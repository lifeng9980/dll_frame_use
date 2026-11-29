"""Unified layered config loader, endpoint canonicalizer, and schemas for station/analysis/features."""
import copy
from dataclasses import dataclass, field
import json
import math
from pathlib import Path

import json5

from bench import DRIVER_KINDS, POWER_DRIVERS, STEPS
from powers import DEFAULT_POWER_OFF_MAX_CURRENT_A, validate_power_off_limit


VALID_ROLE_MODES = ("managed", "attach", "manual")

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
    # Mirrors dll_frame/station/instruments/device_api.cpp parseBlackbodyConfig().
    "pcn7-lt": {"head", "expected_head_serial", "min_setpoint_c", "max_setpoint_c"},
    "dcn1000": {"expected_head_serial", "min_setpoint_c", "max_setpoint_c"},
}

_DRIVER_CONN_OVERRIDE_FIELDS = {
    # Matches device_api.cpp:197 parseBlackbodyConfig(IR_DCN1000)
    "dcn1000": {"type", "port", "expected_head_serial", "timeout_ms",
                "min_setpoint_c", "max_setpoint_c"},
}

# Drivers whose connection may declare an inclusive setpoint range (device_api.cpp).
_SETPOINT_RANGE_DRIVERS = {"pcn7-lt", "dcn1000"}

# Effective SDK defaults (dll_frame/station/instruments/drivers.h BlackbodyConfig, with
# device_api.cpp parseBlackbodyConfig overriding DCN1000's minimum to -5 °C).  A one-sided bound
# is validated against these, so ``min_setpoint_c=101`` alone (or ``max_setpoint_c=-61`` alone) is
# rejected exactly like the SDK would reject it at run time.
_SETPOINT_RANGE_DEFAULTS = {
    "pcn7-lt": (-60.0, 100.0),
    "dcn1000": (-5.0, 100.0),
}

_POWER_CHANNEL_MAX = {
    "it6332a": 3,
    "udp6730": 1,
}

_FLAT_TRANSPORT_KEYS = {
    "port", "baud_rate", "data_bits", "parity", "stop_bits", "timeout_ms",
    "host", "tcp_port", "visa_resource", "driver_path", "driver_id",
    "driver_config", "head", "expected_head_serial", "min_setpoint_c", "max_setpoint_c",
}

_DEFAULT_TCP_PORTS = {
    "pcn7-lt": 2101,
    "detector-serial": 2102,
    "dmm6500": 5025,
    "it6332a": 5026,
    "udp6730": 5026,
}

_ROLE_EXPECTED_DRIVERS = {
    "dmm": {"dmm6500"},
    "detector": {"detector-serial"},
    "blackbody": {"pcn7-lt", "dcn1000"},
}

_DEVICE_META_KEYS = {"id", "driver", "kind", "shared", "source", "connection"}


def _resolve_if_set(base_dir, value):
    return str((base_dir / value).resolve()) if (base_dir and value) else value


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
    cfg = {k: v for k, v in raw_cfg.items() if k not in _DEVICE_META_KEYS}
    if driver == "external-power":
        if any(k in cfg for k in ("port", "host", "tcp_port", "visa_resource")):
            raise ValueError("external-power 配置不可混用串口/TCP/VISA 字段")
        conn = {"type": "external"}
        for key in ("driver_path", "driver_id", "driver_config"):
            if key in cfg:
                conn[key] = cfg[key]
        extra = cfg.keys() - {"driver_path", "driver_id", "driver_config"}
        if extra:
            raise ValueError(f"external-power 包含不支持字段: {', '.join(sorted(extra))}")
        return conn
    present_modes = [mode for key, mode in (("visa_resource", "visa"), ("host", "tcp"), ("port", "serial")) if key in cfg]
    if len(present_modes) != 1:
        raise ValueError(f"驱动 {driver} 的配置须在 port / host / visa_resource 中三选一")
    return {"type": present_modes[0], **cfg}


def _real_number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{name} 必须为有限数值，当前为 {value!r}")
    return float(value)


def _finite_positive(value, name, upper=None):
    num = _real_number(value, name)
    if num <= 0 or (upper is not None and num > upper):
        bound = f"(0, {upper}]" if upper is not None else "> 0"
        raise ValueError(f"{name} 必须满足 {bound}，当前为 {value!r}")
    return num


def _strict_int(value, name, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须为整数，当前为 {value!r}")
    if (low is not None and value < low) or (high is not None and value > high):
        raise ValueError(f"{name} 超出允许范围 [{low}, {high}]，当前为 {value!r}")
    return value


def _validate_setpoint_range(conn, name, driver):
    """Validate optional ``min_setpoint_c`` / ``max_setpoint_c`` like ``device_api.cpp``.

    Omitted sides fall back to the driver's effective SDK defaults, so a one-sided bound that
    contradicts the implicit other side is rejected before it reaches the hardware layer.
    """
    default_min, default_max = _SETPOINT_RANGE_DEFAULTS[driver]
    bounds = {}
    for key in ("min_setpoint_c", "max_setpoint_c"):
        if key in conn:
            bounds[key] = _real_number(conn[key], f"{name}.{key}")
    low = bounds.get("min_setpoint_c", default_min)
    high = bounds.get("max_setpoint_c", default_max)
    if low > high:
        raise ValueError(
            f"{name}.min_setpoint_c ({low}) 不得大于 max_setpoint_c ({high})"
            f"（未声明的一侧取 SDK 默认值 [{default_min}, {default_max}]）")
    return bounds


def _strip_win32_device_prefix(port_text):
    text = str(port_text).strip()
    if text.startswith(("\\\\.\\", "//./")):
        return text[4:].strip()
    return text


#: The DP100 bridge (``drivers/dp100_bridge``) already requires this serial shape and uses it as
#: its intra-process identity key, so the App validates the *same* contract at config time instead
#: of letting an unidentifiable device through.  Only the explicit ``driver_id == "dp100"`` case is
#: constrained: generic external drivers keep their own descriptor-level config mode.
_DP100_DRIVER_ID = "dp100"


def _validate_dp100_serial(conn: dict, where: str) -> None:
    driver_id = str(conn.get("driver_id") or "").strip().lower()
    if driver_id != _DP100_DRIVER_ID:
        return
    driver_config = conn.get("driver_config")
    if not isinstance(driver_config, dict):        # the caller already checked this
        return
    serial = driver_config.get("serial")
    if not isinstance(serial, str) or not serial:
        raise ValueError(
            f"{where}.driver_config.serial 必须为非空字符串（DP100 桥接以它作为物理身份）")
    if any(ord(ch) <= 0x20 or ord(ch) >= 0x7F for ch in serial):
        raise ValueError(
            f"{where}.driver_config.serial 必须为可打印 ASCII（0x21..0x7e，不含空白/控制字符），"
            f"当前为 {serial!r}")


def canonical_endpoint_key(driver, conn):
    """Build canonical physical endpoint key so aliases (e.g. COM6, com6, \\\\.\\COM6) collide deterministically."""
    conn_type = conn.get("type")
    if conn_type == "serial":
        return f"serial:{_strip_win32_device_prefix(conn['port']).lower()}"
    if conn_type == "visa":
        return f"visa:{conn['visa_resource'].strip().lower()}"
    if conn_type == "tcp":
        host = conn["host"].strip().lower()
        if host == "localhost":
            host = "127.0.0.1"
        tcp_port = conn.get("tcp_port", _DEFAULT_TCP_PORTS.get(driver, 0))
        _strict_int(tcp_port, f"{driver}.tcp_port", 1, 65535)
        return f"tcp:{host}:{tcp_port}"
    if conn_type == "external":
        driver_id = str(conn.get("driver_id") or "").strip().lower()
        drv_cfg = copy.deepcopy(conn.get("driver_config") or {})
        if isinstance(drv_cfg.get("serial"), str) and drv_cfg["serial"].strip():
            return f"external:{driver_id}:serial:{drv_cfg['serial'].strip().lower()}"
        if "control_port" in drv_cfg:
            return f"external:{driver_id}:control_port:{drv_cfg['control_port']}"
        drv_cfg.pop("timeout_ms", None)
        if isinstance(drv_cfg.get("dll_path"), str):
            drv_cfg["dll_path"] = drv_cfg["dll_path"].strip().lower()
        return f"external:{driver_id}:{json.dumps(drv_cfg, sort_keys=True, ensure_ascii=False)}"
    raise ValueError(f"不支持的连接类型: {conn_type!r}")


def _extract_systems_view(config, system_id):
    systems = config.pop("systems", None)
    if systems is None:
        return config
    if not isinstance(systems, dict) or not systems:
        raise ValueError("bench 配置的 systems 必须为非空对象")
    selected_id = system_id or config.pop("default_system", None)
    if selected_id is None:
        if len(systems) == 1:
            selected_id = next(iter(systems))
        else:
            raise ValueError(f"配置包含多个 systems ({', '.join(systems)})，请指定 system_id")
    if selected_id not in systems:
        raise ValueError(f"未定义的 system_id: {selected_id!r}")
    config["_all_systems_preview"] = copy.deepcopy(systems)
    sys_cfg = copy.deepcopy(systems[selected_id])
    if not isinstance(sys_cfg, dict):
        raise ValueError(f"systems.{selected_id} 必须为对象")

    config["system_id"] = selected_id
    roles = {}
    for role_key in ("detector_power", "cooler_power", "dmm", "blackbody", "detector"):
        if role_key in sys_cfg:
            roles[role_key] = sys_cfg.pop(role_key)
    extra_roles = sys_cfg.pop("roles", None)
    if isinstance(extra_roles, dict):
        roles.update(extra_roles)
    if roles:
        config["roles"] = roles

    cam_cfg = sys_cfg.pop("camera", None)
    if isinstance(cam_cfg, dict):
        config["camera"] = cam_cfg.get("name", "FX3")
        if cam_cfg.get("device_path") is not None:
            config["camera_device_path"] = cam_cfg["device_path"]
        if "require_unique" in cam_cfg:
            config["require_unique_camera"] = bool(cam_cfg["require_unique"])
    elif cam_cfg is not None:
        config["camera"] = cam_cfg

    for key in (
        "sdk_dir", "profile", "output_dir", "raw_source", "detector_boot_wait_sec",
        "capture_requires_detector_power", "allow_simulated_capture", "steps", "settings",
        "blackbody_target",
    ):
        if key in sys_cfg:
            config[key] = sys_cfg.pop(key)
    return config


def _normalize_devices_collection(raw_devices):
    if isinstance(raw_devices, list):
        devices = {}
        for idx, entry in enumerate(raw_devices):
            if not isinstance(entry, dict) or not entry.get("id"):
                raise ValueError(f"devices[{idx}] 缺少 id")
            dev_id = str(entry["id"])
            if dev_id in devices:
                raise ValueError(f"devices 存在重复 id: {dev_id!r}")
            driver = entry.get("driver") or entry.get("kind")
            if not driver:
                raise ValueError(f"devices.{dev_id} 缺少 driver")
            conn = entry.get("connection")
            if conn is None:
                conn = _legacy_connection_from_dict(driver, entry)
            else:
                mixed = entry.keys() & _FLAT_TRANSPORT_KEYS
                if mixed:
                    raise ValueError(f"devices.{dev_id} 不可混用 connection 与平铺传输字段: {', '.join(sorted(mixed))}")
            normalized = {"driver": driver, "connection": copy.deepcopy(conn)}
            if "shared" in entry:
                if not isinstance(entry["shared"], bool):
                    raise ValueError(f"devices.{dev_id}.shared 必须为布尔值")
                normalized["shared"] = entry["shared"]
            if "source" in entry:
                normalized["source"] = entry["source"]
            devices[dev_id] = normalized
        return devices

    if isinstance(raw_devices, dict):
        devices = {}
        for dev_id, entry in raw_devices.items():
            if not isinstance(entry, dict):
                raise ValueError(f"devices.{dev_id} 必须为对象")
            driver = entry.get("driver") or entry.get("kind")
            if not driver:
                raise ValueError(f"devices.{dev_id} 缺少 driver")
            if "connection" in entry:
                mixed = entry.keys() & _FLAT_TRANSPORT_KEYS
                if mixed:
                    raise ValueError(f"devices.{dev_id} 不可混用 connection 与平铺传输字段: {', '.join(sorted(mixed))}")
                normalized = copy.deepcopy(entry)
                normalized["driver"] = driver
                normalized.pop("kind", None)
            else:
                normalized = {
                    "driver": driver,
                    "connection": _legacy_connection_from_dict(driver, entry),
                }
                if "shared" in entry:
                    normalized["shared"] = entry["shared"]
                if "source" in entry:
                    normalized["source"] = entry["source"]
            if "shared" in normalized and not isinstance(normalized["shared"], bool):
                raise ValueError(f"devices.{dev_id}.shared 必须为布尔值")
            devices[dev_id] = normalized
        return devices

    return raw_devices


def normalize_station_config(raw_config, base_dir=None, system_id=None):
    config = copy.deepcopy(raw_config)
    config = _extract_systems_view(config, system_id)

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
    else:
        config["devices"] = _normalize_devices_collection(config.get("devices"))

    devices = config.get("devices")
    roles = config.get("roles")
    if not isinstance(devices, dict):
        raise ValueError("station.json 的 devices 必须为对象或列表")
    if not isinstance(roles, dict) or "detector_power" not in roles or "cooler_power" not in roles:
        raise ValueError("station.json 的 roles 必须包含 detector_power 与 cooler_power")
    # Allow all-manual stations only when devices is empty and all roles are manual.
    all_manual = all((cfg or {}).get("mode", "managed") == "manual" for cfg in roles.values() if isinstance(cfg, dict))
    if not devices and not all_manual:
        raise ValueError("station.json 必须包含非空的 devices")

    endpoint_owners = {}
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
        allowed_fields = _DRIVER_CONN_OVERRIDE_FIELDS.get(
            driver,
            _CONN_ALLOWED_FIELDS[conn_type] | _DRIVER_CONN_FIELDS.get(driver, set()),
        )
        unexpected = conn.keys() - allowed_fields
        if unexpected:
            raise ValueError(
                f"devices.{dev_id}.connection (type={conn_type}) 包含不兼容字段: {', '.join(sorted(unexpected))}"
            )
        if "timeout_ms" in conn:
            _strict_int(conn["timeout_ms"], f"devices.{dev_id}.connection.timeout_ms", 1, 60000)
        if driver in _SETPOINT_RANGE_DRIVERS:
            _validate_setpoint_range(conn, f"devices.{dev_id}.connection", driver)
        if conn_type == "serial":
            if not isinstance(conn.get("port"), str) or not conn["port"].strip():
                raise ValueError(f"devices.{dev_id}.connection.port 必须为非空字符串")
        elif conn_type == "tcp":
            if not isinstance(conn.get("host"), str) or not conn["host"].strip():
                raise ValueError(f"devices.{dev_id}.connection.host 必须为非空字符串")
            if "tcp_port" in conn:
                _strict_int(conn["tcp_port"], f"devices.{dev_id}.connection.tcp_port", 1, 65535)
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
            # Same identity contract as the DP100 bridge (explicit driver_id only).
            _validate_dp100_serial(conn, f"devices.{dev_id}.connection")

        ep_key = canonical_endpoint_key(driver, conn)
        if ep_key in endpoint_owners:
            raise ValueError(f"物理端点冲突：{dev_id!r} 与 {endpoint_owners[ep_key]!r} 指向同一端点 {ep_key}")
        endpoint_owners[ep_key] = dev_id

    if any(dev_cfg.get("shared") for dev_cfg in devices.values()) or "hub" in config:
        hub = config.get("hub")
        if not isinstance(hub, dict):
            raise ValueError("存在 shared 设备或 hub 节时必须配置有效的 hub 对象")
        host = str(hub.get("host") or "").strip().lower()
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError(f"hub.host 必须为本机回环地址 (127.0.0.1 / localhost)，当前为 {hub.get('host')!r}")
        port = hub.get("port")
        _strict_int(port, "hub.port", 0, 65535)
        ttl_s = hub.get("lease_ttl_s", 15.0)
        _finite_positive(ttl_s, "hub.lease_ttl_s", 3600.0)
        if float(ttl_s) < 0.25:
            raise ValueError("hub.lease_ttl_s 不得小于 0.25 秒")
        if "request_timeout_s" in hub:
            req_t = _finite_positive(hub["request_timeout_s"], "hub.request_timeout_s")
            if float(ttl_s) < 3.0 * req_t:
                raise ValueError(f"hub.lease_ttl_s ({ttl_s}) 不得小于 3 * request_timeout_s ({3 * req_t})")

    all_systems = config.pop("_all_systems_preview", None)
    seen_nonshared_across_systems = {}
    shared_off_limits = {}
    if isinstance(all_systems, dict):
        for sys_name, sys_body in all_systems.items():
            if not isinstance(sys_body, dict):
                raise ValueError(f"systems.{sys_name} 必须为对象")
            sys_roles = {}
            for role_key in ("detector_power", "cooler_power", "dmm", "blackbody", "detector"):
                if role_key in sys_body:
                    sys_roles[role_key] = sys_body[role_key]
            if isinstance(sys_body.get("roles"), dict):
                sys_roles.update(sys_body["roles"])
            _validate_roles_map(sys_roles, devices, prefix=f"systems.{sys_name}.")
            sys_seen = set()
            for rname, rcfg in sys_roles.items():
                dev_id = (rcfg or {}).get("device")
                if dev_id is None:
                    continue
                if not devices[dev_id].get("shared"):
                    ep = (dev_id, rcfg.get("channel"))
                    prev = seen_nonshared_across_systems.get(ep)
                    if prev is not None and prev[0] != sys_name:
                        raise ValueError(
                            f"非共享设备 {dev_id!r} (ch={rcfg.get('channel')}) 同时被 {prev[0]} 与 {sys_name} 绑定，请设置 shared: true"
                        )
                    seen_nonshared_across_systems[ep] = (sys_name, rname)
                elif _is_power_role(rname, devices[dev_id].get("driver")):
                    # Every system sharing a physical channel must agree on the strictest off limit;
                    # omitted fields mean the shared default, never "leave it loose".
                    channel = rcfg.get("channel")
                    limit = validate_power_off_limit(
                        rcfg.get("off_current_max_a", DEFAULT_POWER_OFF_MAX_CURRENT_A),
                        f"systems.{sys_name}.roles.{rname}.off_current_max_a",
                    )
                    previous = shared_off_limits.get((dev_id, channel))
                    if previous is not None and previous[1] != limit:
                        raise ValueError(
                            f"共享电源 {dev_id!r} (ch={channel}) 在 {previous[0]} 与 {sys_name} 中的 "
                            f"off_current_max_a 不一致 ({previous[1]!r} vs {limit!r})"
                        )
                    shared_off_limits[(dev_id, channel)] = (sys_name, limit)
                sys_seen.add((dev_id, rcfg.get("channel")))

    _validate_roles_map(roles, devices, prefix="")

    steps = config.get("steps")
    if not isinstance(steps, list) or not steps or len(set(steps)) != len(steps) or set(steps) - STEPS.keys():
        raise ValueError("steps 必须为有效、无重复的步骤列表")
    if not isinstance(config.get("capture_requires_detector_power", False), bool):
        raise ValueError("capture_requires_detector_power 必须为布尔值")
    if isinstance(config.get("camera"), str) and not config["camera"].strip():
        raise ValueError("camera 必须为非空字符串")
    return config


def _validate_roles_map(roles, devices, prefix=""):
    seen_endpoints = set()
    for role_name, role_cfg in roles.items():
        if not isinstance(role_cfg, dict):
            raise ValueError(f"{prefix}roles.{role_name} 必须为对象")
        mode = role_cfg.get("mode", "managed")
        if mode not in VALID_ROLE_MODES:
            raise ValueError(f"{prefix}roles.{role_name}.mode={mode!r} 无效，须为 {VALID_ROLE_MODES}")
        role_cfg["mode"] = mode

        if "expected_voltage_v" in role_cfg:
            _finite_positive(role_cfg["expected_voltage_v"], f"{prefix}roles.{role_name}.expected_voltage_v", 60.0)
        if "expected_current_a" in role_cfg:
            _finite_positive(role_cfg["expected_current_a"], f"{prefix}roles.{role_name}.expected_current_a", 20.0)
        if "stale_ms" in role_cfg:
            _strict_int(role_cfg["stale_ms"], f"{prefix}roles.{role_name}.stale_ms", 1, 3_600_000)
        if "off_current_max_a" in role_cfg:
            # Strict non-negative finite limit; rejects bool/str/nan/inf exactly like the runtime guard.
            role_cfg["off_current_max_a"] = validate_power_off_limit(
                role_cfg["off_current_max_a"],
                f"{prefix}roles.{role_name}.off_current_max_a",
            )

        dev_id = role_cfg.get("device")
        if dev_id is None:
            if mode != "manual":
                raise ValueError(f"{prefix}roles.{role_name} 在 {mode} 模式下缺少 device")
            continue
        if dev_id not in devices:
            raise ValueError(f"{prefix}roles.{role_name} 引用了未定义的设备 {dev_id!r}")
        driver = devices[dev_id]["driver"]
        if role_name in _ROLE_EXPECTED_DRIVERS:
            if driver not in _ROLE_EXPECTED_DRIVERS[role_name]:
                raise ValueError(f"{prefix}roles.{role_name} 引用了不兼容设备 {dev_id!r} ({driver})")
            if "channel" in role_cfg:
                raise ValueError(f"{prefix}roles.{role_name} 不应包含 channel")
        elif _is_power_role(role_name, driver):
            if driver not in POWER_DRIVERS:
                raise ValueError(f"{prefix}roles.{role_name} 引用了非电源设备 {dev_id!r} ({driver})")
            channel = role_cfg.get("channel")
            max_ch = _POWER_CHANNEL_MAX.get(driver, 16)
            _strict_int(channel, f"{prefix}roles.{role_name}.channel", 1, max_ch)
            endpoint = (dev_id, channel)
            if endpoint in seen_endpoints:
                raise ValueError(f"{prefix}电源物理通道重复绑定: {dev_id} CH{channel}")
            seen_endpoints.add(endpoint)
        else:
            raise ValueError(f"{prefix}roles.{role_name} 为未知角色")

    cooler_cfg = roles.get("cooler_power") or {}
    cooler_dev = cooler_cfg.get("device")
    if (cooler_dev is not None
            and cooler_cfg.get("mode", "managed") == "managed"
            and devices.get(cooler_dev, {}).get("shared")
            and "detector_power" in roles):
        det_cfg = roles["detector_power"] or {}
        det_dev = det_cfg.get("device")
        if det_dev is None or not devices.get(det_dev, {}).get("shared"):
            raise ValueError(
                f"{prefix}cooler_power 使用 shared 设备 {cooler_dev!r} 时，"
                "detector_power 同样必须绑定 shared 设备（否则 Hub 无法在自动断电前核验探测器已断电）"
            )


def load_station(path, system_id=None):
    path = Path(path).resolve()
    raw = json5.loads(path.read_text(encoding="utf-8-sig"), allow_duplicate_keys=False)
    return normalize_station_config(raw, base_dir=path.parent, system_id=system_id)


@dataclass(frozen=True)
class GjbCalcParams:
    t0_c: float = 20.0
    t1_c: float = 35.0
    tm_c: float = 27.5
    pixel_pitch_um: float = 15.0
    emissivity: float = 1.0
    system_gain: float = 1.0
    adc_swing_v: float = 2.0
    f_number: float = 4.0
    vmax_per_count: float = 60000.0
    integration_time_us: int = 1200
    invalid_integration_us: int = 308
    digital_full: int = 65535
    frames_per_temp: int = 100
    vn_source: str = "T0"
    vn_sample_std: int = 0
    allow_small_vmax: bool = False

    def __post_init__(self):
        if self.t1_c <= self.t0_c:
            raise ValueError(f"t1_c ({self.t1_c}) 必须大于 t0_c ({self.t0_c})")
        if self.pixel_pitch_um <= 0 or not math.isfinite(self.pixel_pitch_um):
            raise ValueError("pixel_pitch_um 必须为正有限数")
        if not 0 < self.emissivity <= 1.0:
            raise ValueError("emissivity 必须介于 (0, 1]")
        if self.system_gain <= 0 or self.adc_swing_v <= 0 or self.f_number <= 0:
            raise ValueError("system_gain / adc_swing_v / f_number 必须大于 0")
        if self.digital_full < 1:
            raise ValueError("digital_full 必须 >= 1")
        if type(self.allow_small_vmax) is not bool:
            raise ValueError(f"allow_small_vmax 必须为布尔值，当前为 {self.allow_small_vmax!r}")
        if not self.allow_small_vmax and self.vmax_per_count <= 100.0:
            raise ValueError(
                f"vmax_per_count={self.vmax_per_count} 过小：该字段单位是最大有效输出 Count/DN（如 60000），不是伏特（2.0 V）"
            )
        if self.vmax_per_count <= 0 or self.vmax_per_count > self.digital_full:
            raise ValueError(f"vmax_per_count ({self.vmax_per_count}) 须在 (0, {self.digital_full}]")
        if self.invalid_integration_us < 0 or self.integration_time_us <= self.invalid_integration_us:
            raise ValueError("integration_time_us 必须大于 invalid_integration_us >= 0")
        if self.frames_per_temp < 2:
            raise ValueError("frames_per_temp 必须 >= 2")
        if self.vn_sample_std not in (0, 1):
            raise ValueError("vn_sample_std 必须为 0（总体标准差 N）或 1（样本标准差 N-1）")


@dataclass(frozen=True)
class GbCriteria:
    response_upper: float = 1.3
    response_lower: float = 0.7
    noise_upper: float = 1.5
    netd_upper: float = 2.0
    cycle_upper: int = 99
    short_bad_threshold: float = 45000.0
    open_bad_threshold: float = 20000.0


@dataclass(frozen=True)
class GjbCriteria:
    k1: float = 0.3
    k2: float = 0.3
    k3: float = 0.3
    k4: float = 0.3
    cycle_upper: int = 99

    def __post_init__(self):
        if any(v <= 0 for v in (self.k1, self.k2, self.k3, self.k4)) or self.cycle_upper < 1:
            raise ValueError("GJB 判据 k1..k4 必须 > 0 且 cycle_upper >= 1")


@dataclass(frozen=True)
class Noise3dCriteria:
    response_lower_mul: float = 0.6
    response_upper_mul: float = 1.6
    rms_lower_mul: float = 0.0
    rms_upper_mul: float = 2.0
    k_epsilon: float = 1.0e-5
    hist_interval: int = 100
    frames: int = 100


@dataclass(frozen=True)
class FlickerCriteria:
    frames: int = 100
    std_dev_multiplier: float = 5.0
    exceed_count_threshold: int = 5


@dataclass(frozen=True)
class AnalysisConfig:
    detector_id: str
    calc_params: GjbCalcParams
    gjb_criteria: GjbCriteria
    gb_criteria: GbCriteria
    noise3d_criteria: Noise3dCriteria
    flicker_criteria: FlickerCriteria


def load_analysis_config(path):
    raw = json5.loads(Path(path).read_text(encoding="utf-8-sig"), allow_duplicate_keys=False)
    if raw.get("schema_version") != 1:
        raise ValueError("analysis 配置 schema_version 必须为 1")
    calc_raw = dict(raw["calc_params"])
    if "allow_small_vmax" in calc_raw:
        raise ValueError("生产 analysis 配置禁止包含 allow_small_vmax，vmax_per_count 须使用真实 Count 值（如 60000）")
    for field_name in ("t0_c", "t1_c", "tm_c", "pixel_pitch_um", "emissivity", "system_gain",
                       "adc_swing_v", "f_number", "vmax_per_count"):
        if field_name in calc_raw:
            _real_number(calc_raw[field_name], f"calc_params.{field_name}")
    for field_name in ("integration_time_us", "invalid_integration_us", "digital_full",
                       "frames_per_temp", "vn_sample_std"):
        if field_name in calc_raw:
            _strict_int(calc_raw[field_name], f"calc_params.{field_name}")
    for section_name in ("gjb_criteria", "gb_criteria", "noise3d_criteria", "flicker_criteria"):
        for k, v in raw[section_name].items():
            _real_number(v, f"{section_name}.{k}")
    return AnalysisConfig(
        detector_id=str(raw["detector_id"]),
        calc_params=GjbCalcParams(**calc_raw),
        gjb_criteria=GjbCriteria(**raw["gjb_criteria"]),
        gb_criteria=GbCriteria(**raw["gb_criteria"]),
        noise3d_criteria=Noise3dCriteria(**raw["noise3d_criteria"]),
        flicker_criteria=FlickerCriteria(**raw["flicker_criteria"]),
    )


def validate_calc_integration_sync(calc_params: GjbCalcParams, settings_integration_us: int):
    actual_us = _strict_int(settings_integration_us, "settings.integration_us", 1, 10_000_000)
    if calc_params.integration_time_us != actual_us:
        raise ValueError(
            f"GJB calc_params.integration_time_us ({calc_params.integration_time_us}) "
            f"与当前测试积分时间 settings.integration_us ({actual_us}) 不一致"
        )


_FEATURE_TYPES = {"int", "float", "enum", "bool", "string", "command"}
_FEATURE_ACCESS = {"ro", "rw", "wo"}
_FEATURE_VISIBILITY = {"beginner", "expert", "guru"}


@dataclass(frozen=True)
class FeatureSpec:
    name: str
    category: str
    type: str
    access: str
    visibility: str = "beginner"
    unit: str | None = None
    min: float | None = None
    max: float | None = None
    inc: float | None = None
    default: object = None
    enum: tuple[str, ...] = ()
    locked_while_streaming: bool = False
    invalidates: tuple[str, ...] = ()
    binding: dict = field(default_factory=dict)


@dataclass(frozen=True)
class FeatureTable:
    """GenICam-lite node table plus the optional ``detector_encoding`` formula block.

    ``detector_encoding`` carries what GenICam has no vocabulary for (DAC conversion, phase code
    scaling, clock divider base, timing frame widths, response polarity).  It stays an opaque dict
    here so this loader remains the single descriptor reader; ``detector_adapter`` validates it.
    """

    model: str
    features: tuple[FeatureSpec, ...]
    by_name: dict[str, FeatureSpec]
    detector_encoding: dict = field(default_factory=dict)


def load_feature_table(path):
    raw = json5.loads(Path(path).read_text(encoding="utf-8-sig"), allow_duplicate_keys=False)
    if raw.get("schema_version") != 1:
        raise ValueError("feature 描述符 schema_version 必须为 1")
    items = raw.get("features")
    if not isinstance(items, list) or not items:
        raise ValueError("features 必须为非空列表")

    specs = []
    by_name = {}
    blob_bits = {}
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or not item.get("name"):
            raise ValueError(f"features[{idx}] 缺少 name")
        name = str(item["name"])
        if name in by_name:
            raise ValueError(f"features 存在重复名称: {name!r}")
        ftype = item.get("type")
        access = item.get("access")
        visibility = item.get("visibility", "beginner")
        if ftype not in _FEATURE_TYPES:
            raise ValueError(f"feature {name} type={ftype!r} 无效")
        if access not in _FEATURE_ACCESS:
            raise ValueError(f"feature {name} access={access!r} 无效")
        if visibility not in _FEATURE_VISIBILITY:
            raise ValueError(f"feature {name} visibility={visibility!r} 无效")
        min_v = item.get("min")
        max_v = item.get("max")
        if min_v is not None and max_v is not None and min_v > max_v:
            raise ValueError(f"feature {name} min ({min_v}) > max ({max_v})")
        binding = copy.deepcopy(item.get("binding") or {})
        if binding.get("transport") == "bitfield_blob":
            blob_id = str(binding.get("blob_id") or "")
            off = int(binding["bit_offset"])
            length = int(binding["bit_length"])
            if not blob_id or off < 0 or length < 1:
                raise ValueError(f"feature {name} bitfield_blob 参数无效")
            used = blob_bits.setdefault(blob_id, set())
            positions = set(range(off, off + length))
            if used & positions:
                raise ValueError(f"feature {name} bitfield_blob ({blob_id}) 位域重叠")
            used.update(positions)
        spec = FeatureSpec(
            name=name,
            category=str(item.get("category") or "General"),
            type=ftype,
            access=access,
            visibility=visibility,
            unit=item.get("unit"),
            min=min_v,
            max=max_v,
            inc=item.get("inc"),
            default=item.get("default"),
            enum=tuple(item.get("enum") or ()),
            locked_while_streaming=bool(item.get("locked_while_streaming", False)),
            invalidates=tuple(item.get("invalidates") or ()),
            binding=binding,
        )
        specs.append(spec)
        by_name[name] = spec

    for spec in specs:
        for target in spec.invalidates:
            if target not in by_name:
                raise ValueError(f"feature {spec.name}.invalidates 引用了不存在的节点 {target!r}")
    encoding = raw.get("detector_encoding") or {}
    if not isinstance(encoding, dict):
        raise ValueError("detector_encoding 必须为对象")
    return FeatureTable(model=str(raw.get("model") or ""), features=tuple(specs), by_name=by_name,
                        detector_encoding=dict(encoding))
