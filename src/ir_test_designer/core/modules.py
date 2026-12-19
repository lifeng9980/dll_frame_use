"""Module specification and registry for WS-Designer (pure Python, no Qt)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from ir_test_designer.core.schema import JsonValue, SchemaEntity


@dataclass(frozen=True)
class ParamDef:
    """Typed parameter definition for a module."""

    name: str
    type: str = "str"  # str | int | float | bool | enum
    default: Any = None
    unit: str = ""
    choices: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class InputPortDef(SchemaEntity):
    """An input's value contract and accepted number of upstream connections."""

    name: str
    value_type: str
    required: bool = False
    cardinality: Literal["one", "many"] = "one"
    unit: str = ""
    description: str = ""
    extensions: dict[str, JsonValue] = field(default_factory=dict)


@dataclass(frozen=True)
class OutputPortDef(SchemaEntity):
    """An output's value contract and optional downstream consumer limit."""

    name: str
    value_type: str
    max_consumers: int | None = None
    unit: str = ""
    description: str = ""
    extensions: dict[str, JsonValue] = field(default_factory=dict)


@dataclass(frozen=True)
class ModuleSpec:
    """Declarative capability contract shared by UI buttons and flow nodes."""

    module_id: str
    name: str
    category: str
    description: str = ""
    is_container: bool = False
    allow_manual: bool = True
    required_resource_kind: str = ""
    params: tuple[ParamDef, ...] = ()
    inputs: tuple[InputPortDef, ...] = ()
    outputs: tuple[OutputPortDef, ...] = ()


class ModuleRegistry:
    """Registry of available modules for flow orchestration and UI bindings."""

    def __init__(self) -> None:
        self._modules: dict[str, ModuleSpec] = {}

    def register(self, spec: ModuleSpec) -> None:
        if not spec.module_id:
            raise ValueError("module_id 不能为空")
        if spec.module_id in self._modules:
            raise ValueError(f"重复的 module_id: {spec.module_id}")
        self._modules[spec.module_id] = spec

    def get(self, module_id: str) -> ModuleSpec:
        if module_id not in self._modules:
            raise KeyError(f"未注册模块: {module_id}")
        return self._modules[module_id]

    def has(self, module_id: str) -> bool:
        return module_id in self._modules

    def list_all(self) -> list[ModuleSpec]:
        return list(self._modules.values())

    def list_manual(self) -> list[ModuleSpec]:
        return [m for m in self._modules.values() if m.allow_manual]


def create_default_registry() -> ModuleRegistry:
    """Create the minimal built-in module catalog (WS-1000 + FPA core)."""
    reg = ModuleRegistry()
    builtins = (
        ModuleSpec(
            module_id="comm.connect",
            name="通信连接",
            category="资源与通信",
            description="建立或检查工位设备通信连接",
            params=(
                ParamDef("resource_id", "str", "", description="逻辑资源 ID"),
            ),
            outputs=(OutputPortDef("connected", "bool"),),
        ),
        ModuleSpec(
            module_id="power.set_output",
            name="电源输出控制",
            category="电源",
            description="开启或关闭指定供电通道（遵守保电规程）",
            required_resource_kind="power_supply",
            params=(
                ParamDef("resource_id", "str", "", description="电源资源 ID"),
                ParamDef("enabled", "bool", True, description="是否开启输出"),
            ),
            outputs=(
                OutputPortDef("voltage_v", "float", unit="V"),
                OutputPortDef("current_a", "float", unit="A"),
                OutputPortDef("power_w", "float", unit="W"),
            ),
        ),
        ModuleSpec(
            module_id="detector.init",
            name="探测器初始化",
            category="探测器",
            description="按当前 DUT Profile 执行初始化步骤",
            required_resource_kind="detector",
            params=(
                ParamDef("integration_us", "int", 5000, "us", description="积分时间"),
                ParamDef("frame_hz", "int", 50, "Hz", description="帧频"),
            ),
            outputs=(OutputPortDef("ack_ok", "bool"),),
        ),
        ModuleSpec(
            module_id="detector.set_integration_time",
            name="设置积分时间",
            category="探测器",
            description="下发积分时间 / 帧频 / 主时钟（CC 协议，等待 ACK）",
            params=(
                ParamDef("integration_us", "int", 5000, "us", description="积分时间"),
                ParamDef("frame_hz", "int", 50, "Hz", description="帧频"),
                ParamDef("clock_mhz", "int", 10, "MHz", description="主时钟"),
            ),
            outputs=(
                OutputPortDef("ack_ok", "bool"),
                OutputPortDef("mode", "str"),
                OutputPortDef("integration_us", "int", unit="us"),
                OutputPortDef("frame_hz", "int", unit="Hz"),
                OutputPortDef("writes", "array"),
            ),
        ),
        ModuleSpec(
            module_id="detector.set_gpol",
            name="设置 Gpol 偏压",
            category="探测器",
            description="设置 Gpol 偏压并等待 ACK",
            params=(
                ParamDef("voltage_v", "float", 3.3, "V", description="Gpol 偏压"),
            ),
            outputs=(
                OutputPortDef("ack_ok", "bool"),
                OutputPortDef("voltage_v", "float", unit="V"),
                OutputPortDef("writes", "array"),
            ),
        ),
        ModuleSpec(
            module_id="detector.set_timing",
            name="设置时钟与相位",
            category="探测器",
            description="设置主时钟 / 采样相位 / 采样码并等待 ACK",
            params=(
                ParamDef("clock_mhz", "int", 10, "MHz", description="主时钟"),
                ParamDef("phase_ns", "int", 0, "ns", description="采样相位"),
                ParamDef("sample_code", "int", 0, description="采样码"),
            ),
            outputs=(
                OutputPortDef("ack_ok", "bool"),
                OutputPortDef("clock_mhz", "int", unit="MHz"),
                OutputPortDef("phase_ns", "int", unit="ns"),
                OutputPortDef("sample_code", "int"),
                OutputPortDef("writes", "array"),
            ),
        ),
        ModuleSpec(
            module_id="detector.set_config_field",
            name="设置配置位字段 (0x52)",
            category="探测器",
            description="按字段名修改 0x52 配置位（影子状态随会话保留）",
            params=(
                ParamDef("field_id", "str", "ITR", description="0x52 字段名"),
                ParamDef("value", "str", "0", description="字段值"),
            ),
            outputs=(
                OutputPortDef("ack_ok", "bool"),
                OutputPortDef("field_id", "str"),
                OutputPortDef("value", "str"),
                OutputPortDef("writes", "array"),
            ),
        ),
        ModuleSpec(
            module_id="detector.send_raw_cmd",
            name="发送自定义 CC 指令",
            category="探测器",
            description="发送自定义 CC 指令字节（十六进制命令码 + 负载）并等待 ACK",
            params=(
                ParamDef("cmd_hex", "str", "0x52", description="命令码（十六进制）"),
                ParamDef("payload_hex", "str", "00", description="负载字节（十六进制）"),
            ),
            outputs=(
                OutputPortDef("ack_ok", "bool"),
                OutputPortDef("cmd_hex", "str"),
                OutputPortDef("writes", "array"),
            ),
        ),
        ModuleSpec(
            module_id="blackbody.wait_stable",
            name="黑体控温达稳",
            category="黑体",
            description="设定目标温度并等待连续稳定窗口",
            required_resource_kind="blackbody",
            params=(
                ParamDef("target_c", "float", 25.0, "C", description="目标温度"),
                ParamDef("tolerance_c", "float", 0.1, "C", description="容差"),
                ParamDef("stable_window_ms", "int", 3000, "ms", description="稳定窗口"),
                ParamDef("timeout_ms", "int", 60000, "ms", description="超时时间"),
            ),
            outputs=(OutputPortDef("actual_c", "float", unit="C"), OutputPortDef("stable", "bool")),
        ),
        ModuleSpec(
            module_id="capture.acquire",
            name="采集一批 RAW",
            category="采集",
            description="采集指定帧数并落盘提交",
            required_resource_kind="camera",
            params=(
                ParamDef("frames", "int", 100, "frames", description="采集帧数"),
                ParamDef("discard", "int", 12, "frames", description="过渡弃帧数"),
            ),
            outputs=(OutputPortDef("batch_ref", "artifact"),),
        ),
        ModuleSpec(
            module_id="analysis.noise3d",
            name="Noise3D / 指标评价",
            category="分析",
            description="对已提交 RAW 批次计算均值与 3D 噪声指标",
            inputs=(InputPortDef("batch_ref", "artifact", required=True),),
            outputs=(
                OutputPortDef("mean_dn", "float", unit="DN"),
                OutputPortDef("noise3d_total", "float", unit="DN"),
            ),
        ),
        ModuleSpec(
            module_id="flow.countdown",
            name="倒计时等待",
            category="控制流",
            description="等待指定毫秒数（支持协作式取消）",
            allow_manual=False,
            params=(ParamDef("duration_ms", "int", 1000, "ms", description="等待时长"),),
        ),
        ModuleSpec(
            module_id="flow.manual_gate",
            name="人工判定介入",
            category="控制流",
            description="先执行判定子步骤（采集/指标），再倒数等待人工判定：通过 / 重采 / 跳过 / 失败（可暂停倒计时）",
            is_container=True,
            allow_manual=False,
            params=(
                ParamDef(
                    "prompt",
                    "str",
                    "请核对图像与指标后选择：通过 / 重采 / 跳过 / 失败",
                    description="判定提示语",
                ),
                ParamDef("timeout_s", "float", 10.0, "s", description="自动通过等待时间"),
                ParamDef("max_retries", "int", 5, description="最大重采次数"),
                ParamDef("allow_auto_pass", "bool", True, description="倒计时结束自动通过"),
                ParamDef(
                    "only_when",
                    "str",
                    "",
                    description="仅条件满足时弹出人工判定（留空表示每次弹窗）",
                ),
            ),
            outputs=(
                OutputPortDef("decision", "str"),
                OutputPortDef("attempts", "int"),
                OutputPortDef("passed", "bool"),
                OutputPortDef("triggered", "bool", description="本次是否触发了人工弹窗等待"),
            ),
        ),
        ModuleSpec(
            module_id="flow.loop",
            name="循环容器",
            category="控制流",
            description="按固定次数重复执行子节点",
            is_container=True,
            allow_manual=False,
            params=(
                ParamDef("count", "int", 1, description="循环次数"),
                ParamDef("var_name", "str", "i", description="循环变量名"),
            ),
        ),
        ModuleSpec(
            module_id="flow.branch",
            name="条件分支",
            category="控制流",
            description="根据条件表达式选择执行 THEN 或 ELSE 分支",
            is_container=True,
            allow_manual=False,
            params=(
                ParamDef("condition", "str", "prev_ok == True", description="条件表达式"),
            ),
        ),
        ModuleSpec(
            module_id="flow.branch.then",
            name="THEN (成立分支)",
            category="控制流",
            description="条件成立时执行的子步骤容器",
            is_container=True,
            allow_manual=False,
        ),
        ModuleSpec(
            module_id="flow.branch.else",
            name="ELSE (否则分支)",
            category="控制流",
            description="条件不成立时执行的子步骤容器",
            is_container=True,
            allow_manual=False,
        ),
        ModuleSpec(
            module_id="flow.gateway",
            name="多路条件网关",
            category="控制流",
            description="按顺序评估各 flow.branch 子节点，执行第一个命中的分支；default 或空条件分支作为兜底",
            is_container=True,
            allow_manual=False,
        ),
        ModuleSpec(
            module_id="flow.exit_loop",
            name="跳出循环",
            category="控制流",
            description="提前结束最近一层循环（可带条件）；不在循环内时为空操作",
            is_container=False,
            allow_manual=False,
            params=(
                ParamDef("condition", "str", "", description="跳出条件（空 = 无条件跳出）"),
            ),
            outputs=(OutputPortDef("exited", "bool"),),
        ),
        ModuleSpec(
            module_id="flow.parallel",
            name="并发分支",
            category="控制流",
            description="并行执行全部直接子节点（线程池），任一分支失败则整个并发节点失败",
            is_container=True,
            allow_manual=False,
            params=(
                ParamDef("max_workers", "int", 8, description="最大并发线程数（上限 8）"),
            ),
            outputs=(
                OutputPortDef("branches", "int"),
                OutputPortDef("completed", "int"),
                OutputPortDef("failed", "int"),
            ),
        ),
        ModuleSpec(
            module_id="flow.subflow",
            name="子流程",
            category="控制流",
            description="调用工程内另一个子流程（直接自递归由静态校验拦截，间接递归在运行期拦截）",
            is_container=False,
            allow_manual=False,
            params=(
                ParamDef("subflow_id", "str", "", description="子流程 ID"),
            ),
        ),
        ModuleSpec(
            module_id="script.python",
            name="Python 脚本节点",
            category="扩展",
            description="调用工程内 Python 脚本 run(ctx, inputs, params)；纯计算脚本可选 execution_mode=isolated 隔离子进程",
            params=(
                ParamDef("script_id", "str", "", description="脚本 ID"),
                ParamDef(
                    "execution_mode",
                    "enum",
                    "in_process",
                    "",
                    choices=("in_process", "isolated"),
                    description="执行模式（in_process=主进程；isolated=独立子进程超时/崩溃隔离，不含硬件句柄）",
                ),
                ParamDef("timeout_s", "float", 10.0, "s", description="isolated 模式超时秒数"),
            ),
        ),
    )
    for spec in builtins:
        reg.register(spec)
    return reg
