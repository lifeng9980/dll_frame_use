"""Offline tests for the unified IR SDK ctypes binding (``sdk_binding``) and the analysis wrappers.

Covers: DLL version probing, every struct ``ctypes.sizeof`` assertion, the C ABI functions the
station relies on, and the traceability metadata shared by ``result.json`` / ``summary.json``.
No hardware and no repository ``.raw`` files: replay frames live in a temp directory.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import csv
import ctypes as c
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

STATION_DIR = Path(__file__).resolve().parent
if str(STATION_DIR) not in sys.path:
    sys.path.insert(0, str(STATION_DIR))

import analysis_api  # noqa: E402
import sdk_binding as sdk  # noqa: E402
from bench import Bench  # noqa: E402

SDK_BIN_DIR = Path(os.environ.get("IR_SDK_BIN_DIR")
                   or (STATION_DIR.parents[2] / "dll_frame" / "实验" / "build-release" / "bin"))
SDK_READY = (SDK_BIN_DIR / "IR_station.dll").is_file() and (SDK_BIN_DIR / "IR_analysis.dll").is_file()

REQUIRED_STATION_API = (
    "IR_StationVersion", "IR_RequestStop", "IR_StopFrames", "IR_SetFrameQueueCapacity",
    "IR_GetCaptureStats", "IR_MeasureDetectorCurrent", "IR_WaitPowerCurrentStable",
    "IR_OpenFrames", "IR_StartFrames", "IR_ReadFrames", "IR_CloseFrames", "IR_FlushFrames",
    "IR_OpenDevice", "IR_CloseDevice",
)
REQUIRED_ANALYSIS_API = (
    "IR_AnalysisVersion", "IR_BuildTwoPointNucF64", "IR_ApplyAffineMapF64",
    "IR_FrameStatistics", "IR_FrameStatisticsNuc", "IR_Noise3DBuildCalibDn",
    "IR_Noise3DComputeFramesDn", "IR_FlickerDetect", "IR_MapSummaryF64",
    "IR_GbEvaluateMaps", "IR_GjbEvaluateMaps",
)


def _write_replay(directory, frames):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    frames.astype("<u2", copy=False).tofile(directory / "frames.raw")
    with (directory / "frames.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format",
                         "bit_depth", "endianness", "sequence", "timestamp_ns", "time_origin",
                         "lost_frames"])
        for index in range(frames.shape[0]):
            writer.writerow([index, frames.shape[2], frames.shape[1], frames.shape[2] * 2,
                             "RAW16_LE", 16, "little", index + 1, (index + 1) * 20_000_000, 1, 0])
    return directory


class StructLayoutTests(unittest.TestCase):
    def test_every_struct_matches_the_c_abi(self):
        sizes = sdk.verify_struct_sizes()
        self.assertEqual(sizes, sdk.EXPECTED_SIZES)
        self.assertEqual(sdk.STRUCT_SIZES, sdk.EXPECTED_SIZES)
        for name, expected in sdk.EXPECTED_SIZES.items():
            self.assertEqual(c.sizeof(getattr(sdk, name)), expected, name)

    def test_short_aliases_are_the_same_classes(self):
        self.assertIs(sdk.Array, sdk.IRArrayView)
        self.assertIs(sdk.Array, sdk.IRMutableArrayView)
        self.assertIs(sdk.Batch, sdk.IRFrameBatchView)
        self.assertIs(sdk.Source, sdk.IRFrameSourceInfo)
        self.assertIs(sdk.Stamp, sdk.IRFrameStamp)
        self.assertIs(sdk.Geometry, sdk.IRGeometry)
        self.assertIs(sdk.Dmm, sdk.IRDmmReading)
        self.assertIs(sdk.PowerReading, sdk.IRPowerReading)
        self.assertIs(sdk.BlackbodyReading, sdk.IRBlackbodyReading)

    def test_field_aliases_keep_bench_callers_working(self):
        view = sdk.Array(1, 8, sdk.IR_TYPE_U16, 4, 1, 1)
        self.assertEqual(view.type, sdk.IR_TYPE_U16)
        view.type = sdk.IR_TYPE_U32
        self.assertEqual(view.data_type, sdk.IR_TYPE_U32)
        source = sdk.Source(sdk.Geometry(4, 2, 16), sdk.IR_TYPE_U16)
        self.assertEqual(source.type, sdk.IR_TYPE_U16)
        batch = sdk.Batch(view, 16, None, 0)
        self.assertEqual(batch.array.data_type, view.data_type)
        batch.array.frames = 3
        self.assertEqual(batch.pixels.frames, 3)


@unittest.skipUnless(SDK_READY, f"SDK release bin not found: {SDK_BIN_DIR}")
class SdkLibraryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.libs = sdk.load_sdk(SDK_BIN_DIR)

    def test_versions_are_non_empty_utf8_from_the_dlls(self):
        for version in (self.libs.station_version, self.libs.analysis_version):
            self.assertTrue(version)
            version.encode("utf-8")
            self.assertNotIn("\x00", version)
        self.assertEqual(self.libs.station_version.encode("utf-8"),
                         self.libs.station.IR_StationVersion())
        self.assertEqual(self.libs.analysis_version.encode("utf-8"),
                         self.libs.analysis.IR_AnalysisVersion())

    def test_sdk_versions_never_raises(self):
        versions = sdk.sdk_versions(SDK_BIN_DIR)
        self.assertIsNone(versions["error"])
        self.assertEqual(versions["station"], self.libs.station_version)
        self.assertEqual(versions["analysis"], self.libs.analysis_version)

        missing = sdk.sdk_versions(Path(tempfile.gettempdir()) / "ir_sdk_missing_dir")
        self.assertIsNone(missing["station"])
        self.assertIsNone(missing["analysis"])
        self.assertTrue(missing["error"])

    def test_required_api_is_bound_with_the_error_buffer_convention(self):
        for name in REQUIRED_STATION_API:
            self.assertTrue(hasattr(self.libs.station, name), name)
            function = getattr(self.libs.station, name)
            if name in ("IR_StationVersion", "IR_RequestStop"):
                continue
            self.assertEqual(tuple(function.argtypes[-2:]), (c.c_char_p, c.c_int32), name)
            self.assertIs(function.restype, c.c_int32)
        for name in REQUIRED_ANALYSIS_API:
            self.assertTrue(hasattr(self.libs.analysis, name), name)
            function = getattr(self.libs.analysis, name)
            if name == "IR_AnalysisVersion":
                continue
            self.assertEqual(tuple(function.argtypes[-2:]), (c.c_char_p, c.c_int32), name)
            self.assertIs(function.restype, c.c_int32)
        self.assertIsNone(self.libs.station.IR_RequestStop.restype)

    def test_capture_stats_queue_capacity_request_stop_and_stop_frames(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        frames = np.arange(6 * 4 * 4, dtype="<u2").reshape(6, 4, 4)
        bench = Bench({"sdk_dir": str(SDK_BIN_DIR),
                       "raw_source": str(_write_replay(temp / "replay", frames)),
                       "camera": "FX3"})
        self.addCleanup(bench.close)
        pixels, _stamps, summary, _mono = bench.capture(4, 1)
        self.assertEqual(pixels.shape, (4, 4, 4))
        self.assertTrue(np.isfinite(summary[0]))

        stats = bench.capture_stats()
        self.assertEqual(stats["width"], 4)
        self.assertEqual(stats["height"], 4)
        self.assertTrue(stats["running"])
        self.assertEqual(stats["queue_capacity"], 64)
        self.assertGreaterEqual(stats["frames_delivered"], 4)

        # Queue capacity may only change while the source is stopped (IR_BUSY otherwise).
        with self.assertRaisesRegex(RuntimeError, r"IR_SetFrameQueueCapacity \(9\)"):
            bench.set_frame_queue_capacity(128)
        bench.stop_frames()
        self.assertFalse(bench.capture_stats()["running"])
        bench.set_frame_queue_capacity(128)
        self.assertEqual(bench.capture_stats()["queue_capacity"], 128)
        with self.assertRaisesRegex(RuntimeError, "IR_SetFrameQueueCapacity"):
            bench.set_frame_queue_capacity(1)
        bench.set_frame_queue_capacity(64)
        bench.request_stop()  # idle request must be harmless
        self.assertEqual(sdk.call_sdk(self.libs.station, "IR_CloseFrames"), sdk.IR_OK)

    def test_invalid_handle_errors_do_not_touch_hardware(self):
        spec = sdk.IRPowerCurrentStableSpec(12.0, 0.15, 2.0, 0.0, 0.5, 0.1, 0, 0, 3, 10, 1000, 0)
        reading = sdk.IRPowerReading()
        with self.assertRaisesRegex(RuntimeError, r"IR_WaitPowerCurrentStable \(5\)"):
            sdk.call_sdk(self.libs.station, "IR_WaitPowerCurrentStable", 0, 1,
                         c.byref(spec), c.byref(reading))
        current = sdk.IRDetectorCurrentReading()
        with self.assertRaisesRegex(RuntimeError, r"IR_MeasureDetectorCurrent \(5\)"):
            sdk.call_sdk(self.libs.station, "IR_MeasureDetectorCurrent", 0, 0, 0, c.byref(current))

    # ---------------------------------------------------------------- analysis wrappers
    def test_two_point_nuc_and_affine_match_the_documented_formula(self):
        v1 = np.full((4, 4), 1000.0)
        v2 = np.full((4, 4), 1100.0)
        v1[0, 0] = 1200.0
        v2[0, 0] = 1200.0  # zero-difference pixel
        built = analysis_api.build_two_point_nuc(self.libs.analysis, v1, v2)
        mean1, mean2 = float(np.mean(v1)), float(np.mean(v2))
        self.assertAlmostEqual(built["mean_v1"], mean1, places=9)
        self.assertAlmostEqual(built["mean_v2"], mean2, places=9)
        self.assertEqual(built["valid_count"], v1.size)
        normal = v2 != v1
        expected_k = (mean1 - mean2) / (v1[normal] - v2[normal])
        self.assertTrue(np.allclose(built["k_map"][normal], expected_k))
        expected_b = mean1 - expected_k * v1[normal]
        self.assertTrue(np.allclose(built["b_map"][normal], expected_b))
        # Zero-difference pixels follow the library's safeDivide contract: K = 0, B = MeanV1.
        self.assertEqual(built["k_map"][0, 0], 0.0)
        self.assertAlmostEqual(built["b_map"][0, 0], mean1, places=9)

        nuc = analysis_api.apply_affine_map(self.libs.analysis, v2, built["k_map"], built["b_map"])
        self.assertTrue(np.allclose(nuc, built["k_map"] * v2 + built["b_map"]))
        # After NUC every non-degenerate pixel of V2 collapses onto MeanV2.
        self.assertAlmostEqual(float(np.mean(nuc[v2 != v1])), mean2, places=6)
        # The zero-difference pixel keeps the safeDivide result (K=0, B=MeanV1).
        self.assertAlmostEqual(nuc[0, 0], mean1, places=9)

    def test_two_point_nuc_reports_masked_pixels(self):
        v1 = np.full((3, 3), 1000.0)
        v2 = np.full((3, 3), 1100.0)
        mask = np.ones((3, 3), dtype=np.uint8)
        mask[1, 1] = 0
        built = analysis_api.build_two_point_nuc(self.libs.analysis, v1, v2, valid_mask=mask)
        self.assertEqual(built["valid_count"], 8)
        self.assertEqual(built["k_map"][1, 1], 0.0)
        self.assertEqual(built["b_map"][1, 1], 0.0)
        self.assertGreater(built["k_map"][0, 0], 0.0)

    def test_frame_statistics_nuc_matches_frame_statistics(self):
        rng = np.random.default_rng(20261128)
        frames = (1000 + 20 * rng.standard_normal((8, 6, 5))).astype(np.uint16)
        mean_plain, std_plain, _summary = analysis_api.compute_frame_stats(
            self.libs.analysis, frames, sample_std=0)
        nuc = analysis_api.frame_statistics_nuc(
            self.libs.analysis, frames, sample_std=0,
            k_map=np.ones((6, 5)), b_map=np.zeros((6, 5)))
        self.assertTrue(np.allclose(nuc["mean_map"], mean_plain, atol=1e-9))
        self.assertTrue(np.allclose(nuc["std_map"], std_plain, atol=1e-9))
        self.assertTrue(nuc["nuc_applied"])
        dark = analysis_api.frame_statistics_nuc(
            self.libs.analysis, frames, sample_std=1,
            k_map=np.ones((6, 5)), b_map=np.zeros((6, 5)),
            dark_map=np.full((6, 5), 10.0))
        self.assertTrue(np.allclose(dark["mean_map"], mean_plain - 10.0, atol=1e-6))
        self.assertAlmostEqual(dark["mean_dn"], float(np.mean(mean_plain)) - 10.0, places=6)
        with self.assertRaisesRegex(ValueError, "同时提供"):
            analysis_api.frame_statistics_nuc(self.libs.analysis, frames, sample_std=0,
                                              k_map=np.ones((6, 5)))
        with self.assertRaisesRegex(ValueError, "sample_std"):
            analysis_api.frame_statistics_nuc(self.libs.analysis, frames, sample_std=2)

    def test_noise3d_build_calib_masks_and_k_map(self):
        high = np.full((5, 6), 2000.0)
        low = np.full((5, 6), 1000.0)
        rms = np.full((5, 6), 10.0)
        bias = np.full((5, 6), 1000.0)
        rms[2, 3] = 1000.0  # RMS blind pixel
        high[4, 0] = 1000.0  # response blind pixel (response == 0 -> below 0.6 * mean)
        result = analysis_api.build_noise3d_calib(self.libs.analysis, high, low, rms, bias)
        self.assertEqual(result["rms_blind_count"], 1)
        self.assertEqual(result["response_blind_count"], 1)
        self.assertEqual(result["total_blind_count"], 2)
        self.assertEqual(result["valid_count"], 28)
        # response_mean is averaged after the RMS filter but before the response filter:
        # the zero-response pixel still contributes (28 * 1000) / 29.
        self.assertAlmostEqual(result["response_mean"], 28 * 1000.0 / 29, places=6)
        self.assertEqual(int(result["masks"]["total_blind_mask"][2, 3]), 1)
        self.assertEqual(int(result["masks"]["total_blind_mask"][4, 0]), 1)
        self.assertEqual(int(result["masks"]["valid_mask"][0, 0]), 1)
        self.assertEqual(result["k_map"][2, 3], 0.0)
        self.assertAlmostEqual(float(np.mean(result["k_map"][result["masks"]["valid_mask"] == 1])),
                               (28 * 1000.0 / 29) / 1000.0, places=5)

    def test_flicker_detect_flags_the_injected_outlier(self):
        rng = np.random.default_rng(7)
        frames = (1000 + 3 * rng.standard_normal((12, 8, 8))).astype(np.uint16)
        frames[4:, 1, 2] = np.uint16(9000)
        result = analysis_api.flicker_detect(self.libs.analysis, frames, std_dev_multiplier=5.0,
                                             exceed_count_threshold=5)
        self.assertEqual(result["flicker_count"], 1)
        self.assertEqual(int(result["flicker_mask"][1, 2]), 1)
        self.assertEqual(int(result["exceed_count_map"][1, 2]), frames.shape[0] - 4)
        self.assertEqual(result["max_exceed_frames"], frames.shape[0] - 4)
        self.assertEqual(result["valid_pixel_count"], frames.shape[1] * frames.shape[2])
        self.assertGreater(result["flicker_ratio_pct"], 0.0)
        self.assertEqual(result["frame_count"], frames.shape[0])
        with self.assertRaisesRegex(ValueError, "同时提供"):
            analysis_api.flicker_detect(self.libs.analysis, frames, k_map=np.ones((8, 8)))
        with self.assertRaisesRegex(RuntimeError, "IR_FlickerDetect"):
            analysis_api.flicker_detect(self.libs.analysis, frames, exceed_count_threshold=12)

    def test_map_summary_matches_numpy(self):
        rng = np.random.default_rng(11)
        data = 500.0 + 25 * rng.standard_normal((7, 9))
        summary = analysis_api.map_summary(self.libs.analysis, data, valid_mask=None,
                                           percentile_low=5.0, percentile_high=95.0)
        self.assertAlmostEqual(summary["mean"], float(np.mean(data)), places=9)
        self.assertAlmostEqual(summary["pop_std"], float(np.std(data)), places=9)
        self.assertAlmostEqual(summary["sample_std"], float(np.std(data, ddof=1)), places=9)
        self.assertAlmostEqual(summary["span"], float(np.max(data) - np.min(data)), places=9)
        self.assertEqual(summary["valid_count"], data.size)


class TraceabilityTests(unittest.TestCase):
    def test_traceability_metadata_contains_the_five_report_fields(self):
        config = {"sdk_dir": str(SDK_BIN_DIR), "steps": ["voltage"], "b": 2, "a": 1}
        profile = {"schema_version": 1, "detector": {"id": "T"}}
        meta = sdk.traceability_metadata(config, sample_std=0, profile=profile)
        for field in ("sdk_station_version", "sdk_analysis_version", "station_config_hash",
                      "detector_profile_hash", "statistics_mode"):
            self.assertIn(field, meta)
        self.assertEqual(meta["statistics_mode"], "population")
        self.assertEqual(len(meta["station_config_hash"]), 64)
        self.assertEqual(len(meta["detector_profile_hash"]), 64)
        int(meta["station_config_hash"], 16)
        int(meta["detector_profile_hash"], 16)
        if SDK_READY:
            self.assertTrue(meta["sdk_station_version"])
            self.assertTrue(meta["sdk_analysis_version"])

    def test_station_fingerprint_ignores_run_scoped_keys(self):
        base = {"sdk_dir": str(SDK_BIN_DIR), "steps": ["voltage"], "output_dir": "runs-a",
                "raw_source": "C:/tmp/replay-a"}
        other = {**base, "output_dir": "runs-b", "raw_source": "C:/tmp/replay-b"}
        self.assertEqual(sdk.station_config_fingerprint(base),
                         sdk.station_config_fingerprint(other))
        changed = {**base, "sdk_dir": "elsewhere"}
        self.assertNotEqual(sdk.station_config_fingerprint(base),
                            sdk.station_config_fingerprint(changed))
        self.assertIsNone(sdk.station_config_fingerprint(None))

    def test_hashes_are_canonical_and_order_independent(self):
        self.assertEqual(sdk.canonical_sha256({"a": 1, "b": [2, 3]}),
                         sdk.canonical_sha256({"b": [2, 3], "a": 1}))
        self.assertNotEqual(sdk.canonical_sha256({"a": 1}), sdk.canonical_sha256({"a": 2}))
        self.assertEqual(sdk.canonical_json({"b": 1, "a": 2}), '{"a":2,"b":1}')

    def test_statistics_mode_mapping(self):
        self.assertEqual(sdk.statistics_mode(0), "population")
        self.assertEqual(sdk.statistics_mode(1), "sample")
        self.assertEqual(sdk.statistics_mode("0"), "population")
        self.assertEqual(sdk.statistics_mode(2), "sample")


if __name__ == "__main__":
    unittest.main()
