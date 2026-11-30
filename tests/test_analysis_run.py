import json

import numpy as np
import pytest

from irworkbench.analysis_run import AnalysisInput, AnalysisRequest, run_analysis
from test_analysis import sdk


def test_statistics_archives_masked_sample_noise_and_capture_provenance(sdk, tmp_path):
    source = tmp_path / "capture"
    source.mkdir()
    raw = source / "frames.raw"
    np.array([[[10, 20]], [[14, 26]]], dtype="<u2").tofile(raw)
    (source / "frames.csv").write_text("frame_index\n0\n1\n", encoding="utf-8")
    (source / "record.json").write_text(json.dumps({
        "status": "completed", "measurement_class": "live", "dut": "TC002A",
        "sdk_build_id": sdk.build_id, "requested_settings": {"integration_us": 5000},
        "batches": [{"raw": "frames.raw", "stamps": "frames.csv", "observed_frame_hz": 50}],
    }), encoding="utf-8")
    mask = tmp_path / "mask.npz"
    np.savez(mask, blind=np.array([[0, 1]], dtype=np.uint8))
    request = AnalysisRequest("statistics", AnalysisInput(raw, width=2, height=1),
                              blind_mask=AnalysisInput(mask, key="blind"), sample_std=True)

    result = run_analysis(sdk.libraries.library_dir.parent, request, tmp_path / "runs")

    assert result.record == json.loads((result.directory / "record.json").read_text(encoding="utf-8"))
    assert result.record["status"] == "completed"
    assert result.record["measurement_class"] == "offline_analysis"
    assert result.record["sdk_build_id"] == sdk.build_id
    assert result.record["parameters"]["ddof"] == 1
    assert result.record["metrics"]["mean_dn"] == 12
    assert result.record["metrics"]["temporal_noise_dn"] == pytest.approx(np.sqrt(8))
    evidence = result.record["inputs"]["evaluation"]["capture"]
    assert evidence["measurement_class"] == "live"
    assert evidence["requested_settings"] == {"integration_us": 5000}
    assert evidence["batch"]["observed_frame_hz"] == 50
    with np.load(result.directory / result.record["maps_npz"]) as maps:
        np.testing.assert_allclose(maps["mean_map"], [[12, np.nan]])
        np.testing.assert_allclose(maps["noise_map"], [[np.sqrt(8), np.nan]])


@pytest.mark.parametrize("evaluation_key", ["evaluation", "low.npy"])
def test_nuc_applies_calibration_to_an_independent_npz_member(sdk, tmp_path, evaluation_key):
    path = tmp_path / "inputs.npz"
    low = np.array([[10, 20], [30, 40]])
    high = low + [[10, 20], [30, 40]]
    independent = low + (high - low) / 3
    np.savez(path, low=low, high=high, **{evaluation_key: independent})
    request = AnalysisRequest("nuc", AnalysisInput(path, key=evaluation_key),
                              low=AnalysisInput(path, key="low"), high=AnalysisInput(path, key="high"),
                              save_maps=False)

    result = run_analysis(sdk.libraries.library_dir.parent, request, tmp_path / "runs")

    assert result.record["status"] == "completed"
    assert result.record["maps_npz"] is None
    np.testing.assert_allclose(result.maps["nuc_mean_map"], low.mean() + (high.mean() - low.mean()) / 3)


def test_nonfinite_nuc_result_archives_a_failed_terminal_record(sdk, tmp_path):
    path = tmp_path / "overflow.npz"
    np.savez(path, low=np.array([[0., 1.]]), high=np.array([[1e-300, 2.]]),
             evaluation=np.array([[1e300, 1.]]))
    request = AnalysisRequest("nuc", AnalysisInput(path, key="evaluation"),
                              low=AnalysisInput(path, key="low"), high=AnalysisInput(path, key="high"))

    result = run_analysis(sdk.libraries.library_dir.parent, request, tmp_path / "runs")

    assert result.record == json.loads((result.directory / "record.json").read_text(encoding="utf-8"))
    assert result.record["status"] == "failed"
    assert result.record["finished_utc"]
    assert "finite" in result.record["diagnostic"]
    assert result.record["maps_npz"] is None
    assert not result.maps and not (result.directory / "maps.npz").exists()


def test_nuc_rejects_reusing_the_same_resolved_npz_member(sdk, tmp_path):
    low = tmp_path / "low.npz"
    high = tmp_path / "high.npz"
    np.savez(low, mean=np.ones((2, 2)))
    np.savez(high, mean=np.full((2, 2), 2))
    request = AnalysisRequest("nuc", AnalysisInput(low), low=AnalysisInput(low, key="mean"),
                              high=AnalysisInput(high))

    result = run_analysis(sdk.libraries.library_dir.parent, request, tmp_path / "runs")

    assert result.record["status"] == "failed"
    assert "distinct" in result.record["diagnostic"]
    assert not result.maps
    assert not list(result.directory.glob("*.npz"))


def test_analysis_cancel_is_archived_before_loading_any_data(tmp_path):
    request = AnalysisRequest("noise3d", AnalysisInput(tmp_path / "does-not-exist.npz"))

    result = run_analysis(tmp_path / "no-sdk", request, tmp_path / "runs", cancelled=lambda: True)

    assert result.record["status"] == "cancelled"
    assert result.record["inputs"]["evaluation"]["path"].endswith("does-not-exist.npz")
    assert not result.maps
    assert not list(result.directory.glob("*.npz"))


def test_burst_archives_estimators_and_actual_temperatures(sdk, tmp_path):
    path = tmp_path / "independent.npz"
    np.savez(path, low=np.array([[10, 20]], dtype=np.uint16), high=np.array([[20, 40]], dtype=np.uint16),
             evaluation=np.array([[[11, 27]], [[15, 29]]], dtype=np.uint16))
    request = AnalysisRequest("burst", AnalysisInput(path, key="evaluation"),
                              low=AnalysisInput(path, key="low"), high=AnalysisInput(path, key="high"),
                              low_temp_c=20, high_temp_c=40, evaluation_temp_c=30, volts_per_dn=0.001)

    result = run_analysis(sdk.libraries.library_dir.parent, request, tmp_path / "runs")

    assert result.record["status"] == "completed"
    metrics = result.record["metrics"]
    assert metrics["estimated_netd_mk"] == pytest.approx(2000)
    assert metrics["tn_mean_dn"] == 1.5
    assert metrics["tn_rms_dn"] == pytest.approx(np.sqrt(2.5))
    assert metrics["rfpn_dn"] == pytest.approx(0.75)
    assert metrics["rfpn_denoised_dn"] == 0
    assert result.record["units"]["estimated_netd_mk"] == "mK"
    assert result.record["parameters"]["delta_t_c"] == 20
    assert result.record["parameters"]["evaluation_temp_c"] == 30
    np.testing.assert_allclose(result.maps["nuc_mean_map"], [[19.5, 21]])


def test_blind_analysis_preserves_classification_polarity(sdk, tmp_path):
    path = tmp_path / "independent.npz"
    np.savez(path, low=np.array([[10, 20]]), high=np.array([[20, 40]]),
             evaluation=np.array([[[11, 27]], [[15, 29]]], dtype=np.uint16))
    request = AnalysisRequest("blind_threshold", AnalysisInput(path, key="evaluation"),
                              low=AnalysisInput(path, key="low"), high=AnalysisInput(path, key="high"),
                              response_min_dn=10, response_max_dn=15, noise_max_dn=1)

    result = run_analysis(sdk.libraries.library_dir.parent, request, tmp_path / "runs")

    assert result.record["status"] == "completed"
    assert result.record["metrics"]["bad_pixel_count"] == 2
    np.testing.assert_array_equal(result.maps["response_blind_mask"], [[0, 1]])
    np.testing.assert_array_equal(result.maps["noise_blind_mask"], [[1, 0]])
    np.testing.assert_array_equal(result.maps["total_blind_mask"], [[1, 1]])
    np.testing.assert_array_equal(result.maps["valid_mask"], [[0, 0]])


def test_raw_inputs_cannot_substitute_npz_keys_for_independence(sdk, tmp_path):
    path = tmp_path / "input.raw"
    np.array([[10, 20]], dtype="<u2").tofile(path)
    request = AnalysisRequest("nuc", AnalysisInput(path, key="evaluation", width=2, height=1),
                              low=AnalysisInput(path, key="low", width=2, height=1),
                              high=AnalysisInput(path, key="high", width=2, height=1))

    result = run_analysis(sdk.libraries.library_dir.parent, request, tmp_path / "runs")

    assert result.record["status"] == "failed"
    assert "NPZ" in result.record["diagnostic"]


@pytest.mark.parametrize(("field", "declared", "width", "height", "data_type"), [
    ("width", 2, 4, 1, "u16"),
    ("height", 4, 2, 2, "u16"),
    ("frames", 3, 2, 2, "u16"),
    ("data_type", "u16", 2, 2, "u32"),
])
def test_analysis_rejects_raw_inputs_inconsistent_with_capture_record(
    sdk, tmp_path, field, declared, width, height, data_type,
):
    capture = tmp_path / "capture"
    batch = capture / "batch_a"
    batch.mkdir(parents=True)
    raw = batch / "frames.raw"
    np.arange(8, dtype="<u2").tofile(raw)
    (capture / "record.json").write_text(json.dumps({
        "status": "completed", "batches": [{"raw": "batch_a/frames.raw", field: declared}],
    }), encoding="utf-8")
    request = AnalysisRequest("statistics", AnalysisInput(raw, width=width, height=height, data_type=data_type))

    result = run_analysis(sdk.libraries.library_dir.parent, request, tmp_path / "runs")

    assert result.record["status"] == "failed"
    assert field in result.record["diagnostic"]
    assert result.record["inputs"]["evaluation"]["capture"]["batch"][field] == declared


def test_burst_rejects_conflicting_capture_settings(sdk, tmp_path):
    def capture(name, pixels, tint):
        folder = tmp_path / name
        folder.mkdir()
        raw = folder / "frames.raw"
        np.asarray(pixels, dtype="<u2").tofile(raw)
        (folder / "record.json").write_text(json.dumps({
            "status": "completed", "dut": "TC002A", "requested_settings": {"integration_us": tint},
            "batches": [{"raw": "frames.raw"}],
        }), encoding="utf-8")
        return AnalysisInput(raw, width=2, height=1)

    low = capture("low", [[10, 20]], 5000)
    high = capture("high", [[20, 40]], 5000)
    evaluation = capture("evaluation", [[11, 27], [15, 29]], 1000)
    request = AnalysisRequest("burst", evaluation, low=low, high=high, low_temp_c=20,
                              high_temp_c=40, volts_per_dn=0.001)

    result = run_analysis(sdk.libraries.library_dir.parent, request, tmp_path / "runs")

    assert result.record["status"] == "failed"
    assert "integration_us" in result.record["diagnostic"]
    assert result.record["inputs"]["evaluation"]["capture"]["requested_settings"]["integration_us"] == 1000
