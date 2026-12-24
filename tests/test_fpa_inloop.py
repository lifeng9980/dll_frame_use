import csv
import importlib.util
from pathlib import Path

import numpy as np
import pytest

from ir_test_runner.direct_hardware import DirectHardwareSession


SCRIPT = Path(__file__).parents[1] / "examples/ws1000-fpa-inloop/run_headless.py"
spec = importlib.util.spec_from_file_location("inloop", SCRIPT)
inloop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inloop)


def test_flicker_strict_thresholds_and_common_mode():
    frames = np.full((500, 2, 2), 500, dtype=np.uint16)
    frames[:, 0, 0] += 300
    frames[100:] += 180
    for start, count, amplitude in [(100, 16, 70), (200, 15, 71), (300, 16, 71)]:
        frames[start:start + count, 0, 0] += amplitude
        frames[start:start + count, 1, 1] -= amplitude
    rows = inloop.flicker_rows(frames)
    assert [row["flicker_count"] for row in rows] == [0, 0, 2, 0]
    assert rows[2]["flicker_percent"] == 50
    assert rows[3]["org_mean_dn"] == 755
    assert rows[3]["temporal_rms_dn"] == 0
    with pytest.raises(ValueError):
        inloop.flicker_rows(frames[:-1])


class OfflineStation(DirectHardwareSession):
    def __init__(self):
        super().__init__(None)
        self.mode = "hardware"
        self.station = {
            "capture": {"height": 2, "width": 3},
            "devices": {"supply": {"kind": "it6332a", "connection": {"port": "offline"}}},
            "power": {
                "cooler": {"device_id": "supply", "channel": 1},
                "detector": {"device_id": "supply", "channel": 2},
            },
        }
        self.steps = ["voltage", "clock", "config", "timing", "sample", "phase"]
        self.calls = []
        self.power_on = True
        self.ack = True
        self.source = "fx3"
        self.closed = False

    def power_read(self, ctx, params):
        channel = self._resolve_power_target(params)["channel"]
        return {"output_enabled": self.power_on, "channel": channel, "voltage_v": 5, "current_a": 1}

    def detector_init(self, ctx, params):
        return {"mode": "hardware", "ack_ok": self.ack, "steps": self.steps, "writes": 6, **params}

    def detector_set_gpol(self, ctx, params):
        return {"mode": "hardware", "ack_ok": True, **params}

    def capture_open(self, ctx, params):
        return {"backend": "fx3", "valid_bits": 16}

    def capture_acquire_batch(self, ctx, params):
        size = params["frames"]
        self.calls.append((size, params["discard"]))
        ref = str(len(self.calls))
        frames = np.full((size, 2, 3), 100, dtype=np.uint16)
        if size == 100:
            amplitude = [5, 9, 1, 2, 3, 4, 5, 8, 7, 6][len(self.calls) - 1]
            frames[::2] += amplitude * 2
        self._store_batch(ref, frames)
        return {"batch_ref": ref, "source": self.source, "discarded": params["discard"],
                "pixel_inverted": True}

    def close(self):
        self.closed = True
        super().close()


@pytest.fixture
def station(monkeypatch):
    monkeypatch.delenv("IR_RAW_REPLAY_DIR", raising=False)
    session = OfflineStation()
    monkeypatch.setattr(inloop, "DirectHardwareSession", lambda *args, **kwargs: session)
    return session


def test_headless_report_and_stable_selection(tmp_path, station):
    inloop.main(["--real", "--station", "offline", "--output", str(tmp_path)])
    assert station.calls == [(100, 3)] * 10 + [(500, 12)]
    assert station.closed and not station._batches
    assert {path.name for path in tmp_path.iterdir()} == {"summary.csv", "selection.csv", "report.html"}
    with (tmp_path / "selection.csv").open(encoding="utf-8-sig") as stream:
        selected = [row for row in csv.DictReader(stream) if row["selected"] == "True"]
    assert len(selected) == 1 and selected[0]["batch"] == "1"
    assert float(selected[0]["temporal_rms_dn"]) == 5
    html = (tmp_path / "report.html").read_text(encoding="utf-8")
    assert "DELTA_T" in html and "5.025189 DN" in html and "27.5 °C" in html


@pytest.mark.parametrize("field,value", [
    ("power_on", False), ("ack", False), ("source", "simulation"), ("steps", ["voltage"]),
])
def test_refuse_missing_evidence(tmp_path, station, field, value):
    setattr(station, field, value)
    with pytest.raises(RuntimeError):
        inloop.main(["--real", "--station", "offline", "--output", str(tmp_path)])
    assert station.closed and not station._batches
    assert len(station.calls) == (1 if field == "source" else 0)
    assert not list(tmp_path.iterdir())


def test_output_collision_precedes_station_open(tmp_path):
    old = tmp_path / "report.html"
    old.write_text("previous", encoding="utf-8")
    with pytest.raises(FileExistsError):
        inloop.main(["--real", "--station", "missing", "--output", str(tmp_path)])
    assert old.read_text(encoding="utf-8") == "previous"


def test_reject_modified_recipe():
    project = inloop.load_project(inloop.PROJECT)
    project.flows[0].nodes[3].params.clear()
    with pytest.raises(ValueError):
        inloop.validate_recipe(project)


@pytest.mark.parametrize("override", [{"valid_bits": 14}, {"replay_dir": "offline"}, {"width": 4}])
def test_invalid_capture_configuration(tmp_path, station, override):
    station.station["capture"].update(override)
    with pytest.raises(RuntimeError):
        inloop.main(["--real", "--station", "offline", "--output", str(tmp_path)])
    assert station.closed and not list(tmp_path.iterdir())


@pytest.mark.parametrize("alias", [False, True])
def test_refuse_shared_output(station, alias):
    station.station["power"]["detector"]["channel"] = 1
    if alias:
        station.station["devices"]["alias"] = {"kind": "it6332a", "connection": {"port": "OFFLINE"}}
        station.station["power"]["detector"]["device_id"] = "alias"
    with pytest.raises(ValueError):
        inloop.measure(station)


def test_refuse_incomplete_station_steps(station):
    station.station["detector"] = {"steps": ["voltage", "clock", "config"]}
    with pytest.raises(ValueError):
        inloop.measure(station)
