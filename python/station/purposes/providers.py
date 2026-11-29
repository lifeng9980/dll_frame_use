"""Provider layer: synthetic FPA model, capture result DTO and the live/sim providers.

Extracted verbatim from ``purposes.common`` (behaviour unchanged).  Dependency direction:
``purposes.common -> purposes.providers``; this module imports only the SDK binding and ``bench``
(plus stdlib/numpy) and never imports ``purposes.common``.  Providers receive the purpose ``ctx``
by duck typing; the production ``LiveProvider`` only calls the guarded ``Station`` hardware methods
(no bench bypass).
"""
from __future__ import annotations

import csv
import json
from ctypes import byref
import shutil
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from bench import Bench, PowerReading, commands
from sdk_binding import default_sdk_dir

STATION_DIR = Path(__file__).resolve().parents[1]
USE_ROOT = STATION_DIR.parents[1]

SDK_RELEASE_BIN = Path(default_sdk_dir())


CAPTURE_SAMPLE_STD = 0


SIM_SIZE = 64


SIM_KNEE_DN = 55000.0


SIM_K_DN_PER_US = 1.54


SIM_TEMPORAL_NOISE_DN = 9.0


SIM_FLICKER_DN = 200.0


SIM_FLICKER_PIXELS = 5


SIM_DMM_DIODE_V = 1.080


def _result_from_maps(integration_us, frame_hz, gpol_v, frames, mean_map, noise_map, summary, pixels, mono):
    sat_threshold = 65535.0 * 0.995
    saturated = float(np.mean(mean_map >= sat_threshold)) if mean_map.size else 0.0
    return CaptureResult(
        integration_us=int(integration_us),
        frame_hz=int(frame_hz),
        gpol_v=float(gpol_v),
        frames=int(frames),
        mean_dn=float(summary[0]),
        temporal_noise_dn=float(summary[1]),
        spatial_rms_dn=float(np.sqrt(np.mean((mean_map - float(np.mean(mean_map))) ** 2))) if mean_map.size else 0.0,
        min_dn=float(np.min(pixels)) if pixels is not None else float(np.min(mean_map)),
        max_dn=float(np.max(pixels)) if pixels is not None else float(np.max(mean_map)),
        saturated_fraction=saturated,
        mean_map=np.asarray(mean_map, dtype=np.float64),
        noise_map=np.asarray(noise_map, dtype=np.float64),
        pixels=pixels,
        started_mono_ns=int(mono),
    )


_PRNU_CACHE = {}


def _prnu_maps(size):
    if size not in _PRNU_CACHE:
        rng = np.random.default_rng(20261127)
        prnu = 1.0 + 0.03 * rng.standard_normal((size, size))
        fpn = 200.0 * rng.standard_normal((size, size))
        flicker = np.zeros(size * size, dtype=bool)
        flicker[rng.choice(size * size, size=SIM_FLICKER_PIXELS, replace=False)] = True
        _PRNU_CACHE[size] = (prnu, fpn, flicker.reshape(size, size))
    return _PRNU_CACHE[size]


def sim_response_dn(integration_us, gpol_v, blackbody_c, *, k=SIM_K_DN_PER_US):
    """Monotonic, integration-linear response with a soft knee above 55000 DN."""
    bb_factor = 1.0 + max(0.0, float(blackbody_c) - 20.0) / 50.0
    gpol_factor = 1.0 / max(0.1, float(gpol_v))
    raw = float(k) * float(integration_us) * bb_factor * gpol_factor
    if raw > SIM_KNEE_DN:
        raw = SIM_KNEE_DN + 0.02 * (raw - SIM_KNEE_DN)
    return raw


def synthesize_frames(*, integration_us, gpol_v, blackbody_c, frames, size=SIM_SIZE):
    prnu, fpn, flicker = _prnu_maps(size)
    level = sim_response_dn(integration_us, gpol_v, blackbody_c)
    mean_map = level * prnu + fpn
    seed = (int(level * 1000) ^ int(float(gpol_v) * 1000) ^ int(integration_us) ^ int(frames)) & 0x7FFFFFFF
    rng = np.random.default_rng(seed)
    out = np.empty((int(frames), size, size), dtype=np.float64)
    for index in range(int(frames)):
        frame = mean_map + SIM_TEMPORAL_NOISE_DN * rng.standard_normal((size, size))
        frame[flicker] += SIM_FLICKER_DN
        out[index] = frame
    np.clip(out, 0.0, 65535.0, out=out)
    return out.astype(np.uint16)


def _timing_settings(ctx, integration_us, frame_hz, settings=None):
    """ctx.settings + declared overrides + (integration_us, frame_hz), defaulting ``empty_us``.

    ``empty_us`` is derived from the frame rate only when the caller did not declare an explicit
    override, so a replay point can pin the exact register value the detector must see.
    """
    integration_us, frame_hz = int(integration_us), int(frame_hz)
    overrides = dict(settings or {})
    merged = dict(ctx.settings)
    merged.update(overrides)
    merged.update(integration_us=integration_us, frame_hz=frame_hz)
    if "empty_us" not in overrides:
        merged["empty_us"] = max(0, 1_000_000 // frame_hz - integration_us)
    return merged


class SimProvider:
    """Synthetic FPA target: model -> temp RAW -> real IR_station/IR_analysis C ABI."""

    name = "sim-fpa"

    def __init__(self, sdk_dir=None, *, size=SIM_SIZE, control_port=None, use_server=False):
        self.sdk_dir = Path(sdk_dir or SDK_RELEASE_BIN)
        self.size = int(size)
        self.control_port = int(control_port) if control_port is not None else None
        self.use_server = bool(use_server)
        self.blackbody_target_c = 20.0
        self.blackbody_actual_c = 20.0
        self.dmm_voltage_v = SIM_DMM_DIODE_V
        self.dmm_jitter_v = 0.0
        self._dmm_tick = 0
        self.gpol_v = 1.0
        self.integration_us = 1000
        self.frame_hz = 50
        self._bench = None

    # ---- virtual-bench plumbing
    def _station_bench(self, ctx):
        return ctx.station.bench()

    def _role_device(self, ctx, role_name):
        role = ctx.role(role_name)
        dev_id = role.get("device") if role else None
        if dev_id is None:
            raise RuntimeError(f"虚拟台架模式需要配置 {role_name} 设备")
        return dev_id, ctx.device(dev_id)

    def prepare(self, ctx):
        # Program the IT6332A channel limits before the power-cycle precheck (virtual default is 1.0 A).
        if not self.use_server:
            return
        cool_role = ctx.role("cooler_power") or {}
        det_role = ctx.role("detector_power") or {}
        dev_id = det_role.get("device") or cool_role.get("device")
        if dev_id is None:
            return
        bench = self._station_bench(ctx)
        handle = bench.open_device(dev_id, ctx.device(dev_id))
        reading = PowerReading()
        for role, default_channel, default_amps in ((cool_role, 1, 2.0), (det_role, 2, 1.5)):
            if not role:
                continue
            channel = int(role.get("channel") or default_channel)
            volts = float(role.get("expected_voltage_v", 12.0))
            amps = float(role.get("expected_current_a", default_amps))
            bench.call("IR_SetPowerChannel", handle, channel, volts, amps, byref(reading))
            ctx.log(f"[sim] IR_SetPowerChannel CH{channel} {volts:.2f}V/{amps:.3f}A")

    def _server_state(self):
        if self.control_port is None:
            raise RuntimeError("SimProvider(use_server=True) 需要 control_port")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(f"http://127.0.0.1:{self.control_port}/state")
        try:
            with opener.open(request, timeout=5) as reply:
                return json.loads(reply.read().decode("utf-8"))
        except (urllib.error.URLError, OSError) as err:
            raise RuntimeError(f"无法读取虚拟台架 /state: {err}") from err

    # blackbody / dmm
    def set_blackbody(self, ctx, target_c):
        if self.use_server:
            dev_id, dev_cfg = self._role_device(ctx, "blackbody")
            setpoint = self._station_bench(ctx).set_blackbody(dev_id, dev_cfg, float(target_c))
            self.blackbody_target_c = float(target_c)
            self.blackbody_actual_c = float(setpoint)
            ctx.log(f"[sim] IR_SetBlackbody {target_c:.3f} °C -> {self.blackbody_actual_c:.3f}")
            return {"actual_c": self.blackbody_actual_c, "setpoint_c": self.blackbody_actual_c, "stable": True}
        self.blackbody_target_c = float(target_c)
        self.blackbody_actual_c = float(target_c)
        ctx.log(f"[sim] blackbody setpoint -> {target_c:.3f} °C")
        return {"actual_c": self.blackbody_actual_c, "setpoint_c": self.blackbody_target_c, "stable": True}

    def read_blackbody(self, ctx):
        if self.use_server:
            dev_id, dev_cfg = self._role_device(ctx, "blackbody")
            return self._station_bench(ctx).read_blackbody(dev_id, dev_cfg)
        return {"actual_c": self.blackbody_actual_c, "setpoint_c": self.blackbody_target_c, "stable": True}

    def read_dmm(self, ctx):
        if self.use_server:
            dev_id, dev_cfg = self._role_device(ctx, "dmm")
            return float(self._station_bench(ctx).read_dmm(dev_id, dev_cfg))
        value = float(self.dmm_voltage_v)
        if self.dmm_jitter_v:
            value += self.dmm_jitter_v if self._dmm_tick % 2 else -self.dmm_jitter_v
            self._dmm_tick += 1
        return value

    # detector knobs
    def initialize(self, ctx, dut_id=None):
        if self.use_server:
            ctx.log("[sim] detector initialisation over COM16 (6 steps / 25 commands)")
            dev_id, dev_cfg = ctx.detector_device()
            bench = self._station_bench(ctx)
            for step in ctx.steps:
                bench.apply(commands(step, ctx.settings, ctx.profile_data), ctx.log, dev_id, dev_cfg)
            return
        ctx.log("[sim] detector initialisation skipped (synthetic RAW replay)")

    def set_gpol(self, ctx, gpol_v):
        self.gpol_v = float(gpol_v)
        if self.use_server:
            dev_id, dev_cfg = ctx.detector_device()
            self._station_bench(ctx).set_detector_gpol(dev_id, dev_cfg, float(gpol_v))

    def apply_timing(self, ctx, integration_us, frame_hz, settings=None):
        self.integration_us = int(integration_us)
        self.frame_hz = int(frame_hz)
        if self.use_server:
            dev_id, dev_cfg = ctx.detector_device()
            merged = _timing_settings(ctx, integration_us, frame_hz, settings)
            self._station_bench(ctx).apply(commands("timing", merged, ctx.profile_data),
                                           ctx.log, dev_id, dev_cfg)

    def close(self):
        if self._bench is not None:
            try:
                self._bench.close()
            except Exception:  # pragma: no cover
                pass
            self._bench = None

    def capture(self, ctx, *, integration_us, frame_hz, gpol_v, frames, discard, keep=False):
        if self.use_server:
            state = self._server_state()
            detector = state.get("detector") or {}
            power = state.get("power") or {}
            outputs = power.get("output") or []
            if not detector.get("powered"):
                raise RuntimeError("虚拟台架 state.detector.powered=False，拒绝合成采集")
            if len(outputs) < 2 or not outputs[1]:
                raise RuntimeError("虚拟台架 state.power.output[1]=False（探测器通道未上电），拒绝合成采集")
            self.set_gpol(ctx, gpol_v)
            overrides = ctx.timing_override_for(integration_us, frame_hz)
            if overrides:
                self.apply_timing(ctx, integration_us, frame_hz, settings=overrides)
            else:
                self.apply_timing(ctx, integration_us, frame_hz)
            state = self._server_state()
            detector = state.get("detector") or {}
            blackbody = state.get("blackbody") or {}
            if blackbody.get("actual_c") is not None:
                self.blackbody_actual_c = float(blackbody["actual_c"])
            integration_us = int(detector.get("integration_us") or integration_us)
            gpol_v = float(detector.get("gpol_v") if detector.get("gpol_v") is not None else gpol_v)
        total = int(frames) + int(discard)
        data = synthesize_frames(integration_us=integration_us, gpol_v=gpol_v,
                                 blackbody_c=self.blackbody_actual_c, frames=total, size=self.size)
        tmp = Path(tempfile.mkdtemp(prefix="ir_purpose_raw_"))
        try:
            (tmp / "frames.raw").write_bytes(data.tobytes())
            with (tmp / "frames.csv").open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format", "bit_depth",
                                 "endianness", "sequence", "timestamp_ns", "time_origin", "lost_frames"])
                for index in range(total):
                    writer.writerow([index, self.size, self.size, self.size * 2, "RAW16_LE", 16, "little",
                                     index + 1, (index + 1) * 20_000_000, 1, 0])
            if self._bench is None:
                self._bench = Bench({"sdk_dir": str(self.sdk_dir), "raw_source": str(tmp), "camera": "FX3"})
            else:
                self._bench.config["raw_source"] = str(tmp)
            pixels, _stamps, mean_map, noise_map, summary, mono = self._bench.capture_with_maps(
                int(frames), int(discard), sample_std=CAPTURE_SAMPLE_STD, keep=bool(keep))
        finally:
            if self._bench is not None:
                try:
                    self._bench.close_camera()
                except Exception:  # pragma: no cover
                    pass
            shutil.rmtree(tmp, ignore_errors=True)
        return _result_from_maps(integration_us, frame_hz, gpol_v, frames, mean_map, noise_map, summary,
                                 pixels if keep else None, mono)


class LiveProvider:
    """Real bench: detector serial writes + FX3 capture through the single guarded ``Station`` path.

    Every hardware call goes to the *current* ``Station`` interface.  There is deliberately no
    ``getattr``/``bench()`` escape hatch: a test double must implement the same interface, otherwise
    the call fails loudly instead of silently bypassing the safety gates.
    """

    name = "live"

    def initialize(self, ctx, dut_id=None):
        ctx.log("[live] detector initialisation (6 steps)")
        ctx.station.initialize_detector(ctx.steps, ctx.settings, ctx.profile_data,
                                        dut_id=dut_id, log_fn=ctx.log,
                                        cancel_event=ctx.cancel_event)
        ctx.state.set("detector_initialized", True)

    def set_gpol(self, ctx, gpol_v):
        return ctx.station.set_gpol(float(gpol_v), cancel_event=ctx.cancel_event)

    def apply_timing(self, ctx, integration_us, frame_hz, settings=None):
        merged = _timing_settings(ctx, integration_us, frame_hz, settings)
        return ctx.station.apply_timing(merged, ctx.profile_data, log_fn=ctx.log,
                                        cancel_event=ctx.cancel_event)

    def capture(self, ctx, *, integration_us, frame_hz, gpol_v, frames, discard, keep=False):
        self.set_gpol(ctx, gpol_v)
        overrides = ctx.timing_override_for(integration_us, frame_hz)
        if overrides:
            self.apply_timing(ctx, integration_us, frame_hz, settings=overrides)
        else:
            self.apply_timing(ctx, integration_us, frame_hz)
        result = ctx.station.capture_measurement(
            int(frames), int(discard), sample_std=CAPTURE_SAMPLE_STD, keep_pixels=bool(keep))
        pixels, _stamps, mean_map, noise_map, summary, mono = result
        return _result_from_maps(integration_us, frame_hz, gpol_v, frames, mean_map, noise_map, summary,
                                 pixels if keep else None, mono)


@dataclass
class CaptureResult:
    integration_us: int
    frame_hz: int
    gpol_v: float
    frames: int
    mean_dn: float
    temporal_noise_dn: float
    spatial_rms_dn: float
    min_dn: float
    max_dn: float
    saturated_fraction: float
    mean_map: np.ndarray = field(repr=False)
    noise_map: np.ndarray = field(repr=False)
    pixels: np.ndarray | None = field(default=None, repr=False)
    started_mono_ns: int = 0

    def to_summary(self):
        return {
            "integration_us": self.integration_us,
            "frame_hz": self.frame_hz,
            "gpol_v": round(float(self.gpol_v), 6),
            "frames": self.frames,
            "mean_dn": round(float(self.mean_dn), 4),
            "temporal_noise_dn": round(float(self.temporal_noise_dn), 4),
            "spatial_rms_dn": round(float(self.spatial_rms_dn), 4),
            "min_dn": round(float(self.min_dn), 4),
            "max_dn": round(float(self.max_dn), 4),
            "saturated_fraction": round(float(self.saturated_fraction), 6),
        }


class SimBlackbodyServer:
    """Minimal DOC058 TCP blackbody used only by the explicit ``hil`` target."""

    def __init__(self, temperature=20.0, host="127.0.0.1"):
        sys.path.insert(0, str(USE_ROOT.parent / "dll_frame" / "simulators"))
        from ir_sim_devices import Blackbody  # noqa: E402
        self.bb = Blackbody(tcp=True, temperature=float(temperature), stable=True)
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.bind((host, 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def _serve(self):
        self.srv.settimeout(0.1)
        while not self.stop.is_set():
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.1)
                buf = b""
                while not self.stop.is_set():
                    try:
                        chunk = conn.recv(4096)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\r" in buf:
                        request, buf = buf.split(b"\r", 1)
                        reply = self.bb.handle(request)
                        if reply:
                            conn.sendall(reply)

    def close(self):
        self.stop.set()
        try:
            self.srv.close()
        except OSError:
            pass
        self.thread.join(2)


_SIM_BLACKBODY = None


SIM_BLACKBODY_DEVICE_ID = "bb_sim"


def start_sim_blackbody(temperature=20.0):
    """Start (or reuse) the in-process DOC058 simulated blackbody and return its server."""
    global _SIM_BLACKBODY
    if _SIM_BLACKBODY is None:
        _SIM_BLACKBODY = SimBlackbodyServer(float(temperature)).start()
    return _SIM_BLACKBODY


def stop_sim_blackbody():
    global _SIM_BLACKBODY
    if _SIM_BLACKBODY is not None:
        try:
            _SIM_BLACKBODY.close()
        finally:
            _SIM_BLACKBODY = None


def sim_blackbody_device(server=None, device_id=SIM_BLACKBODY_DEVICE_ID):
    """Return ``(device_id, device_cfg)`` for the in-process simulated blackbody."""
    server = start_sim_blackbody() if server is None else server
    return device_id, {
        "driver": "pcn7-lt",
        "source": "simulated",
        "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": server.port,
                       "timeout_ms": 1500},
    }
