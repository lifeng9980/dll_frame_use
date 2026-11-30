"""Own the SDK frame source on a dedicated thread across measurement rounds."""

from concurrent.futures import CancelledError
from dataclasses import dataclass
import math
from pathlib import Path
from threading import Event, Lock
from time import monotonic

from PySide6 import QtCore

from irworkbench.capture import CaptureSession, CaptureSource
from irworkbench.sdk import load_installed_sdk
from irworkbench.storage import RunArchive


@dataclass
class _Round:
    destination: Path
    metadata: dict
    cancelled: bool = False
    reading: bool = False
    committed: bool = False
    terminal: bool = False
    stop_requested: bool = False


class _CaptureWorker(QtCore.QObject):
    opened = QtCore.Signal()
    invalidated = QtCore.Signal()
    previewed = QtCore.Signal(object, float)
    released = QtCore.Signal(bool)
    completed = QtCore.Signal(object, object)
    failed = QtCore.Signal(str, str)
    closed = QtCore.Signal()

    def __init__(self, config, sdk_loader, session_factory):
        super().__init__()
        self._config = config
        self._options = config.capture
        self._sdk_loader = sdk_loader
        self._session_factory = session_factory
        self._sdk = self._session = None
        self._closing = Event()
        self._closed = False
        self._round_lock = Lock()

    @QtCore.Slot()
    def open(self):
        try:
            if not self._closing.is_set():
                options = self._options
                self._sdk = self._sdk_loader(self._config.sdk_prefix)
                if self._closing.is_set():
                    return
                source = CaptureSource(options.backend, options.name, options.valid_bits)
                self._session = self._session_factory(self._sdk, source)
                self._session.open()
                # Open can block. A close requested while it ran must never start it.
                if not self._closing.is_set():
                    self._session.start()
        except Exception as error:
            self.failed.emit("open", str(error))
            self.close()
        else:
            if not self._closing.is_set():
                self.opened.emit()

    @QtCore.Slot()
    def preview(self):
        frame = None
        observed_at = monotonic()
        try:
            if not self._closing.is_set():
                frame = self._session.preview()
        except Exception as error:
            self.failed.emit("preview", str(error))
        self.previewed.emit(frame, observed_at)

    def cancel(self, round_request):
        # Only this method runs outside the owner thread. The short lock excludes
        # cancellation during the transition from SDK read to archive commit.
        with self._round_lock:
            if round_request.committed or round_request.terminal or round_request.cancelled:
                return False
            round_request.cancelled = True
            if round_request.reading:
                self._session.request_stop()
                round_request.stop_requested = True
            return True

    def request_close(self, round_request):
        self._closing.set()
        if round_request is not None:
            self.cancel(round_request)

    def _read(self, round_request):
        with self._round_lock:
            if round_request.cancelled:
                raise CancelledError("Cancelled before reading frames")
            round_request.reading = True
        try:
            options = self._options
            batch = self._session.read_batch(options.frames, options.timeout_ms, options.discard_frames)
        except BaseException:
            with self._round_lock:
                round_request.reading = False
                round_request.terminal = True
            raise
        with self._round_lock:
            round_request.reading = False
            if round_request.cancelled:
                round_request.terminal = True
                raise CancelledError("Cancelled before archiving the batch")
            round_request.committed = True
        return batch

    @QtCore.Slot(object)
    def record(self, round_request):
        options = self._options
        archive = None
        try:
            archive = RunArchive(round_request.destination, "capture", {
                **round_request.metadata,
                "station_id": self._config.station_id,
                "measurement_class": "live" if options.backend == "fx3" else "replay",
                "sdk_build_id": self._sdk.build_id,
                "source": {"backend": options.backend, "name": options.name},
                "requested_frames": options.frames,
                "timeout_ms": options.timeout_ms,
                "requested_discard_frames": options.discard_frames,
            })
            batch = self._read(round_request)
            archive.add_batch(batch, sdk=self._sdk)
            archive.finish("completed")
        except Exception as error:
            self._report_failure(round_request, archive, error)
        else:
            with self._round_lock:
                round_request.terminal = True
            self.completed.emit(archive.directory, batch)

    def _report_failure(self, round_request, archive, error):
        # Freeze before terminal archive I/O: a late UI cancel cannot change an
        # existing failure into a cancellation or cause an unrelated restart.
        with self._round_lock:
            round_request.terminal = True
            stopped = round_request.stop_requested
        cancelled = isinstance(error, CancelledError) or (
            self._sdk is not None and getattr(error, "status", None) == self._sdk.binding.IR_CANCELLED)
        message = str(error)
        diagnostic = getattr(error, "diagnostics", None)
        if diagnostic is not None:
            message += (f" ({diagnostic.stage}: {diagnostic.completed_frames}/{diagnostic.requested_frames} frames,"
                        f" {diagnostic.discarded_frames}/{diagnostic.requested_discard_frames} discarded)")
        status = "cancelled" if cancelled else "failed"
        if archive is not None:
            try:
                archive.finish(status, diagnostic=message)
            except Exception as storage_error:
                message += f". Writing terminal record failed: {storage_error}"
            message += f" [{archive.directory}]"
        if stopped and not self._closing.is_set():
            self.invalidated.emit()
            try:
                self._session.stop()
                # Stop can block too. Closing wins over recovery once it returns.
                if not self._closing.is_set():
                    self._session.start()
                    self.opened.emit()
            except Exception as restart_error:
                self.failed.emit("record", f"{message}. Capture restart failed: {restart_error}")
                self.close()
                return
        self.failed.emit("cancel" if cancelled else "record", message)

    @QtCore.Slot()
    def close(self):
        self._closing.set()
        if self._closed:
            return
        self._closed = True
        self.invalidated.emit()
        released = True
        if self._session is not None:
            try:
                self._session.close()
            except Exception as error:
                released = False
                self.failed.emit("close", f"{error}. Native capture source release is uncertain; "
                                 "do not retry this source's close. Restart the process if a new open is busy.")
            finally:
                self._session = None
        self.released.emit(released)
        self.closed.emit()


class CaptureController(QtCore.QObject):
    """Require three fresh, advancing FX3 snapshots; RAW is ready after start.

    Preview can skip callback sequences. Source timestamps are compared only within
    their advertised clock domain, never against the host monotonic clock.
    `stopped` means the worker exited. Check `native_released` before releasing an
    external ownership/power guard: native cleanup may have failed ambiguously.
    """

    ready = QtCore.Signal(bool)
    previewed = QtCore.Signal(object)
    completed = QtCore.Signal(object, object)
    failed = QtCore.Signal(str, str)
    stopped = QtCore.Signal()
    _peek = QtCore.Signal()
    _record = QtCore.Signal(object)
    _close = QtCore.Signal()

    def __init__(self, config, parent=None, *, sdk_loader=load_installed_sdk, session_factory=CaptureSession):
        super().__init__(parent)
        self.native_released = False
        self._raw_replay = config.capture.backend == "raw_replay"
        self._stale_s = config.stale_ms / 1000
        self._source_opened = False
        self._is_ready = None
        self._last_stamp = None
        self._batch_stamp = None
        self._last_fresh = None
        self._advancing = 0
        self._configuration_active = False
        self._configuration_fence = None
        self._needs_baseline = False
        self._closing = False
        self._preview_pending = False
        self._round = None
        self._freshness_timer = QtCore.QTimer(self)
        self._freshness_timer.setSingleShot(True)
        self._freshness_timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self._freshness_timer.timeout.connect(self._expire_readiness)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._poll_preview)
        self._thread = QtCore.QThread(self)
        self._worker = _CaptureWorker(config, sdk_loader, session_factory)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.open)
        self._peek.connect(self._worker.preview, QtCore.Qt.ConnectionType.QueuedConnection)
        self._record.connect(self._worker.record, QtCore.Qt.ConnectionType.QueuedConnection)
        self._close.connect(self._worker.close, QtCore.Qt.ConnectionType.QueuedConnection)
        self._worker.opened.connect(self._opened)
        self._worker.invalidated.connect(self._source_invalidated)
        self._worker.released.connect(self._released)
        self._worker.previewed.connect(self._preview_result)
        self._worker.completed.connect(self._completed)
        self._worker.failed.connect(self._failed)
        self._worker.closed.connect(self._thread.quit, QtCore.Qt.ConnectionType.DirectConnection)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._finished)
        self._thread.start()

    def acquire(self, destination, metadata):
        if not self._raw_replay:
            self._expire_readiness()
        if (self._closing or self._configuration_active or self._round is not None
                or not self._source_opened or not self._is_ready):
            return False
        self._round = _Round(Path(destination), dict(metadata))
        self._timer.stop()
        self._invalidate_readiness()
        self._record.emit(self._round)
        return True

    def set_configuration_active(self, active: bool) -> bool:
        """Bracket detector writes without stopping the camera or cancelling a batch.

        Call True before submitting a write and False after its ACK/failure. After
        False, ignore pre-ACK preview work, establish a new snapshot baseline, then
        require three advancing observations. This proves new callbacks, not an
        exact sensor exposure time; per-round discard remains the SDK's contract.
        """
        if type(active) is not bool:
            raise ValueError("active must be a boolean")
        if self._closing or self._round is not None or active == self._configuration_active:
            return False
        self._configuration_active = active
        self._timer.stop()
        self._invalidate_readiness()
        if not active:
            self._configuration_fence = monotonic()
            self._needs_baseline = not self._raw_replay
            self._resume_preview()
        return True

    def cancel(self):
        return self._round is not None and self._worker.cancel(self._round)

    def close(self):
        if not self._closing:
            self._closing = True
            self._timer.stop()
            self._source_invalidated()
            self._worker.request_close(self._round)
            self._close.emit()

    def _set_ready(self, ready):
        if self._is_ready != ready:
            self._is_ready = ready
            self.ready.emit(ready)

    def _invalidate_readiness(self):
        self._advancing = 0
        self._last_fresh = None
        self._freshness_timer.stop()
        self._set_ready(False)

    @QtCore.Slot()
    def _source_invalidated(self):
        self._source_opened = False
        self._last_stamp = self._batch_stamp = None
        self._invalidate_readiness()

    @QtCore.Slot(bool)
    def _released(self, released):
        self.native_released = released

    @QtCore.Slot()
    def _expire_readiness(self):
        if self._raw_replay or self._last_fresh is None:
            return
        remaining = self._stale_s - (monotonic() - self._last_fresh)
        if remaining <= 0:
            self._invalidate_readiness()
        else:
            self._freshness_timer.start(max(1, math.ceil(remaining * 1000)))

    @QtCore.Slot()
    def _opened(self):
        if not self._closing:
            self._last_stamp = self._batch_stamp = None
            self._source_opened = True
            self._invalidate_readiness()
            self._set_ready(self._raw_replay and self._round is None and not self._configuration_active)
            if self._round is None and not self._configuration_active:
                self._timer.start()

    @QtCore.Slot()
    def _poll_preview(self):
        if (self._source_opened and not self._closing and not self._configuration_active
                and self._round is None and not self._preview_pending):
            self._preview_pending = True
            self._peek.emit()

    def _newer_than(self, previous, stamp):
        binding = self._worker._sdk.binding
        common = previous.fields & stamp.fields
        flags = (binding.IR_HAS_SEQUENCE, binding.IR_HAS_DRIVER_SEQUENCE)
        if not common & (flags[0] | flags[1]):
            return False
        for flag, field in zip(flags, ("sequence", "driver_sequence")):
            if common & flag and getattr(stamp, field) <= getattr(previous, field):
                return False
        return (stamp.time_origin != previous.time_origin or
                stamp.time_origin == binding.IR_TIME_UNKNOWN or
                stamp.timestamp_ns > previous.timestamp_ns)

    @QtCore.Slot(object, float)
    def _preview_result(self, result, observed_at=None):
        self._preview_pending = False
        if (self._closing or self._configuration_active or not self._source_opened
                or self._round is not None):
            return
        observed_at = monotonic() if observed_at is None else observed_at
        if self._configuration_fence is not None and observed_at < self._configuration_fence:
            return
        # A preview queued before/during the formal batch may arrive afterwards.
        # It must never replace that batch's last image or rebuild readiness.
        if self._batch_stamp is not None and result is not None:
            if len(result.stamps) != 1 or not self._newer_than(self._batch_stamp, result.stamps[0]):
                if not self._raw_replay:
                    self._invalidate_readiness()
                return
        if self._raw_replay:
            if result is not None:
                if self._last_stamp is None or self._newer_than(self._last_stamp, result.stamps[0]):
                    self._last_stamp = result.stamps[0]
                    self.previewed.emit(result.pixels[0])
            return
        self._expire_readiness()
        observed_at = monotonic() if observed_at is None else observed_at
        if result is None or monotonic() - observed_at >= self._stale_s:
            self._invalidate_readiness()
            return
        binding = self._worker._sdk.binding
        flags = (binding.IR_HAS_SEQUENCE, binding.IR_HAS_DRIVER_SEQUENCE)
        if len(result.stamps) != 1 or result.pixels.shape[0] != 1:
            self._invalidate_readiness()
            return
        stamp = result.stamps[0]
        if (not stamp.fields & (flags[0] | flags[1]) or
                (stamp.fields & binding.IR_HAS_LOSS and stamp.lost_frames)):
            self._invalidate_readiness()
            return
        previous = self._last_stamp
        rebuild = previous is None
        if previous is not None:
            common = previous.fields & stamp.fields
            if not common & (flags[0] | flags[1]):
                rebuild = True
            else:
                for flag, field in zip(flags, ("sequence", "driver_sequence")):
                    if common & flag and getattr(stamp, field) <= getattr(previous, field):
                        self._invalidate_readiness()
                        return
            if stamp.time_origin != previous.time_origin:
                rebuild = True
            elif (stamp.time_origin != binding.IR_TIME_UNKNOWN and
                    stamp.timestamp_ns <= previous.timestamp_ns):
                self._invalidate_readiness()
                return
        if self._needs_baseline:
            self._needs_baseline = False
            self._last_stamp = stamp
            self._invalidate_readiness()
            return
        self._last_stamp = stamp
        self._last_fresh = observed_at
        self._advancing = 1 if rebuild else self._advancing + 1
        self._set_ready(self._advancing >= 3)
        self._expire_readiness()
        self.previewed.emit(result.pixels[0])

    def _resume_preview(self):
        if not self._closing and not self._configuration_active and self._source_opened:
            self._set_ready(self._raw_replay)
            self._timer.start()

    @QtCore.Slot(object, object)
    def _completed(self, path, batch):
        self._round = None
        self._invalidate_readiness()
        self._last_stamp = self._batch_stamp = batch.stamps[-1]
        self._resume_preview()
        self.completed.emit(path, batch)

    @QtCore.Slot(str, str)
    def _failed(self, operation, message):
        if operation in ("open", "close"):
            self._source_invalidated()
        elif operation == "preview" and not self._raw_replay:
            self._invalidate_readiness()
        if operation in ("record", "cancel"):
            self._round = None
            self._resume_preview()
        self.failed.emit(operation, message)

    @QtCore.Slot()
    def _finished(self):
        self._timer.stop()
        self._source_invalidated()
        if not self._thread.wait(0):
            QtCore.QTimer.singleShot(10, self, self._finished)
            return
        self.stopped.emit()
