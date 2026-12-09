"""Universal CC detector modules: registry, simulation/hardware wiring, frame_stats aliases.

Covers the five ``detector.*`` CC-protocol nodes (integration time / Gpol / timing /
``0x52`` config field / raw command):

* all sources stay 100% Qt-free (AST guard);
* ``create_default_registry`` exposes the five specs with their documented defaults;
* a simulated flow runs every node through ``RunnerEngine`` and keeps a session-scoped
  shadow state (integration / Gpol / ``0x52`` fields / last CC command);
* the hardware path delegates to ``DetectorDriver`` with resolved parameters and the
  session's shadow ``DetectorConfigProfile``;
* ``analysis.frame_stats`` accepts the legacy ``img_limit`` / ``rms_limit`` aliases while
  ``img_max`` / ``rms_max`` keep precedence (``mean=55607.4 > img_limit=50000`` repro).
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from ir_test_designer.core.modules import create_default_registry
from ir_test_designer.core.project import FlowNodeSpec, ParamSpec, ProjectSpec, new_default_project
from ir_test_runner import direct_hardware, instrument_modules
from ir_test_runner.context import RunContext
from ir_test_runner.direct_hardware import DirectHardwareSession, create_runner_registry
from ir_test_runner.engine import RunnerEngine, RunnerState, default_simulated_handlers
from ir_test_runner.instrument_modules import build_ws1000_instrument_handlers

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

MODULES_PATH = SRC / "ir_test_designer" / "core" / "modules.py"
DIRECT_HARDWARE_PATH = SRC / "ir_test_runner" / "direct_hardware.py"
INSTRUMENT_MODULES_PATH = SRC / "ir_test_runner" / "instrument_modules.py"

ZERO_QT_SOURCES = (MODULES_PATH, DIRECT_HARDWARE_PATH, INSTRUMENT_MODULES_PATH)

FORBIDDEN_MODULE_ROOTS = {"PySide6", "silx", "shiboken6"}
FORBIDDEN_MODULE_PREFIXES = ("ir_test_designer.gui",)

#: The five CC nodes: module id -> (display name, param defaults, expected outputs).
CC_MODULES: dict[str, tuple[str, dict[str, Any], tuple[str, ...]]] = {
    "detector.set_integration_time": (
        "设置积分时间",
        {"integration_us": 5000, "frame_hz": 50, "clock_mhz": 10},
        ("ack_ok", "mode", "integration_us", "frame_hz", "writes"),
    ),
    "detector.set_gpol": (
        "设置 Gpol 偏压",
        {"voltage_v": 3.3},
        ("ack_ok", "voltage_v", "writes"),
    ),
    "detector.set_timing": (
        "设置时钟与相位",
        {"clock_mhz": 10, "phase_ns": 0, "sample_code": 0},
        ("ack_ok", "clock_mhz", "phase_ns", "sample_code", "writes"),
    ),
    "detector.set_config_field": (
        "设置配置位字段 (0x52)",
        {"field_id": "ITR", "value": "0"},
        ("ack_ok", "field_id", "value", "writes"),
    ),
    "detector.send_raw_cmd": (
        "发送自定义 CC 指令",
        {"cmd_hex": "0x52", "payload_hex": "00"},
        ("ack_ok", "cmd_hex", "writes"),
    ),
}


# --------------------------------------------------------------------------- helpers


def _imported_modules(path: Path) -> set[str]:
    """Every absolute module name imported by ``path`` (AST, never executed)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module and not node.level:
                modules.add(node.module)
                modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def _string_constants(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def _node(node_id: str, module_id: str, **params: Any) -> FlowNodeSpec:
    return FlowNodeSpec(
        id=node_id,
        module_id=module_id,
        name=CC_MODULES.get(module_id, ("节点",))[0],
        params=dict(params),
    )


def _project(nodes: list[FlowNodeSpec]) -> ProjectSpec:
    project = new_default_project("CC 协议测试工程")
    project.flows[0].nodes = nodes
    return project


def _engine(session: DirectHardwareSession) -> RunnerEngine:
    return RunnerEngine(registry=create_runner_registry(), handlers=session.handlers())


def _run(session: DirectHardwareSession, nodes: list[FlowNodeSpec], ctx: RunContext | None = None):
    return _engine(session).run(_project(nodes), ctx=ctx)


def _sim_session() -> DirectHardwareSession:
    """Session with no station profile: every detector node must simulate deterministically."""
    session = DirectHardwareSession(None)
    assert session.mode == "simulation"
    assert session.has_hardware is False
    return session


def _write_station(root: Path, *, power: bool = False) -> Path:
    """Workbench station profile with a detector block pointing at a JSONC profile."""
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "tc002a.profile.jsonc").write_text(
        '{"model": "tc002a", /* comment */ "itr": 0}', encoding="utf-8"
    )
    (root / "sdk").mkdir(parents=True, exist_ok=True)
    (root / "sdk" / "IR_station.dll").write_bytes(b"\x00")
    document: dict[str, Any] = {
        "station_id": "cc002a-detector",
        "sdk_prefix": "sdk",
        "devices": {},
        "roles": {},
        "detector": {
            "kind": "tc002a",
            "profile": "config/tc002a.profile.jsonc",
            "boot_wait_ms": 0,
        },
    }
    if power:
        document["detector"]["power"] = {"channel": 1, "voltage_v": 5.0}
    path = root / "station.local.json"
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class _FakeProfile:
    """Stand-in for Pi-CC1's ``DetectorConfigProfile`` (resource-free, records writes)."""

    loaded_paths: list[str] = []

    def __init__(self) -> None:
        self.config_fields: dict[str, str] = {"ITR": "0", "GAIN": "1"}
        self.gpol_v = 3.3
        self.writes: list[tuple[str, str]] = []

    @classmethod
    def from_jsonc_file(cls, path: Path) -> "_FakeProfile":
        profile = cls()
        cls.loaded_paths.append(str(path))
        profile.path = str(path)
        return profile

    def list_fields(self) -> list[dict[str, Any]]:
        return [
            {"field_id": "ITR", "name": "积分时间档位"},
            {"field_id": "GAIN", "name": "增益档位"},
        ]

    def set_field(self, field_id: str, value: str) -> None:
        self.writes.append((field_id, value))
        self.config_fields[field_id] = value


class _FakeDetectorDriver:
    """Mocked ``DetectorDriver`` mirroring Pi-CC1's CC method signatures."""

    instances: list["_FakeDetectorDriver"] = []

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.power_ready_calls = 0
        _FakeDetectorDriver.instances.append(self)

    def _record(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, args, dict(kwargs)))
        return {"ack_ok": True, "writes": 1}

    def init_detector(
        self,
        detector_cfg: dict[str, Any],
        station_dir: str,
        *,
        sdk_dll_path: Any = None,
        integration_us: int | None = None,
        frame_hz: int | None = None,
    ) -> dict[str, Any]:
        def power_ready() -> bool:
            self.power_ready_calls += 1
            return True

        assert power_ready() is True
        self.calls.append(
            (
                "init_detector",
                (detector_cfg, station_dir),
                {"sdk_dll_path": sdk_dll_path, "integration_us": integration_us, "frame_hz": frame_hz},
            )
        )
        return {"ack_ok": True, "steps": ["reset", "configure"], "firmware": "tc002a-1.4.2"}

    def set_integration_time(
        self,
        detector_cfg: dict[str, Any],
        station_dir: str,
        *,
        integration_us: int,
        frame_hz: int = 50,
        clock_mhz: int = 10,
        profile: Any = None,
        sdk_dll_path: Any = None,
        power_ready: Any = None,
    ) -> dict[str, Any]:
        return self._record(
            "set_integration_time",
            (detector_cfg, station_dir),
            {
                "integration_us": integration_us,
                "frame_hz": frame_hz,
                "clock_mhz": clock_mhz,
                "profile": profile,
                "sdk_dll_path": sdk_dll_path,
            },
        )

    def set_gpol(
        self,
        detector_cfg: dict[str, Any],
        station_dir: str,
        *,
        voltage_v: float,
        profile: Any = None,
        sdk_dll_path: Any = None,
        power_ready: Any = None,
    ) -> dict[str, Any]:
        return self._record(
            "set_gpol",
            (detector_cfg, station_dir),
            {"voltage_v": voltage_v, "profile": profile, "sdk_dll_path": sdk_dll_path},
        )

    def set_timing(
        self,
        detector_cfg: dict[str, Any],
        station_dir: str,
        *,
        clock_mhz: int,
        phase_ns: int,
        sample_code: int,
        profile: Any = None,
        sdk_dll_path: Any = None,
        power_ready: Any = None,
    ) -> dict[str, Any]:
        return self._record(
            "set_timing",
            (detector_cfg, station_dir),
            {
                "clock_mhz": clock_mhz,
                "phase_ns": phase_ns,
                "sample_code": sample_code,
                "profile": profile,
                "sdk_dll_path": sdk_dll_path,
            },
        )

    def set_config_field(
        self,
        detector_cfg: dict[str, Any],
        station_dir: str,
        field_id: str,
        value: Any,
        *,
        profile: Any = None,
        sdk_dll_path: Any = None,
        power_ready: Any = None,
    ) -> dict[str, Any]:
        if profile is not None and hasattr(profile, "set_field"):
            profile.set_field(field_id, value)
        return self._record(
            "set_config_field",
            (detector_cfg, station_dir, field_id, value),
            {"profile": profile, "sdk_dll_path": sdk_dll_path},
        )

    def send_raw_cmd(
        self,
        detector_cfg: dict[str, Any],
        station_dir: str,
        cmd_hex: str | int,
        payload_hex: str | bytes,
        *,
        profile: Any = None,
        sdk_dll_path: Any = None,
        power_ready: Any = None,
    ) -> dict[str, Any]:
        return self._record(
            "send_raw_cmd",
            (detector_cfg, station_dir, cmd_hex, payload_hex),
            {"profile": profile, "sdk_dll_path": sdk_dll_path},
        )

    def find(self, name: str) -> tuple[Any, dict[str, Any]] | None:
        for call_name, args, kwargs in self.calls:
            if call_name == name:
                return args, kwargs
        return None


@pytest.fixture()
def hardware(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Install a fake driver module + fake profile model and return the recorder."""
    _FakeDetectorDriver.instances.clear()
    _FakeProfile.loaded_paths.clear()
    module = SimpleNamespace(DetectorDriver=_FakeDetectorDriver)
    monkeypatch.setattr(direct_hardware, "_driver_module", lambda: module)
    monkeypatch.setattr(
        direct_hardware, "_detector_profile_class", lambda: _FakeProfile
    )
    return SimpleNamespace(module=module, driver_cls=_FakeDetectorDriver, profile_cls=_FakeProfile)


# ------------------------------------------------------------------- zero Qt guard


@pytest.mark.parametrize("path", ZERO_QT_SOURCES, ids=lambda p: p.name)
def test_owned_sources_are_zero_qt(path: Path) -> None:
    """AST guard: no Qt import, no GUI layer, no Qt module name in a string literal."""
    assert path.is_file(), path
    for module in _imported_modules(path):
        root = module.split(".")[0]
        assert root not in FORBIDDEN_MODULE_ROOTS, f"{path.name} 引入了 Qt 模块: {module}"
        assert not module.startswith(FORBIDDEN_MODULE_PREFIXES), (
            f"{path.name} 引入了界面层: {module}"
        )
    for literal in _string_constants(path):
        assert not literal.startswith(tuple(FORBIDDEN_MODULE_ROOTS)), (
            f"{path.name} 内出现 Qt 字符串: {literal!r}"
        )


# ---------------------------------------------------------------------- registry


def test_default_registry_exposes_the_five_cc_modules() -> None:
    registry = create_default_registry()
    for module_id, (name, defaults, outputs) in CC_MODULES.items():
        spec = registry.get(module_id)
        assert spec.name == name
        assert spec.category == "探测器", module_id
        assert {param.name: param.default for param in spec.params} == defaults, module_id
        declared = {port.name for port in spec.outputs}
        assert set(outputs) <= declared, f"{module_id} 缺少输出: {set(outputs) - declared}"
        assert spec.description, module_id
    # The runner catalog inherits the same specs and wires one handler for each.
    runner_registry = create_runner_registry()
    session = _sim_session()
    handlers = session.handlers()
    for module_id in CC_MODULES:
        assert runner_registry.has(module_id)
        assert module_id in handlers
    # Pre-existing detector init must stay registered untouched.
    assert registry.get("detector.init").name == "探测器初始化"
    assert handlers["detector.init"]


def test_cc_modules_are_not_container_or_manual_only() -> None:
    registry = create_default_registry()
    for module_id in CC_MODULES:
        spec = registry.get(module_id)
        assert spec.is_container is False
        assert spec.allow_manual is True


# ----------------------------------------------------------- simulation execution


def test_simulation_flow_runs_all_five_cc_modules() -> None:
    session = _sim_session()
    nodes = [
        _node("n_gpol", "detector.set_gpol", voltage_v=3.4),
        _node("n_int", "detector.set_integration_time", integration_us=2000, frame_hz=100),
        _node("n_timing", "detector.set_timing", clock_mhz=20, phase_ns=5, sample_code=2),
        _node("n_field", "detector.set_config_field", field_id="ITR", value="0x3"),
        _node("n_raw", "detector.send_raw_cmd", cmd_hex="0x52", payload_hex="0001"),
    ]
    report = _run(session, nodes)

    assert report.state is RunnerState.COMPLETED, report.error
    assert [item.status for item in report.trace] == ["COMPLETED"] * 5

    state = session.detector_shadow_state()
    assert state["integration_us"] == 2000
    assert state["frame_hz"] == 100
    assert state["gpol_v"] == pytest.approx(3.4)
    assert state["clock_mhz"] == 20
    assert state["phase_ns"] == 5
    assert state["sample_code"] == 2
    assert state["config_fields"] == {"ITR": "0x3"}
    assert state["last_cc_cmd"] == "0x52 0001"

    # Every node published its simulated outputs (mode == "sim") into the session vars.
    for module_id in ("detector.set_timing", "detector.send_raw_cmd"):
        published = session.runtime_vars[module_id]
        assert published["mode"] == "sim"
        assert published["ack_ok"] is True
        assert isinstance(published["writes"], list) and published["writes"]
    assert session.runtime_vars["integration_us"] == 2000
    assert session.runtime_vars["frame_hz"] == 100
    assert session.runtime_vars["gpol_v"] == pytest.approx(3.4)
    assert session.runtime_vars["last_cc_cmd"] == "0x52 0001"


def test_simulation_resolves_parameter_variables_and_text_numbers() -> None:
    session = _sim_session()
    project = _project(
        [
            _node(
                "n_int",
                "detector.set_integration_time",
                integration_us="${it_us}",
                frame_hz="${hz}",
                clock_mhz="20",
            ),
            _node("n_gpol", "detector.set_gpol", voltage_v="3.45"),
        ]
    )
    # ``${it_us}`` arrives as text, ``${hz}`` as a number: both must coerce cleanly.
    project.parameters = [
        ParamSpec(id="prm_it_us", name="it_us", type="str", default="2500"),
        ParamSpec(id="prm_hz", name="hz", type="int", default=100),
    ]

    ctx = RunContext(
        initial_vars={param.name: param.default for param in project.parameters}
    )
    report = _engine(session).run(project, ctx=ctx)

    assert report.state is RunnerState.COMPLETED, report.error
    state = session.detector_shadow_state()
    assert state["integration_us"] == 2500
    assert state["frame_hz"] == 100
    assert state["clock_mhz"] == 20
    assert state["gpol_v"] == pytest.approx(3.45)


def test_simulation_rejects_integration_longer_than_the_frame_period() -> None:
    session = _sim_session()
    report = _run(
        session,
        [_node("n_int", "detector.set_integration_time", integration_us=12000, frame_hz=100)],
    )
    assert report.state is RunnerState.FAILED
    assert "超过帧周期" in report.error
    # A rejected write must never leak into the shadow state.
    assert session.detector_shadow_state()["integration_us"] == 5000

    for bad in (
        {"integration_us": 0, "frame_hz": 50},
        {"integration_us": 5000, "frame_hz": 0},
        {"integration_us": 5000, "frame_hz": 50, "clock_mhz": 0},
    ):
        report = _run(session, [_node("n_bad", "detector.set_integration_time", **bad)])
        assert report.state is RunnerState.FAILED, bad


def test_simulation_config_field_shadow_state_persists_across_nodes() -> None:
    session = _sim_session()
    report = _run(
        session,
        [
            _node("n_field_it", "detector.set_config_field", field_id="ITR", value="0x3"),
            _node("n_field_gain", "detector.set_config_field", field_id="GAIN", value=2),
            _node("n_field_it2", "detector.set_config_field", field_id="ITR", value="4"),
        ],
    )
    assert report.state is RunnerState.COMPLETED, report.error
    assert session.detector_shadow_state()["config_fields"] == {"ITR": "4", "GAIN": "2"}

    fields = {item["field_id"]: item["value"] for item in session.list_detector_fields()}
    assert fields == {"ITR": "4", "GAIN": "2"}

    # An empty field id and a non-numeric value are rejected before any write.
    report = _run(session, [_node("n_empty", "detector.set_config_field", field_id="  ")])
    assert report.state is RunnerState.FAILED
    assert "字段名不能为空" in report.error
    report = _run(session, [_node("n_junk", "detector.set_config_field", value="up")])
    assert report.state is RunnerState.FAILED
    assert "不是合法的数字" in report.error
    assert session.detector_shadow_state()["config_fields"] == {"ITR": "4", "GAIN": "2"}


def test_simulation_send_raw_cmd_rejects_invalid_hex() -> None:
    session = _sim_session()
    cases = [
        ({"cmd_hex": "zz"}, "十六进制"),
        ({"cmd_hex": "0x123"}, "单字节"),
        ({"cmd_hex": ""}, "不能为空"),
        ({"cmd_hex": "0x52", "payload_hex": "abc"}, "偶数字节"),
        ({"cmd_hex": "0x52", "payload_hex": "zz"}, "十六进制"),
    ]
    for params, expected in cases:
        report = _run(session, [_node("n_raw", "detector.send_raw_cmd", **params)])
        assert report.state is RunnerState.FAILED, params
        assert expected in report.error, (params, report.error)
    # Nothing was recorded as the "last CC command" by the rejected writes.
    assert session.detector_shadow_state()["last_cc_cmd"] == ""

    # A valid command still normalizes to upper-case hex.
    output = session.handlers()["detector.send_raw_cmd"](
        RunContext(), {"cmd_hex": "52", "payload_hex": "0x00aa"}
    )
    assert output["cmd_hex"] == "0x52"
    assert output["payload_hex"] == "00AA"
    assert output["mode"] == "sim"
    assert session.detector_shadow_state()["last_cc_cmd"] == "0x52 00AA"


def test_reset_runtime_state_clears_the_detector_shadow_state() -> None:
    session = _sim_session()
    run_context = RunContext()
    session.detector_set_integration_time(
        run_context, {"integration_us": 3000, "frame_hz": 80, "clock_mhz": 15}
    )
    session.detector_set_gpol(run_context, {"voltage_v": 4.2})
    session.detector_set_config_field(
        run_context, {"field_id": "ITR", "value": "0x5"}
    )
    session.detector_send_raw_cmd(
        run_context, {"cmd_hex": "0x52", "payload_hex": "00"}
    )
    assert session.detector_shadow_state()["config_fields"] == {"ITR": "0x5"}

    # Project switch A -> B: nothing of A's detector state may survive.
    session.reset_runtime_state()

    state = session.detector_shadow_state()
    assert state["integration_us"] == 5000
    assert state["frame_hz"] == 50
    assert state["gpol_v"] == pytest.approx(3.3)
    assert state["clock_mhz"] == 10
    assert state["phase_ns"] == 0
    assert state["sample_code"] == 0
    assert state["config_fields"] == {}
    assert state["last_cc_cmd"] == ""
    assert session.runtime_vars == {}
    assert session.list_detector_fields() == []
    # A fresh write after the switch is recorded on the clean shadow again.
    session.detector_set_config_field(run_context, {"field_id": "GAIN", "value": "3"})
    assert session.detector_shadow_state()["config_fields"] == {"GAIN": "3"}


def test_get_detector_profile_degrades_when_the_profile_model_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(direct_hardware, "_detector_profile_class", lambda: None)
    monkeypatch.setattr(direct_hardware, "_driver_module", lambda: None)
    session = DirectHardwareSession(_write_station(tmp_path))
    assert session.has_hardware is True
    assert session.get_detector_profile() is None
    assert session.list_detector_fields() == []
    # The shadow state still works without the profile model.
    output = session.handlers()["detector.set_config_field"](
        RunContext(), {"field_id": "ITR", "value": "7"}
    )
    assert output["ack_ok"] is True
    assert session.detector_shadow_state()["config_fields"] == {"ITR": "7"}
    assert session.list_detector_fields() == [{"field_id": "ITR", "value": "7"}]


def test_detector_profile_is_loaded_once_and_exposed_with_field_specs(
    hardware: SimpleNamespace, tmp_path: Path
) -> None:
    session = DirectHardwareSession(_write_station(tmp_path))
    profile = session.get_detector_profile()
    assert isinstance(profile, hardware.profile_cls)
    assert profile.path == str(tmp_path / "config" / "tc002a.profile.jsonc")
    assert hardware.profile_cls.loaded_paths == [profile.path]
    # Cached: a second access never re-reads the JSONC file.
    assert session.get_detector_profile() is profile
    assert hardware.profile_cls.loaded_paths == [profile.path]

    fields = session.list_detector_fields()
    assert [item["field_id"] for item in fields] == ["ITR", "GAIN"]
    assert fields[0]["name"] == "积分时间档位"
    assert {item["field_id"]: item["value"] for item in fields} == {"ITR": "0", "GAIN": "1"}

    session.handlers()["detector.set_config_field"](
        RunContext(), {"field_id": "ITR", "value": "0x9"}
    )
    # Hardware path: the driver owns the write and the shadow profile/state both track it.
    assert profile.config_fields["ITR"] == "0x9"
    assert profile.writes == [("ITR", "0x9")]
    assert session.detector_shadow_state()["config_fields"] == {"ITR": "0x9"}
    assert {item["field_id"]: item["value"] for item in session.list_detector_fields()} == {
        "ITR": "0x9",
        "GAIN": "1",
    }


# ------------------------------------------------------------ hardware delegation


def test_hardware_cc_nodes_delegate_to_detector_driver(
    hardware: SimpleNamespace, tmp_path: Path
) -> None:
    session = DirectHardwareSession(_write_station(tmp_path, power=True))
    assert session.has_hardware is True
    profile = session.get_detector_profile()
    assert profile is not None

    report = _run(
        session,
        [
            _node("n_init", "detector.init", integration_us=4000, frame_hz=60),
            _node("n_int", "detector.set_integration_time", integration_us=4000, frame_hz=60),
            _node("n_gpol", "detector.set_gpol", voltage_v=3.6),
            _node("n_timing", "detector.set_timing", clock_mhz=25, phase_ns=7, sample_code=1),
            _node("n_field", "detector.set_config_field", field_id="GAIN", value="2"),
            _node("n_raw", "detector.send_raw_cmd", cmd_hex="0x52", payload_hex="00FF"),
        ],
    )
    assert report.state is RunnerState.COMPLETED, report.error
    assert session.runtime_vars["detector.set_gpol"]["mode"] == "hardware"

    driver = hardware.driver_cls.instances[0]
    # ``detector.init`` still runs the proven driver init (with its power_ready probe).
    args, init_kwargs = driver.find("init_detector")
    detector_cfg, station_dir = args
    assert detector_cfg["kind"] == "tc002a"
    assert detector_cfg["power"] == {"channel": 1, "voltage_v": 5.0}
    assert Path(station_dir) == tmp_path
    assert init_kwargs["integration_us"] == 4000
    assert init_kwargs["frame_hz"] == 60
    assert str(init_kwargs["sdk_dll_path"]).endswith("IR_station.dll")
    assert driver.power_ready_calls == 1

    for name, expected in (
        ("set_integration_time", {"integration_us": 4000, "frame_hz": 60, "clock_mhz": 10}),
        ("set_gpol", {"voltage_v": 3.6}),
        ("set_timing", {"clock_mhz": 25, "phase_ns": 7, "sample_code": 1}),
    ):
        args, kwargs = driver.find(name)
        # Every CC call carries the station detector block + the station directory.
        assert args[0]["kind"] == "tc002a", name
        assert Path(args[1]) == tmp_path, name
        assert {key: kwargs[key] for key in expected} == expected, name
        assert kwargs["profile"] is profile, name
        assert str(kwargs["sdk_dll_path"]).endswith("IR_station.dll"), name

    args, kwargs = driver.find("set_config_field")
    assert args[2:] == ("GAIN", "2")
    assert kwargs["profile"] is profile
    assert profile.config_fields["GAIN"] == "2"

    args, kwargs = driver.find("send_raw_cmd")
    assert args[2:] == ("0x52", "00FF")
    assert kwargs["profile"] is profile

    state = session.detector_shadow_state()
    assert state["integration_us"] == 4000
    assert state["gpol_v"] == pytest.approx(3.6)
    assert state["last_cc_cmd"] == "0x52 00FF"
    assert session.runtime_vars["gpol_v"] == pytest.approx(3.6)


def test_hardware_driver_without_the_cc_api_fails_loudly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class LegacyDetectorDriver:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def init_detector(
            self, detector_cfg: dict[str, Any], station_dir: str, **kwargs: Any
        ) -> dict[str, Any]:
            self.calls.append("init_detector")
            return {"ack_ok": True}

    monkeypatch.setattr(
        direct_hardware,
        "_driver_module",
        lambda: SimpleNamespace(DetectorDriver=LegacyDetectorDriver),
    )
    session = DirectHardwareSession(_write_station(tmp_path))
    report = _run(session, [_node("n_gpol", "detector.set_gpol", voltage_v=3.3)])
    assert report.state is RunnerState.FAILED
    assert "不支持 set_gpol" in report.error


def test_detector_init_still_works_in_simulation() -> None:
    session = _sim_session()
    handlers = session.handlers()
    output = handlers["detector.init"](
        RunContext(), {"integration_us": 6000, "frame_hz": 40}
    )
    assert output["ack_ok"] is True
    assert output["integration_us"] == 6000
    assert output["frame_hz"] == 40
    assert output["mode"] == "simulation"


# ------------------------------------------------ analysis.frame_stats aliases fix


def _frame_stats(session: DirectHardwareSession, **params: Any) -> dict[str, Any]:
    handlers = build_ws1000_instrument_handlers(session)
    return handlers["analysis.frame_stats"](RunContext(), {"batch_ref": "ref_cc", **params})


def test_frame_stats_accepts_legacy_limit_aliases() -> None:
    session = _sim_session()
    # Reproduces the field report: mean = 55607.4 DN with img_limit = 50000 must fail.
    session._store_batch("ref_cc", np.full((4, 6, 8), 55607.4, dtype="float64"))
    output = _frame_stats(session, img_limit=50000, rms_limit=300)
    assert output["mean_dn"] == pytest.approx(55607.4)
    # ``img_over_count`` counts pixels of the 2D mean image (6 x 8), not raw frames.
    assert output["img_over_count"] == 6 * 8
    assert output["rms_over_count"] == 0
    assert output["pass_check"] is False

    # In-bounds alias limits pass.
    output = _frame_stats(session, img_limit=60000, rms_limit=300)
    assert output["img_over_count"] == 0
    assert output["rms_over_count"] == 0
    assert output["pass_check"] is True

    # RMS alias: two frames 800 DN apart -> per-pixel RMS == 400 DN.
    session._store_batch(
        "ref_rms",
        np.stack(
            [
                np.full((3, 5), 52000.0, dtype="float64"),
                np.full((3, 5), 52800.0, dtype="float64"),
            ]
        ),
    )
    output = _frame_stats(session, batch_ref="ref_rms", rms_limit=300)
    assert output["rms_mean_dn"] == pytest.approx(400.0)
    assert output["rms_over_count"] == 3 * 5
    output = _frame_stats(session, batch_ref="ref_rms", rms_limit=500)
    assert output["rms_over_count"] == 0


def test_frame_stats_explicit_max_takes_precedence_over_the_legacy_limit() -> None:
    session = _sim_session()
    session._store_batch(
        "ref_cc",
        np.stack(
            [
                np.full((2, 4), 52000.0, dtype="float64"),
                np.full((2, 4), 52800.0, dtype="float64"),
            ]
        ),
    )
    # img_max (60000) wins over img_limit (50000); rms_max (500) wins over rms_limit (300).
    output = _frame_stats(session, img_max=60000, img_limit=50000, rms_max=500, rms_limit=300)
    assert output["img_over_count"] == 0
    assert output["rms_over_count"] == 0
    assert output["pass_check"] is True

    # Explicit *max bounds still act when they are the only ones given.
    output = _frame_stats(session, img_max=50000, rms_max=300)
    assert output["img_over_count"] == 2 * 4
    assert output["rms_over_count"] == 2 * 4
    assert output["pass_check"] is False

    # img_min / rms_min keep working (untouched by the alias fix).
    output = _frame_stats(session, img_min=60000, rms_min=500)
    assert output["img_over_count"] == 2 * 4
    assert output["rms_over_count"] == 2 * 4


def test_frame_stats_aliases_work_through_the_flow_runner() -> None:
    session = _sim_session()
    session._store_batch("ref_cc", np.full((2, 3, 4), 55607.4, dtype="float64"))
    nodes = [_node("n_stats", "analysis.frame_stats", img_limit=50000, rms_limit=300)]
    engine = RunnerEngine(
        registry=create_runner_registry(),
        handlers={**default_simulated_handlers(), **session.handlers()},
    )
    report = engine.run(_project(nodes))
    assert report.state is RunnerState.COMPLETED, report.error
    output = session.runtime_vars["analysis.frame_stats"]
    assert output["img_over_count"] == 3 * 4
    assert output["pass_check"] is False


# --------------------------------------------- real profile model (DetectorConfigProfile)

#: Minimal TC002A-style JSONC profile the real ``DetectorConfigProfile`` can parse.
REAL_PROFILE_JSONC = """
{
  "schema_version": 1,
  "detector": { "id": "TC002A", "name": "TC002A", "revision": "1.0" },
  "integration_time_config": { "mode": "default" },
  "config_data": {
    "command": "0x52",
    "byte_length": "0x02",
    "undefined_bit_value": 0,
    "fields": [
      { "id": "ITR", "name": "积分模式", "start_bit": 0, "bit_length": 1, "value": "0" },
      { "id": "UPCOL", "name": "列翻转", "start_bit": 1, "bit_length": 1, "value": "1" },
      { "id": "GAIN_SEL", "name": "增益", "start_bit": 4, "bit_length": 3, "value": "101" }
    ]
  }
}
"""


def _write_real_profile_station(root: Path) -> Path:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "tc002a.profile.jsonc").write_text(
        REAL_PROFILE_JSONC, encoding="utf-8"
    )
    document = {
        "station_id": "cc002a-real-profile",
        "devices": {},
        "roles": {},
        "detector": {"kind": "tc002a", "profile": "config/tc002a.profile.jsonc"},
    }
    path = root / "station.local.json"
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_real_detector_config_profile_shadow_is_reused_by_the_cc_nodes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile_module = pytest.importorskip("ir_test_runner.detector_profile")
    # No driver module: the CC nodes take the deterministic shadow path, but the *real*
    # profile object still owns the ``0x52`` shadow blob.
    monkeypatch.setattr(direct_hardware, "_driver_module", lambda: None)
    session = DirectHardwareSession(_write_real_profile_station(tmp_path))

    profile = session.get_detector_profile()
    assert isinstance(profile, profile_module.DetectorConfigProfile)
    assert profile.detector_id == "TC002A"

    fields = {item["field_id"]: item for item in session.list_detector_fields()}
    assert set(fields) == {"ITR", "UPCOL", "GAIN_SEL"}
    assert fields["UPCOL"]["name"] == "列翻转"
    assert fields["GAIN_SEL"]["current_int"] == 5
    before = profile.config_data_hex()

    output = session.handlers()["detector.set_config_field"](
        RunContext(), {"field_id": "GAIN_SEL", "value": "0b010"}
    )
    assert output["mode"] == "sim"
    assert output["ack_ok"] is True
    # The packed ``0x52`` blob really changed and the session sees the new value.
    assert profile.config_data_hex() != before
    assert profile.get_field_int("GAIN_SEL") == 2
    assert session.detector_shadow_state()["config_fields"] == {"GAIN_SEL": "0b010"}
    reported = {item["field_id"]: item["value"] for item in session.list_detector_fields()}
    assert reported["GAIN_SEL"] == "0b010"

    # A project switch drops the loaded profile so the next project reloads its own.
    session.reset_runtime_state()
    assert session.detector_shadow_state()["config_fields"] == {}
    reloaded = session.get_detector_profile()
    assert reloaded is not profile
    assert reloaded.get_field_int("GAIN_SEL") == 5


def test_adapted_kwargs_match_the_shipped_detector_driver_signatures() -> None:
    """Contract with Pi-CC1: the handler's parameter aliases bind onto the real methods."""
    pytest.importorskip("ir_test_runner.hardware_drivers")
    from ir_test_runner.hardware_drivers import DetectorDriver

    profile = object()
    shared = {
        "detector_cfg": {"kind": "tc002a"},
        "station_dir": "C:/station",
        "profile": profile,
        "sdk_dll_path": "IR_station.dll",
    }
    expected_by_action = {
        "set_integration_time": {
            "detector_cfg",
            "station_dir",
            "integration_us",
            "frame_hz",
            "clock_mhz",
            "profile",
            "sdk_dll_path",
        },
        "set_gpol": {"detector_cfg", "station_dir", "voltage_v", "profile", "sdk_dll_path"},
        "set_timing": {
            "detector_cfg",
            "station_dir",
            "clock_mhz",
            "phase_ns",
            "sample_code",
            "profile",
            "sdk_dll_path",
        },
        "set_config_field": {
            "detector_cfg",
            "station_dir",
            "field_id",
            "value",
            "profile",
            "sdk_dll_path",
        },
        "send_raw_cmd": {
            "detector_cfg",
            "station_dir",
            "cmd_hex",
            "payload_hex",
            "profile",
            "sdk_dll_path",
        },
    }
    aliases = {
        "set_integration_time": {
            "integration_us": 2000,
            "integration": 2000,
            "frame_hz": 100,
            "frame_rate_hz": 100,
            "clock_mhz": 20,
            "clock": 20,
        },
        "set_gpol": {"voltage_v": 3.3, "voltage": 3.3, "gpol_v": 3.3},
        "set_timing": {
            "clock_mhz": 20,
            "phase_ns": 5,
            "sample_code": 1,
            "clock": 20,
            "phase": 5,
            "sample": 1,
        },
        "set_config_field": {
            "field_id": "ITR",
            "value": "1",
            "name": "ITR",
            "field": "ITR",
        },
        "send_raw_cmd": {
            "cmd_hex": "0x52",
            "payload_hex": "00",
            "cmd": 0x52,
            "payload": b"\x00",
            "cmd_byte": 0x52,
        },
    }
    for action, expected in expected_by_action.items():
        method = getattr(DetectorDriver, action, None)
        assert callable(method), f"DetectorDriver.{action} 缺失"
        picked = direct_hardware._adapt_kwargs(
            method, {**shared, **aliases[action]}
        )
        assert set(picked) == expected, action
        assert picked["profile"] is profile, action
        assert picked["station_dir"] == "C:/station", action
