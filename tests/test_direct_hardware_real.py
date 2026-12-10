"""Real-driver wiring for ``ir_test_runner.direct_hardware`` (mocked drivers, no hardware).

The session must be able to run a Workbench ``station.local.json`` flow end to end with
``PowerDriver`` / ``DetectorDriver`` / ``Fx3LiveCapture`` / ``VisaDmmDriver`` from
``ir_test_runner.hardware_drivers``: every station path is relative to the profile folder
and no pre-flight gate may block a flow.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from ir_test_designer.core.project import ResourceSpec
from ir_test_runner import direct_hardware
from ir_test_runner.context import RunContext


STATION_ID = "tc002a-dp100-udp6730"
VISA_ADDRESS = "USB0::0x05E6::0x6500::04412345::INSTR"
FRAME_HEIGHT = 512
FRAME_WIDTH = 640


# --------------------------------------------------------------------------- helpers


def _fake_frames(count: int, height: int = 8, width: int = 8) -> np.ndarray:
    """Deterministic RAW frames shared by the fake driver and the assertions."""
    return np.stack(
        [np.full((height, width), 2000 + index, dtype="uint16") for index in range(count)]
    )


def _write(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _write_station(root: Path) -> Path:
    """Realistic Workbench station profile using only station-relative paths."""
    for relative in (
        "sdk/IR_station.dll",
        "drivers/dp100_bridge.dll",
        "drivers/aru_vcl.dll",
        "config/tc002a.profile.json",
        "config/tc002a.features.json",
    ):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x00")
    _write(root / "config" / "tc002a.profile.json", {"width": FRAME_WIDTH, "height": FRAME_HEIGHT})
    _write(root / "config" / "tc002a.features.json", {"bad_pixels": 0})
    return _write(
        root / "station.local.json",
        {
            "station_id": STATION_ID,
            "sdk_prefix": "sdk",
            "devices": {
                "dp100_main": {
                    "kind": "dp100",
                    "connection": {
                        "driver_path": "drivers/dp100_bridge.dll",
                        "driver_id": "dp100_bridge",
                        "driver_config": {
                            "dll_path": "drivers/dp100_bridge.dll",
                            "serial": "DP100-TC002A-0001",
                            "timeout_ms": 1500,
                        },
                    },
                },
                "it6332a_main": {
                    "kind": "it6332a",
                    "connection": {"port": "USB0::0x2A8D::0x1102::MY5678::INSTR"},
                },
                "udp6730_cam": {"kind": "udp6730", "connection": {"ip": "192.168.1.50"}},
                "dmm6500_main": {
                    "kind": "dmm6500",
                    "connection": {"address": VISA_ADDRESS},
                },
            },
            "roles": {
                "res_det_pwr": {"device_id": "dp100_main", "params": {"channel": 1}},
                "res_cooler_pwr": {"device_id": "it6332a_main", "params": {"channel": 2}},
                "res_cam": {"device_id": "udp6730_cam"},
                "res_dmm": {"device_id": "dmm6500_main"},
            },
            "power": {
                "detector": {
                    "channel": 1,
                    "voltage_v": 5.0,
                    "current_limit_a": 0.8,
                },
                "cooler": {
                    "channel": 2,
                    "voltage_v": 12.0,
                    "current_limit_a": 2.0,
                },
            },
            "blackbody": {"kind": "pcn7-lt", "connection": {"port": "COM3"}},
            "detector": {
                "kind": "tc002a",
                "profile": "config/tc002a.profile.json",
                "features": "config/tc002a.features.json",
                "boot_wait_ms": 1200,
            },
            "capture": {
                "name": "FX3",
                "backend": "fx3",
                "prefix": "fx3",
                "height": FRAME_HEIGHT,
                "width": FRAME_WIDTH,
                "dll_path": "drivers/aru_vcl.dll",
            },
            "dmm": {"kind": "dmm6500", "timeout_ms": 2500},
        },
    )


def _project_resources() -> list[ResourceSpec]:
    return [
        ResourceSpec(id="res_det_pwr", name="探测器电源", kind="power_supply", role="res_det_pwr"),
        ResourceSpec(
            id="res_cooler_pwr", name="制冷机电源", kind="power_supply", role="res_cooler_pwr"
        ),
        ResourceSpec(id="res_cam", name="FX3 相机", kind="camera", role="res_cam"),
        ResourceSpec(
            id="res_dmm",
            name="万用表",
            kind="dmm",
            role="res_dmm",
            params={"address": VISA_ADDRESS},
        ),
    ]


class _Recorder:
    """Capture every driver call so the exact wiring can be asserted."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def record(self, owner: str, method: str, *args: Any, **kwargs: Any) -> None:
        self.records.append({"owner": owner, "method": method, "args": args, "kwargs": kwargs})

    def of(self, owner: str, method: str | None = None) -> list[dict[str, Any]]:
        return [
            record
            for record in self.records
            if record["owner"] == owner and (method is None or record["method"] == method)
        ]


@pytest.fixture()
def hardware(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Install a fake ``ir_test_runner.hardware_drivers`` module and record its calls."""
    recorder = _Recorder()
    record = recorder.record
    fx3_instances: list[Any] = []

    class PowerDriver:
        def __init__(self, sdk_dll_path: Any, abi: Any = None) -> None:
            record("power", "__init__", sdk_dll_path, abi)
            self.sdk_dll_path = sdk_dll_path

        @staticmethod
        def device_kind(device_cfg: dict[str, Any]) -> str:
            return str(device_cfg.get("kind") or "").strip().lower()

        def set_output(
            self, device_cfg: dict[str, Any], channel: int, **kwargs: Any
        ) -> dict[str, Any]:
            record("power", "set_output", device_cfg, channel, **kwargs)
            enabled = bool(kwargs.get("enabled"))
            return {
                "voltage_v": 4.98 if enabled else 0.0,
                "current_a": 0.42 if enabled else 0.0,
                "output_enabled": enabled,
            }

        def read(self, device_cfg: dict[str, Any], channel: int) -> Any:
            record("power", "read", device_cfg, channel)
            return SimpleNamespace(voltage_v=5.01, current_a=0.4, output_enabled=True)

    class DetectorDriver:
        def __init__(self) -> None:
            record("detector", "__init__")

        def init_detector(
            self,
            detector_cfg: dict[str, Any],
            station_dir: str,
            sdk_dll_path: Any = None,
            integration_us: int | None = None,
            frame_hz: int | None = None,
        ) -> dict[str, Any]:
            record(
                "detector",
                "init_detector",
                detector_cfg,
                station_dir,
                sdk_dll_path=sdk_dll_path,
                integration_us=integration_us,
                frame_hz=frame_hz,
            )
            return {"ack_ok": True, "steps": ["reset", "configure"], "firmware": "tc002a-1.4.2"}

    class Fx3LiveCapture:
        def __init__(self, capture_cfg: dict[str, Any], sdk_prefix: str, **kwargs: Any) -> None:
            record("fx3", "__init__", capture_cfg, sdk_prefix, **kwargs)
            self.capture_cfg = capture_cfg
            self.sdk_prefix = sdk_prefix
            self.backend = kwargs.get("backend")
            self.frames = [np.full((FRAME_HEIGHT, FRAME_WIDTH), 1000 + i, dtype="uint16") for i in range(3)]
            fx3_instances.append(self)

        def open(self) -> None:
            record("fx3", "open")

        def pop_latest_frame(self) -> Any | None:
            record("fx3", "pop_latest_frame")
            return self.frames.pop(0) if self.frames else None

        def acquire_batch(
            self, frame_count: int, discard_count: int, timeout_ms: int
        ) -> np.ndarray:
            record("fx3", "acquire_batch", frame_count, discard_count, timeout_ms)
            return _fake_frames(frame_count)

        def stop(self) -> None:
            record("fx3", "stop")

    class VisaDmmDriver:
        def __init__(
            self,
            visa_resource: str = "",
            timeout_ms: int = 3000,
            resource_manager: Any = None,
        ) -> None:
            record(
                "dmm",
                "__init__",
                visa_resource=visa_resource,
                timeout_ms=timeout_ms,
                resource_manager=resource_manager,
            )
            self.visa_resource = visa_resource

        def read(self, mode: str = "dcv") -> Any:
            record("dmm", "read", mode=mode)
            return "5.0123"

        def close(self) -> None:
            record("dmm", "close")

    module = SimpleNamespace(
        PowerDriver=PowerDriver,
        DetectorDriver=DetectorDriver,
        Fx3LiveCapture=Fx3LiveCapture,
        VisaDmmDriver=VisaDmmDriver,
    )
    monkeypatch.setattr(direct_hardware, "_driver_module", lambda: module)
    return SimpleNamespace(module=module, recorder=recorder, fx3_instances=fx3_instances)


# --------------------------------------------------------------------------- wiring


def test_workbench_station_dispatches_every_real_driver(tmp_path: Path, hardware: SimpleNamespace) -> None:
    station = _write_station(tmp_path)
    session = direct_hardware.DirectHardwareSession(station)
    session.map_project_resources(SimpleNamespace(resources=_project_resources()))
    handlers = session.handlers()
    ctx = RunContext()

    # -- no pre-flight blockers at all -------------------------------------
    assert session.mode == "hardware"
    assert session.load_error == ""
    assert session.describe() == f"工位：{STATION_ID}（硬件）"
    assert session._hardware_dll() == (tmp_path / "sdk" / "IR_station.dll").resolve()

    # -- power: role -> power.detector / power.cooler channels -------------
    detector_power = handlers["power.set_output"](
        ctx,
        {
            "resource_id": "res_det_pwr",
            "enabled": True,
            "voltage_v": 5.0,
            "current_limit_a": 0.8,
            "_output_to_vars": {"voltage_v": "det_voltage"},
        },
    )
    set_calls = hardware.recorder.of("power", "set_output")
    assert len(set_calls) == 1
    config, channel = set_calls[0]["args"]
    assert channel == 1
    # DP100 is output-only: the driver contract forbids writing setpoints.
    assert set_calls[0]["kwargs"] == {"enabled": True}
    assert config["role"] == "detector"
    assert config["kind"] == "dp100"
    assert config["device_id"] == "dp100_main"
    assert config["channel"] == 1
    assert config["station_dir"] == str(tmp_path.resolve())
    assert config["sdk_dll"] == str((tmp_path / "sdk" / "IR_station.dll").resolve())
    assert config["connection"]["driver_config"]["dll_path"] == str(
        (tmp_path / "drivers" / "dp100_bridge.dll").resolve()
    )
    assert config["connection"]["driver_config"]["serial"] == "DP100-TC002A-0001"
    assert detector_power["output_enabled"] is True
    assert detector_power["voltage_v"] == pytest.approx(4.98)
    assert detector_power["current_a"] == pytest.approx(0.42)
    assert detector_power["setpoint_v"] == pytest.approx(5.0)
    assert ctx.vars["det_voltage"] == pytest.approx(4.98)
    assert session.runtime_vars["det_voltage"] == pytest.approx(4.98)

    cooler_power = handlers["power.set_output"](
        ctx, {"resource_id": "res_cooler_pwr", "enabled": True, "voltage_v": 12.0}
    )
    cooler_call = hardware.recorder.of("power", "set_output")[1]
    cooler_config, cooler_channel = cooler_call["args"]
    assert cooler_channel == 2
    assert cooler_config["role"] == "cooler"
    assert cooler_config["kind"] == "it6332a"
    # IT6332A is a setpoint device: both setpoints travel with the enable command.
    assert cooler_call["kwargs"] == {
        "enabled": True,
        "voltage_v": 12.0,
        "current_limit_a": 2.0,
    }
    assert cooler_power["setpoint_v"] == pytest.approx(12.0)
    assert cooler_power["current_limit_a"] == pytest.approx(2.0)

    reading = handlers["power.read"](ctx, {"resource_id": "res_det_pwr"})
    read_config, read_channel = hardware.recorder.of("power", "read")[0]["args"]
    assert read_channel == 1 and read_config["role"] == "detector"
    assert reading["voltage_v"] == pytest.approx(5.01)
    assert reading["current_a"] == pytest.approx(0.4)
    assert reading["output_enabled"] is True

    # -- detector: profile/features resolved, no inline power gate ---------
    power_calls_before = len(hardware.recorder.of("power"))
    detector = handlers["detector.init"](ctx, {"integration_us": 8000, "frame_hz": 60})
    init_call = hardware.recorder.of("detector", "init_detector")[0]
    detector_cfg, station_dir = init_call["args"]
    assert station_dir == str(tmp_path.resolve())
    assert detector_cfg["profile"] == str((tmp_path / "config" / "tc002a.profile.json").resolve())
    assert detector_cfg["features"] == str((tmp_path / "config" / "tc002a.features.json").resolve())
    assert init_call["kwargs"]["sdk_dll_path"] == str(
        (tmp_path / "sdk" / "IR_station.dll").resolve()
    )
    assert init_call["kwargs"]["integration_us"] == 8000
    assert init_call["kwargs"]["frame_hz"] == 60
    assert detector["ack_ok"] is True
    assert detector["steps"] == ["reset", "configure"]
    assert detector["mode"] == "hardware"
    assert len(hardware.recorder.of("power")) == power_calls_before  # never gates on power

    # -- capture: FX3 stays open for live streaming ------------------------
    opened = handlers["capture.open"](ctx, {})
    fx3_init = hardware.recorder.of("fx3", "__init__")[0]
    assert fx3_init["args"][1] == str((tmp_path / "sdk").resolve())
    assert fx3_init["kwargs"] == {"backend": "fx3"}
    assert fx3_init["args"][0]["dll_path"] == str((tmp_path / "drivers" / "aru_vcl.dll").resolve())
    assert hardware.recorder.of("fx3", "open")
    assert opened["opened"] is True and opened["backend"] == "fx3"

    frame = session.pop_latest_frame()
    assert isinstance(frame, np.ndarray)
    assert frame.shape == (FRAME_HEIGHT, FRAME_WIDTH)
    assert frame.dtype == np.uint16
    assert session.pop_latest_frame() is not None
    assert session.pop_latest_frame() is not None
    assert session.pop_latest_frame() is None  # no new frame: the poller simply skips

    batch = handlers["capture.acquire_batch"](ctx, {"frames": 4, "discard": 1})
    acquire_call = hardware.recorder.of("fx3", "acquire_batch")[0]
    assert acquire_call["args"] == (4, 1, 10000)
    expected = np.subtract(np.uint16(65535), _fake_frames(4), dtype=np.uint16)
    assert batch["pixel_inverted"] is True
    assert batch["shape"] == [4, 8, 8]
    assert batch["dtype"] == "uint16"
    assert batch["mean_dn"] == pytest.approx(float(expected.astype("float64").mean()))
    assert len(batch["preview_curve"]) == 8

    noise = handlers["analysis.noise3d"](ctx, {"batch_ref": batch["batch_ref"]})
    assert noise["batch_ref"] == batch["batch_ref"]
    assert noise["frames"] == 4
    assert noise["mean_dn"] == pytest.approx(float(expected.astype("float64").mean()))
    assert noise["noise3d_total"] == pytest.approx(float(expected.astype("float64").std()))
    assert noise["noise3d_total"] > 0.0

    # -- stop releases the streaming handle ---------------------------------
    stopped = handlers["capture.stop"](ctx, {})
    assert stopped["stopped"] is True and stopped["opened"] is False
    assert len(hardware.recorder.of("fx3", "stop")) == 1
    assert session.pop_latest_frame() is None

    # -- DMM: project resource address, no simulation fallback -------------
    dmm = handlers["dmm.read"](ctx, {"resource_id": "res_dmm", "mode": "dcv"})
    dmm_init = hardware.recorder.of("dmm", "__init__")[0]
    assert dmm_init["kwargs"] == {
        "visa_resource": VISA_ADDRESS,
        "timeout_ms": 2500,
        "resource_manager": None,
    }
    assert hardware.recorder.of("dmm", "read")[0]["kwargs"] == {"mode": "dcv"}
    assert dmm["value"] == pytest.approx(5.0123)
    assert dmm["unit"] == "V"
    assert dmm["voltage_v"] == pytest.approx(5.0123)
    assert dmm["valid"] is True
    assert session.mode == "hardware"

    handlers["dmm.read"](ctx, {"resource_id": "res_dmm", "mode": "dcv"})
    assert len(hardware.recorder.of("dmm", "__init__")) == 1  # driver is reused

    # -- close is idempotent and releases the DMM --------------------------
    session.close()
    assert len(hardware.recorder.of("dmm", "close")) == 1
    total = len(hardware.recorder.records)
    session.close()
    assert len(hardware.recorder.records) == total


def test_capture_batch_auto_opens_and_dmm_auto_discovers(tmp_path: Path, hardware: SimpleNamespace) -> None:
    bridge = tmp_path / "drivers" / "dp100_bridge.dll"
    bridge.parent.mkdir(parents=True, exist_ok=True)
    bridge.write_bytes(bytes(1))
    station = _write(
        tmp_path / "station.local.json",
        {
            "station_id": "auto-discover",
            "devices": {"dp100_main": {"kind": "dp100"}},
            "power": {
                "kind": "dp100",
                "channel": 1,
                "voltage_v": 5.0,
                "driver_path": "drivers/dp100_bridge.dll",
            },
            "detector": {"kind": "tc002a"},
            "capture": {"name": "FX3", "height": 64, "width": 32},
        },
    )
    session = direct_hardware.DirectHardwareSession(station)
    handlers = session.handlers()
    ctx = RunContext()

    assert session.mode == "hardware" and session.load_error == ""

    # Flat power section: the whole section is the device config, channel 1.
    handlers["power.set_output"](ctx, {"enabled": True, "voltage_v": 5.0})
    set_call = hardware.recorder.of("power", "set_output")[0]
    config, channel = set_call["args"]
    assert channel == 1
    assert config["kind"] == "dp100"
    assert config["sdk_dll"].endswith("dp100_bridge.dll")  # resolved from the profile folder
    assert set_call["kwargs"] == {"enabled": True}  # output-only device

    # acquire_batch opens the FX3 implicitly; no backend kwarg when unset.
    batch = handlers["capture.acquire_batch"](ctx, {"frames": 2, "discard": 0})
    fx3_init = hardware.recorder.of("fx3", "__init__")[0]
    assert fx3_init["kwargs"] == {}
    assert fx3_init["args"][1] == ""
    assert hardware.recorder.of("fx3", "open")
    assert batch["frames"] == 2 and batch["source"] == "fx3"

    # No visa resource anywhere -> VisaDmmDriver("") auto-discovers USB*::INSTR.
    dmm = handlers["dmm.read"](ctx, {"mode": "dci"})
    dmm_init = hardware.recorder.of("dmm", "__init__")[0]
    assert dmm_init["kwargs"]["visa_resource"] == ""
    assert dmm_init["kwargs"]["timeout_ms"] == 3000
    assert dmm["mode"] == "dci" and dmm["unit"] == "A"
    assert dmm["current_a"] == pytest.approx(5.0123)
    assert session.mode == "hardware"

    session.close()
    assert len(hardware.recorder.of("fx3", "stop")) == 1
    assert len(hardware.recorder.of("dmm", "close")) == 1


def test_pop_latest_frame_simulates_only_when_capture_is_open() -> None:
    session = direct_hardware.DirectHardwareSession(None)
    handlers = session.handlers()
    ctx = RunContext()

    assert session.pop_latest_frame() is None
    handlers["capture.open"](ctx, {})
    frame = session.pop_latest_frame()
    assert isinstance(frame, np.ndarray)
    assert frame.ndim == 2 and frame.dtype == np.uint16
    handlers["capture.stop"](ctx, {})
    assert session.pop_latest_frame() is None
    session.close()


def test_resolve_sdk_dll_finds_bin_subdir_under_sdk_prefix(tmp_path: Path) -> None:
    sdk_bin = tmp_path / "dist" / "sdk" / "bin"
    sdk_bin.mkdir(parents=True)
    dll = sdk_bin / "IR_station.dll"
    dll.write_bytes(b"MZ")
    station_file = tmp_path / "station.local.json"
    station_file.write_text('{"sdk_prefix": "dist/sdk"}', encoding="utf-8")

    found = direct_hardware.resolve_sdk_dll({"sdk_prefix": "dist/sdk"}, station_file)
    assert found == dll.resolve()
