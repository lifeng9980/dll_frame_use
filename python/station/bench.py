"""Detector wire encoding and the IR SDK C ABI used by the station app.

Every ctypes structure / DLL signature lives in :mod:`sdk_binding`; this module only keeps the
bench-level workflows (wire encoding, device handles, capture batches).  The short structure
names below are re-exported so existing callers (``app``, ``purposes``, tests) keep working.
"""
from contextlib import nullcontext
import ctypes as c
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import threading
import time

import json5
import numpy as np

from sdk_binding import (  # noqa: F401 - re-exported for backwards compatibility
    DRIVER_KINDS,
    D,
    I,
    P,
    Array,
    Batch,
    BlackbodyReading,
    CaptureStats,
    Dmm,
    Geometry,
    HANDLE,
    IRArrayView,
    IRCaptureStats,
    IRDetectorCurrentReading,
    IRFrameBatchView,
    IRFrameSourceInfo,
    IRFrameStamp,
    IRGeometry,
    IRPowerCurrentStableSpec,
    IRPowerReading,
    Source,
    Stamp,
    PowerReading,
    call_sdk,
    load_sdk,
)


STEPS = {"voltage": "电压设置", "clock": "时钟频率", "config": "下发配置位",
         "sample": "采样点移动", "phase": "相位移动", "timing": "积分时间设置"}

# Canonical full-initialisation order required before a ``write_uncertain`` state may be cleared.
DETECTOR_STEPS = ("voltage", "clock", "config", "timing", "sample", "phase")

VOLTAGES = (
    ("fine", (0x11, 0x12, 0x13, 0x17), lambda v: (v - 1.41) * 204.8),
    ("normal", (0x14, 0x15, 0x16, 0x18), lambda v: (v - 1.488) * 1e6 / 3906),
    ("bias", (0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x29, 0x31, 0x32),
     lambda v: v * 65535 / 5),
)


def read_profile(path):
    profile = json5.loads(Path(path).read_text(encoding="utf-8-sig"), allow_duplicate_keys=False)
    if profile["schema_version"] != 1:
        raise ValueError("探测器配置版本必须为 1")
    return profile


def config_number(value):
    return int(value, 0) if isinstance(value, str) else value


def commands(step, settings, profile):
    if step == "voltage":
        result = []
        for group, codes, convert in VOLTAGES:
            values = profile["voltage_config"][group]
            if len(values) != len(codes) or any(
                type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 5
                for v in values
            ):
                raise ValueError(f"{group} 需要 {len(codes)} 路 0–5 V 有限电压")
            result.extend((code, min(65535, max(0, math.floor(convert(v) + 0.5))).to_bytes(2, "little"))
                          for code, v in zip(codes, values))
        return result
    if step == "config":
        spec = profile["config_data"]
        size = config_number(spec["byte_length"])
        fill = spec["undefined_bit_value"]
        if config_number(spec["command"]) != 0x52 or not 1 <= size <= 255 or fill not in (0, 1):
            raise ValueError("配置位命令、字节长度或填充值无效")
        payload = bytearray([255 * fill] * size)
        used = set()
        for field in spec["fields"]:
            start, length, value = field["start_bit"], field["bit_length"], field["value"]
            positions = range(start, start + length)
            if (start < 0 or length < 1 or start + length > size * 8 or
                    len(value) != length or set(value) - {"0", "1"} or used.intersection(positions)):
                raise ValueError(f"配置位字段无效或重叠：{field['id']}")
            used.update(positions)
            for bit, digit in zip(positions, value):
                mask = 1 << (bit % 8)
                payload[bit // 8] = (payload[bit // 8] & ~mask) | (int(digit) * mask)
        return [(0x52, bytes(payload))]
    if step == "clock":
        frequency = settings["clock_mhz"]
        if not 2 <= frequency <= 320:
            raise ValueError("时钟频率须介于 2–320 MHz")
        return [(0x65, bytes([320 // frequency]))]
    if step == "sample":
        return [(0x62, bytes([settings["sample"]]))]
    if step == "phase":
        code = math.floor(settings["phase_ns"] * 35.84 + 0.5)
        return [(0x66, code.to_bytes(2, "little") + b"\x01")]
    if step == "timing":
        integration, hz, empty = (settings[k] for k in ("integration_us", "frame_hz", "empty_us"))
        if not 1 <= hz <= 1000000 or not 1 <= integration <= 1000000 // hz or not 0 <= empty <= 0xFFFFFF:
            raise ValueError("积分时间、帧频或空白时间超出 SDK 范围")
        return [(0x50, integration.to_bytes(3, "little")), (0x51, empty.to_bytes(3, "little"))]
    raise ValueError(f"未知操作 {step}")


POWER_DRIVERS = {"it6332a", "udp6730", "external-power"}


def _validate_blackbody_params(target_c, tolerance_c=None, stable_window_ms=None, timeout_ms=None):
    if isinstance(target_c, bool) or not isinstance(target_c, (int, float)) or not math.isfinite(float(target_c)):
        raise ValueError(f"target_c 必须为有限数值，当前为 {target_c!r}")
    if tolerance_c is not None:
        if isinstance(tolerance_c, bool) or not isinstance(tolerance_c, (int, float)) or not math.isfinite(float(tolerance_c)) or float(tolerance_c) <= 0:
            raise ValueError(f"tolerance_c 必须为有限正数，当前为 {tolerance_c!r}")
    if stable_window_ms is not None:
        if isinstance(stable_window_ms, bool) or not isinstance(stable_window_ms, (int, float)) or not math.isfinite(float(stable_window_ms)) or float(stable_window_ms) < 0:
            raise ValueError(f"stable_window_ms 必须为有限非负数，当前为 {stable_window_ms!r}")
    if timeout_ms is not None:
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, (int, float)) or not math.isfinite(float(timeout_ms)) or float(timeout_ms) <= 0:
            raise ValueError(f"timeout_ms 必须为有限正数，当前为 {timeout_ms!r}")


def sdk_connection_payload(device_cfg):
    conn = dict(device_cfg.get("connection") or {})
    conn.pop("type", None)
    conn.pop("source", None)
    return conn


class Bench:
    def __init__(self, config):
        self.config = config
        self.handles = {}
        self._handle_lock = threading.Lock()
        self._op_locks = {}
        self._camera_lock = threading.RLock()
        self.camera = None
        self._batch_cache = None
        self._preview_cache = None
        path = Path(config["sdk_dir"]).resolve()
        self.libraries = load_sdk(path)
        self.station = self.libraries.station
        self.analysis = self.libraries.analysis
        self.station_version = self.libraries.station_version
        self.analysis_version = self.libraries.analysis_version

    @property
    def statistics_sample_std(self):
        """0 = population sigma (N), 1 = sample sigma (N-1); reported as ``statistics_mode``."""
        return int(self.config.get("sample_std", 0) or 0)

    def call(self, name, *args, library=None):
        return call_sdk(library or self.station, name, *args)

    def _lock(self):
        lock = getattr(self, "_handle_lock", None)
        return lock if lock is not None else nullcontext()

    def _cam_lock(self):
        lock = getattr(self, "_camera_lock", None)
        return lock if lock is not None else nullcontext()

    def _device_lock(self, device_id):
        op_locks = getattr(self, "_op_locks", None)
        if op_locks is None:
            return nullcontext()
        with self._lock():
            lock = op_locks.get(device_id)
            if lock is None:
                lock = op_locks[device_id] = threading.RLock()
            return lock

    def open_device(self, device_id, device_cfg):
        with self._device_lock(device_id):
            with self._lock():
                if device_id not in self.handles:
                    driver = device_cfg["driver"]
                    if driver not in DRIVER_KINDS:
                        raise ValueError(f"未知设备驱动 {driver}")
                    conn = sdk_connection_payload(device_cfg)
                    handle = HANDLE()
                    self.call("IR_OpenDevice", DRIVER_KINDS[driver],
                              json.dumps(conn).encode("utf-8"), c.byref(handle))
                    self.handles[device_id] = handle
                return self.handles[device_id]

    def apply(self, frames, progress, device_id, device_cfg):
        with self._device_lock(device_id):
            handle = self.open_device(device_id, device_cfg)
            for code, data in frames:
                progress(f"发送 {code:02X} {data.hex(' ').upper()}")
                self.call("IR_SetDetectorRegister", handle, code,
                          (c.c_uint8 * len(data)).from_buffer_copy(data), len(data))
                progress(f"ACK {code:02X}")

    def list_capture_devices(self, backend=1):
        cap = 4096
        for _ in range(3):
            buf = c.create_string_buffer(cap)
            req = I(0)
            err = c.create_string_buffer(1024)
            status = self.station.IR_ListCaptureDevices(int(backend), buf, cap, c.byref(req), err, len(err))
            if status == 0:
                return json.loads(buf.value.decode("utf-8") or "[]")
            if status == 3 and req.value > cap:
                cap = int(req.value)
                continue
            raise RuntimeError(f"IR_ListCaptureDevices ({status}) {err.value.decode('utf-8', errors='replace')}")
        raise RuntimeError("IR_ListCaptureDevices 缓冲区重试超限")

    def set_detector_gpol(self, device_id, device_cfg, gpol_v):
        with self._device_lock(device_id):
            handle = self.open_device(device_id, device_cfg)
            self.call("IR_SetDetectorGpol", handle, float(gpol_v))

    def measure_detector_current(self, device_id, device_cfg, gain_code, channel_code):
        """``IR_MeasureDetectorCurrent``: 24-bit detector supply current (R = 1 Ohm)."""
        with self._device_lock(device_id):
            handle = self.open_device(device_id, device_cfg)
            reading = IRDetectorCurrentReading()
            self.call("IR_MeasureDetectorCurrent", handle, int(gain_code), int(channel_code),
                      c.byref(reading))
            return {
                "raw_code": int(reading.raw_code),
                "sense_voltage_v": float(reading.sense_voltage_v),
                "current_ma": float(reading.current_ma),
            }

    def wait_power_current_stable(self, device_id, device_cfg, channel, spec):
        """``IR_WaitPowerCurrentStable``: wait for startup confirmation then a stable window."""
        c_spec = IRPowerCurrentStableSpec(
            float(spec.get("expected_voltage_v", 0.0)),
            float(spec.get("voltage_tolerance_v", 0.0)),
            float(spec.get("max_current_a", 0.0)),
            float(spec.get("startup_threshold_a", 0.0)),
            float(spec["stable_threshold_a"]),
            float(spec.get("max_variation_a", 0.0)),
            int(spec.get("startup_required_samples", 0)),
            int(spec.get("startup_timeout_ms", 0)),
            int(spec.get("stable_required_samples", 1)),
            int(spec.get("sample_interval_ms", 0)),
            int(spec["timeout_ms"]),
            0,
        )
        with self._device_lock(device_id):
            handle = self.open_device(device_id, device_cfg)
            reading = PowerReading()
            self.call("IR_WaitPowerCurrentStable", handle, int(channel), c.byref(c_spec),
                      c.byref(reading))
            return self._power_dict(reading)

    def request_stop(self):
        """``IR_RequestStop``: cross-thread cancellation for capture and instrument waits."""
        self.station.IR_RequestStop()

    def stop_frames(self):
        """``IR_StopFrames``: stop the stream but keep the source open for a restart."""
        with self._cam_lock():
            self.call("IR_StopFrames")

    def set_frame_queue_capacity(self, capacity):
        """``IR_SetFrameQueueCapacity``: measurement queue capacity (2..4096, default 64)."""
        self.call("IR_SetFrameQueueCapacity", int(capacity))

    def capture_stats(self):
        """``IR_GetCaptureStats``: capture session counters and FrameQueue diagnostics."""
        stats = CaptureStats()
        self.call("IR_GetCaptureStats", c.byref(stats))
        return {
            "frames_received": int(stats.frames_received),
            "frames_delivered": int(stats.frames_delivered),
            "frames_dropped": int(stats.frames_dropped),
            "preview_frames": int(stats.preview_frames),
            "queue_capacity": int(stats.queue_capacity),
            "queue_depth": int(stats.queue_depth),
            "width": int(stats.width),
            "height": int(stats.height),
            "running": bool(stats.running),
            "estimated_fps": float(stats.estimated_fps),
        }

    def start_camera(self):
        with self._cam_lock():
            if self.camera is not None:
                return
            source = Source()
            replay = self.config.get("raw_source")
            selector = replay or self.config.get("camera_device_path") or self.config["camera"]
            if not replay and self.config.get("require_unique_camera"):
                wanted = str(selector).lower()
                matches = [
                    dev for dev in self.list_capture_devices(1)
                    if wanted in str(dev.get("name") or "").lower()
                    or wanted in str(dev.get("device_path") or "").lower()
                ]
                if len(matches) > 1:
                    raise RuntimeError(
                        f"相机选择器 {selector!r} 匹配到 {len(matches)} 台设备，请绑定唯一的 camera_device_path"
                    )
            self.call("IR_OpenFrames", 2 if replay else 1, str(selector).encode("utf-8"), 0, c.byref(source))
            try:
                if source.type != 2:
                    raise ValueError("工位界面需要 U16 图像")
                self.call("IR_StartFrames")
            except Exception:
                self.call("IR_CloseFrames")
                raise
            self.camera = source.geometry

    def make_batch(self, count):
        geometry = self.camera
        key = (int(count), int(geometry.height), int(geometry.width))
        if self._batch_cache is None or self._batch_cache[0] != key:
            pixels = np.empty(key, dtype=np.uint16)
            stamps = (Stamp * count)()
            view = Array(pixels.ctypes.data, pixels.nbytes, 2, geometry.width, geometry.height, count)
            batch = Batch(view, geometry.valid_bits, stamps, count)
            mean_map = np.empty(key[1:], dtype=np.float64)
            noise = np.empty_like(mean_map)
            summary = (D * 2)()
            self._batch_cache = (key, pixels, stamps, view, batch, mean_map, noise, summary)
        _, pixels, stamps, _, batch, mean_map, noise, summary = self._batch_cache
        batch.array.frames = count
        batch.valid_bits = geometry.valid_bits
        batch.stamp_capacity = count
        return pixels, stamps, batch, mean_map, noise, summary

    def capture(self, count, discard):
        with self._cam_lock():
            self.start_camera()
            pixels, stamps, batch, mean_map, noise, summary = self.make_batch(count)
            self.call("IR_FlushFrames", discard, 2000, None)
            capture_started_mono_ns = time.monotonic_ns()
            self.call("IR_ReadFrames", 2000, c.byref(batch))
            self.call("IR_FrameStatistics", c.byref(batch.array), self.statistics_sample_std,
                      mean_map.ctypes.data_as(P(D)), noise.ctypes.data_as(P(D)),
                      mean_map.size, summary, 2, library=self.analysis)
            return pixels, stamps, tuple(summary), capture_started_mono_ns

    def capture_with_maps(self, count, discard, sample_std=0):
        with self._cam_lock():
            self.start_camera()
            pixels, stamps, batch, mean_map, noise, summary = self.make_batch(count)
            self.call("IR_FlushFrames", discard, 2000, None)
            capture_started_mono_ns = time.monotonic_ns()
            self.call("IR_ReadFrames", 2000, c.byref(batch))
            self.call("IR_FrameStatistics", c.byref(batch.array), int(sample_std), mean_map.ctypes.data_as(P(D)),
                      noise.ctypes.data_as(P(D)), mean_map.size, summary, 2, library=self.analysis)
            stamps_copy = [Stamp(s.sequence, s.driver_sequence, s.timestamp_ns, s.lost_frames, s.fields, s.time_origin, s.reserved) for s in stamps]
            return pixels.copy(), stamps_copy, mean_map.copy(), noise.copy(), tuple(summary), capture_started_mono_ns

    def preview(self):
        with self._cam_lock():
            self.start_camera()
            geometry = self.camera
            key = (1, int(geometry.height), int(geometry.width))
            if self._preview_cache is None or self._preview_cache[0] != key:
                pixels = np.empty(key, dtype=np.uint16)
                stamps = (Stamp * 1)()
                view = Array(pixels.ctypes.data, pixels.nbytes, 2, geometry.width, geometry.height, 1)
                batch = Batch(view, geometry.valid_bits, stamps, 1)
                self._preview_cache = (key, pixels, stamps, view, batch)
            _, pixels, _, _, batch = self._preview_cache
            batch.array.frames = 1
            batch.valid_bits = geometry.valid_bits
            batch.stamp_capacity = 1
            self.call("IR_TryReadLatestFrame", c.byref(batch))
            return pixels[0] if batch.array.frames else None

    def read_dmm(self, device_id, device_cfg):
        with self._device_lock(device_id):
            handle = self.open_device(device_id, device_cfg)
            reading = Dmm()
            self.call("IR_ReadDmm", handle, 4, c.byref(reading))
            return reading.value

    @staticmethod
    def _power_dict(reading):
        return {
            "enabled": bool(reading.output_enabled),
            "set_voltage": float(reading.setpoint_v),
            "set_current": float(reading.current_limit_a),
            "voltage": float(reading.measured_v),
            "current": float(reading.measured_a),
        }

    def read_power(self, device_id, device_cfg, channel):
        with self._device_lock(device_id):
            handle = self.open_device(device_id, device_cfg)
            reading = PowerReading()
            self.call("IR_ReadPower", handle, int(channel), c.byref(reading))
            return self._power_dict(reading)

    def set_power_output(self, device_id, device_cfg, channel, enabled):
        with self._device_lock(device_id):
            handle = self.open_device(device_id, device_cfg)
            reading = PowerReading()
            self.call("IR_SetPowerOutput", handle, int(channel), 1 if enabled else 0, c.byref(reading))
            return self._power_dict(reading)

    def read_blackbody(self, device_id, device_cfg):
        with self._device_lock(device_id):
            handle = self.open_device(device_id, device_cfg)
            reading = BlackbodyReading()
            self.call("IR_ReadBlackbody", handle, c.byref(reading))
            return {
                "source": device_cfg.get("source") or "real",
                "actual_c": float(reading.actual_c),
                "setpoint_c": float(reading.setpoint_c),
                "stable": bool(reading.stable),
            }

    def set_blackbody(self, device_id, device_cfg, target_c):
        _validate_blackbody_params(target_c)
        with self._device_lock(device_id):
            handle = self.open_device(device_id, device_cfg)
            setpoint = D()
            self.call("IR_SetBlackbody", handle, float(target_c), c.byref(setpoint))
            return float(setpoint.value)

    def stabilize_blackbody(self, device_id, device_cfg, target_c, tolerance_c,
                            stable_window_ms, timeout_ms, require_device_stable=True):
        _validate_blackbody_params(target_c, tolerance_c, stable_window_ms, timeout_ms)
        with self._device_lock(device_id):
            handle = self.open_device(device_id, device_cfg)
            setpoint = D()
            self.call("IR_SetBlackbody", handle, float(target_c), c.byref(setpoint))
            reading = BlackbodyReading()
            self.call("IR_WaitBlackbodyStable", handle, float(target_c), float(tolerance_c),
                      int(stable_window_ms), int(timeout_ms), 1 if require_device_stable else 0,
                      c.byref(reading))
            source = device_cfg.get("source") or "real"
            return {
                "source": source,
                "target_c": float(target_c),
                "setpoint_readback_c": float(setpoint.value),
                "actual_c": float(reading.actual_c),
                "device_stable": bool(reading.stable),
                "tolerance_c": float(tolerance_c),
                "stable_window_ms": int(stable_window_ms),
                "timeout_ms": int(timeout_ms),
                "stabilized_mono_ns": time.monotonic_ns(),
                "stabilized_utc": datetime.now(timezone.utc).isoformat(),
            }

    def close_camera(self):
        with self._cam_lock():
            if self.camera is not None:
                self.call("IR_CloseFrames")
                self.camera = None

    def close_detector(self, device_id=None):
        with self._lock():
            if device_id is None:
                roles = self.config.get("roles") or {}
                if "detector" in roles:
                    device_id = roles["detector"].get("device")
            targets = [device_id] if device_id is not None else [
                dev_id for dev_id in list(self.handles)
                if dev_id == 7 or (self.config.get("devices") or {}).get(dev_id, {}).get("driver") == "detector-serial"
            ]
        for dev_id in targets:
            with self._device_lock(dev_id):
                with self._lock():
                    handle = self.handles.pop(dev_id, None)
                if handle is not None:
                    self.call("IR_CloseDevice", handle)

    def close(self):
        errors = []
        try:
            self.close_camera()
        except RuntimeError as error:
            errors.append(str(error))
        with self._lock():
            dev_ids = list(self.handles.keys())
        for dev_id in dev_ids:
            try:
                with self._device_lock(dev_id):
                    with self._lock():
                        handle = self.handles.get(dev_id)
                    if handle is not None:
                        self.call("IR_CloseDevice", handle)
                        with self._lock():
                            self.handles.pop(dev_id, None)
            except RuntimeError as error:
                errors.append(str(error))
        if errors:
            raise RuntimeError(" / ".join(errors))
