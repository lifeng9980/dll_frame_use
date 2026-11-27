"""Detector wire encoding and the IR SDK C ABI used by the station app."""
import ctypes as c
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import time

import json5
import numpy as np


STEPS = {"voltage": "电压设置", "clock": "时钟频率", "config": "下发配置位",
         "sample": "采样点移动", "phase": "相位移动", "timing": "积分时间设置"}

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


I = c.c_int32
HANDLE = c.c_uint64
D = c.c_double
P = c.POINTER


class Geometry(c.Structure):
    _fields_ = [("width", I), ("height", I), ("valid_bits", I)]


class Source(c.Structure):
    _fields_ = [("geometry", Geometry), ("type", I)]


class Stamp(c.Structure):
    _fields_ = [("sequence", c.c_uint64), ("driver_sequence", c.c_uint64),
                ("timestamp_ns", c.c_int64), ("lost_frames", c.c_uint32), ("fields", c.c_uint32),
                ("time_origin", I), ("reserved", I)]


class Array(c.Structure):
    _fields_ = [("data", c.c_void_p), ("byte_size", c.c_uint64), ("type", I),
                ("width", I), ("height", I), ("frames", I)]


class Batch(c.Structure):
    _fields_ = [("array", Array), ("valid_bits", I), ("stamps", P(Stamp)), ("stamp_capacity", I)]


class Dmm(c.Structure):
    _fields_ = [("value", D), ("mode", I), ("valid", I)]


class PowerReading(c.Structure):
    _fields_ = [("setpoint_v", D), ("current_limit_a", D), ("measured_v", D),
                ("measured_a", D), ("output_enabled", I), ("reserved", I)]


class BlackbodyReading(c.Structure):
    _fields_ = [("actual_c", D), ("setpoint_c", D), ("stable", I), ("reserved", I)]


DRIVER_KINDS = {
    "pcn7-lt": 2,
    "dcn1000": 3,
    "it6332a": 4,
    "dmm6500": 6,
    "detector-serial": 7,
    "udp6730": 9,
    "external-power": 10,
}

POWER_DRIVERS = {"it6332a", "udp6730", "external-power"}


def sdk_connection_payload(device_cfg):
    conn = dict(device_cfg.get("connection") or {})
    conn.pop("type", None)
    conn.pop("source", None)
    return conn


class Bench:
    def __init__(self, config):
        self.config = config
        self.handles = {}
        self.camera = None
        self._batch_cache = None
        self._preview_cache = None
        path = Path(config["sdk_dir"]).resolve()
        with os.add_dll_directory(str(path)):
            self.station = c.CDLL(str(path / "IR_station.dll"))
            self.analysis = c.CDLL(str(path / "IR_analysis.dll"))
        for name, args in {
            "IR_OpenDevice": (I, c.c_char_p, P(HANDLE)), "IR_CloseDevice": (HANDLE,),
            "IR_SetDetectorRegister": (HANDLE, c.c_uint8, P(c.c_uint8), I),
            "IR_ReadDmm": (HANDLE, I, P(Dmm)),
            "IR_ReadPower": (HANDLE, I, P(PowerReading)),
            "IR_SetPowerOutput": (HANDLE, I, I, P(PowerReading)),
            "IR_SetPowerChannel": (HANDLE, I, D, D, P(PowerReading)),
            "IR_SetBlackbody": (HANDLE, D, P(D)),
            "IR_ReadBlackbody": (HANDLE, P(BlackbodyReading)),
            "IR_WaitBlackbodyStable": (HANDLE, D, D, I, I, I, P(BlackbodyReading)),
            "IR_OpenFrames": (I, c.c_char_p, I, P(Source)), "IR_StartFrames": (),
            "IR_CloseFrames": (), "IR_FlushFrames": (I, I, P(I)),
            "IR_ReadFrames": (I, P(Batch)), "IR_TryReadLatestFrame": (P(Batch),),
        }.items():
            function = getattr(self.station, name)
            function.argtypes = (*args, c.c_char_p, I)
            function.restype = I
        self.analysis.IR_FrameStatistics.argtypes = (P(Array), I, P(D), P(D), c.c_int64,
                                                     P(D), I, c.c_char_p, I)
        self.analysis.IR_FrameStatistics.restype = I

    def call(self, name, *args, library=None):
        error = c.create_string_buffer(1024)
        status = getattr(library or self.station, name)(*args, error, len(error))
        if status:
            raise RuntimeError(f"{name} ({status}) {error.value.decode('utf-8', errors='replace')}")

    def open_device(self, device_id, device_cfg):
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

    def _resolve_role_device(self, role_name, fallback_id, fallback_cfg):
        roles = self.config.get("roles") or {}
        devices = self.config.get("devices") or {}
        if role_name in roles:
            dev_id = roles[role_name]["device"]
            return dev_id, devices[dev_id]
        return fallback_id, fallback_cfg

    def apply(self, frames, progress, device_id=None, device_cfg=None):
        if device_id is None or device_cfg is None:
            device_id, device_cfg = self._resolve_role_device(
                "detector",
                "detector_main",
                {"driver": "detector-serial", "connection": {
                    "type": "serial",
                    "port": self.config["detector_port"],
                    "baud_rate": self.config["detector_baud"],
                }},
            )
        handle = self.open_device(device_id, device_cfg)
        for code, data in frames:
            progress(f"发送 {code:02X} {data.hex(' ').upper()}")
            self.call("IR_SetDetectorRegister", handle, code,
                      (c.c_uint8 * len(data)).from_buffer_copy(data), len(data))
            progress(f"ACK {code:02X}")

    def start_camera(self):
        if self.camera is not None:
            return
        source = Source()
        replay = self.config.get("raw_source")
        self.call("IR_OpenFrames", 2 if replay else 1,
                  (replay or self.config["camera"]).encode("utf-8"), 0, c.byref(source))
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
        self.start_camera()
        pixels, stamps, batch, mean_map, noise, summary = self.make_batch(count)
        self.call("IR_FlushFrames", discard, 2000, None)
        capture_started_mono_ns = time.monotonic_ns()
        self.call("IR_ReadFrames", 2000, c.byref(batch))
        self.call("IR_FrameStatistics", c.byref(batch.array), 0, mean_map.ctypes.data_as(P(D)),
                  noise.ctypes.data_as(P(D)), mean_map.size, summary, 2, library=self.analysis)
        return pixels, stamps, tuple(summary), capture_started_mono_ns

    def preview(self):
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

    def read_dmm(self, device_id=None, device_cfg=None):
        if device_id is None or device_cfg is None:
            device_id, device_cfg = self._resolve_role_device(
                "dmm",
                "dmm_main",
                {"driver": "dmm6500", "connection": {
                    "type": "visa",
                    "visa_resource": self.config["visa_resource"],
                }},
            )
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
        handle = self.open_device(device_id, device_cfg)
        reading = PowerReading()
        self.call("IR_ReadPower", handle, int(channel), c.byref(reading))
        return self._power_dict(reading)

    def set_power_output(self, device_id, device_cfg, channel, enabled):
        handle = self.open_device(device_id, device_cfg)
        reading = PowerReading()
        self.call("IR_SetPowerOutput", handle, int(channel), 1 if enabled else 0, c.byref(reading))
        return self._power_dict(reading)

    def stabilize_blackbody(self, device_id_or_cfg, device_cfg_or_target, target_or_tol,
                            tol_or_window, window_or_timeout, timeout_or_req=True,
                            require_device_stable=True):
        if isinstance(device_id_or_cfg, dict):
            bb_cfg = device_id_or_cfg
            driver = bb_cfg.get("driver") or bb_cfg.get("kind") or ("pcn7-lt" if "host" in bb_cfg else "dcn1000")
            conn = {k: v for k, v in bb_cfg.items() if k not in ("source", "kind", "driver")}
            device_id = "blackbody_main"
            device_cfg = {"driver": driver, "connection": conn}
            target_c = device_cfg_or_target
            tolerance_c = target_or_tol
            stable_window_ms = tol_or_window
            timeout_ms = window_or_timeout
            require_device_stable = timeout_or_req
        else:
            device_id = device_id_or_cfg
            device_cfg = device_cfg_or_target
            target_c = target_or_tol
            tolerance_c = tol_or_window
            stable_window_ms = window_or_timeout
            timeout_ms = timeout_or_req
        handle = self.open_device(device_id, device_cfg)
        setpoint = D()
        self.call("IR_SetBlackbody", handle, float(target_c), c.byref(setpoint))
        reading = BlackbodyReading()
        self.call("IR_WaitBlackbodyStable", handle, float(target_c), float(tolerance_c),
                  int(stable_window_ms), int(timeout_ms), 1 if require_device_stable else 0,
                  c.byref(reading))
        source = (device_cfg.get("connection") or {}).get("source", "simulated")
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
        if self.camera is not None:
            self.call("IR_CloseFrames")
            self.camera = None

    def close_detector(self, device_id=None):
        if device_id is None:
            roles = self.config.get("roles") or {}
            if "detector" in roles:
                device_id = roles["detector"]["device"]
        targets = [device_id] if device_id is not None else [
            dev_id for dev_id in list(self.handles)
            if dev_id == 7 or (self.config.get("devices") or {}).get(dev_id, {}).get("driver") == "detector-serial"
        ]
        for dev_id in targets:
            handle = self.handles.get(dev_id)
            if handle is not None:
                self.call("IR_CloseDevice", handle)
                del self.handles[dev_id]

    def close(self):
        errors = []
        try:
            self.close_camera()
        except RuntimeError as error:
            errors.append(str(error))
        for dev_id, handle in list(self.handles.items()):
            try:
                self.call("IR_CloseDevice", handle)
                del self.handles[dev_id]
            except RuntimeError as error:
                errors.append(str(error))
        if errors:
            raise RuntimeError(" / ".join(errors))
