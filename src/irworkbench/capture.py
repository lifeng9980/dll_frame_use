"""SDK-only capture for RAW replay and FX3; all lifecycle calls belong to one worker.

The caller supplies the worker/thread. Only request_stop() may be called from another
thread. RAW preview observes frames already read; the SDK does not clock RAW playback.
"""
from __future__ import annotations

import ctypes as c
from dataclasses import dataclass
from pathlib import Path
import threading

import numpy as np

from .sdk import InstalledSdk


class CaptureIntegrityError(RuntimeError):
    """A successful native call did not produce an acceptable complete batch."""


@dataclass(frozen=True)
class CaptureSource:
    backend: str
    name: str
    valid_bits: int = 0

    def __post_init__(self):
        if self.backend not in ("raw_replay", "fx3"):
            raise ValueError("Capture backend must be raw_replay or fx3")
        if not self.name or "\0" in self.name:
            raise ValueError("Capture source must be a nonempty name without NUL")
        if not isinstance(self.valid_bits, int) or not 0 <= self.valid_bits <= 32:
            raise ValueError("valid_bits must be in 0..32 (0 means unknown/index metadata)")

    @classmethod
    def raw_replay(cls, directory: Path | str) -> CaptureSource:
        return cls("raw_replay", str(Path(directory).resolve()))

    @classmethod
    def fx3(cls, name: str, valid_bits: int = 0) -> CaptureSource:
        return cls("fx3", name, valid_bits)


@dataclass(frozen=True)
class FrameStamp:
    sequence: int
    driver_sequence: int
    timestamp_ns: int
    lost_frames: int
    fields: int
    time_origin: int
    reserved: int


def _copy_stamp(stamp):
    return FrameStamp(stamp.sequence, stamp.driver_sequence, stamp.timestamp_ns,
                      stamp.lost_frames, stamp.fields, stamp.time_origin, stamp.reserved)


@dataclass(frozen=True)
class CapturedBatch:
    pixels: np.ndarray  # owned, read-only array, axes: frames, height, width
    stamps: tuple[FrameStamp, ...]
    valid_bits: int


@dataclass(frozen=True)
class CaptureDiagnostics:
    """Rejected attempt evidence only; never a successful CapturedBatch.

    Pixels/stamps contain exactly the completed prefix reported by IR_ReadFrames.
    The SDK does not expose the rejected gap frame or stamps of discarded frames.
    """
    stage: str
    requested_frames: int
    completed_frames: int
    requested_discard_frames: int
    discarded_frames: int
    pixels: np.ndarray
    stamps: tuple[FrameStamp, ...]
    valid_bits: int


class CaptureSession:
    def __init__(self, sdk: InstalledSdk, source: CaptureSource):
        self.sdk = sdk
        self.source = source
        self._owner: int | None = None
        self._opened = False
        self._running = False
        # No source before open; after a failed CloseFrames this stays False even
        # when local ownership is retired and a later close is a no-op.
        self.native_released = True
        self._info = None
        self._preview_buffer = None
        self._last_batch: FrameStamp | None = None
        self._last_preview: FrameStamp | None = None
        self._cancel_lock = threading.RLock()
        self._cancel_requested = False
        self.last_diagnostics: CaptureDiagnostics | None = None

    def _call(self, name, *args):
        return self.sdk.binding.call_sdk(self.sdk.libraries.station, name, *args)

    def _check_owner(self):
        if self._owner is not None and self._owner != threading.get_ident():
            raise RuntimeError("Capture lifecycle must run on the thread that opened the source")

    def _require_running(self):
        self._check_owner()
        if not self._running:
            raise RuntimeError("Start the capture source before reading")

    def open(self) -> CaptureSession:
        self._check_owner()
        if self._opened:
            return self
        binding = self.sdk.binding
        info = binding.IRFrameSourceInfo()
        backend = binding.IR_RAW_REPLAY if self.source.backend == "raw_replay" else binding.IR_DIRECTSHOW
        self._call("IR_OpenFrames", backend, self.source.name.encode("utf-8"),
                   self.source.valid_bits, c.byref(info))
        self._owner = threading.get_ident()
        self._opened = True
        self.native_released = False
        self._info = info
        try:
            if info.data_type not in (binding.IR_TYPE_U16, binding.IR_TYPE_U32):
                raise CaptureIntegrityError(f"SDK source returned unsupported pixel type {info.data_type}")
            if info.geometry.width <= 0 or info.geometry.height <= 0:
                raise CaptureIntegrityError("SDK source returned invalid geometry")
        except Exception:
            self.close()
            raise
        return self

    def start(self) -> None:
        self._check_owner()
        if not self._opened:
            raise RuntimeError("Open the capture source before starting")
        if self._running:
            raise RuntimeError("Capture is already running")
        with self._cancel_lock:
            self._call("IR_StartFrames")
            self._running = True
            self._cancel_requested = False
            self.last_diagnostics = None
            self._last_batch = self._last_preview = None

    def _allocate(self, frames):
        binding, info = self.sdk.binding, self._info
        dtype = np.uint16 if info.data_type == binding.IR_TYPE_U16 else np.uint32
        pixels = np.empty((frames, info.geometry.height, info.geometry.width), dtype=dtype)
        stamps = (binding.IRFrameStamp * frames)()
        view = binding.IRArrayView(pixels.ctypes.data, pixels.nbytes, info.data_type,
                                   info.geometry.width, info.geometry.height, frames)
        batch = binding.IRFrameBatchView(view, info.geometry.valid_bits, stamps, frames)
        return pixels, stamps, batch

    @staticmethod
    def _result(pixels, stamps, batch) -> CapturedBatch:
        copied = tuple(_copy_stamp(stamp) for stamp in stamps[:batch.pixels.frames])
        pixels.flags.writeable = False
        return CapturedBatch(pixels, copied, batch.valid_bits)

    def preview(self) -> CapturedBatch | None:
        """Nonconsuming snapshot; None before first frame or when snapshot is unchanged."""
        self._require_running()
        if self._preview_buffer is None:
            self._preview_buffer = self._allocate(1)
        pixels, stamps, batch = self._preview_buffer
        batch.pixels.frames = 1  # Restore the input capacity after the previous read.
        self._call("IR_TryReadLatestFrame", c.byref(batch))
        if batch.pixels.frames == 0:
            return None
        if batch.pixels.frames != 1:
            raise CaptureIntegrityError("SDK preview returned an invalid frame count")
        stamp = _copy_stamp(stamps[0])
        if stamp == self._last_preview:
            return None
        snapshot = pixels.copy()
        snapshot.flags.writeable = False
        self._last_preview = stamp
        return CapturedBatch(snapshot, (stamp,), batch.valid_bits)

    def _validate_stamps(self, stamps):
        binding = self.sdk.binding
        sequence_fields = binding.IR_HAS_SEQUENCE | binding.IR_HAS_DRIVER_SEQUENCE
        for stamp in stamps:
            if stamp.lost_frames:
                raise CaptureIntegrityError("SDK batch reports lost frames")
            if not stamp.fields & sequence_fields:
                raise CaptureIntegrityError("SDK batch lacks sequence evidence for continuity")
        for previous, current in zip(stamps, stamps[1:]):
            common = previous.fields & current.fields
            if not common & sequence_fields:
                raise CaptureIntegrityError("SDK batch changes sequence metadata availability")
            for flag, field in ((binding.IR_HAS_SEQUENCE, "sequence"),
                                (binding.IR_HAS_DRIVER_SEQUENCE, "driver_sequence")):
                if common & flag and getattr(current, field) != getattr(previous, field) + 1:
                    raise CaptureIntegrityError(f"SDK batch has a {field} discontinuity")
            if (current.time_origin != binding.IR_TIME_UNKNOWN and
                    current.time_origin == previous.time_origin and
                    current.timestamp_ns <= previous.timestamp_ns):
                raise CaptureIntegrityError("SDK batch timestamps do not advance")
        # A flush may intentionally skip frames between batches; the first must still be newer.
        for previous in (self._last_batch, self._last_preview):
            if previous is None:
                continue
            current = stamps[0]
            common = previous.fields & current.fields
            if not common & sequence_fields:
                raise CaptureIntegrityError("Cannot establish freshness across SDK batches")
            for flag, field in ((binding.IR_HAS_SEQUENCE, "sequence"),
                                (binding.IR_HAS_DRIVER_SEQUENCE, "driver_sequence")):
                if common & flag and getattr(current, field) <= getattr(previous, field):
                    raise CaptureIntegrityError(f"SDK batch contains stale {field}")
            if (current.time_origin != binding.IR_TIME_UNKNOWN and
                    current.time_origin == previous.time_origin and
                    current.timestamp_ns <= previous.timestamp_ns):
                raise CaptureIntegrityError("SDK batch contains stale timestamps")

    def read_batch(self, frames: int, timeout_ms: int = 1000,
                   discard_frames: int = 0) -> CapturedBatch:
        """Flush queued frames, then return only a complete, continuous raw SDK batch.

        All nonzero statuses (including errors after a partial read) propagate as the
        original SdkCallError, with CaptureDiagnostics on error.diagnostics and
        last_diagnostics. Partial pixels are diagnostic evidence only. Flush establishes
        a queue boundary, not sensor trigger time. request_stop and batch commit share
        a short lock; neither the native flush nor read holds that lock.
        """
        self._require_running()
        for name, value, minimum in (("frames", frames, 1), ("timeout_ms", timeout_ms, 0),
                                     ("discard_frames", discard_frames, 0)):
            if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= 2147483647:
                raise ValueError(f"{name} must be an integer in {minimum}..2147483647")
        self.last_diagnostics = None
        pixels, stamps, batch = self._allocate(frames)
        discarded = c.c_int32()
        stage, read_started = "flush", False
        try:
            with self._cancel_lock:
                self._check_cancelled()
            self._call("IR_FlushFrames", discard_frames, timeout_ms, c.byref(discarded))
            if discarded.value != discard_frames:
                raise CaptureIntegrityError("SDK flush did not complete the requested discard count")
            stage = "read"
            with self._cancel_lock:
                self._check_cancelled()
            read_started = True
            self._call("IR_ReadFrames", timeout_ms, c.byref(batch))
            stage = "validate"
            if batch.pixels.frames != frames:
                raise CaptureIntegrityError(f"SDK returned a short batch: {batch.pixels.frames}/{frames}")
            result = self._result(pixels, stamps, batch)
            self._validate_stamps(result.stamps)
            stage = "commit"
            with self._cancel_lock:
                self._check_cancelled()
                self._last_batch = result.stamps[-1]
                return result
        except Exception as error:
            completed = max(0, min(frames, batch.pixels.frames)) if read_started else 0
            evidence = pixels[:completed].copy()
            evidence.flags.writeable = False
            copied = tuple(_copy_stamp(stamp) for stamp in stamps[:completed])
            diagnostic = CaptureDiagnostics(stage, frames, completed, discard_frames,
                                            discarded.value, evidence, copied, batch.valid_bits)
            self.last_diagnostics = error.diagnostics = diagnostic
            raise

    def _check_cancelled(self) -> None:
        # Caller holds _cancel_lock: this is the linearization point against request_stop.
        if self._cancel_requested:
            raise self.sdk.binding.SdkCallError(
                "IR_ReadFrames", self.sdk.binding.IR_CANCELLED,
                "Python capture cancellation observed before batch commit")

    def request_stop(self) -> None:
        """Thread-safe, latched request; owner worker must still stop and close."""
        with self._cancel_lock:
            if self._running:
                self._cancel_requested = True
                self.sdk.libraries.station.IR_RequestStop()

    def stop(self) -> None:
        self._check_owner()
        with self._cancel_lock:
            if self._running:
                self._call("IR_StopFrames")
                self._running = False
                self._last_batch = self._last_preview = None

    def close(self) -> None:
        """Attempt cleanup once, then retire local ownership even on native failure.

        Frozen SDK CloseFrames can return an error before OR after consuming its global
        source; it has no source handle/generation or consumption probe. Retrying an old
        object's close could close a newer source. If the old source remains occupied,
        a new open fails through the SDK; restart the process to recover that unknown state.
        """
        self._check_owner()
        with self._cancel_lock:
            if not self._opened:
                return
            errors = []
            try:
                self.stop()
            except Exception as error:
                errors.append(error)
            try:
                self._call("IR_CloseFrames")
            except Exception as error:
                error.add_note(
                    "Local capture session retired after CloseFrames attempt; native source "
                    "consumption is unknown. Do not retry close; restart the process if a new open is busy.")
                errors.append(error)
            finally:
                self.native_released = not errors
                self._opened = self._running = False
                self._info = None
                self._preview_buffer = None
                self._last_batch = self._last_preview = None
                self._owner = None
            if len(errors) == 1:
                raise errors[0]
            if errors:
                raise ExceptionGroup("Capture stop and close failed", errors)

    def __enter__(self) -> CaptureSession:
        return self.open()

    def __exit__(self, exc_type, exc, traceback):
        try:
            self.close()
        except Exception as cleanup:
            if exc is not None:
                raise BaseExceptionGroup("Capture operation and cleanup failed", [exc, cleanup]) from None
            raise
        return False
