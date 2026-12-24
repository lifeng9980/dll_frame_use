"""WS-1000 Creator `config.dll` replica: 配置左树 + 子页 + 流程编排 + 极简参数弹窗.

Blueprint evidence (``tmp/ws1000-ui-blueprint.md`` §3、§4):

* ``ConfigWidget``: 顶部 24px 标题条(``配置`` + 两枚 22x22 图标按钮) + ``MiniSplitter``(左 ``ConfigTree`` / 右 ``QStackedWidget``);
* ``ConfigTree``: ``indentation=12``、``headerHidden=True``、``NoFrame``、不可就地编辑;
* ``ProcessOrchWidget``: 顶部分组/流程下拉 + 步骤树(≤250 宽) + 右侧两组参数表 + 底部保存;
* ``Process*ParamEditorDlg``: 无系统菜单 ``QDialog``、``<类名>Class`` 对象名、确定/取消在底部。

本模块对用户 **完全不暴露** 内部英文 ``module_id`` / ``node_id`` / 参数键，只呈现中文步骤名与中文参数表;
内部映射到 ``FlowNodeSpec(module_id, params)`` 以保持与 ``ir_test_runner`` 的契约一致。
"""
from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import socket
import time
from typing import Any, Callable

from ir_test_runner.station_paths import discover_station_config

from PySide6.QtCore import QSettings, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QUndoCommand, QUndoStack
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.modules import ModuleRegistry, ModuleSpec, ParamDef, create_default_registry
from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    ParamSpec,
    ProjectSpec,
    ResourceSpec,
    ScriptSpec,
    new_id,
)
from ir_test_designer.core.validation import find_references
from ir_test_designer.gui.flow_editor import EXECUTION_LABELS, RESULT_LABELS
from ir_test_designer.gui.script_editor import ScriptEditor
from ir_test_designer.gui.ws_navi_bar import load_ws_icon


# --------------------------------------------------------------------------- 中文标签表

PARAM_TYPE_LABELS: tuple[tuple[str, str], ...] = (
    ("int", "有符号整数"),
    ("uint", "无符号整数"),
    ("float", "浮点数"),
    ("str", "字符串"),
    ("bool", "布尔"),
)
PARAM_TYPE_TO_CN = dict(PARAM_TYPE_LABELS)
PARAM_CN_TO_TYPE = {cn: key for key, cn in PARAM_TYPE_LABELS}

RESOURCE_KIND_LABELS: tuple[tuple[str, str], ...] = (
    ("power_supply", "电源"),
    ("blackbody", "黑体"),
    ("detector", "探测器"),
    ("camera", "采集卡"),
    ("dmm", "数字万用表"),
    ("serial", "串口设备"),
)
RESOURCE_KIND_TO_CN = dict(RESOURCE_KIND_LABELS)
RESOURCE_CN_TO_KIND = {cn: key for key, cn in RESOURCE_KIND_LABELS}

#: 资源管理默认 6 项中文逻辑仪器（WS-1000 `ProcessResCfgWidget` 的资源类型口径）。
DEFAULT_RESOURCES: tuple[tuple[str, str], ...] = (
    ("探测器电源", "power_supply"),
    ("黑体", "blackbody"),
    ("探测器", "detector"),
    ("图像采集卡", "camera"),
    ("数字万用表", "dmm"),
    ("工位串口", "serial"),
)


# --------------------------------------------------------------------------- 步骤目录

@dataclass(frozen=True)
class WsFieldDef:
    """One row of a WS-1000 minimal parameter dialog (label + editor)."""

    key: str
    label: str
    kind: str = "text"  # text | int | float | float_optional | var | script
    suffix: str = ""
    default: Any = None


@dataclass(frozen=True)
class WsOption:
    """One entry of the dialog's 类型/档位 combo (``value`` is the hidden internal key)."""

    label: str
    value: str
    module_id: str = ""
    params: tuple[tuple[str, Any], ...] = ()
    fields: tuple[str, ...] = ()
    operand: str = ""  # 参数键：接受“值”或 `${变量}`
    into_output: str = ""  # “存入变量”对应 Runner `_output_to_vars` 的输出键


@dataclass(frozen=True)
class WsStepKind:
    """A Chinese step category mapped onto one hidden flow module contract."""

    category: str
    module_id: str
    icon: str
    dialog_title: str
    resource_kind: str = ""
    select_label: str = ""
    select_field: str = ""
    options: tuple[WsOption, ...] = ()
    fields: tuple[WsFieldDef, ...] = ()
    exclusive_var_value: bool = False


WS_STEP_KINDS: tuple[WsStepKind, ...] = (
    WsStepKind(
        category="电源操作",
        module_id="power.set_output",
        icon="power",
        dialog_title="电源参数",
        resource_kind="power_supply",
        select_label="类型",
        select_field="action",
        options=(
            WsOption("打开输出（保留当前设定）", "output_on", params=(("enabled", True),)),
            WsOption("关闭输出", "output_off", params=(("enabled", False),)),
            WsOption(
                "设置电压限流并打开",
                "set_and_on",
                params=(("enabled", True),),
                fields=("variable", "voltage_v", "current_limit_a", "into_var"),
                operand="voltage_v",
                into_output="voltage_v",
            ),
            WsOption(
                "读取状态",
                "read_status",
                module_id="power.read",
                fields=("into_var",),
                into_output="voltage_v",
            ),
            WsOption(
                "等待达稳",
                "wait_stable",
                module_id="power.wait_stable",
                fields=("variable", "voltage_v"),
                operand="voltage_v",
            ),
        ),
        fields=(
            WsFieldDef("variable", "变量", "var"),
            WsFieldDef("voltage_v", "值", "float", "V", 12.0),
            WsFieldDef("current_limit_a", "限流", "float", "A", 2.0),
            WsFieldDef("into_var", "存入变量", "var"),
        ),
    ),
    WsStepKind(
        category="黑体操作",
        module_id="blackbody.wait_stable",
        icon="blackbody",
        dialog_title="黑体参数",
        resource_kind="blackbody",
        select_label="类型",
        select_field="action",
        options=(
            WsOption("待机", "standby"),
            WsOption("读取绝对温度", "read_abs_temp", fields=("variable",), into_output="actual_c"),
            WsOption("设置温度", "set_temp", fields=("variable", "target_c"), operand="target_c"),
            WsOption("读取环境温度", "read_ambient_temp", fields=("variable",), into_output="actual_c"),
        ),
        fields=(
            WsFieldDef("variable", "变量", "var"),
            WsFieldDef("target_c", "值", "float_optional", "℃", 25.0),
        ),
        exclusive_var_value=True,
    ),
    WsStepKind(
        category="万用表操作",
        module_id="dmm.read",
        icon="dmm",
        dialog_title="万用表参数",
        resource_kind="dmm",
        select_label="档位",
        select_field="mode",
        options=(
            WsOption("直流电压", "dcv", fields=("into_var",), into_output="value"),
            WsOption("二极管", "diode", fields=("into_var",), into_output="value"),
            WsOption("直流电流", "dci", fields=("into_var",), into_output="value"),
            WsOption("电阻", "res", fields=("into_var",), into_output="value"),
        ),
        fields=(WsFieldDef("into_var", "存入变量", "var"),),
    ),
    WsStepKind(
        category="探测器初始化",
        module_id="detector.init",
        icon="detector",
        dialog_title="探测器初始化参数",
        resource_kind="detector",
        fields=(
            WsFieldDef("integration_us", "积分时间", "int", "us", 5000),
            WsFieldDef("frame_hz", "帧频", "int", "Hz", 50),
        ),
    ),
    WsStepKind(
        category="图像采集",
        module_id="capture.acquire",
        icon="camera",
        dialog_title="图像采集参数",
        resource_kind="camera",
        fields=(
            WsFieldDef("frames", "采集帧数", "int", "帧", 100),
            WsFieldDef("discard", "弃帧数", "int", "帧", 12),
        ),
    ),
    WsStepKind(
        category="倒计时等待",
        module_id="flow.countdown",
        icon="countdown",
        dialog_title="倒计时参数",
        fields=(WsFieldDef("duration_ms", "等待时长", "int", "ms", 1000),),
    ),
    WsStepKind(
        category="循环",
        module_id="flow.loop",
        icon="loop",
        dialog_title="循环参数",
        fields=(
            WsFieldDef("count", "循环次数", "int", default=1),
            WsFieldDef("var_name", "循环变量", "text", default="i"),
        ),
    ),
    WsStepKind(
        category="Python 脚本",
        module_id="script.python",
        icon="script",
        dialog_title="Python 脚本参数",
        fields=(WsFieldDef("script_id", "脚本", "script"),),
    ),
)

#: 设计器侧补充的模块契约：与 `ir_test_runner.direct_hardware.create_runner_registry()`
#: 及 `direct_hardware` 节点处理器的参数键保持一致（power.read / dmm.read 为运行器既有契约）。
_EXTRA_MODULES: tuple[ModuleSpec, ...] = (
    ModuleSpec(
        module_id="power.read",
        name="电源读取",
        category="电源",
        description="读取电源通道的实际电压、电流与输出状态",
        required_resource_kind="power_supply",
        params=(ParamDef("resource_id", "str", "", description="电源资源 ID"),),
        outputs=(),
    ),
    ModuleSpec(
        module_id="power.wait_stable",
        name="电源达稳等待",
        category="电源",
        description="等待电源通道电压电流进入稳定窗口",
        required_resource_kind="power_supply",
        params=(
            ParamDef("resource_id", "str", "", description="电源资源 ID"),
            ParamDef("expected_voltage_v", "float", 12.0, "V", description="预期电压"),
            ParamDef("voltage_tolerance_v", "float", 0.1, "V", description="电压容差"),
            ParamDef("timeout_ms", "int", 60000, "ms", description="总超时"),
        ),
        outputs=(),
    ),
    ModuleSpec(
        module_id="dmm.read",
        name="万用表读取",
        category="测量",
        description="读取万用表电压/电流/电阻（pyvisa 或仿真）",
        required_resource_kind="dmm",
        params=(
            ParamDef("resource_id", "str", "", description="万用表资源 ID"),
            ParamDef("mode", "str", "dcv", description="档位 dcv/dci/res/diode/any"),
            ParamDef("visa_resource", "str", "", description="VISA 资源地址"),
        ),
        outputs=(),
    ),
)

_MODULE_TO_KIND: dict[str, WsStepKind] = {}
for _kind in WS_STEP_KINDS:
    _MODULE_TO_KIND.setdefault(_kind.module_id, _kind)
    for _opt in _kind.options:
        if _opt.module_id:
            _MODULE_TO_KIND.setdefault(_opt.module_id, _kind)

KIND_BY_CATEGORY: dict[str, WsStepKind] = {k.category: k for k in WS_STEP_KINDS}


def create_ws_module_registry() -> ModuleRegistry:
    """Default designer module catalog plus the WS-1000 电源读取/达稳与万用表契约.

    ``drift.*`` 长测/漂移模块与 Runner 共用同一份 ModuleSpec（
    :func:`ir_test_runner.drift_modules.register_drift_modules`），否则 Designer 的静态
    校验会把样板工程里的真实长测节点判成“未注册模块”。导入放在函数内，保持 GUI 模块
    导入期不依赖 runner 包（runner 侧又复用 designer.core，避免反向环）。
    """
    registry = create_default_registry()
    for spec in _EXTRA_MODULES:
        if not registry.has(spec.module_id):
            registry.register(spec)
    from ir_test_runner.direct_hardware import create_runner_registry
    from ir_test_runner.drift_modules import register_drift_modules

    runner_reg = create_runner_registry()
    for spec in runner_reg.list_all():
        if not registry.has(spec.module_id):
            registry.register(spec)
    register_drift_modules(registry)
    return registry


def kind_for_module(module_id: str) -> WsStepKind | None:
    return _MODULE_TO_KIND.get(module_id)


def kind_for_node(node: FlowNodeSpec) -> WsStepKind | None:
    return kind_for_module(node.module_id)


def option_index_for(kind: WsStepKind, params: dict[str, Any]) -> int:
    if not kind.options:
        return -1
    wanted = params.get(kind.select_field) if kind.select_field else None
    for idx, opt in enumerate(kind.options):
        if wanted is not None and opt.value == wanted:
            return idx
    return 0


def step_option(node: FlowNodeSpec) -> tuple[WsStepKind | None, WsOption | None]:
    kind = kind_for_node(node)
    if kind is None or not kind.options:
        return kind, None
    return kind, kind.options[option_index_for(kind, node.params)]


def step_display_name(kind: WsStepKind, option: WsOption | None) -> str:
    return f"{kind.category}（{option.label}）" if option is not None else kind.category


def node_label(node: FlowNodeSpec) -> str:
    """Chinese-only label for the step tree (never leaks ``module_id`` / ``node_id``)."""
    if node.name:
        return node.name
    kind, option = step_option(node)
    return step_display_name(kind, option) if kind is not None else "未识别步骤"


def make_step_node(kind: WsStepKind) -> FlowNodeSpec:
    """Build a default, immediately runnable node for one Chinese step category."""
    option = kind.options[0] if kind.options else None
    params: dict[str, Any] = {}
    if option is not None:
        params.update(dict(option.params))
        if kind.select_field:
            params[kind.select_field] = option.value
    visible = set(option.fields) if option is not None else None
    for fdef in kind.fields:
        if visible is not None and fdef.key not in visible:
            continue
        if fdef.default is not None:
            params[fdef.key] = fdef.default
    return FlowNodeSpec(
        id=new_id("node"),
        module_id=(option.module_id if option is not None and option.module_id else kind.module_id),
        name=step_display_name(kind, option),
        params=params,
    )


def params_summary(node: FlowNodeSpec) -> str:
    """Chinese-only one-line parameter summary for the 参数 row."""
    kind = kind_for_node(node)
    if kind is None:
        return "—"
    parts: list[str] = []
    for fdef in kind.fields:
        value = node.params.get(fdef.key)
        if value is None or value == "":
            continue
        parts.append(f"{fdef.label} {value}{fdef.suffix}")
    return " / ".join(parts) if parts else "—"


# --------------------------------------------------------------------------- 本机工位配置

#: 本机连接保存在 `QSettings("IR Test Platform", "local")`，绝不写入工程文件。
SETTINGS_ORG = "IR Test Platform"
SETTINGS_APPLICATION = "local"
PINNED_CONNECTION_KEYS: dict[str, str] = {
    "serial": "connections/serial",
    "visa": "connections/visa",
}

#: TCP / 网口设备（黑体、以太网仪器）固定在本机 QSettings 的同一命名空间下：
#: JSON 列表 ``[{"label": ..., "address": "tcp://ip:port"}, ...]``。
TCP_PINNED_KEY = "connections/tcp"
TCP_DEFAULT_PORT = 502
TCP_UNREACHABLE_DETAIL = "连接超时/拒绝"
CONNECTION_TCP_UNREACHABLE_LABEL = "未检测到，请检查网线/IP 或先上电"

#: “绑定连接”下拉中工位（Workbench）设备的写法：`工位:<设备或角色名>`。
WORKBENCH_CONNECTION_PREFIX = "工位:"

CONNECTION_UNBOUND = "unbound"
CONNECTION_UNCHECKED = "unchecked"
CONNECTION_ONLINE = "connected"
CONNECTION_MISSING = "missing"

#: 资源「连接状态」列的中文文案（缺失/未上电只提示，绝不阻断编辑或运行）。
CONNECTION_STATE_LABELS: dict[str, str] = {
    CONNECTION_UNBOUND: "未绑定（可选）",
    CONNECTION_UNCHECKED: "未检查（点击「检查连接」）",
    CONNECTION_ONLINE: "已连接",
    CONNECTION_MISSING: "未检测到，请检查控制线或先上电",
}
CONNECTION_STATE_COLORS: dict[str, str] = {
    CONNECTION_UNBOUND: "#5b6470",
    CONNECTION_UNCHECKED: "#5b6470",
    CONNECTION_ONLINE: "#1a7f37",
    CONNECTION_MISSING: "#b26a00",
}


def load_station_config(path: Path | str) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("station.local.json 根节点必须是对象")
    return data


def describe_station_config(data: dict[str, Any]) -> list[str]:
    """Turn a Workbench station profile into Chinese, machine-local report lines."""
    lines: list[str] = []
    station_id = str(data.get("station_id") or "")
    if station_id:
        lines.append(f"工位标识：{station_id}")
    devices = data.get("devices") or {}
    if isinstance(devices, dict):
        lines.append("设备：")
        for device_id, info in devices.items():
            info = info if isinstance(info, dict) else {}
            kind = str(info.get("kind") or "")
            model = RESOURCE_KIND_TO_CN.get(kind, kind or "未声明")
            lines.append(f"  {device_id}：{model}")
            conn = info.get("connection") or {}
            if isinstance(conn, dict) and conn:
                detail = " · ".join(str(v) for v in conn.values() if isinstance(v, (str, int)) and v)
                lines.append(f"    连接：{detail or '待设置'}")
            caps = info.get("capabilities") or []
            if caps:
                lines.append(f"    能力：{'、'.join(str(c) for c in caps)}")
    power = data.get("power")
    if isinstance(power, dict):
        for key, title in (("cooler", "制冷机"), ("detector", "探测器")):
            binding = power.get(key)
            if isinstance(binding, dict):
                lines.append(f"{title}供电：{binding.get('device_id') or '未绑定'} · 通道 {binding.get('channel', '—')}")
    for key, title in (("blackbody", "黑体"), ("dmm", "万用表")):
        device = data.get(key)
        if isinstance(device, dict) and device.get("enabled") is False:
            lines.append(f"{title}：未接入")
    roles = data.get("roles") or {}
    if isinstance(roles, dict) and roles:
        lines.append("角色绑定：")
        for role, binding in roles.items():
            binding = binding if isinstance(binding, dict) else {}
            params = binding.get("params") or {}
            extra = ""
            if isinstance(params, dict) and params:
                extra = "，" + "，".join(f"{k}={v}" for k, v in params.items())
            lines.append(f"  {role} -> {binding.get('device_id') or '未绑定'}{extra}")
    return lines


def enumerate_serial_ports() -> list[tuple[str, str]]:
    """Enumerate local COM ports: pyserial first, then the Windows registry."""
    ports: list[tuple[str, str]] = []
    try:  # pragma: no cover - depends on host packages
        from serial.tools import list_ports  # type: ignore

        for info in list_ports.comports():
            ports.append((str(info.device), str(info.description or "")))
    except Exception:
        ports = []
    if ports or os.name != "nt":
        return ports
    try:  # pragma: no cover - Windows only
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
            index = 0
            while True:
                try:
                    _name, value, _type = winreg.EnumValue(key, index)
                except OSError:
                    break
                ports.append((str(value), f"注册表 {_name}"))
                index += 1
    except Exception:
        return ports
    return ports


def enumerate_visa_resources() -> list[str]:
    """Enumerate local VISA addresses through pyvisa when it is installed."""
    try:  # pragma: no cover - depends on host packages
        import pyvisa  # type: ignore

        manager = pyvisa.ResourceManager()
        try:
            return [str(item) for item in manager.list_resources()]
        finally:
            try:
                manager.close()
            except Exception:
                pass
    except Exception:
        return []


# --------------------------------------------------------------------------- 本机连接池（解决方案级）

def _qsettings() -> QSettings | None:
    """Return the machine-local settings store, or ``None`` when it is unavailable."""
    try:
        return QSettings(SETTINGS_ORG, SETTINGS_APPLICATION)
    except Exception:  # pragma: no cover - defensive
        return None


def load_pinned_connections(kind: str) -> list[str]:
    """Read manually pinned local connection strings for ``serial`` / ``visa``."""
    key = PINNED_CONNECTION_KEYS.get(kind)
    settings = _qsettings() if key else None
    if settings is None or key is None:
        return []
    try:
        raw = settings.value(key, [])
    except Exception:  # pragma: no cover - defensive
        return []
    if raw is None:
        return []
    if isinstance(raw, str):
        values: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        values = [raw]
    return [str(item).strip() for item in values if str(item).strip()]


def save_pinned_connections(kind: str, values: Sequence[str]) -> bool:
    """Persist pinned local connections into ``QSettings("IR Test Platform", "local")``."""
    key = PINNED_CONNECTION_KEYS.get(kind)
    settings = _qsettings() if key else None
    if settings is None or key is None:
        return False
    try:
        settings.setValue(key, [str(item).strip() for item in values if str(item).strip()])
        settings.sync()
    except Exception:  # pragma: no cover - defensive
        return False
    return True


@dataclass(frozen=True)
class LocalConnections:
    """Snapshot of the machine-local connection pool (solution-level hardware pool)."""

    serial_ports: tuple[tuple[str, str], ...] = ()
    visa_resources: tuple[str, ...] = ()
    station_devices: tuple[tuple[str, str], ...] = ()  # (device_id, kind)
    station_roles: tuple[str, ...] = ()
    station_path: Path | None = None

    @property
    def station_names(self) -> set[str]:
        """Workbench device ids and role names that can be bound as ``工位:<name>``."""
        return {name for name, _kind in self.station_devices} | set(self.station_roles)


def collect_local_connections(
    *,
    station_path: Path | str | None = None,
    project_dir: Path | str | None = None,
) -> LocalConnections:
    """Enumerate COM ports / VISA resources / Workbench devices for local binding."""
    ports = tuple(enumerate_serial_ports())
    visa = tuple(enumerate_visa_resources())
    target: Path | None
    if station_path is not None:
        target = Path(station_path)
    else:
        target = discover_station_config(project_dir)
    devices: list[tuple[str, str]] = []
    roles: list[str] = []
    data: dict[str, Any] = {}
    if target is not None:
        try:
            data = load_station_config(target)
        except Exception:
            data = {}
    raw_devices = data.get("devices") if isinstance(data, dict) else None
    if isinstance(raw_devices, dict):
        for device_id, info in raw_devices.items():
            kind = str(info.get("kind") or "") if isinstance(info, dict) else ""
            devices.append((str(device_id), kind))
    raw_roles = data.get("roles") if isinstance(data, dict) else None
    if isinstance(raw_roles, dict):
        roles = [str(name) for name in raw_roles]
    return LocalConnections(
        serial_ports=ports,
        visa_resources=visa,
        station_devices=tuple(devices),
        station_roles=tuple(roles),
        station_path=target,
    )


def normalize_serial_address(value: str) -> str:
    """Map ``COM3`` / ``ASRL3::INSTR`` onto ``COM3`` (empty when not a serial address)."""
    text = (value or "").strip().upper()
    match = re.fullmatch(r"COM(\d+)", text) or re.fullmatch(r"ASRL(\d+)::INSTR", text)
    return f"COM{match.group(1)}" if match else ""


def connection_state(address: str, connections: LocalConnections) -> tuple[str, str]:
    """Classify one bound address as 已连接 / 未检测到 / 未绑定 (never raises).

    Only decorates the status column: a missing device never blocks editing,
    saving or running.
    """
    text = (address or "").strip()
    if not text:
        return CONNECTION_UNBOUND, CONNECTION_STATE_LABELS[CONNECTION_UNBOUND]

    if text.startswith(WORKBENCH_CONNECTION_PREFIX):
        name = text[len(WORKBENCH_CONNECTION_PREFIX):].strip()
        if name and name in connections.station_names:
            return CONNECTION_ONLINE, CONNECTION_STATE_LABELS[CONNECTION_ONLINE]
        return CONNECTION_MISSING, CONNECTION_STATE_LABELS[CONNECTION_MISSING]

    serial = normalize_serial_address(text)
    if serial:
        live = {normalize_serial_address(device) for device, _desc in connections.serial_ports}
        if serial in live:
            return CONNECTION_ONLINE, CONNECTION_STATE_LABELS[CONNECTION_ONLINE]
        return CONNECTION_MISSING, CONNECTION_STATE_LABELS[CONNECTION_MISSING]

    upper = text.upper()
    visa = {item.strip().upper() for item in connections.visa_resources if item.strip()}
    if upper in visa:
        return CONNECTION_ONLINE, CONNECTION_STATE_LABELS[CONNECTION_ONLINE]
    if "::" in upper:
        return CONNECTION_MISSING, CONNECTION_STATE_LABELS[CONNECTION_MISSING]

    lowered = text.lower()
    for device_id, kind in connections.station_devices:
        if lowered == device_id.lower() or (kind and lowered == kind.lower()):
            return CONNECTION_ONLINE, CONNECTION_STATE_LABELS[CONNECTION_ONLINE]
    return CONNECTION_MISSING, CONNECTION_STATE_LABELS[CONNECTION_MISSING]


def local_connection_options(connections: LocalConnections, *extra: str) -> list[str]:
    """Bindable connection strings: live COM ports, VISA resources, 工位 devices, pinned extras."""
    options: list[str] = [device for device, _desc in connections.serial_ports]
    options.extend(connections.visa_resources)
    for device_id, _kind in connections.station_devices:
        options.append(f"{WORKBENCH_CONNECTION_PREFIX}{device_id}")
    options.extend(str(item) for item in extra if str(item))
    unique: list[str] = []
    seen: set[str] = set()
    for option in options:
        key = option.strip()
        if not key or key.lower() in seen:
            continue
        seen.add(key.lower())
        unique.append(key)
    return unique


# --------------------------------------------------------------------------- TCP / 网口设备

def list_local_ipv4_addresses() -> list[str]:
    """Enumerate local non-loopback IPv4 addresses (best effort, never raises).

    Shown above the TCP tab so the operator can immediately compare the blackbody
    IP against the PC subnet(s) without opening a console.
    """
    addresses: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if not text or text.startswith("127.") or text == "0.0.0.0" or text in seen:
            return
        seen.add(text)
        addresses.append(text)

    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except Exception:
        infos = []
    for info in infos:
        try:
            add(info[4][0])
        except Exception:
            continue
    # 主路由网卡的地址（UDP connect 不发包，仅让内核选路）。
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))
            add(probe.getsockname()[0])
        finally:
            probe.close()
    except Exception:
        pass
    return addresses


def probe_tcp_endpoint(host: str, port: int, timeout_s: float = 0.5) -> tuple[bool, str]:
    """Try one TCP connect and close immediately; returns ``(reachable, detail)``.

    Never raises: a refused / timed-out connect is reported as
    ``(False, "连接超时/拒绝")`` so the caller only decorates a status column.
    """
    host_text = (host or "").strip()
    try:
        port_number = int(port)
    except Exception:
        return False, TCP_UNREACHABLE_DETAIL
    if not host_text or not 0 < port_number <= 65535:
        return False, TCP_UNREACHABLE_DETAIL
    started = time.monotonic()
    try:
        connection = socket.create_connection((host_text, port_number), timeout=timeout_s)
    except Exception:
        return False, TCP_UNREACHABLE_DETAIL
    try:
        connection.close()
    except Exception:
        pass
    elapsed_ms = max(1, int(round((time.monotonic() - started) * 1000)))
    return True, f"TCP 可达 ({elapsed_ms} ms)"


_TCP_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def parse_tcp_address(address: str) -> tuple[str, int] | None:
    """Parse ``tcp://192.168.1.100:502`` or ``192.168.1.100:502`` -> ``(host, port)``."""
    text = (address or "").strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered.startswith("tcp://"):
        text = text[len("tcp://"):].strip()
    elif "://" in text:
        return None
    host_text, sep, port_text = text.rpartition(":")
    if not sep:
        return None
    host_text = host_text.strip().strip("[]")
    port_text = port_text.strip()
    if not host_text or not _TCP_HOST_RE.fullmatch(host_text):
        return None
    if not re.fullmatch(r"\d{1,5}", port_text):
        return None
    port = int(port_text)
    if not 0 < port <= 65535:
        return None
    return host_text, port


def format_tcp_address(host: str, port: int) -> str:
    """Canonical ``tcp://IP:Port`` spelling used in combos and QSettings."""
    return f"tcp://{(host or '').strip()}:{int(port)}"


def load_pinned_tcp_connections() -> list[dict[str, str]]:
    """Read pinned ``tcp://IP:Port`` endpoints from ``QSettings`` (never raises)."""
    settings = _qsettings()
    if settings is None:
        return []
    try:
        raw = settings.value(TCP_PINNED_KEY, "")
    except Exception:  # pragma: no cover - defensive
        return []
    if raw is None:
        return []
    items: list[Any]
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except Exception:
            return []
        items = list(data) if isinstance(data, list) else []
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = []

    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        label = ""
        address = ""
        if isinstance(item, dict):
            label = str(item.get("label") or "").strip()
            address = str(item.get("address") or "").strip()
        else:
            address = str(item or "").strip()
        parsed = parse_tcp_address(address)
        if parsed is None:
            continue
        canonical = format_tcp_address(*parsed)
        key = canonical.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append({"label": label, "address": canonical})
    return result


def save_pinned_tcp_connections(items: Sequence[dict[str, str]]) -> bool:
    """Persist pinned ``tcp://IP:Port`` endpoints into ``QSettings`` (never raises)."""
    settings = _qsettings()
    if settings is None:
        return False
    normalised: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        label = str((item or {}).get("label") or "").strip()
        address = str((item or {}).get("address") or "").strip()
        parsed = parse_tcp_address(address)
        if parsed is None:
            continue
        canonical = format_tcp_address(*parsed)
        if canonical.lower() in seen:
            continue
        seen.add(canonical.lower())
        normalised.append({"label": label, "address": canonical})
    try:
        settings.setValue(TCP_PINNED_KEY, json.dumps(normalised, ensure_ascii=False))
        settings.sync()
    except Exception:  # pragma: no cover - defensive
        return False
    return True


def pinned_tcp_addresses() -> list[str]:
    """Pinned ``tcp://IP:Port`` strings in table order (for 绑定连接 dropdowns)."""
    return [item["address"] for item in load_pinned_tcp_connections()]


# --------------------------------------------------------------------------- 小部件

class IconBtn(QPushButton):
    """22x22 WS-1000 `IconBtn` (18x18 icon, tooltip only)."""

    def __init__(self, tooltip: str, icon_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("IconBtn")
        self.setToolTip(tooltip)
        self.setFixedSize(22, 22)
        self.setIconSize(QSize(18, 18))
        self.setIcon(load_ws_icon(icon_name, 18, chip=False))
        self.setFlat(True)


class _PaneTitle(QWidget):
    """Thin pane header bar (WS-1000 `StyledBar` + label)."""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("StyledBar")
        self.setFixedHeight(24)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 0, 6, 0)
        lay.setSpacing(4)
        label = QLabel(title, self)
        font = label.font()
        font.setBold(True)
        label.setFont(font)
        lay.addWidget(label)
        self._layout = lay

    def add_widget(self, widget: QWidget, stretch: int = 0) -> None:
        self._layout.addWidget(widget, stretch)


def _hint(text: str, parent: QWidget | None = None) -> QLabel:
    label = QLabel(text, parent)
    label.setWordWrap(True)
    label.setStyleSheet("color:#5b6470;")
    return label


class WsStepParamDialog(QDialog):
    """WS-1000 极简参数弹窗：``类型/档位`` 下拉 + 中文参数行 + 底部确定/取消。

    完全对用户隐藏内部英文函数名与参数键；``accept()`` 时写回
    ``FlowNodeSpec.module_id`` / ``params`` / ``name``（中文步骤名）。
    """

    def __init__(
        self,
        node: FlowNodeSpec,
        *,
        project: ProjectSpec | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.node = node
        self.project = project
        kind = kind_for_node(node)
        if kind is None:
            raise ValueError(f"无法识别的步骤类型: {node.module_id}")
        self.kind: WsStepKind = kind
        self.option_index = max(0, option_index_for(self.kind, node.params))

        self.setObjectName("WsStepParamDialogClass")
        self.setWindowTitle(self.kind.dialog_title)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowSystemMenuHint)
        self.setModal(True)
        self.setMinimumWidth(380)

        self.select_combo: QComboBox | None = None
        self.editors: dict[str, QWidget] = {}
        self._labels: dict[str, QLabel] = {}
        self._script_ids: list[str] = []

        self._build()
        self._sync_visibility()
        self.adjustSize()

    # ------------------------------------------------------------------ 构建
    @property
    def option(self) -> WsOption | None:
        if not self.kind.options:
            return None
        return self.kind.options[min(max(self.option_index, 0), len(self.kind.options) - 1)]

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(11, 11, 11, 11)
        root.setSpacing(6)

        form_host = QWidget(self)
        form = QFormLayout(form_host)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(6)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        if self.kind.select_label and self.kind.options:
            self.select_combo = QComboBox(form_host)
            for opt in self.kind.options:
                self.select_combo.addItem(opt.label)
            self.select_combo.setCurrentIndex(self.option_index)
            self.select_combo.currentIndexChanged.connect(self._on_option_changed)
            form.addRow(self.kind.select_label, self.select_combo)

        for fdef in self.kind.fields:
            label = QLabel(fdef.label, form_host)
            editor = self._make_editor(fdef, form_host)
            form.addRow(label, editor)
            self.editors[fdef.key] = editor
            self._labels[fdef.key] = label

        root.addWidget(form_host, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        btn_row.addStretch(1)
        self.btn_ok = QPushButton("确定", self)
        self.btn_ok.setDefault(True)
        self.btn_cancel = QPushButton("取消", self)
        self.btn_cancel.setAutoDefault(False)
        self.btn_ok.clicked.connect(self.accept)
        self.btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_ok)
        btn_row.addWidget(self.btn_cancel)
        root.addLayout(btn_row)

    def _make_editor(self, fdef: WsFieldDef, parent: QWidget) -> QWidget:
        value = self.node.params.get(fdef.key, "")
        if fdef.kind == "var":
            combo = QComboBox(parent)
            combo.setEditable(True)
            combo.addItem("")
            for prm in (self.project.parameters if self.project else []):
                combo.addItem(prm.name)
            combo.setCurrentText("" if value is None else str(value))
            return combo
        if fdef.kind == "script":
            combo = QComboBox(parent)
            combo.addItem("")
            self._script_ids = [""]
            for scr in (self.project.scripts if self.project else []):
                combo.addItem(scr.name)
                self._script_ids.append(scr.id)
            wanted = str(value or "")
            if wanted in self._script_ids:
                combo.setCurrentIndex(self._script_ids.index(wanted))
            return combo
        if fdef.kind == "int":
            spin = QSpinBox(parent)
            spin.setRange(-10**9, 10**9)
            if fdef.suffix:
                spin.setSuffix(f" {fdef.suffix}")
            try:
                spin.setValue(int(value))
            except Exception:
                spin.setValue(0)
            return spin
        if fdef.kind == "float":
            spin = QDoubleSpinBox(parent)
            spin.setRange(-1e9, 1e9)
            spin.setDecimals(3)
            if fdef.suffix:
                spin.setSuffix(f" {fdef.suffix}")
            try:
                spin.setValue(float(value))
            except Exception:
                spin.setValue(0.0)
            return spin
        edit = QLineEdit(parent)
        edit.setText("" if value is None else str(value))
        if fdef.kind == "float_optional":
            edit.setPlaceholderText("留空表示不使用")
            edit.setToolTip(f"{fdef.label}（{fdef.suffix}）" if fdef.suffix else fdef.label)
        return edit

    # ------------------------------------------------------------------ 交互
    def _on_option_changed(self, index: int) -> None:
        self.option_index = max(0, index)
        self._sync_visibility()

    def _visible_keys(self) -> set[str] | None:
        """Return visible field keys; ``None`` means “all fields” (kinds without a 类型/档位 combo)."""
        option = self.option
        if option is None:
            return None
        return set(option.fields)

    def _sync_visibility(self) -> None:
        visible_keys = self._visible_keys()
        for fdef in self.kind.fields:
            visible = visible_keys is None or fdef.key in visible_keys
            self._labels[fdef.key].setVisible(visible)
            self.editors[fdef.key].setVisible(visible)

    def _raw_text(self, fdef: WsFieldDef) -> str:
        editor = self.editors.get(fdef.key)
        if isinstance(editor, QComboBox):
            return editor.currentText().strip()
        if isinstance(editor, QLineEdit):
            return editor.text().strip()
        if isinstance(editor, (QSpinBox, QDoubleSpinBox)):
            return editor.cleanText().strip()
        return ""

    def _field_def(self, key: str) -> WsFieldDef:
        for fdef in self.kind.fields:
            if fdef.key == key:
                return fdef
        return WsFieldDef(key, key)

    def _editor_value(self, fdef: WsFieldDef) -> Any:
        editor = self.editors.get(fdef.key)
        if fdef.kind == "int" and isinstance(editor, QSpinBox):
            return int(editor.value())
        if fdef.kind == "float" and isinstance(editor, QDoubleSpinBox):
            return float(editor.value())
        if fdef.kind == "float_optional":
            text = self._raw_text(fdef)
            if not text:
                return ""
            try:
                return float(text)
            except ValueError:
                return text
        if fdef.kind == "script" and isinstance(editor, QComboBox):
            idx = editor.currentIndex()
            return self._script_ids[idx] if 0 <= idx < len(self._script_ids) else ""
        return self._raw_text(fdef)

    def _validate(self) -> bool:
        option = self.option
        if self.kind.exclusive_var_value and option is not None and option.operand:
            visible = self._visible_keys()
            if visible is None or {"variable", option.operand} <= visible:
                has_var = bool(self._raw_text(self._field_def("variable")))
                has_value = bool(self._raw_text(self._field_def(option.operand)))
                if has_var and has_value:
                    QMessageBox.warning(self, "参数校验", "变量和值不能同时都有值。")
                    return False
        if "script_id" in self.editors:
            if not str(self._editor_value(self._field_def("script_id")) or ""):
                QMessageBox.information(self, "参数校验", "请先选择 Python 脚本。")
                return False
        return True

    def apply(self) -> None:
        """Write the dialog state back into ``self.node`` (Chinese name + hidden params)."""
        option = self.option
        params: dict[str, Any] = {}
        if option is not None:
            params.update(dict(option.params))
            if self.kind.select_field:
                params[self.kind.select_field] = option.value

        visible_keys = self._visible_keys()
        for fdef in self.kind.fields:
            if visible_keys is not None and fdef.key not in visible_keys:
                continue
            value = self._editor_value(fdef)
            if value is None or value == "":
                continue
            params[fdef.key] = value

        # “变量”优先于常量值：写入 `${变量名}`，由 Runner 在运行时解析。
        variable = str(params.get("variable") or "").strip()
        if option is not None and option.operand and variable and not params.get(option.operand):
            params[option.operand] = "${" + variable + "}"

        # “存入变量”映射到 Runner 的 `_output_to_vars`（输出键 -> 变量名）。
        if option is not None and option.into_output:
            destination = str(params.get("into_var") or variable or "").strip()
            if destination:
                params["_output_to_vars"] = {option.into_output: destination}

        preserved_resource = self.node.params.get("resource_id")
        if preserved_resource:
            params["resource_id"] = preserved_resource

        self.node.params = params
        self.node.module_id = option.module_id if option is not None and option.module_id else self.kind.module_id
        self.node.name = step_display_name(self.kind, option)

    def accept(self) -> None:  # noqa: D102 - Qt slot
        if not self._validate():
            return
        self.apply()
        super().accept()


# --------------------------------------------------------------------------- 子页：基础配置

class BasicCfgPage(QWidget):
    """`CommonCfgWidget`: 工程名 + 描述。"""

    modified = Signal()

    def __init__(self, project: ProjectSpec | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project = project
        self._syncing = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        title = QLabel("基础配置", self)
        f = title.font()
        f.setBold(True)
        title.setFont(f)
        lay.addWidget(title)

        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.name_edit = QLineEdit(self)
        self.desc_edit = QPlainTextEdit(self)
        self.desc_edit.setFixedHeight(120)
        form.addRow("工程名", self.name_edit)
        form.addRow("描述", self.desc_edit)
        lay.addLayout(form)
        lay.addWidget(_hint("工程名与描述写入工程清单 project.json，保存后对 Runner 生效。", self))
        lay.addStretch(1)

        self.name_edit.editingFinished.connect(self._apply)
        self.desc_edit.textChanged.connect(self._apply)

    def set_project(self, project: ProjectSpec | None) -> None:
        self._project = project
        self._syncing = True
        if project is not None:
            self.name_edit.setText(project.name)
            self.desc_edit.setPlainText(project.description)
        else:
            self.name_edit.clear()
            self.desc_edit.clear()
        self._syncing = False

    def _apply(self) -> None:
        if self._syncing or self._project is None:
            return
        name = self.name_edit.text().strip() or "未命名工程"
        desc = self.desc_edit.toPlainText()
        if name == self._project.name and desc == self._project.description:
            return
        self._project.name = name
        self._project.description = desc
        self.modified.emit()


# --------------------------------------------------------------------------- 子页：通信配置

class CommCfgPage(QWidget):
    """`CommCfgWidget`: 解决方案级本机硬件池（串口 / VISA / 本机工位三类分页）。

    本机连接只保存在 ``QSettings("IR Test Platform", "local")``，不写入工程文件；
    工程侧“资源管理”仅引用这里的连接串。
    """

    modified = Signal()
    station_config_changed = Signal(object)  # Path | None

    SERIAL_TAB = "serial"
    VISA_TAB = "visa"
    TCP_TAB = "tcp"

    def __init__(self, project: ProjectSpec | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project = project
        self._project_dir: Path | None = None
        self._station_path: Path | None = None
        self._selected_station: Path | None = None
        self._pinned: dict[str, list[str]] = {self.SERIAL_TAB: [], self.VISA_TAB: []}
        self._tcp_pinned: list[dict[str, str]] = []
        self._tcp_status: dict[str, tuple[str, str]] = {}
        self._syncing = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        title = QLabel("通信配置", self)
        f = title.font()
        f.setBold(True)
        title.setFont(f)
        lay.addWidget(title)
        lay.addWidget(
            _hint(
                "通信配置是解决方案级的本机硬件池：串口与 VISA 地址只保存在本机 "
                "QSettings(\"IR Test Platform\", \"local\")，不写入工程文件；"
                "工程“资源管理”只引用这里的连接串。",
                self,
            )
        )

        top = QHBoxLayout()
        top.setSpacing(6)
        self.btn_refresh = QPushButton("刷新本机枚举", self)
        self.btn_refresh.setToolTip("重新枚举本机 COM 口、VISA 地址与本机工位")
        top.addWidget(self.btn_refresh)
        top.addStretch(1)
        lay.addLayout(top)

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("CommCfgTabs")
        self.connection_tables: dict[str, QTableWidget] = {}
        self.connection_combos: dict[str, QComboBox] = {}

        self.tabs.addTab(
            self._build_connection_tab(
                self.SERIAL_TAB,
                "COM 口：可从本机枚举中选择，也可直接输入自定义连接串（如 COM9）。",
            ),
            "串口设备（COM）",
        )
        self.tabs.addTab(
            self._build_connection_tab(
                self.VISA_TAB,
                "VISA 资源：未安装 pyvisa 时仅显示已固定的自定义连接串。",
            ),
            "VISA 仪器",
        )
        self.tabs.addTab(self._build_workbench_tab(), "本机工位（Workbench）")
        self.tabs.addTab(self._build_tcp_tab(), "TCP / 网口设备")
        lay.addWidget(self.tabs, 1)

        lay.addWidget(
            _hint("固定连接写入本机 QSettings；换机或未插入设备时只影响本机可用性，不阻断工程编辑与运行。", self)
        )

        self.btn_refresh.clicked.connect(self.refresh)
        self.reload_pinned()
        self.refresh()

    # ------------------------------------------------------------------ 构建
    def _build_connection_tab(self, kind: str, hint: str) -> QWidget:
        host = QWidget(self)
        vl = QVBoxLayout(host)
        vl.setContentsMargins(8, 8, 8, 8)
        vl.setSpacing(6)
        vl.addWidget(_hint(hint, host))

        table = QTableWidget(0, 3, host)
        table.setObjectName("CommConnectionTable")
        table.setHorizontalHeaderLabels(["连接", "说明", "来源"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        vl.addWidget(table, 1)
        self.connection_tables[kind] = table

        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(QLabel("连接串", host))
        combo = QComboBox(host)
        combo.setObjectName("CommConnectionCombo")
        combo.setEditable(True)
        combo.setMinimumWidth(240)
        combo.setToolTip("可从本机枚举中选择，也可直接输入自定义连接串")
        row.addWidget(combo, 1)
        btn_pin = QPushButton("固定连接", host)
        btn_pin.setToolTip("把当前连接串固定到本机 QSettings，下次启动仍可用")
        btn_unpin = QPushButton("取消固定", host)
        btn_unpin.setToolTip("从本机 QSettings 移除当前连接串")
        row.addWidget(btn_pin)
        row.addWidget(btn_unpin)
        vl.addLayout(row)
        self.connection_combos[kind] = combo
        btn_pin.clicked.connect(lambda _checked=False, k=kind: self.pin_connection(k))
        btn_unpin.clicked.connect(lambda _checked=False, k=kind: self.unpin_connection(k))
        return host

    def _build_workbench_tab(self) -> QWidget:
        host = QWidget(self)
        vl = QVBoxLayout(host)
        vl.setContentsMargins(8, 8, 8, 8)
        vl.setSpacing(6)
        vl.addWidget(
            _hint(
                "Designer 与 Runner 共用本机工位。先配置设备，再核对供电用途和采集源。",
                host,
            )
        )

        row = QHBoxLayout()
        row.setSpacing(6)
        self.btn_import = QPushButton("重新读取工位", host)
        self.btn_import.setToolTip("导入自动发现（或手动选择）的本机工位配置文件")
        self.btn_pick = QPushButton("选择文件…", host)
        self.btn_station = QPushButton("工位配置…", host)
        self.btn_station.clicked.connect(self.open_station_config)
        row.addWidget(self.btn_station)
        row.addWidget(self.btn_import)
        row.addWidget(self.btn_pick)
        row.addStretch(1)
        vl.addLayout(row)

        self.path_label = QLabel("station.local.json：未找到", host)
        self.path_label.setWordWrap(True)
        vl.addWidget(self.path_label)

        self.report_box = QPlainTextEdit(host)
        self.report_box.setReadOnly(True)
        self.report_box.setStyleSheet("QPlainTextEdit { padding: 10px; font-size: 14px; }")
        vl.addWidget(self.report_box, 1)

        self.btn_import.clicked.connect(lambda: self.import_station_config())
        self.btn_pick.clicked.connect(self._pick_station_config)
        return host

    @staticmethod
    def _tcp_ip_hint_text() -> str:
        """One subtle line listing the PC's own IPv4 addresses (subnet sanity check)."""
        addresses = list_local_ipv4_addresses()
        if not addresses:
            return "本机网卡 IP：未检测到（TCP 黑体请确认与本机同网段）"
        shown = "、".join(addresses[:4])
        return f"本机网卡 IP：{shown}（TCP 黑体请确认与本机同网段）"

    def _build_tcp_tab(self) -> QWidget:
        host = QWidget(self)
        vl = QVBoxLayout(host)
        vl.setContentsMargins(8, 8, 8, 8)
        vl.setSpacing(6)

        self.tcp_ip_hint = _hint(self._tcp_ip_hint_text(), host)
        self.tcp_ip_hint.setObjectName("TcpLocalIpHint")
        vl.addWidget(self.tcp_ip_hint)

        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(QLabel("设备备注", host))
        self.tcp_label_edit = QLineEdit(host)
        self.tcp_label_edit.setObjectName("TcpLabelEdit")
        self.tcp_label_edit.setPlaceholderText("主黑体 DCN1000")
        self.tcp_label_edit.setMaximumWidth(180)
        row.addWidget(self.tcp_label_edit)
        row.addWidget(QLabel("IP 地址", host))
        self.tcp_host_edit = QLineEdit(host)
        self.tcp_host_edit.setObjectName("TcpHostEdit")
        self.tcp_host_edit.setPlaceholderText("192.168.1.100")
        self.tcp_host_edit.setMaximumWidth(160)
        row.addWidget(self.tcp_host_edit)
        row.addWidget(QLabel("端口", host))
        self.tcp_port_spin = QSpinBox(host)
        self.tcp_port_spin.setObjectName("TcpPortSpin")
        self.tcp_port_spin.setRange(1, 65535)
        self.tcp_port_spin.setValue(TCP_DEFAULT_PORT)
        row.addWidget(self.tcp_port_spin)
        self.btn_tcp_add = QPushButton("添加并固定", host)
        self.btn_tcp_add.setToolTip("把 TCP 黑体 / 网口仪器固定到本机 QSettings，资源管理立即可绑定")
        self.btn_tcp_remove = QPushButton("删除选中", host)
        self.btn_tcp_remove.setToolTip("从本机 QSettings 移除选中的 TCP 地址")
        self.btn_tcp_test = QPushButton("测试全部连通性", host)
        self.btn_tcp_test.setToolTip("逐个尝试 TCP 连接（只作提示，不阻断编辑与运行）")
        row.addWidget(self.btn_tcp_add)
        row.addWidget(self.btn_tcp_remove)
        row.addWidget(self.btn_tcp_test)
        row.addStretch(1)
        vl.addLayout(row)

        table = QTableWidget(0, 3, host)
        table.setObjectName("TcpConnectionTable")
        table.setHorizontalHeaderLabels(["设备备注", "TCP 地址 (tcp://IP:Port)", "连通状态"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        vl.addWidget(table, 1)
        self.tcp_table = table
        self.connection_tables[self.TCP_TAB] = table

        self.btn_tcp_add.clicked.connect(lambda: self.add_tcp_connection())
        self.btn_tcp_remove.clicked.connect(lambda: self.remove_tcp_connection())
        self.btn_tcp_test.clicked.connect(lambda: self.test_tcp_connections())
        return host

    # ------------------------------------------------------------------ API
    @property
    def station_path(self) -> Path | None:
        return self._station_path

    def set_project(self, project: ProjectSpec | None) -> None:
        self._project = project

    def set_project_dir(self, project_dir: Path | str | None) -> None:
        self._project_dir = Path(project_dir) if project_dir else None
        self._resolve_station_path()
        self._refresh_workbench()

    def reload_pinned(self) -> list[str]:
        """Reload pinned connection strings from ``QSettings``."""
        self._pinned[self.SERIAL_TAB] = load_pinned_connections(self.SERIAL_TAB)
        self._pinned[self.VISA_TAB] = load_pinned_connections(self.VISA_TAB)
        self._tcp_pinned = load_pinned_tcp_connections()
        return (
            self._pinned[self.SERIAL_TAB]
            + self._pinned[self.VISA_TAB]
            + [item["address"] for item in self._tcp_pinned]
        )

    def connection_options(self) -> list[str]:
        """All bindable connection strings for the project resource bindings."""
        connections = collect_local_connections(station_path=self._station_path, project_dir=self._project_dir)
        extra = self._pinned[self.SERIAL_TAB] + self._pinned[self.VISA_TAB] + self.tcp_addresses()
        return local_connection_options(connections, *extra)

    def available_connections(self) -> list[str]:
        """Bindable connection strings (COM / VISA / 工位 / 已固定 ``tcp://IP:Port``)."""
        return self.connection_options()

    # ------------------------------------------------------------------ TCP / 网口设备
    def tcp_pinned_connections(self) -> list[dict[str, str]]:
        """Fixed TCP endpoints in table order (``[{"label", "address"}, ...]``)."""
        return [dict(item) for item in self._tcp_pinned]

    def tcp_addresses(self) -> list[str]:
        """Pinned ``tcp://IP:Port`` strings offered to 资源管理's 绑定连接 dropdown."""
        return [item["address"] for item in self._tcp_pinned]

    def add_tcp_connection(
        self,
        label: str | None = None,
        host: str | None = None,
        port: int | None = None,
    ) -> bool:
        """Pin one TCP endpoint (defaults read the form fields); never raises."""
        label_text = (self.tcp_label_edit.text() if label is None else str(label)).strip()
        host_text = (self.tcp_host_edit.text() if host is None else str(host)).strip()
        try:
            port_value = int(self.tcp_port_spin.value() if port is None else port)
        except Exception:
            return False
        parsed = parse_tcp_address(format_tcp_address(host_text, port_value))
        if parsed is None:
            return False
        address = format_tcp_address(*parsed)
        entry = {"label": label_text, "address": address}
        for index, item in enumerate(self._tcp_pinned):
            if str(item.get("address") or "").lower() == address.lower():
                self._tcp_pinned[index] = entry
                break
        else:
            self._tcp_pinned.append(entry)
        save_pinned_tcp_connections(self._tcp_pinned)
        self._refresh_tcp_table()
        self.modified.emit()
        return True

    def remove_tcp_connection(self, index: int | None = None) -> bool:
        """Remove one pinned TCP endpoint (selected table row by default)."""
        target = self.tcp_table.currentRow() if index is None else int(index)
        if target is None or not 0 <= target < len(self._tcp_pinned):
            return False
        removed = self._tcp_pinned.pop(target)
        self._tcp_status.pop(str(removed.get("address") or "").lower(), None)
        save_pinned_tcp_connections(self._tcp_pinned)
        self._refresh_tcp_table()
        self.modified.emit()
        return True

    def test_tcp_connections(self) -> list[tuple[str, str]]:
        """Probe every pinned endpoint; returns ``[(address, state), ...]`` (advisory only)."""
        results: list[tuple[str, str]] = []
        for entry in self._tcp_pinned:
            address = str(entry.get("address") or "").strip()
            parsed = parse_tcp_address(address)
            if parsed is None:
                continue
            reachable, detail = probe_tcp_endpoint(parsed[0], parsed[1])
            state = CONNECTION_ONLINE if reachable else CONNECTION_MISSING
            label = detail if reachable else f"未检测到（{TCP_UNREACHABLE_DETAIL}）"
            self._tcp_status[address.lower()] = (state, label)
            results.append((address, state))
        self._refresh_tcp_table()
        return results

    def _refresh_tcp_table(self) -> None:
        table = getattr(self, "tcp_table", None)
        if table is None:
            return
        table.setRowCount(0)
        for entry in self._tcp_pinned:
            address = str(entry.get("address") or "").strip()
            row = table.rowCount()
            table.insertRow(row)
            label_item = QTableWidgetItem(str(entry.get("label") or "（未备注）"))
            label_item.setFlags(label_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(row, 0, label_item)
            address_item = QTableWidgetItem(address)
            address_item.setFlags(address_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(row, 1, address_item)
            state, label = self._tcp_status.get(
                address.lower(),
                (CONNECTION_UNCHECKED, CONNECTION_STATE_LABELS[CONNECTION_UNCHECKED]),
            )
            status_item = QTableWidgetItem(label)
            status_item.setFlags(status_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            status_item.setForeground(QBrush(QColor(CONNECTION_STATE_COLORS.get(state, "#5b6470"))))
            status_item.setToolTip("点击「测试全部连通性」尝试 TCP 连接；状态只作提示，不阻断编辑与运行。")
            table.setItem(row, 2, status_item)

    def _resolve_station_path(self) -> Path | None:
        found = self._selected_station or discover_station_config(self._project_dir)
        self._station_path = found
        self.path_label.setText(
            f"station.local.json：{found}" if found else "station.local.json：未找到（可手动选择文件）"
        )
        self.station_config_changed.emit(found)
        return found

    def refresh(self) -> None:
        """Re-enumerate COM / VISA and re-read the discoverable station profile."""
        ports = enumerate_serial_ports()
        visa = enumerate_visa_resources()
        self._fill_connection_table(
            self.SERIAL_TAB,
            [(device, desc or "（无描述）", "本机枚举") for device, desc in ports],
            self._pinned[self.SERIAL_TAB],
        )
        self._fill_connection_table(
            self.VISA_TAB,
            [(resource, "VISA 资源", "本机枚举") for resource in visa],
            self._pinned[self.VISA_TAB],
        )
        self._fill_connection_combo(
            self.SERIAL_TAB,
            [device for device, _desc in ports] + self._pinned[self.SERIAL_TAB],
        )
        self._fill_connection_combo(
            self.VISA_TAB,
            list(visa) + self._pinned[self.VISA_TAB],
        )
        self._refresh_tcp_table()
        self._resolve_station_path()
        self._refresh_workbench()

    def _fill_connection_table(
        self,
        kind: str,
        rows: Sequence[tuple[str, str, str]],
        pinned: Sequence[str],
    ) -> None:
        table = self.connection_tables.get(kind)
        if table is None:
            return
        seen: set[str] = set()
        table.setRowCount(0)

        def add(value: str, description: str, source: str) -> None:
            key = value.strip().lower()
            if not key or key in seen:
                return
            seen.add(key)
            row = table.rowCount()
            table.insertRow(row)
            table.setItem(row, 0, QTableWidgetItem(value))
            table.setItem(row, 1, QTableWidgetItem(description))
            table.setItem(row, 2, QTableWidgetItem(source))

        for value, description, source in rows:
            add(value, description, source)
        for value in pinned:
            add(str(value).strip(), "手工固定（本机 QSettings）", "已固定")

    def _fill_connection_combo(self, kind: str, values: Sequence[str]) -> None:
        combo = self.connection_combos.get(kind)
        if combo is None:
            return
        current = combo.currentText().strip()
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("")
        seen: set[str] = set()
        for value in values:
            text = str(value).strip()
            if not text or text.lower() in seen:
                continue
            seen.add(text.lower())
            combo.addItem(text)
        if current and combo.findText(current) < 0:
            combo.addItem(current)
        combo.setCurrentText(current)
        combo.blockSignals(False)

    def pin_connection(self, kind: str = SERIAL_TAB) -> bool:
        """Pin the current connection string into ``QSettings``."""
        combo = self.connection_combos.get(kind)
        if combo is None:
            return False
        value = combo.currentText().strip()
        if not value:
            return False
        values = list(self._pinned.get(kind, []))
        if value not in values:
            values.append(value)
        self._pinned[kind] = values
        save_pinned_connections(kind, values)
        self.refresh()
        self.modified.emit()
        return True

    def unpin_connection(self, kind: str = SERIAL_TAB) -> bool:
        """Remove the current connection string from ``QSettings``."""
        combo = self.connection_combos.get(kind)
        if combo is None:
            return False
        value = combo.currentText().strip()
        current_values = list(self._pinned.get(kind, []))
        values = [item for item in current_values if item != value]
        removed = len(values) != len(current_values)
        self._pinned[kind] = values
        if removed:
            save_pinned_connections(kind, values)
            self.refresh()
            self.modified.emit()
        return removed

    def _refresh_workbench(self) -> None:
        box = getattr(self, "report_box", None)
        if box is None:
            return
        lines: list[str] = []
        found = self._station_path
        if found is None:
            lines.append("station.local.json：未自动发现（已在工程目录向上 3 级查找，可手动选择文件）")
        else:
            try:
                data = load_station_config(found)
            except Exception as exc:
                lines.append(f"station.local.json 读取失败：{exc}")
            else:
                lines.append(f"station.local.json：{found}")
                lines.extend(describe_station_config(data))
                lines.append("")
                lines.append(f"“绑定连接”的工位项写作：{WORKBENCH_CONNECTION_PREFIX}<设备或角色名>")
        box.setPlainText("\n".join(lines))

    def open_station_config(self) -> None:
        """Edit the local profile without creating a hardware session."""
        from ir_test_runner.direct_hardware import load_station_document, station_snapshot
        from ir_test_runner.station_config_dialog import StationConfigDialog

        path = self._station_path
        try:
            document = load_station_document(path) if path else {}
            snapshot = station_snapshot(document, path)
        except (OSError, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "工位配置读取失败", str(exc))
            return
        dialog = StationConfigDialog(
            snapshot, station_document=document, station_path=path,
            session_available=False, parent=self,
        )
        try:
            if dialog.exec() and dialog.saved_path:
                self.import_station_config(dialog.saved_path)
        finally:
            dialog.deleteLater()

    def _pick_station_config(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择本机工位配置",
            str(self._project_dir or Path.cwd()),
            "工位配置 (station.local.json station.json *.json)",
        )
        if path:
            self.import_station_config(Path(path))

    def import_station_config(self, path: Path | str | None = None) -> bool:
        target = Path(path) if path else (self._station_path or discover_station_config(self._project_dir))
        if target is None:
            QMessageBox.information(
                self,
                "未找到 station.local.json",
                "未自动发现本机工位配置文件，请使用“选择文件…”手动指定。",
            )
            return False
        try:
            data = load_station_config(target)
        except Exception as exc:
            QMessageBox.warning(self, "导入失败", f"无法读取本机工位配置：\n{target}\n\n原因：{exc}")
            return False
        self._station_path = target.resolve()
        self._selected_station = self._station_path
        self.path_label.setText(f"station.local.json：{self._station_path}")
        lines = [f"已导入：{self._station_path}", ""] + describe_station_config(data)
        self.report_box.setPlainText("\n".join(lines))
        self.station_config_changed.emit(self._station_path)
        return True


# --------------------------------------------------------------------------- 子页：流程管理

class ProcessCfgPage(QWidget):
    """`ProcessCfgWidget`: 流程列表（名称 / 类型 / 步骤数）+ 添加/删除/重命名。"""

    modified = Signal()
    save_requested = Signal()
    edit_flow_tree_requested = Signal()

    def __init__(self, project: ProjectSpec | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project = project

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        title = QLabel("流程管理", self)
        f = title.font()
        f.setBold(True)
        title.setFont(f)
        lay.addWidget(title)
        lay.addWidget(_hint("流程列表保存于工程清单；双击行可重命名。", self))

        self.table = QTableWidget(0, 3, self)
        self.table.setHorizontalHeaderLabels(["名称", "类型", "步骤数"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        lay.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.btn_add = QPushButton("添加", self)
        self.btn_delete = QPushButton("删除", self)
        self.btn_rename = QPushButton("重命名", self)
        self.btn_tree = QPushButton("编排步骤", self)
        self.btn_save = QPushButton("保存", self)
        for btn in (self.btn_add, self.btn_delete, self.btn_rename, self.btn_tree):
            btn_row.addWidget(btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_save)
        lay.addLayout(btn_row)

        self.btn_add.clicked.connect(self.add_flow)
        self.btn_delete.clicked.connect(self.delete_flow)
        self.btn_rename.clicked.connect(self.rename_flow)
        self.btn_tree.clicked.connect(self.edit_flow_tree_requested.emit)
        self.btn_save.clicked.connect(self.save_requested.emit)
        self.table.doubleClicked.connect(lambda *_: self.rename_flow())

    # ------------------------------------------------------------------ API
    def set_project(self, project: ProjectSpec | None) -> None:
        self._project = project
        self.rebuild()

    def rebuild(self) -> None:
        self.table.setRowCount(0)
        project = self._project
        if project is None:
            return
        rows: list[tuple[str, str, str, int]] = []
        rows.extend(("flow", f.id, f.name, len(f.nodes)) for f in project.flows)
        rows.extend(("subflow", sf.id, sf.name, len(sf.nodes)) for sf in project.subflows)
        for kind, ident, name, count in rows:
            row = self.table.rowCount()
            self.table.insertRow(row)
            item = QTableWidgetItem(name)
            item.setData(Qt.ItemDataRole.UserRole, (kind, ident))
            self.table.setItem(row, 0, item)
            self.table.setItem(row, 1, QTableWidgetItem("主流程" if kind == "flow" else "子流程"))
            self.table.setItem(row, 2, QTableWidgetItem(str(count)))

    def _current(self) -> tuple[str, str] | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        return (str(data[0]), str(data[1])) if data else None

    def _spec(self, kind: str, ident: str) -> FlowSpec | None:
        if self._project is None:
            return None
        pool = self._project.flows if kind == "flow" else self._project.subflows
        return next((f for f in pool if f.id == ident), None)

    def add_flow(self) -> None:
        if self._project is None:
            return
        name, ok = QInputDialog.getText(self, "新建流程", "流程名称:", text=f"流程 {len(self._project.flows) + 1}")
        if not ok or not name.strip():
            return
        self._project.flows.append(FlowSpec(id=new_id("flow"), name=name.strip()))
        self.rebuild()
        self.modified.emit()

    def delete_flow(self) -> None:
        current = self._current()
        if current is None or self._project is None:
            return
        kind, ident = current
        if kind == "flow" and len(self._project.flows) <= 1:
            QMessageBox.information(self, "提示", "至少存在一个流程。")
            return
        refs = find_references(self._project, kind, ident)
        if refs:
            QMessageBox.warning(self, "无法删除", "该对象仍被以下位置引用:\n" + "\n".join(r[2] for r in refs))
            return
        if kind == "flow":
            self._project.flows = [f for f in self._project.flows if f.id != ident]
        else:
            self._project.subflows = [sf for sf in self._project.subflows if sf.id != ident]
        self.rebuild()
        self.modified.emit()

    def rename_flow(self) -> None:
        current = self._current()
        if current is None:
            return
        kind, ident = current
        flow = self._spec(*current)
        if flow is None:
            return
        name, ok = QInputDialog.getText(self, "重命名流程", "流程名称:", text=flow.name)
        if not ok or not name.strip() or name.strip() == flow.name:
            return
        flow.name = name.strip()
        self.rebuild()
        self.modified.emit()


# --------------------------------------------------------------------------- 子页：变量管理

class VariablePage(QWidget):
    """`TagManagementWidget`: 4 列中文变量表（名称/类型/初始值/单位），隐藏 ID 自动生成。"""

    modified = Signal()
    save_requested = Signal()

    def __init__(self, project: ProjectSpec | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project = project
        self._syncing = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        title = QLabel("变量管理", self)
        f = title.font()
        f.setBold(True)
        title.setFont(f)
        lay.addWidget(title)
        lay.addWidget(_hint("变量用于流程参数与界面绑定；内部 ID 自动生成，不对外展示。", self))

        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(["名称", "类型", "初始值", "单位"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        lay.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.btn_add = QPushButton("添加变量", self)
        self.btn_delete = QPushButton("删除变量", self)
        self.btn_save = QPushButton("保存", self)
        btn_row.addWidget(self.btn_add)
        btn_row.addWidget(self.btn_delete)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_save)
        lay.addLayout(btn_row)

        self.btn_add.clicked.connect(self.add_variable)
        self.btn_delete.clicked.connect(self.delete_variable)
        self.btn_save.clicked.connect(self.save_requested.emit)
        self.table.itemChanged.connect(self._on_item_changed)

    # ------------------------------------------------------------------ API
    def set_project(self, project: ProjectSpec | None) -> None:
        self._project = project
        self.rebuild()

    def rebuild(self) -> None:
        self._syncing = True
        self.table.setRowCount(0)
        project = self._project
        if project is not None:
            for prm in project.parameters:
                row = self.table.rowCount()
                self.table.insertRow(row)
                name_item = QTableWidgetItem(prm.name)
                name_item.setData(Qt.ItemDataRole.UserRole, prm.id)
                self.table.setItem(row, 0, name_item)
                combo = QComboBox(self.table)
                combo.addItems([cn for _key, cn in PARAM_TYPE_LABELS])
                combo.setCurrentText(PARAM_TYPE_TO_CN.get(prm.type, "字符串"))
                combo.currentTextChanged.connect(lambda text, r=row: self._on_type_changed(r, text))
                self.table.setCellWidget(row, 1, combo)
                self.table.setItem(row, 2, QTableWidgetItem(_format_default(prm.default)))
                self.table.setItem(row, 3, QTableWidgetItem(prm.unit))
        self._syncing = False

    def _spec_at(self, row: int) -> ParamSpec | None:
        item = self.table.item(row, 0)
        if item is None or self._project is None:
            return None
        ident = item.data(Qt.ItemDataRole.UserRole)
        return next((p for p in self._project.parameters if p.id == ident), None)

    def add_variable(self) -> None:
        if self._project is None:
            return
        prm = ParamSpec(id=new_id("tag"), name=f"变量{len(self._project.parameters) + 1}", type="float", default=0.0)
        self._project.parameters.append(prm)
        self.rebuild()
        self.modified.emit()

    def delete_variable(self) -> None:
        row = self.table.currentRow()
        spec = self._spec_at(row) if row >= 0 else None
        if spec is None or self._project is None:
            return
        self._project.parameters = [p for p in self._project.parameters if p.id != spec.id]
        self.rebuild()
        self.modified.emit()

    def _on_type_changed(self, row: int, text: str) -> None:
        if self._syncing:
            return
        spec = self._spec_at(row)
        if spec is None:
            return
        spec.type = PARAM_CN_TO_TYPE.get(text, "str")
        self.modified.emit()

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._syncing:
            return
        spec = self._spec_at(item.row())
        if spec is None:
            return
        if item.column() == 0:
            spec.name = item.text().strip() or spec.name
        elif item.column() == 2:
            spec.default = _parse_default(item.text())
        elif item.column() == 3:
            spec.unit = item.text().strip()
        self.modified.emit()


# --------------------------------------------------------------------------- 子页：资源管理

class ResourcePage(QWidget):
    """`ProcessResCfgWidget`: 仪器名称 / 类别 / 绑定连接 / 连接状态 四列表。

    ``绑定连接`` 从本机硬件池（COM / VISA / 工位）取值，写入
    ``ResourceSpec.params["address"]``（不改 ``core/project.py``）；
    「检查连接」只做本机校验提示，绝不阻断编辑、保存或运行。
    """

    modified = Signal()
    save_requested = Signal()

    TABLE_HEADERS: tuple[str, ...] = (
        "仪器名称",
        "类别",
        "绑定连接（串口/VISA/采集卡）",
        "连接状态",
    )

    def __init__(self, project: ProjectSpec | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project = project
        self._syncing = False
        self._project_dir: Path | None = None
        self._station_path: Path | None = None
        self._connections = LocalConnections()
        self._address_options: list[str] = []
        self._options_loaded = False
        self._status_by_resource: dict[str, str] = {}
        self._message_by_resource: dict[str, str] = {}
        self._tcp_option_snapshot: list[str] = []
        self.last_check_results: list[tuple[str, str]] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        title = QLabel("资源管理", self)
        f = title.font()
        f.setBold(True)
        title.setFont(f)
        lay.addWidget(title)
        lay.addWidget(
            _hint(
                "逻辑仪器只声明角色与类别；「绑定连接」从通信配置的本机硬件池"
                "（串口 / VISA / 工位采集卡）中选择。本机没有对应设备时只在状态列提示，"
                "不影响编辑与运行。",
                self,
            )
        )

        self.table = QTableWidget(0, 4, self)
        self.table.setObjectName("ResourceTable")
        self.table.setHorizontalHeaderLabels(list(self.TABLE_HEADERS))
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        lay.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.btn_add = QPushButton("添加仪器", self)
        self.btn_delete = QPushButton("删除仪器", self)
        self.btn_auto_match = QPushButton("自动匹配本机资源", self)
        self.btn_auto_match.setToolTip(
            "按类别为未绑定的逻辑仪器填入本机工位/VISA/COM 候选（不覆盖已绑定项，绝不上电）"
        )
        self.btn_check = QPushButton("检查连接", self)
        self.btn_check.setToolTip(
            "对照本机 COM / VISA / 工位枚举标记连接状态（只提示，不阻断编辑或运行）"
        )
        self.btn_save = QPushButton("保存", self)
        btn_row.addWidget(self.btn_add)
        btn_row.addWidget(self.btn_delete)
        btn_row.addWidget(self.btn_auto_match)
        btn_row.addWidget(self.btn_check)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_save)
        lay.addLayout(btn_row)

        self.btn_add.clicked.connect(self.add_resource)
        self.btn_delete.clicked.connect(self.delete_resource)
        self.btn_auto_match.clicked.connect(self.auto_match_resources)
        self.btn_check.clicked.connect(self.check_connections)
        self.btn_save.clicked.connect(self.save_requested.emit)
        self.table.itemChanged.connect(self._on_item_changed)

    # ------------------------------------------------------------------ API
    def set_project(self, project: ProjectSpec | None) -> None:
        self._project = project
        if project is not None:
            # 保证默认 6 类中文逻辑仪器齐备（已有的自定义资源全部保留）。
            present = {res.kind for res in project.resources}
            for name, kind in DEFAULT_RESOURCES:
                if kind not in present:
                    project.resources.append(ResourceSpec(id=new_id("res"), name=name, kind=kind))
                    present.add(kind)
        self.rebuild()

    def set_project_dir(self, project_dir: Path | str | None) -> None:
        self._project_dir = Path(project_dir) if project_dir else None
        self._station_path = None

    def set_station_path(self, station_path: Path | str | None) -> None:
        self._station_path = Path(station_path) if station_path else None

    def showEvent(self, event: Any) -> None:  # noqa: D102 - Qt override
        super().showEvent(event)
        tcp_now = pinned_tcp_addresses()
        if not self._options_loaded or tcp_now != self._tcp_option_snapshot:
            # 刚从「通信配置」新固定的 tcp://IP:Port 立刻出现在绑定连接下拉里。
            self.refresh_address_options()

    @staticmethod
    def resource_address(resource: ResourceSpec | None) -> str:
        """Read the bound connection string from ``ResourceSpec.params["address"]``."""
        if resource is None:
            return ""
        params = resource.params if isinstance(resource.params, dict) else {}
        return str(params.get("address") or "").strip()

    def rebuild(self) -> None:
        if not self._options_loaded:
            # 首次建表时采集一次本机硬件池（COM / VISA / 工位）作为绑定连接候选项。
            self.refresh_address_options()
        self._syncing = True
        self.table.setRowCount(0)
        project = self._project
        if project is not None:
            for res in project.resources:
                row = self.table.rowCount()
                self.table.insertRow(row)

                name_item = QTableWidgetItem(res.name)
                name_item.setData(Qt.ItemDataRole.UserRole, res.id)
                self.table.setItem(row, 0, name_item)

                kind_combo = QComboBox(self.table)
                kind_combo.addItems([cn for _kind, cn in RESOURCE_KIND_LABELS])
                kind_combo.setCurrentText(RESOURCE_KIND_TO_CN.get(res.kind, "串口设备"))
                kind_combo.currentTextChanged.connect(lambda text, r=row: self._on_kind_changed(r, text))
                self.table.setCellWidget(row, 1, kind_combo)

                address = self.resource_address(res)
                combo = QComboBox(self.table)
                combo.setObjectName("resourceAddressCombo")
                combo.setEditable(True)
                combo.setToolTip("从本机 COM / VISA / 工位连接中选择，或直接输入自定义连接串")
                self._fill_address_combo(combo, address)
                combo.currentTextChanged.connect(lambda text, r=row: self._on_address_changed(r, text))
                self.table.setCellWidget(row, 2, combo)

                self.table.setItem(row, 3, self._status_item(res.id, address))
        self._syncing = False

    def _spec_at(self, row: int) -> ResourceSpec | None:
        item = self.table.item(row, 0)
        if item is None or self._project is None:
            return None
        ident = item.data(Qt.ItemDataRole.UserRole)
        return next((r for r in self._project.resources if r.id == ident), None)

    # ------------------------------------------------------------------ 绑定连接
    def _fill_address_combo(self, combo: QComboBox, current: str) -> None:
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("")
        for option in self._address_options:
            combo.addItem(option)
        text = (current or "").strip()
        if text and combo.findText(text) < 0:
            combo.addItem(text)
        combo.setCurrentText(text)
        combo.blockSignals(False)

    def refresh_address_options(self) -> list[str]:
        """Re-enumerate the local hardware pool and refresh every 绑定连接 combo."""
        try:
            connections = collect_local_connections(
                station_path=self._station_path, project_dir=self._project_dir
            )
        except Exception:  # pragma: no cover - defensive
            connections = LocalConnections()
        self._connections = connections
        if self._station_path is None:
            self._station_path = connections.station_path
        pinned = (
            load_pinned_connections("serial")
            + load_pinned_connections("visa")
            + pinned_tcp_addresses()
        )
        self._tcp_option_snapshot = pinned_tcp_addresses()
        self._address_options = local_connection_options(connections, *pinned)
        self._options_loaded = True
        for row in range(self.table.rowCount()):
            combo = self.table.cellWidget(row, 2)
            if isinstance(combo, QComboBox):
                self._fill_address_combo(combo, combo.currentText())
        return self._address_options

    def _on_address_changed(self, row: int, text: str) -> None:
        if self._syncing:
            return
        spec = self._spec_at(row)
        if spec is None:
            return
        value = (text or "").strip()
        params = spec.params if isinstance(spec.params, dict) else {}
        if value:
            params["address"] = value
        else:
            params.pop("address", None)
        spec.params = params
        self._status_by_resource.pop(spec.id, None)
        self._message_by_resource.pop(spec.id, None)
        self._set_status_cell(
            row,
            CONNECTION_UNCHECKED if value else CONNECTION_UNBOUND,
        )
        self.modified.emit()

    # ------------------------------------------------------------------ 连接状态
    def _status_item(self, resource_id: str, address: str) -> QTableWidgetItem:
        state = self._status_by_resource.get(resource_id)
        if state not in CONNECTION_STATE_LABELS:
            state = CONNECTION_UNCHECKED if address else CONNECTION_UNBOUND
        label = self._message_by_resource.get(resource_id) or CONNECTION_STATE_LABELS[state]
        item = QTableWidgetItem(label)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        item.setForeground(QBrush(QColor(CONNECTION_STATE_COLORS[state])))
        item.setToolTip("点击「检查连接」对照本机枚举/TCP 探测；状态只作提示，不阻断编辑与运行。")
        return item

    def _set_status_cell(self, row: int, state: str, label: str | None = None) -> None:
        item = self.table.item(row, 3)
        if item is None:
            item = QTableWidgetItem()
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row, 3, item)
        previous = self._syncing
        self._syncing = True
        item.setText(label or CONNECTION_STATE_LABELS.get(state, ""))
        item.setForeground(QBrush(QColor(CONNECTION_STATE_COLORS.get(state, "#5b6470"))))
        item.setToolTip("点击「检查连接」对照本机枚举/TCP 探测；状态只作提示，不阻断编辑与运行。")
        self._syncing = previous

    def _check_address(self, address: str) -> tuple[str, str]:
        """Return ``(state, label)``: TCP binding is probed, other bindings are enumerated."""
        tcp = parse_tcp_address(address)
        if tcp is not None:
            reachable, detail = probe_tcp_endpoint(tcp[0], tcp[1])
            if reachable:
                return CONNECTION_ONLINE, f"已连接（{detail}）"
            return CONNECTION_MISSING, CONNECTION_TCP_UNREACHABLE_LABEL
        return connection_state(address, self._connections)

    def check_connections(self) -> list[tuple[str, str]]:
        """Mark each bound address as 已连接 / 未检测到；returns ``[(address, state), ...]``.

        Purely advisory: no dialog, no modal block, no disabling of editing or running.
        TCP bindings are probed with a short connect-and-close timeout.
        """
        self.refresh_address_options()
        results: list[tuple[str, str]] = []
        previous = self._syncing
        self._syncing = True
        try:
            for row in range(self.table.rowCount()):
                spec = self._spec_at(row)
                address = self.resource_address(spec)
                state, label = self._check_address(address)
                if spec is not None:
                    self._status_by_resource[spec.id] = state
                    self._message_by_resource[spec.id] = label
                self._set_status_cell(row, state, label)
                results.append((address, state))
        finally:
            self._syncing = previous
        self.last_check_results = results
        return results

    def auto_match_resources(self) -> dict[str, str]:
        """Auto-fill unbound rows from discovered station roles/VISA/COM (read-only, never powers on)."""
        self.refresh_address_options()
        used = {
            self.resource_address(self._spec_at(row))
            for row in range(self.table.rowCount())
            if self.resource_address(self._spec_at(row))
        }
        serial_candidates = [port for port, _desc in self._connections.serial_ports]
        visa_candidates = list(self._connections.visa_resources)
        station_by_kind: dict[str, list[str]] = {}
        for dev_id, dev_kind in self._connections.station_devices:
            station_by_kind.setdefault(dev_kind.lower(), []).append(f"工位:{dev_id}")
        role_hints: dict[str, tuple[str, ...]] = {
            "power_supply": ("detector_power", "cooler_power", "power"),
            "detector": ("detector", "detector_serial"),
            "camera": ("camera", "capture", "fx3"),
            "dmm": ("dmm", "multimeter"),
            "blackbody": ("blackbody",),
            "serial": ("serial",),
        }
        matched: dict[str, str] = {}
        for row in range(self.table.rowCount()):
            spec = self._spec_at(row)
            if spec is None or self.resource_address(spec):
                continue
            chosen = ""
            for role in role_hints.get(spec.kind, ()):
                cand = f"工位:{role}"
                if role in self._connections.station_roles and cand not in used:
                    chosen = cand
                    break
            if not chosen:
                for cand in station_by_kind.get(spec.kind.lower(), ()):
                    if cand not in used:
                        chosen = cand
                        break
            if not chosen and spec.kind in ("power_supply", "dmm", "blackbody"):
                chosen = next((v for v in visa_candidates if v not in used), "")
            if not chosen and spec.kind in ("detector", "serial", "blackbody", "power_supply"):
                chosen = next((p for p in serial_candidates if p not in used), "")
            if chosen:
                used.add(chosen)
                combo = self.table.cellWidget(row, 2)
                if isinstance(combo, QComboBox):
                    self._fill_address_combo(combo, chosen)
                self._on_address_changed(row, chosen)
                matched[spec.id] = chosen
        if matched:
            self.check_connections()
        return matched

    # ------------------------------------------------------------------ 增删改
    def add_resource(self) -> None:
        if self._project is None:
            return
        self._project.resources.append(ResourceSpec(id=new_id("res"), name="新仪器", kind="serial"))
        self.rebuild()
        self.modified.emit()

    def delete_resource(self) -> None:
        row = self.table.currentRow()
        spec = self._spec_at(row) if row >= 0 else None
        if spec is None or self._project is None:
            return
        self._project.resources = [r for r in self._project.resources if r.id != spec.id]
        self._status_by_resource.pop(spec.id, None)
        self.rebuild()
        self.modified.emit()

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._syncing or item.column() != 0:
            return
        spec = self._spec_at(item.row())
        if spec is None:
            return
        spec.name = item.text().strip() or spec.name
        self.modified.emit()

    def _on_kind_changed(self, row: int, text: str) -> None:
        if self._syncing:
            return
        spec = self._spec_at(row)
        if spec is None:
            return
        spec.kind = RESOURCE_CN_TO_KIND.get(text, "serial")
        self.modified.emit()


# --------------------------------------------------------------------------- 子页：Python 脚本

class ScriptsPage(QWidget):
    """Python 脚本页：脚本选择 + 复用现有 ``ScriptEditor``。"""

    modified = Signal()
    save_requested = Signal()

    def __init__(self, project: ProjectSpec | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project = project
        self._syncing = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(6)
        top.addWidget(QLabel("脚本", self))
        self.script_combo = QComboBox(self)
        self.script_combo.setMinimumWidth(180)
        top.addWidget(self.script_combo)
        self.btn_add = QPushButton("新建脚本", self)
        self.btn_save = QPushButton("保存", self)
        top.addWidget(self.btn_add)
        top.addStretch(1)
        top.addWidget(self.btn_save)
        lay.addLayout(top)

        self.script_editor = ScriptEditor(self)
        self.script_editor.script_modified.connect(self.modified.emit)
        lay.addWidget(self.script_editor, 1)

        self.btn_add.clicked.connect(self.add_script)
        self.btn_save.clicked.connect(self.save_requested.emit)
        self.script_combo.currentIndexChanged.connect(self._on_combo_changed)

    # ------------------------------------------------------------------ API
    @property
    def current_script(self) -> ScriptSpec | None:
        idx = self.script_combo.currentIndex()
        if self._project is None or not (0 <= idx < len(self._project.scripts)):
            return None
        return self._project.scripts[idx]

    def set_project(self, project: ProjectSpec | None) -> None:
        self._project = project
        self.rebuild()

    def rebuild(self) -> None:
        self._syncing = True
        self.script_combo.clear()
        if self._project is not None:
            for scr in self._project.scripts:
                self.script_combo.addItem(scr.name)
        if self.script_combo.count():
            self.script_combo.setCurrentIndex(0)
        self._syncing = False
        self.script_editor.set_script(self.current_script)

    def set_script(self, script: ScriptSpec | None) -> None:
        if script is None or self._project is None:
            self.script_editor.set_script(None)
            return
        idx = next((i for i, s in enumerate(self._project.scripts) if s.id == script.id), -1)
        if idx >= 0:
            self._syncing = True
            self.script_combo.setCurrentIndex(idx)
            self._syncing = False
        self.script_editor.set_script(script)

    def _on_combo_changed(self, _index: int) -> None:
        if self._syncing:
            return
        self.script_editor.set_script(self.current_script)

    def add_script(self) -> None:
        if self._project is None:
            return
        name, ok = QInputDialog.getText(self, "新建 Python 脚本", "脚本名称:", text="新脚本")
        if not ok or not name.strip():
            return
        sid = new_id("scr")
        script = ScriptSpec(id=sid, name=name.strip(), path=f"scripts/{sid}.py")
        self._project.scripts.append(script)
        self._syncing = True
        self.script_combo.addItem(script.name)
        self.script_combo.setCurrentIndex(self.script_combo.count() - 1)
        self._syncing = False
        self.script_editor.set_script(script)
        self.modified.emit()


# --------------------------------------------------------------------------- 通用小工具

def _format_default(value: Any) -> str:
    if isinstance(value, bool):
        return "真" if value else "假"
    return "" if value is None else str(value)


def _parse_default(text: str) -> Any:
    raw = (text or "").strip()
    if raw == "":
        return ""
    if raw in ("真", "True", "true"):
        return True
    if raw in ("假", "False", "false"):
        return False
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


def _count_nodes(nodes: list[FlowNodeSpec]) -> int:
    return sum(1 + _count_nodes(n.children) for n in nodes)


# --------------------------------------------------------------------------- 流程编排

class _StepsCmd(QUndoCommand):
    """Undoable snapshot command for 流程编排 step structure/parameter edits."""

    def __init__(
        self,
        page: "ProcessOrchPage",
        before: list[FlowNodeSpec],
        after: list[FlowNodeSpec],
        text: str,
        select_id: str | None = None,
        before_select_id: str | None = None,
    ) -> None:
        super().__init__(text)
        self._page = page
        self._before = before
        self._after = after
        self._select_id = select_id
        self._before_select_id = before_select_id

    def redo(self) -> None:  # noqa: D102 - Qt override
        self._page._apply_nodes(self._after, self._select_id)

    def undo(self) -> None:  # noqa: D102 - Qt override
        self._page._apply_nodes(self._before, self._before_select_id)


class ProcessOrchPage(QWidget):
    """`ProcessOrchWidget`: 流程下拉 + 步骤列表 + 两组极简属性表 + 保存。

    步骤列表只展示图标 + 中文步骤名；双击或“设置”打开 `WsStepParamDialog`。
    """

    steps_modified = Signal()
    save_requested = Signal()

    def __init__(
        self,
        project: ProjectSpec | None = None,
        *,
        undo_stack: QUndoStack | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._project = project
        self._undo = undo_stack if undo_stack is not None else QUndoStack(self)
        self._flow: FlowSpec | None = None
        self._node_id: str | None = None
        self._syncing = False

        self._build()
        self.set_project(project)

    # ------------------------------------------------------------------ 构建
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(6)
        top.addWidget(QLabel("流程", self))
        self.flow_combo = QComboBox(self)
        self.flow_combo.setMinimumWidth(124)
        self.flow_combo.setMaximumWidth(280)
        top.addWidget(self.flow_combo)

        def _icon_btn(icon_name: str, fallback_text: str, tip: str) -> QPushButton:
            btn = QPushButton(self)
            btn.setFixedSize(26, 26)
            btn.setToolTip(tip)
            btn.setStyleSheet("QPushButton { padding: 0px; }")
            ic = load_ws_icon(icon_name)
            if not ic.isNull():
                btn.setIcon(ic)
                btn.setIconSize(QSize(16, 16))
            else:
                btn.setText(fallback_text)
            return btn

        self.btn_add_step = _icon_btn("config/add", "+", "添加步骤")
        self.btn_del_step = _icon_btn("config/delete1", "-", "删除步骤")
        self.btn_up = _icon_btn("config/move-up", "↑", "上移")
        self.btn_down = _icon_btn("config/move-down", "↓", "下移")
        for btn in (self.btn_add_step, self.btn_del_step, self.btn_up, self.btn_down):
            top.addWidget(btn)
        top.addStretch(1)
        self.count_label = QLabel("", self)
        self.count_label.setStyleSheet("color:#5b6470;")
        top.addWidget(self.count_label)
        root.addLayout(top)

        body = QHBoxLayout()
        body.setSpacing(10)

        left = QWidget(self)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(0)
        left_lay.addWidget(_PaneTitle("步骤", left))
        self.tree = QTreeWidget(left)
        self.tree.setObjectName("processOrchTree")
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(True)
        self.tree.setIndentation(12)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        self.tree.setIconSize(QSize(18, 18))
        self.tree.setMinimumWidth(200)
        self.tree.setMaximumWidth(280)
        self.tree.setMinimumHeight(250)
        left_lay.addWidget(self.tree, 1)
        body.addWidget(left, 0)

        right = QWidget(self)
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(6)

        self.group_basic = QGroupBox("基础属性", right)
        basic_form = QFormLayout(self.group_basic)
        basic_form.setSpacing(6)
        basic_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.name_edit = QLineEdit(self.group_basic)
        self.type_label = QLineEdit(self.group_basic)
        self.type_label.setReadOnly(True)
        self.device_combo = QComboBox(self.group_basic)
        param_row = QWidget(self.group_basic)
        param_lay = QHBoxLayout(param_row)
        param_lay.setContentsMargins(0, 0, 0, 0)
        param_lay.setSpacing(6)
        self.param_label = QLabel("—", param_row)
        self.param_label.setWordWrap(True)
        self.btn_param = QPushButton("设置", param_row)
        self.btn_param.setFixedWidth(64)
        param_lay.addWidget(self.param_label, 1)
        param_lay.addWidget(self.btn_param, 0)
        basic_form.addRow("名称", self.name_edit)
        basic_form.addRow("类型", self.type_label)
        basic_form.addRow("目标设备", self.device_combo)
        basic_form.addRow("参数", param_row)
        right_lay.addWidget(self.group_basic)

        self.group_action = QGroupBox("动作", right)
        action_form = QFormLayout(self.group_action)
        action_form.setSpacing(6)
        action_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.exec_combo = QComboBox(self.group_action)
        for value, label in EXECUTION_LABELS:
            self.exec_combo.addItem(label, value)
        self.result_combo = QComboBox(self.group_action)
        for value, label in RESULT_LABELS:
            self.result_combo.addItem(label, value)
        action_form.addRow("执行", self.exec_combo)
        action_form.addRow("结果", self.result_combo)
        right_lay.addWidget(self.group_action)
        right_lay.addStretch(1)
        body.addWidget(right, 1)

        root.addLayout(body, 1)

        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        bottom.addStretch(1)
        self.btn_save = QPushButton("保存", self)
        bottom.addWidget(self.btn_save)
        root.addLayout(bottom)

        self.flow_combo.currentIndexChanged.connect(self._on_flow_changed)
        self.btn_add_step.clicked.connect(self._show_add_menu)
        self.btn_del_step.clicked.connect(self.delete_step)
        self.btn_up.clicked.connect(lambda: self.move_step(-1))
        self.btn_down.clicked.connect(lambda: self.move_step(1))
        self.btn_save.clicked.connect(self.save_requested.emit)
        self.btn_param.clicked.connect(lambda: self.open_step_param_dialog())
        self.tree.currentItemChanged.connect(self._on_current_changed)
        self.tree.itemDoubleClicked.connect(lambda *_: self.open_step_param_dialog())
        self.name_edit.editingFinished.connect(self._on_name_edited)
        self.device_combo.currentIndexChanged.connect(self._on_device_changed)
        self.exec_combo.currentIndexChanged.connect(self._on_action_changed)
        self.result_combo.currentIndexChanged.connect(self._on_action_changed)

    # ------------------------------------------------------------------ 工程/流程
    def set_project(self, project: ProjectSpec | None, *, select_flow_index: int = 0) -> None:
        self._project = project
        self._syncing = True
        self.flow_combo.clear()
        if project is not None:
            for flow in project.flows:
                self.flow_combo.addItem(flow.name)
            if self.flow_combo.count():
                self.flow_combo.setCurrentIndex(min(max(select_flow_index, 0), self.flow_combo.count() - 1))
        self._syncing = False
        flows = project.flows if project is not None else []
        index = self.flow_combo.currentIndex()
        self._flow = flows[index] if 0 <= index < len(flows) else None
        self._node_id = None
        self.rebuild()

    def set_flow(self, flow: FlowSpec | None) -> None:
        if flow is None or self._project is None:
            self._flow = flow
            self.rebuild()
            return
        idx = next((i for i, f in enumerate(self._project.flows) if f.id == flow.id), -1)
        if idx >= 0:
            self._syncing = True
            self.flow_combo.setCurrentIndex(idx)
            self._syncing = False
        self._flow = flow
        self.rebuild()

    def _on_flow_changed(self, index: int) -> None:
        if self._syncing or self._project is None:
            return
        flows = self._project.flows
        self._flow = flows[index] if 0 <= index < len(flows) else None
        self._node_id = None
        self.rebuild()

    # ------------------------------------------------------------------ 步骤树
    def rebuild(self) -> None:
        selected = self._node_id
        self._syncing = True
        self.tree.clear()
        if self._flow is not None:
            self._populate(self._flow.nodes, None)
        self.tree.expandAll()
        self._syncing = False
        self.count_label.setText(f"共 {_count_nodes(self._flow.nodes) if self._flow else 0} 个步骤")
        if selected and self.select_node(selected):
            return
        if self.tree.topLevelItemCount():
            self.tree.setCurrentItem(self.tree.topLevelItem(0))
        else:
            self._node_id = None
            self._show_node(None)

    def _populate(self, nodes: list[FlowNodeSpec], parent: QTreeWidgetItem | None) -> None:
        for node in nodes:
            item = QTreeWidgetItem([node_label(node)])
            item.setData(0, Qt.ItemDataRole.UserRole, node.id)
            kind = kind_for_node(node)
            if kind is not None:
                item.setIcon(0, load_ws_icon(kind.icon, 18, chip=False))
            item.setToolTip(0, params_summary(node))
            if parent is None:
                self.tree.addTopLevelItem(item)
            else:
                parent.addChild(item)
            if node.children:
                self._populate(node.children, item)

    def select_node(self, node_id: str) -> bool:
        found = self._find_item(node_id)
        if found is None:
            return False
        self._syncing = True
        self.tree.setCurrentItem(found)
        self._syncing = False
        self._node_id = node_id
        self._show_node(self._find_node(node_id))
        return True

    def _find_item(self, node_id: str) -> QTreeWidgetItem | None:
        def walk(item: QTreeWidgetItem) -> QTreeWidgetItem | None:
            if item.data(0, Qt.ItemDataRole.UserRole) == node_id:
                return item
            for i in range(item.childCount()):
                hit = walk(item.child(i))
                if hit is not None:
                    return hit
            return None

        for i in range(self.tree.topLevelItemCount()):
            hit = walk(self.tree.topLevelItem(i))
            if hit is not None:
                return hit
        return None

    def _find_node(self, node_id: str | None) -> FlowNodeSpec | None:
        if not node_id or self._flow is None:
            return None

        def walk(nodes: list[FlowNodeSpec]) -> FlowNodeSpec | None:
            for node in nodes:
                if node.id == node_id:
                    return node
                hit = walk(node.children)
                if hit is not None:
                    return hit
            return None

        return walk(self._flow.nodes)

    def _locate(self, node_id: str) -> tuple[list[FlowNodeSpec], int] | None:
        if self._flow is None:
            return None

        def walk(nodes: list[FlowNodeSpec]) -> tuple[list[FlowNodeSpec], int] | None:
            for idx, node in enumerate(nodes):
                if node.id == node_id:
                    return nodes, idx
                hit = walk(node.children)
                if hit is not None:
                    return hit
            return None

        return walk(self._flow.nodes)

    def current_node(self) -> FlowNodeSpec | None:
        return self._find_node(self._node_id)

    def _on_current_changed(self, current: QTreeWidgetItem | None, _prev: QTreeWidgetItem | None) -> None:
        if self._syncing or current is None:
            return
        node_id = current.data(0, Qt.ItemDataRole.UserRole)
        self._node_id = str(node_id) if node_id else None
        self._show_node(self.current_node())

    def _apply_nodes(self, nodes: list[FlowNodeSpec], select_id: str | None) -> None:
        if self._flow is None:
            return
        self._flow.nodes = deepcopy(nodes)
        self._node_id = select_id
        self.rebuild()
        self.steps_modified.emit()

    # ------------------------------------------------------------------ 属性表
    def _show_node(self, node: FlowNodeSpec | None) -> None:
        self._syncing = True
        enabled = node is not None
        self.name_edit.setEnabled(enabled)
        self.device_combo.setEnabled(enabled)
        self.exec_combo.setEnabled(enabled)
        self.result_combo.setEnabled(enabled)
        self.btn_param.setEnabled(enabled)
        if node is None:
            self.name_edit.clear()
            self.type_label.clear()
            self.param_label.setText("—")
            self.device_combo.clear()
            self._syncing = False
            return

        kind, option = step_option(node)
        self.name_edit.setText(node_label(node))
        self.type_label.setText(step_display_name(kind, option) if kind is not None else "未识别步骤")

        self.device_combo.clear()
        self.device_combo.addItem("未指定", "")
        resources = self._project.resources if self._project is not None else []
        if kind is not None and kind.resource_kind:
            for res in resources:
                if res.kind == kind.resource_kind:
                    self.device_combo.addItem(res.name, res.id)
            current = str(node.params.get("resource_id") or "")
            idx = self.device_combo.findData(current)
            self.device_combo.setCurrentIndex(max(idx, 0))
            self.device_combo.setEnabled(True)
        else:
            self.device_combo.setCurrentIndex(0)
            self.device_combo.setEnabled(False)

        self.param_label.setText(params_summary(node))
        exec_idx = self.exec_combo.findData(node.execution)
        self.exec_combo.setCurrentIndex(max(exec_idx, 0))
        result_idx = self.result_combo.findData(node.result)
        self.result_combo.setCurrentIndex(max(result_idx, 0))
        self._syncing = False

    def _on_name_edited(self) -> None:
        if self._syncing:
            return
        node = self.current_node()
        if node is None:
            return
        text = self.name_edit.text().strip()
        if not text or text == node.name:
            self._syncing = True
            self.name_edit.setText(node_label(node))
            self._syncing = False
            return
        node.name = text
        item = self._find_item(node.id)
        if item is not None:
            item.setText(0, text)
        self.steps_modified.emit()

    def _on_device_changed(self, _index: int) -> None:
        if self._syncing:
            return
        node = self.current_node()
        if node is None:
            return
        resource_id = str(self.device_combo.currentData() or "")
        if resource_id:
            node.params["resource_id"] = resource_id
        else:
            node.params.pop("resource_id", None)
        self.steps_modified.emit()

    def _on_action_changed(self, _index: int) -> None:
        if self._syncing:
            return
        node = self.current_node()
        if node is None:
            return
        node.execution = str(self.exec_combo.currentData() or "on_prev_success")
        node.result = str(self.result_combo.currentData() or "self")
        self.steps_modified.emit()

    # ------------------------------------------------------------------ 步骤增删移
    def _insertion_point(self) -> tuple[list[FlowNodeSpec], int]:
        if self._flow is None:
            return [], 0
        located = self._locate(self._node_id) if self._node_id else None
        if located is None:
            return self._flow.nodes, len(self._flow.nodes)
        nodes, idx = located
        return nodes, idx + 1

    def _show_add_menu(self) -> None:
        menu = QMenu(self)
        for kind in WS_STEP_KINDS:
            act = menu.addAction(load_ws_icon(kind.icon, 18, chip=False), kind.category)
            act.setData(kind.category)
        pos = self.btn_add_step.mapToGlobal(self.btn_add_step.rect().bottomLeft())
        chosen = menu.exec(pos)
        if chosen is not None and chosen.data():
            self.add_step(str(chosen.data()))

    def add_step(self, category: str) -> FlowNodeSpec | None:
        """Insert one Chinese step category after the current selection (undoable)."""
        kind = KIND_BY_CATEGORY.get(category)
        if kind is None or self._flow is None:
            return None
        node = make_step_node(kind)
        if kind.module_id == "script.python" and self._project is not None and self._project.scripts:
            node.params["script_id"] = self._project.scripts[0].id
        before = deepcopy(self._flow.nodes)
        nodes, index = self._insertion_point()
        nodes.insert(index, node)
        after = deepcopy(self._flow.nodes)
        self._undo.push(_StepsCmd(self, before, after, f"添加步骤 {kind.category}", node.id, self._node_id))
        # 命令 redo 会以深拷贝重建节点，返回真实存活的那一份供调用方继续编辑。
        return self._find_node(node.id)

    def delete_step(self) -> None:
        node = self.current_node()
        if node is None or self._flow is None:
            return
        located = self._locate(node.id)
        if located is None:
            return
        before = deepcopy(self._flow.nodes)
        nodes, index = located
        del nodes[index]
        after = deepcopy(self._flow.nodes)
        self._undo.push(_StepsCmd(self, before, after, "删除步骤", None, node.id))

    def move_step(self, delta: int) -> None:
        node = self.current_node()
        if node is None or self._flow is None:
            return
        located = self._locate(node.id)
        if located is None:
            return
        nodes, index = located
        target = index + delta
        if not (0 <= target < len(nodes)):
            return
        before = deepcopy(self._flow.nodes)
        moved = nodes.pop(index)
        nodes.insert(target, moved)
        after = deepcopy(self._flow.nodes)
        self._undo.push(_StepsCmd(self, before, after, "调整步骤顺序", node.id, node.id))

    # ------------------------------------------------------------------ 参数弹窗
    def open_step_param_dialog(self) -> WsStepParamDialog | None:
        """Open the WS-1000 minimal parameter dialog for the selected step."""
        node = self.current_node()
        if node is None or self._flow is None:
            return None
        before = deepcopy(self._flow.nodes)
        dialog = WsStepParamDialog(node, project=self._project, parent=self)
        if dialog.exec() != int(QDialog.DialogCode.Accepted):
            return dialog
        after = deepcopy(self._flow.nodes)
        if after == before:
            return dialog
        self._undo.push(_StepsCmd(self, before, after, "修改步骤参数", node.id, node.id))
        return dialog


# --------------------------------------------------------------------------- 配置页容器

#: 左树 item 数据角色：子页 key（``basic``/``comm``/…）与所属工程 ID。
TREE_KEY_ROLE = Qt.ItemDataRole.UserRole
TREE_PROJECT_ROLE = int(Qt.ItemDataRole.UserRole) + 1


class WsConfigPage(QWidget):
    """`ConfigWidget`: 顶部 24px 标题条 + 左 `ConfigTree` + 右缓存子页栈。"""

    modified = Signal()
    save_requested = Signal()
    new_project_requested = Signal()
    project_selected = Signal(str)  # project_id
    import_project_requested = Signal()
    edit_flow_tree_requested = Signal()
    station_config_changed = Signal(object)

    PAGE_KEYS: tuple[str, ...] = (
        "basic",
        "comm",
        "proc_manage",
        "proc_orch",
        "variables",
        "resources",
        "scripts",
    )
    EAGER_PAGE_KEYS: tuple[str, ...] = ("basic", "proc_manage", "proc_orch", "variables", "resources", "scripts")

    def __init__(
        self,
        project: ProjectSpec | None = None,
        *,
        undo_stack: QUndoStack | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ConfigWidget")
        self._project = project
        self._undo = undo_stack
        self._project_dir: Path | None = None
        self._pages: dict[str, QWidget] = {}
        self._current_key = "basic"
        self._solution: Any | None = None
        self._active_project_id = str(getattr(project, "project_id", "") or "")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        top = QWidget(self)
        top.setObjectName("configTopBar")
        top.setFixedHeight(24)
        top_lay = QHBoxLayout(top)
        top_lay.setContentsMargins(5, 0, 5, 0)
        top_lay.setSpacing(6)
        title = QLabel("配置", top)
        font = title.font()
        font.setPointSize(9)
        title.setFont(font)
        top_lay.addWidget(title)
        top_lay.addStretch(1)
        self.btn_new_solution = IconBtn("新建工程", "new", top)
        self.btn_import_solution = IconBtn("导入工程", "open", top)
        top_lay.addWidget(self.btn_new_solution)
        top_lay.addWidget(self.btn_import_solution)
        root.addWidget(top)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setObjectName("MiniSplitter")
        splitter.setChildrenCollapsible(False)

        self.tree = QTreeWidget(splitter)
        self.tree.setObjectName("ConfigTree")
        self.tree.setIndentation(12)
        self.tree.setHeaderHidden(True)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setMinimumWidth(150)
        self.tree.setMaximumWidth(280)

        self.stack = QStackedWidget(splitter)
        splitter.addWidget(self.tree)
        splitter.addWidget(self.stack)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([200, 760])
        root.addWidget(splitter, 1)

        self.btn_new_solution.clicked.connect(self.new_project_requested.emit)
        self.btn_import_solution.clicked.connect(self.import_project_requested.emit)

        self._build_tree()
        for key in self.EAGER_PAGE_KEYS:
            self._page(key)
        self.tree.currentItemChanged.connect(self._on_current_changed)

        self.set_project(project)
        first = self._item_for_key("basic")
        if first is not None:
            self.tree.setCurrentItem(first)

    # ------------------------------------------------------------------ 左树
    @staticmethod
    def _projects_of(solution: Any) -> list[ProjectSpec]:
        """Duck-typed ``solution.projects`` reader (list / tuple / dict / None)."""
        raw = getattr(solution, "projects", None)
        if isinstance(raw, dict):
            candidates = list(raw.values())
        elif isinstance(raw, (list, tuple)):
            candidates = list(raw)
        else:
            return []
        return [item for item in candidates if hasattr(item, "project_id")]

    def _tree_projects(self) -> list[ProjectSpec]:
        if self._solution is not None:
            projects = self._projects_of(self._solution)
            if projects:
                return projects
        return [self._project] if self._project is not None else []

    def _build_tree(self) -> None:
        """Rebuild ``ConfigTree``: 解决方案(基础配置/通信配置) + one subtree per project."""
        self.tree.clear()

        def group(parent: QTreeWidgetItem | None, title: str, project_id: str = "") -> QTreeWidgetItem:
            item = QTreeWidgetItem([title])
            if parent is None:
                self.tree.addTopLevelItem(item)
            else:
                parent.addChild(item)
            if project_id:
                item.setData(0, TREE_PROJECT_ROLE, project_id)
            item.setExpanded(True)
            return item

        def leaf(
            parent: QTreeWidgetItem,
            title: str,
            key: str,
            icon: str,
            project_id: str = "",
        ) -> QTreeWidgetItem:
            item = QTreeWidgetItem([title])
            item.setData(0, TREE_KEY_ROLE, key)
            if project_id:
                item.setData(0, TREE_PROJECT_ROLE, project_id)
            item.setIcon(0, load_ws_icon(icon, 16, chip=False))
            parent.addChild(item)
            return item

        solution = group(None, "解决方案")
        leaf(solution, "基础配置", "basic", "config")
        leaf(solution, "通信配置", "comm", "comm")

        for project in self._tree_projects():
            project_id = str(getattr(project, "project_id", "") or "")
            node = group(None, str(getattr(project, "name", "") or "未命名工程"), project_id)
            node.setToolTip(0, f"工程 {project_id}" if project_id else "工程")
            process = group(node, "流程", project_id)
            leaf(process, "流程管理", "proc_manage", "flow", project_id)
            leaf(process, "流程编排", "proc_orch", "loop", project_id)
            leaf(node, "变量管理", "variables", "variable", project_id)
            leaf(node, "资源管理", "resources", "resource", project_id)
            leaf(node, "Python 脚本", "scripts", "script", project_id)
        self._refresh_tree_active()

    def _refresh_tree_active(self) -> None:
        """Bold the active project node and expand it (others collapse when multi-project)."""
        multi = len(self._tree_projects()) > 1
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            project_id = str(item.data(0, TREE_PROJECT_ROLE) or "")
            if not project_id:
                continue
            is_active = bool(self._active_project_id) and project_id == self._active_project_id
            font = item.font(0)
            font.setBold(is_active)
            item.setFont(0, font)
            item.setExpanded(is_active or not multi)

    def _item_for_key(self, key: str, project_id: str | None = None) -> QTreeWidgetItem | None:
        exact: QTreeWidgetItem | None = None
        fallback: QTreeWidgetItem | None = None

        def walk(item: QTreeWidgetItem) -> None:
            nonlocal exact, fallback
            if item.data(0, TREE_KEY_ROLE) == key:
                pid = str(item.data(0, TREE_PROJECT_ROLE) or "")
                if pid and pid == project_id:
                    exact = exact or item
                else:
                    fallback = fallback or item
            for index in range(item.childCount()):
                walk(item.child(index))

        for index in range(self.tree.topLevelItemCount()):
            walk(self.tree.topLevelItem(index))
        return exact or fallback

    # ------------------------------------------------------------------ 子页
    def _station_changed(self, path: Path | None) -> None:
        resources = self._pages.get("resources")
        if isinstance(resources, ResourcePage):
            resources.set_station_path(path)
            if resources.isVisible():
                resources.refresh_address_options()
        self.station_config_changed.emit(path)

    def _page(self, key: str) -> QWidget:
        cached = self._pages.get(key)
        if cached is not None:
            return cached

        page: QWidget
        if key == "basic":
            page = BasicCfgPage(self._project, self.stack)
            page.modified.connect(self.modified.emit)
        elif key == "comm":
            comm = CommCfgPage(self._project, self.stack)
            comm.modified.connect(self.modified.emit)
            comm.station_config_changed.connect(self._station_changed)
            comm.set_project_dir(self._project_dir)
            page = comm
        elif key == "proc_manage":
            manage = ProcessCfgPage(self._project, self.stack)
            manage.modified.connect(self.modified.emit)
            manage.save_requested.connect(self.save_requested.emit)
            manage.edit_flow_tree_requested.connect(self._open_selected_flow_in_orch)
            page = manage
        elif key == "proc_orch":
            orch = ProcessOrchPage(self._project, undo_stack=self._undo, parent=self.stack)
            orch.steps_modified.connect(self.modified.emit)
            orch.save_requested.connect(self.save_requested.emit)
            page = orch
        elif key == "variables":
            variables = VariablePage(self._project, self.stack)
            variables.modified.connect(self.modified.emit)
            variables.save_requested.connect(self.save_requested.emit)
            page = variables
        elif key == "resources":
            resources = ResourcePage(self._project, self.stack)
            resources.modified.connect(self.modified.emit)
            resources.save_requested.connect(self.save_requested.emit)
            resources.set_project_dir(self._project_dir)
            resources.set_station_path(self.station_path)
            page = resources
        elif key == "scripts":
            scripts = ScriptsPage(self._project, self.stack)
            scripts.modified.connect(self.modified.emit)
            scripts.save_requested.connect(self.save_requested.emit)
            page = scripts
        else:  # pragma: no cover - defensive
            raise KeyError(f"未定义的配置子页: {key}")

        self._pages[key] = page
        self.stack.addWidget(page)
        return page

    def _on_current_changed(self, current: QTreeWidgetItem | None, _prev: QTreeWidgetItem | None) -> None:
        if current is None:
            return
        key = current.data(0, TREE_KEY_ROLE)
        if not key:
            return
        project_id = str(current.data(0, TREE_PROJECT_ROLE) or "")
        if project_id and project_id != self._active_project_id:
            # 只发信号，由主窗口切换工程后再刷新子页：避免编辑落到未激活的工程。
            self.project_selected.emit(project_id)
        self.select_page(str(key))

    def _open_selected_flow_in_orch(self) -> None:
        selected_flow_id = ""
        manage = self._pages.get("proc_manage")
        if isinstance(manage, ProcessCfgPage):
            row = manage.table.currentRow()
            if self._project is not None and 0 <= row < len(self._project.flows):
                selected_flow_id = self._project.flows[row].id
        orch = self.select_page("proc_orch")
        if isinstance(orch, ProcessOrchPage) and selected_flow_id:
            idx = orch.flow_combo.findData(selected_flow_id)
            if idx >= 0:
                orch.flow_combo.setCurrentIndex(idx)

    def select_page(self, key: str) -> QWidget:
        page = self._page(key)
        setter: Callable[[ProjectSpec | None], None] | None = getattr(page, "set_project", None)
        if setter is not None and self._project is not None:
            setter(self._project)
        self._current_key = key
        self.stack.setCurrentWidget(page)
        item = self._item_for_key(key, self._active_project_id)
        current = self.tree.currentItem()
        current_key = str(current.data(0, TREE_KEY_ROLE) or "") if current is not None else ""
        if item is not None and (current is None or current_key != key):
            # 仅当左树当前项与目标页不一致时同步选中，避免多工程下把选中跳回别的工程。
            self.tree.blockSignals(True)
            self.tree.setCurrentItem(item)
            self.tree.blockSignals(False)
        return page

    # ------------------------------------------------------------------ 工程同步
    def set_solution(self, solution: Any) -> None:
        """Rebuild the left tree from a duck-typed solution.

        Reads ``solution.projects`` and ``solution.active_project_id``; one
        expandable subtree is rendered per project. ``set_project(project)`` keeps
        working for single-project callers.
        """
        projects = self._projects_of(solution) if solution is not None else []
        self._solution = solution if projects else None
        active_id = str(getattr(solution, "active_project_id", "") or "") if solution is not None else ""
        active = next((item for item in projects if str(item.project_id) == active_id), None)
        if active is None and projects:
            active = projects[0]
            active_id = str(active.project_id)
        if active is not None:
            self._project = active
            self._active_project_id = active_id
        elif self._project is not None:
            self._active_project_id = str(getattr(self._project, "project_id", "") or "")
        self._build_tree()
        for page in self._pages.values():
            setter: Callable[[ProjectSpec | None], None] | None = getattr(page, "set_project", None)
            if setter is not None:
                setter(self._project)
        self.select_page(self._current_key)

    def set_project(self, project: ProjectSpec | None) -> None:
        self._project = project
        project_id = str(getattr(project, "project_id", "") or "") if project is not None else ""
        if self._solution is not None:
            projects = self._projects_of(self._solution)
            known = any(item is project or str(item.project_id) == project_id for item in projects)
            if known and projects:
                # 解决方案内切换：保留多工程树，只移动激活标记。
                self._active_project_id = project_id or str(projects[0].project_id)
                self._refresh_tree_active()
            else:
                self._solution = None
                self._active_project_id = project_id
                self._build_tree()
        else:
            self._active_project_id = project_id
            self._build_tree()
        for page in self._pages.values():
            setter: Callable[[ProjectSpec | None], None] | None = getattr(page, "set_project", None)
            if setter is not None:
                setter(project)
        self.select_page(self._current_key)

    def set_project_dir(self, project_dir: Path | str | None) -> None:
        self._project_dir = Path(project_dir) if project_dir else None
        comm = self._pages.get("comm")
        if isinstance(comm, CommCfgPage):
            comm.set_project_dir(self._project_dir)
        resources = self._pages.get("resources")
        if isinstance(resources, ResourcePage):
            resources.set_project_dir(self._project_dir)
            resources.set_station_path(self.station_path)

    # ------------------------------------------------------------------ 便捷访问
    @property
    def current_key(self) -> str:
        return self._current_key

    @property
    def process_orch_page(self) -> ProcessOrchPage:
        return self._page("proc_orch")  # type: ignore[return-value]

    @property
    def process_manage_page(self) -> ProcessCfgPage:
        return self._page("proc_manage")  # type: ignore[return-value]

    @property
    def variable_page(self) -> VariablePage:
        return self._page("variables")  # type: ignore[return-value]

    @property
    def resource_page(self) -> ResourcePage:
        return self._page("resources")  # type: ignore[return-value]

    @property
    def scripts_page(self) -> ScriptsPage:
        return self._page("scripts")  # type: ignore[return-value]

    @property
    def script_editor(self) -> ScriptEditor:
        return self.scripts_page.script_editor

    @property
    def comm_page(self) -> CommCfgPage:
        return self._page("comm")  # type: ignore[return-value]

    @property
    def station_path(self) -> Path | None:
        comm = self._pages.get("comm")
        return comm.station_path if isinstance(comm, CommCfgPage) else None
