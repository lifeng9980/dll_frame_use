"""PySide6 operator console for the TC002A bench."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from uuid import uuid4

import numpy as np
from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from bench import Bench, DRIVER_KINDS, POWER_DRIVERS, STEPS, commands, read_profile
from powers import PowerRoleBinding, expect_rating


DEFAULT_STATION = Path(__file__).resolve().parents[2] / "station.json"


def _resolve_if_set(base_dir, value):
    return str((base_dir / value).resolve()) if (base_dir and value) else value


_ALLOWED_CONN_TYPES = {
    "it6332a": {"serial", "tcp", "visa"},
    "udp6730": {"serial", "tcp"},
    "external-power": {"external"},
    "dmm6500": {"serial", "tcp", "visa"},
    "detector-serial": {"serial", "tcp"},
    "pcn7-lt": {"tcp"},
    "dcn1000": {"serial"},
}

_CONN_ALLOWED_FIELDS = {
    "serial": {"type", "port", "baud_rate", "data_bits", "parity", "stop_bits", "timeout_ms"},
    "tcp": {"type", "host", "tcp_port", "timeout_ms"},
    "visa": {"type", "visa_resource", "timeout_ms"},
    "external": {"type", "driver_path", "driver_id", "driver_config"},
}

_DRIVER_CONN_FIELDS = {
    "pcn7-lt": {"head", "expected_head_serial"},
    "dcn1000": {"expected_head_serial"},
}

_ROLE_EXPECTED_DRIVERS = {
    "dmm": {"dmm6500"},
    "detector": {"detector-serial"},
    "blackbody": {"pcn7-lt", "dcn1000"},
}


def _is_power_role(role_name, driver=None):
    if role_name in ("detector_power", "cooler_power"):
        return True
    if role_name in _ROLE_EXPECTED_DRIVERS:
        return False
    return driver in POWER_DRIVERS


def _unique_device_id(devices, base_name):
    if base_name not in devices:
        return base_name
    index = 2
    while f"{base_name}_{index}" in devices:
        index += 1
    return f"{base_name}_{index}"


def _legacy_connection_from_dict(driver, raw_cfg):
    cfg = {k: v for k, v in raw_cfg.items() if k not in ("driver", "kind", "source")}
    if driver == "external-power":
        if any(k in cfg for k in ("port", "host", "tcp_port", "visa_resource")):
            raise ValueError("external-power 旧版配置不可混用串口/TCP/VISA 字段")
        conn = {"type": "external"}
        for key in ("driver_path", "driver_id", "driver_config"):
            if key in cfg:
                conn[key] = cfg[key]
        return conn
    present_modes = [mode for key, mode in (("visa_resource", "visa"), ("host", "tcp"), ("port", "serial")) if key in cfg]
    if len(present_modes) != 1:
        raise ValueError(f"驱动 {driver} 的旧版配置须在 port / host / visa_resource 中三选一")
    return {"type": present_modes[0], **cfg}


def normalize_station_config(raw_config, base_dir=None):
    config = copy.deepcopy(raw_config)
    for key in ("sdk_dir", "profile", "output_dir", "raw_source"):
        if config.get(key):
            config[key] = _resolve_if_set(base_dir, config[key])

    if "devices" not in config and "roles" not in config:
        devices = {}
        roles = {}
        power_devices = config.pop("power_devices", None)
        power_roles = config.pop("power_roles", None)
        if isinstance(power_devices, dict):
            for dev_id, dev_cfg in power_devices.items():
                if not isinstance(dev_cfg, dict) or not dev_cfg.get("driver"):
                    raise ValueError(f"power_devices.{dev_id} 缺少 driver")
                driver = dev_cfg["driver"]
                devices[dev_id] = {
                    "driver": driver,
                    "connection": _legacy_connection_from_dict(driver, dev_cfg),
                }
        if isinstance(power_roles, dict):
            for role_name, role_cfg in power_roles.items():
                roles[role_name] = copy.deepcopy(role_cfg)

        visa_resource = config.pop("visa_resource", None)
        if visa_resource:
            dmm_id = _unique_device_id(devices, "dmm_main")
            devices[dmm_id] = {
                "driver": "dmm6500",
                "connection": {"type": "visa", "visa_resource": visa_resource},
            }
            roles["dmm"] = {"device": dmm_id}

        detector_port = config.pop("detector_port", None)
        detector_baud = config.pop("detector_baud", 115200)
        if detector_port:
            det_id = _unique_device_id(devices, "detector_main")
            devices[det_id] = {
                "driver": "detector-serial",
                "connection": {"type": "serial", "port": detector_port, "baud_rate": detector_baud},
            }
            roles["detector"] = {"device": det_id}

        bb_cfg = config.pop("blackbody", None)
        if isinstance(bb_cfg, dict) and bb_cfg:
            bb_driver = bb_cfg.get("driver") or bb_cfg.get("kind") or ("pcn7-lt" if "host" in bb_cfg else "dcn1000")
            bb_id = _unique_device_id(devices, "blackbody_main")
            bb_entry = {
                "driver": bb_driver,
                "connection": _legacy_connection_from_dict(bb_driver, bb_cfg),
            }
            if "source" in bb_cfg:
                bb_entry["source"] = bb_cfg["source"]
            devices[bb_id] = bb_entry
            roles["blackbody"] = {"device": bb_id}

        config["devices"] = devices
        config["roles"] = roles

    devices = config.get("devices")
    roles = config.get("roles")
    if not isinstance(devices, dict) or not devices:
        raise ValueError("station.json 必须包含非空的 devices")
    if not isinstance(roles, dict) or "detector_power" not in roles or "cooler_power" not in roles:
        raise ValueError("station.json 的 roles 必须包含 detector_power 与 cooler_power")

    for dev_id, dev_cfg in devices.items():
        if not isinstance(dev_cfg, dict) or not dev_cfg.get("driver"):
            raise ValueError(f"devices.{dev_id} 缺少 driver")
        driver = dev_cfg["driver"]
        if driver not in DRIVER_KINDS:
            raise ValueError(f"devices.{dev_id}.driver 不受支持: {driver!r}")
        conn = dev_cfg.get("connection")
        if not isinstance(conn, dict):
            raise ValueError(f"devices.{dev_id}.connection 必须为对象")
        conn_type = conn.get("type")
        if conn_type not in _ALLOWED_CONN_TYPES[driver]:
            raise ValueError(f"devices.{dev_id}.connection.type={conn_type!r} 不适用于驱动 {driver}")
        allowed_fields = _CONN_ALLOWED_FIELDS[conn_type] | _DRIVER_CONN_FIELDS.get(driver, set())
        unexpected = conn.keys() - allowed_fields
        if unexpected:
            raise ValueError(
                f"devices.{dev_id}.connection (type={conn_type}) 包含不兼容字段: {', '.join(sorted(unexpected))}"
            )
        if conn_type == "serial":
            if not isinstance(conn.get("port"), str) or not conn["port"].strip():
                raise ValueError(f"devices.{dev_id}.connection.port 必须为非空字符串")
        elif conn_type == "tcp":
            if not isinstance(conn.get("host"), str) or not conn["host"].strip():
                raise ValueError(f"devices.{dev_id}.connection.host 必须为非空字符串")
        elif conn_type == "visa":
            if not isinstance(conn.get("visa_resource"), str) or not conn["visa_resource"].strip():
                raise ValueError(f"devices.{dev_id}.connection.visa_resource 必须为非空字符串")
        elif conn_type == "external":
            if not isinstance(conn.get("driver_path"), str) or not conn["driver_path"].strip():
                raise ValueError(f"devices.{dev_id}.connection.driver_path 必须为非空字符串")
            conn["driver_path"] = _resolve_if_set(base_dir, conn["driver_path"])
            drv_cfg = conn.get("driver_config")
            if not isinstance(drv_cfg, dict):
                raise ValueError(f"devices.{dev_id}.connection.driver_config 必须为对象")
            if drv_cfg.get("dll_path"):
                drv_cfg["dll_path"] = _resolve_if_set(base_dir, drv_cfg["dll_path"])

    seen_endpoints = set()
    for role_name, role_cfg in roles.items():
        if not isinstance(role_cfg, dict):
            raise ValueError(f"roles.{role_name} 必须为对象")
        dev_id = role_cfg.get("device")
        if dev_id not in devices:
            raise ValueError(f"roles.{role_name} 引用了未定义的设备 {dev_id!r}")
        driver = devices[dev_id]["driver"]
        if role_name in _ROLE_EXPECTED_DRIVERS:
            if driver not in _ROLE_EXPECTED_DRIVERS[role_name]:
                raise ValueError(f"roles.{role_name} 引用了不兼容设备 {dev_id!r} ({driver})")
            if "channel" in role_cfg:
                raise ValueError(f"roles.{role_name} 不应包含 channel")
        elif _is_power_role(role_name, driver):
            if driver not in POWER_DRIVERS:
                raise ValueError(f"roles.{role_name} 引用了非电源设备 {dev_id!r} ({driver})")
            channel = role_cfg.get("channel")
            if isinstance(channel, bool) or not isinstance(channel, int) or channel < 1:
                raise ValueError(f"roles.{role_name}.channel 必须为 >= 1 的整数")
            endpoint = (dev_id, channel)
            if endpoint in seen_endpoints:
                raise ValueError(f"电源物理通道重复绑定: {dev_id} CH{channel}")
            seen_endpoints.add(endpoint)
        else:
            raise ValueError(f"roles.{role_name} 为未知角色")

    steps = config.get("steps")
    if not isinstance(steps, list) or not steps or len(set(steps)) != len(steps) or set(steps) - STEPS.keys():
        raise ValueError("steps 必须为有效、无重复的步骤列表")
    if not isinstance(config.get("capture_requires_detector_power", False), bool):
        raise ValueError("capture_requires_detector_power 必须为布尔值")
    return config


def load_station(path):
    path = Path(path).resolve()
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    return normalize_station_config(raw, base_dir=path.parent)


class Station:
    def __init__(self, config, log):
        self.config, self.log = config, log
        self.sdk = None
        self.supplies = {}
        self.applied = {}
        self.pending_discard = 0
        self.detector_ready_after = 0.0
        self.state = "READY"
        self.write_uncertain = False
        self.attempt_counter = 0

    def bench(self):
        if self.sdk is None:
            self.sdk = Bench(self.config)
        return self.sdk

    def power_roles(self):
        roles = self.config.get("roles") or {}
        devices = self.config.get("devices") or {}
        return {
            name: cfg
            for name, cfg in roles.items()
            if _is_power_role(name, devices.get(cfg.get("device"), {}).get("driver"))
        }

    def supply(self, role_name):
        if role_name not in self.supplies:
            role_cfg = self.config["roles"][role_name]
            device_cfg = self.config["devices"][role_cfg["device"]]
            self.supplies[role_name] = PowerRoleBinding(
                self.bench, role_name, role_cfg, device_cfg
            )
        return self.supplies[role_name]

    def read_role_with_retry(self, role_name, max_retries=1):
        binding = self.supply(role_name)
        last_error = None
        for _ in range(max_retries + 1):
            try:
                state = binding.read()
                if binding.observation.is_fresh():
                    return state
            except Exception as error:
                last_error = error
        raise RuntimeError(f"{role_name} 回读失败或已陈旧：{last_error}") from last_error

    def telemetry(self):
        result = {}
        roles = self.config.get("roles") or {}
        keys = [*self.power_roles().keys(), *(("dmm",) if "dmm" in roles else ())]
        for key in keys:
            try:
                if key == "dmm":
                    dmm_id = roles["dmm"]["device"]
                    result[key] = self.bench().read_dmm(dmm_id, self.config["devices"][dmm_id])
                else:
                    result[key] = self.supply(key).read()
                if key == "detector_power" and not result[key]["enabled"]:
                    self.release_detector()
            except Exception as error:
                result[key] = str(error)
        return result

    def output(self, role_name, enabled):
        if role_name == "detector_power":
            self.release_detector()
        state = self.supply(role_name).set_output(enabled)
        if role_name == "detector_power" and enabled:
            self.detector_ready_after = time.monotonic() + self.config.get("detector_boot_wait_sec", 0)
        return {role_name: state}

    def release_detector(self):
        self.applied.clear()
        self.pending_discard = 0
        self.detector_ready_after = 0.0
        self.write_uncertain = False
        if self.state == "AWAITING_RETEST_DECISION":
            self.state = "READY"
        if self.sdk:
            det_role = (self.config.get("roles") or {}).get("detector")
            det_id = det_role["device"] if det_role else None
            try:
                self.sdk.close_camera()
            finally:
                self.sdk.close_detector(det_id)

    def require_capture_power(self):
        if not self.config.get("capture_requires_detector_power", False):
            return
        try:
            state = self.read_role_with_retry("detector_power", max_retries=1)
        except Exception:
            if self.sdk is not None:
                self.sdk.close_camera()
            raise
        if not state["enabled"]:
            self.release_detector()
            raise RuntimeError("detector_power 输出未开启，无法采集")

    def _power_command_snapshot(self):
        return {
            role_name: {
                "on_commands": binding.power_on_commands,
                "off_commands": binding.power_off_commands,
            }
            for role_name, binding in self.supplies.items()
        }

    def _power_observation_snapshot(self):
        return {
            role_name: binding.observation.to_dict()
            for role_name, binding in self.supplies.items()
        }

    def run(self, steps, settings, profile_path, *, point_id=None, run_id=None,
            blackbody_target=None, read_dmm=False, max_capture_retries=1,
            acknowledge_uncertain=False):
        self.attempt_counter += 1
        attempt = Path(self.config["output_dir"]) / (
            datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8])
        attempt.mkdir(parents=True)
        report = {
            "run_id": run_id or attempt.name,
            "point_id": point_id,
            "attempt_index": self.attempt_counter,
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "steps": list(steps),
            "settings": dict(settings),
            "profile": str(profile_path),
            "events": [],
            "status": "error",
            "command_ok": False,
            "valid_frames": 0,
            "metrics_available": False,
            "failure_category": None,
            "write_uncertain": self.write_uncertain,
            "power_telemetry": {},
            "power_commands": self._power_command_snapshot(),
            "blackbody": None,
            "dmm_voltage_v": None,
        }

        def event(message):
            report["events"].append(message)
            self.log(message)

        self.state = "RUNNING"
        try:
            profile = read_profile(profile_path)
            report["detector"] = profile["detector"]
            (attempt / "detector.json").write_text(
                json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            wire = [(step, commands(step, settings, profile)) for step in steps]
            if wire:
                if "detector" not in (self.config.get("roles") or {}):
                    report["failure_category"] = "device_config"
                    raise RuntimeError("roles 未配置 detector 设备，无法执行探测器寄存器写入步骤")
                if self.write_uncertain:
                    if not acknowledge_uncertain:
                        report["failure_category"] = "write_uncertain"
                        raise RuntimeError("上一次寄存器写入状态未知，请先重新确认或完整初始化后再继续")
                    self.applied.clear()
                    self.write_uncertain = False
                    report["write_uncertain"] = False
                if self.config.get("raw_source") and not self.config.get("allow_simulated_capture"):
                    report["failure_category"] = "raw_replay_readonly"
                    raise RuntimeError("RAW 回放模式只提供采集和复算")
                for role_name, role_cfg in self.power_roles().items():
                    try:
                        state = self.read_role_with_retry(role_name, max_retries=1)
                        expect_rating(state, role_cfg.get("expected_voltage_v", 12.0),
                                      role_cfg.get("expected_current_a", 2.0))
                        report["power_telemetry"][role_name] = state
                        if not state["enabled"]:
                            if role_name == "detector_power":
                                self.release_detector()
                            raise RuntimeError(f"{role_name} 输出未开启")
                    except Exception:
                        report["failure_category"] = "power_precheck"
                        raise
                remaining = self.detector_ready_after - time.monotonic()
                if remaining > 0:
                    self.log(f"等待探测器上电启动 {remaining:.1f} 秒")
                    time.sleep(remaining)
                self.pending_discard = settings["discard"]

            bb_spec = blackbody_target or self.config.get("blackbody_target")
            bb_role = (self.config.get("roles") or {}).get("blackbody")
            if bb_spec and bb_role:
                try:
                    bb_id = bb_role["device"]
                    report["blackbody"] = self.bench().stabilize_blackbody(
                        bb_id,
                        self.config["devices"][bb_id],
                        bb_spec["target_c"],
                        bb_spec["tolerance_c"],
                        bb_spec["stable_window_ms"],
                        bb_spec["timeout_ms"],
                        bb_spec.get("require_device_stable", True),
                    )
                except Exception:
                    report["failure_category"] = "blackbody_unstable"
                    raise

            for step, frames in wire:
                self.applied.pop(step, None)
                event(STEPS[step])
                try:
                    det_role = self.config["roles"]["detector"]
                    det_id = det_role["device"]
                    self.bench().apply(frames, event, det_id, self.config["devices"][det_id])
                except Exception:
                    self.write_uncertain = True
                    self.state = "AWAITING_RETEST_DECISION"
                    report["write_uncertain"] = True
                    report["failure_category"] = "detector_write_uncertain"
                    raise
                self.applied[step] = [[code, payload.hex()] for code, payload in frames]
            if wire:
                report["command_ok"] = True
                self.write_uncertain = False

            try:
                self.require_capture_power()
            except Exception:
                report["failure_category"] = "power_precheck"
                raise
            last_capture_err = None
            for cap_attempt in range(max_capture_retries + 1):
                try:
                    pixels, stamps, (mean, noise), cap_mono_ns = self.bench().capture(
                        settings["frames"], settings["discard"]
                    )
                    report["capture_started_mono_ns"] = cap_mono_ns
                    break
                except RuntimeError as error:
                    last_capture_err = error
                    try:
                        self.bench().close_camera()
                    except RuntimeError:
                        pass
                    if cap_attempt >= max_capture_retries:
                        prefix = "配置命令已收到 ACK，" if wire else ""
                        report["failure_category"] = "capture_failed"
                        raise RuntimeError(f"{prefix}FX3 取图失败：{last_capture_err}") from last_capture_err
                    event(f"采集失败，重试一次（第 {cap_attempt + 1} 次）：{error}")

            self.pending_discard = 0
            pixels.astype("<u2", copy=False).tofile(attempt / "frames.raw")
            with (attempt / "frames.csv").open("w", newline="", encoding="utf-8") as file:
                rows = csv.writer(file)
                rows.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format", "bit_depth",
                               "endianness", "sequence", "timestamp_ns", "time_origin", "lost_frames"])
                for index, stamp in enumerate(stamps):
                    rows.writerow([index, pixels.shape[2], pixels.shape[1], pixels.shape[2] * 2,
                                   "RAW16_LE", self.sdk.camera.valid_bits or 16, "little",
                                   stamp.sequence, stamp.timestamp_ns, stamp.time_origin, stamp.lost_frames])
            if read_dmm:
                dmm_id = self.config["roles"]["dmm"]["device"]
                report["dmm_voltage_v"] = self.bench().read_dmm(dmm_id, self.config["devices"][dmm_id])
            uniform = np.flatnonzero(pixels.min(axis=(1, 2)) == pixels.max(axis=(1, 2))).tolist()
            report.update(
                status="ok",
                valid_frames=int(pixels.shape[0]),
                metrics_available=True,
                uniform_frame_indices=uniform,
                shape=list(pixels.shape),
                mean_dn=mean,
                temporal_noise_dn=noise,
                min_dn=int(pixels.min()),
                max_dn=int(pixels.max()),
            )
            return pixels[-1].copy(), report, attempt
        except Exception as error:
            report["error"] = str(error)
            if report["failure_category"] is None:
                report["failure_category"] = "unexpected_error"
            raise
        finally:
            if self.state == "RUNNING":
                self.state = "READY"
            report["finished_utc"] = datetime.now(timezone.utc).isoformat()
            report["station_state"] = self.state
            report["acknowledged_commands"] = self.applied
            report["power_commands"] = self._power_command_snapshot()
            report["power_observations"] = self._power_observation_snapshot()
            (attempt / "result.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    def preview(self):
        self.require_capture_power()
        if self.pending_discard:
            self.bench().start_camera()
            self.bench().call("IR_FlushFrames", self.pending_discard, 2000, None)
            self.pending_discard = 0
        return self.bench().preview()

    def close(self):
        self.state = "TEARDOWN"
        try:
            if self.sdk is not None:
                self.sdk.close()
        finally:
            self.state = "CLOSED"


class Window(W.QMainWindow):
    logged = C.Signal(str)

    def __init__(self, config):
        super().__init__()
        self.setWindowTitle("红外探测器工位")
        self.resize(1280, 790)
        self.config = config
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.station = Station(config, self.logged.emit)
        self.future = None
        self.closing = False
        self.poll = C.QTimer(self, interval=30)
        self.poll.timeout.connect(self.tick)
        self.poll.start()

        root = W.QWidget()
        self.setCentralWidget(root)
        outer = W.QVBoxLayout(root)
        header = W.QLabel("红外探测器工位")
        header.setObjectName("header")
        outer.addWidget(header)
        roles = self.station.config["roles"]
        devices = self.station.config["devices"]
        bb_text = "黑体已配置" if "blackbody" in roles else "黑体未安装"
        det_conn = devices[roles["detector"]["device"]]["connection"] if "detector" in roles else {}
        det_label = det_conn.get("port") or det_conn.get("host") or ""
        state = W.QLabel(f"{det_label}  ·  {config['camera']}  ·  {bb_text}")
        outer.addWidget(state)
        columns = W.QHBoxLayout()
        outer.addLayout(columns, 1)

        self.controls = []
        equipment = W.QGroupBox("设备状态")
        left = W.QVBoxLayout(equipment)
        self.power_labels = {}
        role_items = [(role, cfg.get("label") or role) for role, cfg in self.station.power_roles().items()]
        for key, name in (*role_items, ("dmm", "DMM6500 · 二极管电压")):
            left.addWidget(W.QLabel(name))
            label = W.QLabel("待读取")
            label.setWordWrap(True)
            label.setMaximumWidth(245)
            self.power_labels[key] = label
            left.addWidget(label)
            if key != "dmm":
                pair = W.QHBoxLayout()
                self.button(pair, "开启输出", lambda key=key: self.toggle(key, True))
                self.button(pair, "关闭输出", lambda key=key: self.toggle(key, False))
                left.addLayout(pair)
        self.button(left, "刷新设备读数", lambda: self.submit(self.station.telemetry, self.show_equipment))
        left.addStretch()
        columns.addWidget(equipment)

        center = W.QGroupBox("FX3 图像")
        middle = W.QVBoxLayout(center)
        self.image = W.QLabel("等待新图像", alignment=C.Qt.AlignmentFlag.AlignCenter)
        self.image.setObjectName("image")
        self.image.setMinimumSize(470, 340)
        self.image.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Expanding)
        middle.addWidget(self.image, 1)
        self.metrics = W.QLabel("未采集")
        middle.addWidget(self.metrics)
        self.live = W.QCheckBox("实时预览")
        self.live.setEnabled(not config.get("raw_source"))
        middle.addWidget(self.live)
        self.button(middle, "采集并保存一批", lambda: self.run([]))
        columns.addWidget(center, 1)

        setup = W.QGroupBox("探测器初始化")
        right = W.QVBoxLayout(setup)
        self.profile = W.QLineEdit(config["profile"])
        self.profile.setMinimumWidth(220)
        right.addWidget(self.profile)
        self.button(right, "选择探测器 JSONC", self.pick_profile)
        self.step_list = W.QListWidget()
        for step in [*config["steps"], *(step for step in STEPS if step not in config["steps"])]:
            item = W.QListWidgetItem(STEPS[step])
            item.setData(C.Qt.ItemDataRole.UserRole, step)
            self.step_list.addItem(item)
        self.step_list.setCurrentRow(0)
        right.addWidget(self.step_list)
        self.values = {}
        form = W.QFormLayout()
        for key, title, minimum, maximum in (
            ("clock_mhz", "时钟 MHz", 2, 320), ("sample", "采样点", 0, 255),
            ("phase_ns", "相位 ns", 0, 1828), ("frame_hz", "帧频 Hz", 1, 1000000),
            ("integration_us", "积分 µs", 1, 1000000), ("empty_us", "空白 µs", 0, 0xFFFFFF),
            ("frames", "批次帧数", 1, 100), ("discard", "过渡弃帧", 0, 1000),
        ):
            field = W.QSpinBox()
            field.setRange(minimum, maximum)
            field.setValue(config["settings"][key])
            self.values[key] = field
            form.addRow(title, field)
        right.addLayout(form)
        self.button(right, "执行选中步骤并取图",
                    lambda: self.run([self.step_list.currentItem().data(C.Qt.ItemDataRole.UserRole)]))
        self.button(right, "按配置初始化并取图", lambda: self.run(config["steps"]))
        columns.addWidget(setup)

        self.history = W.QPlainTextEdit(readOnly=True)
        self.history.document().setMaximumBlockCount(300)
        self.history.setMaximumHeight(135)
        outer.addWidget(self.history)
        self.logged.connect(self.log)

    def button(self, layout, name, callback):
        button = W.QPushButton(name)
        button.clicked.connect(lambda _checked: callback())
        self.controls.append(button)
        layout.addWidget(button)

    def pick_profile(self):
        file, _ = W.QFileDialog.getOpenFileName(self, "选择探测器配置", self.profile.text(), "配置 (*.jsonc *.json)")
        if file:
            self.profile.setText(file)

    def log(self, message):
        self.history.appendPlainText(f"{datetime.now():%H:%M:%S}  {message}")

    def submit(self, work, result, preview=False):
        if self.future:
            if self.preview_job and not preview:
                self.live.setChecked(False)
                C.QTimer.singleShot(40, lambda: self.submit(work, result) if not self.closing else None)
            return
        self.future = self.executor.submit(work)
        self.result = result
        self.preview_job = preview
        if not preview:
            for button in self.controls:
                button.setEnabled(False)

    def tick(self):
        if self.future and self.future.done():
            future, self.future = self.future, None
            try:
                self.result(future.result())
            except Exception as error:
                self.log(str(error))
                if self.preview_job:
                    self.live.setChecked(False)
                elif not self.closing:
                    W.QMessageBox.warning(self, "操作失败", str(error))
            for button in self.controls:
                button.setEnabled(not self.closing)
        if self.closing:
            if self.future is None:
                self.close()
        elif not self.future and self.live.isChecked():
            self.submit(self.station.preview, self.show_image, preview=True)

    def run(self, steps):
        if self.future and self.preview_job:
            self.live.setChecked(False)
            C.QTimer.singleShot(40, lambda: self.run(steps) if not self.closing else None)
            return
        ack = False
        if steps and self.station.write_uncertain:
            if set(steps) >= set(self.config.get("steps", [])):
                if W.QMessageBox.question(
                    self, "确认重新初始化", "上次寄存器写入状态未知，确认按配置重新完整初始化？"
                ) != W.QMessageBox.StandardButton.Yes:
                    return
                ack = True
        settings = {key: field.value() for key, field in self.values.items()}
        profile = self.profile.text()
        self.submit(lambda: self.station.run(steps, settings, profile, acknowledge_uncertain=ack), self.show_capture)

    def toggle(self, key, enabled):
        self.live.setChecked(False)
        if self.future and self.preview_job:
            C.QTimer.singleShot(40, lambda: self.toggle(key, enabled) if not self.closing else None)
            return
        role_cfg = self.station.config["roles"][key]
        model = role_cfg.get("label") or key
        action = "开启" if enabled else "关闭"
        if W.QMessageBox.question(self, "切换电源输出", f"{action} {model}输出？") == W.QMessageBox.StandardButton.Yes:
            self.submit(lambda: self.station.output(key, enabled), self.show_equipment)

    def show_equipment(self, result):
        for key, value in result.items():
            if isinstance(value, dict):
                output = "输出开启" if value["enabled"] else "输出关闭"
                value = (f"{output}\n设定 {value['set_voltage']:.2f} V / {value['set_current']:.3f} A\n"
                         f"实测 {value['voltage']:.2f} V / {value['current']:.3f} A")
            elif isinstance(value, float):
                value = f"{value:.7f} V"
            self.power_labels[key].setText(value)

    def show_image(self, frame):
        if frame is None:
            return
        lo, hi = int(frame.min()), int(frame.max())
        scaled = ((frame.astype(np.float32) - lo) * (255 / max(1, hi - lo))).astype(np.uint8)
        height, width = scaled.shape
        pixels = G.QImage(scaled.data, width, height, scaled.strides[0], G.QImage.Format.Format_Grayscale8)
        self.image.setPixmap(G.QPixmap.fromImage(pixels).scaled(
            self.image.size(), C.Qt.AspectRatioMode.KeepAspectRatio, C.Qt.TransformationMode.FastTransformation))

    def show_capture(self, result):
        frame, report, path = result
        self.show_image(frame)
        count, height, width = report["shape"]
        self.metrics.setText(f"{width} × {height} · {count} 帧 · 均值 {report['mean_dn']:.2f} DN · "
                             f"时域噪声 {report['temporal_noise_dn']:.3f} DN")
        if report["uniform_frame_indices"]:
            self.log(f"发现像元完全同值的帧（从 0 编号）{report['uniform_frame_indices']}")
        self.log(f"已保存 {path}")

    def closeEvent(self, event):
        if self.future:
            self.closing = True
            event.ignore()
            return
        self.poll.stop()
        try:
            self.executor.submit(self.station.close).result()
        except Exception as error:
            print(error, file=sys.stderr)
        finally:
            self.executor.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--station", default=DEFAULT_STATION)
    parser.add_argument("--smoke", action="store_true", help="open and close the layout without touching hardware")
    args = parser.parse_args()
    app = W.QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    app.setStyleSheet("""
        QWidget { background: #eef1f5; color: #182638; font-size: 14px; }
        QLabel#header { font-size: 25px; font-weight: 700; padding: 8px 0; }
        QLabel#image { background: #152335; color: #e9f1f8; border-radius: 5px; }
        QGroupBox { border: 1px solid #bcc8d4; border-radius: 6px; margin-top: 12px; padding: 12px 6px 6px; }
        QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; font-weight: bold; }
        QLineEdit, QSpinBox, QListWidget, QPlainTextEdit { background: white; }
        QPushButton { padding: 6px 8px; border: 1px solid #94abbf; border-radius: 4px; background: #f8fbff; }
        QPushButton:hover { background: #dbeeff; }
        QPushButton:disabled { color: #596a7c; background: #e4e9ef; }
    """)
    window = Window(load_station(args.station))
    window.show()
    if args.smoke:
        C.QTimer.singleShot(200, window.close)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
