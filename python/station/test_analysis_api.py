"""Opt-in numeric acceptance for the App ``plugin:ir_quality.rfpn_tn`` metric plugin.

The normal offline suite never needs this file's SDK plugin: enable it with

    IR_APP_RFPN_TN_PLUGIN=<absolute path to ir_rfpn_tn.dll>

When enabled, a missing plugin file, a missing official ``IR_MetricHost*`` export, or an SDK
binding loaded from outside the configured prefix is a **failure**, not a skip.  The NumPy
reference below is independent of the C++ implementation and implements the same clipped 15x15
box window from first principles.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys
import threading
from fractions import Fraction
import unittest
from pathlib import Path

import numpy as np

STATION_DIR = Path(__file__).resolve().parent
if str(STATION_DIR) not in sys.path:
    sys.path.insert(0, str(STATION_DIR))

import analysis_api  # noqa: E402
import irsdk  # noqa: E402
import sdk_binding  # noqa: E402

PLUGIN_ENV = "IR_APP_RFPN_TN_PLUGIN"
PLUGIN_PATH = Path(os.environ[PLUGIN_ENV]).expanduser() if os.environ.get(PLUGIN_ENV) else None
KERNEL = 15
RADIUS = KERNEL // 2


def _reference(mean_map, noise_map, valid_mask):
    """Independent clipped-window reference for the engineering formula."""
    mean = np.asarray(mean_map, dtype=np.float64)
    noise = np.asarray(noise_map, dtype=np.float64)
    mask = np.asarray(valid_mask, dtype=np.uint8)
    rows, cols = mean.shape

    valid = (mask != 0) & np.isfinite(mean) & np.isfinite(noise) & (noise >= 0.0)
    residual = np.zeros((rows, cols), dtype=np.float64)
    for row in range(rows):
        r0 = max(0, row - RADIUS)
        r1 = min(rows, row + RADIUS + 1)
        for col in range(cols):
            c0 = max(0, col - RADIUS)
            c1 = min(cols, col + RADIUS + 1)
            local_valid = valid[r0:r1, c0:c1]
            if not local_valid.any():
                continue
            if valid[row, col]:
                window = mean[r0:r1, c0:c1]
                residual[row, col] = float(mean[row, col] - np.mean(window[local_valid]))

    if not valid.any():
        raise ValueError("reference has no valid pixels")
    r_values = residual[valid]
    n_values = noise[valid]
    residual_mean = float(np.mean(r_values))
    sigma_hf = float(np.std(r_values, ddof=0))
    sigma_t = float(np.sqrt(np.mean(n_values ** 2)))
    if sigma_t == 0.0:
        raise ValueError("reference temporal-noise RMS is zero")
    outlier = np.zeros((rows, cols), dtype=np.uint8)
    if sigma_hf > 0.0:
        outlier[valid] = (np.abs(r_values - residual_mean) > 3.0 * sigma_hf).astype(np.uint8)
    return {
        "residual_map": residual,
        "outlier_mask": outlier,
        "metrics": {
            "hf_rfpn_dn": sigma_hf,
            "tn_rms_dn": sigma_t,
            "ratio": sigma_hf / sigma_t,
            "valid_count": int(np.count_nonzero(valid)),
        },
    }


def _fraction_outlier_mask(residual_map):
    """Exact >3*sigma decision on the binary residual values, independent of the plugin.

    Uses (n*R_i - S)^2 > 9*(n*Q - S^2), with S=sum(R), Q=sum(R^2), evaluated with Fraction.
    """
    values = [Fraction.from_float(float(value)) for value in np.ravel(residual_map)]
    count = len(values)
    total = sum(values, Fraction(0))
    squares = sum((value * value for value in values), Fraction(0))
    threshold = 9 * (count * squares - total * total)
    mask = np.zeros(np.shape(residual_map), dtype=np.uint8)
    for index, value in enumerate(values):
        if (count * value - total) ** 2 > threshold:
            mask.flat[index] = 1
    return mask


def _explicit_sdk_prefix():
    """Return an explicitly configured install/unpacked prefix that owns bindings/python/irsdk.

    Use the App's existing ``sdk_binding._install_prefix`` normalisation so a CMake package path
    (``<prefix>/lib/cmake/IRSDK``) is checked against the same prefix as an install root.
    """
    for variable in ("IRSDK_DIR", "IR_SDK_ROOT"):
        raw = os.environ.get(variable)
        if not raw:
            continue
        prefix = sdk_binding._install_prefix(Path(raw).expanduser()).resolve()
        if (prefix / "bindings" / "python" / "irsdk").is_dir():
            return prefix
    raw = os.environ.get("IR_SDK_BIN_DIR")
    if raw:
        prefix = sdk_binding._install_prefix(
            Path(raw).expanduser().resolve().parent).resolve()
        if (prefix / "bindings" / "python" / "irsdk").is_dir():
            return prefix
    return None


def _misaligned_f64(values):
    """C-contiguous F64 view whose first byte is not 8-byte aligned."""
    source = np.ascontiguousarray(values, dtype=np.float64)
    storage = bytearray(source.nbytes + 1)
    storage[1:] = source.tobytes(order="C")
    view = np.frombuffer(storage, dtype=np.float64, offset=1,
                         count=source.size).reshape(source.shape)
    if view.flags.aligned or not view.flags.c_contiguous:
        raise AssertionError("misaligned fixture did not produce C-contiguous/unaligned F64")
    return view, storage


def _synthetic_case():
    """Edges + holes + non-finite/negative noise + one active outlier + non-zero TN."""
    rows, cols = 23, 27
    row_index = np.arange(rows, dtype=np.float64)[:, None]
    col_index = np.arange(cols, dtype=np.float64)[None, :]
    mean = 100.0 + 1.7 * row_index + 0.9 * col_index + 3.0 * np.sin(col_index / 3.0)
    noise = 2.5 + 0.15 * row_index + 0.05 * col_index

    mask = np.ones((rows, cols), dtype=np.uint8)
    mask[3:6, 4:8] = 0             # hole with finite inputs
    mask[16, 20] = 0               # isolated masked pixel
    mean[8, 9] = np.nan            # non-finite mean behind a non-zero mask
    mean[9, 10] = np.inf
    noise[11, 12] = np.nan         # non-finite noise
    noise[12, 13] = -1.0           # negative noise
    noise[13, 14] = np.inf
    mean[14, 15] = 1000.0          # active 3-sigma outlier
    return mean, noise, mask


@unittest.skipUnless(PLUGIN_PATH is not None,
                     f"opt-in: 设置 {PLUGIN_ENV}=<绝对插件 DLL 路径> 启用 rfpn_tn 数值验收")
class RfpnTnPluginAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not PLUGIN_PATH.is_absolute():
            raise AssertionError(f"{PLUGIN_ENV} 必须是绝对路径: {PLUGIN_PATH}")
        if not PLUGIN_PATH.is_file():
            raise AssertionError(f"{PLUGIN_ENV} 指向的插件文件不存在: {PLUGIN_PATH}")

        # Use the App's existing SDK resolution path (official resolver + one library pair).
        # Do not assume IRSDK_DIR adds /bin: ordinary install prefixes, CMake build directories and
        # packaged SDK layouts all map through load_sdk/default_sdk_dir.
        cls.libs = sdk_binding.load_sdk()
        cls.library_dir = Path(cls.libs.library_dir).resolve()
        for name in sdk_binding._library_names():
            if not (cls.library_dir / name).is_file():
                raise AssertionError(f"App SDK resolution did not find {name} in {cls.library_dir}")
        missing = [name for name in ("IR_MetricHostOpen", "IR_MetricHostRun", "IR_MetricHostClose")
                   if not hasattr(cls.libs.station, name)]
        if missing:
            raise AssertionError(f"IR_station 未导出独立 metric host: {missing}")
        if not hasattr(cls.libs.analysis, "IR_SpatialLowHighPassF64"):
            raise AssertionError("IR_analysis 未导出 IR_SpatialLowHighPassF64")
        if irsdk is not sdk_binding._irsdk:
            raise AssertionError("定向测试必须使用 sdk_binding 已实载的同一个 irsdk 绑定")

        # An explicitly named install/unpacked prefix must supply both halves. This catches the
        # previous false green where bd07863 bindings happily drove a clean 24dc33a library pair.
        # A CMake build/package without bindings keeps the existing library-only verification.
        explicit_prefix = _explicit_sdk_prefix()
        if explicit_prefix is not None:
            expected_binding = (explicit_prefix / "bindings" / "python" / "irsdk").resolve()
            actual_binding = Path(irsdk.__file__).resolve().parent
            if actual_binding != expected_binding:
                raise AssertionError(
                    f"显式 SDK 前缀的绑定被混用: {actual_binding} != {expected_binding}")
            expected_library_dir = sdk_binding._requested_library_dir(explicit_prefix)
            if expected_library_dir is None:
                raise AssertionError(
                    f"显式 SDK 前缀未解析出双库目录: {explicit_prefix}")
            if cls.library_dir != Path(expected_library_dir).resolve():
                raise AssertionError(
                    f"显式 SDK 前缀的双库目录被回退: {cls.library_dir} != "
                    f"{Path(expected_library_dir).resolve()}")

    def test_constant_mean_zero_residual_is_a_valid_engineering_result(self):
        """residual==0 must not filter the Omega domain: zero RFPN is a valid result."""
        mean = np.full((21, 23), 100.0, dtype=np.float64)
        noise = np.full((21, 23), 2.5, dtype=np.float64)
        mask = np.ones((21, 23), dtype=np.uint8)
        mask[2:5, 3:6] = 0
        mean[7, 8] = np.nan
        noise[9, 10] = -1.0
        valid_count = int(np.count_nonzero(
            (mask != 0) & np.isfinite(mean) & np.isfinite(noise) & (noise >= 0.0)))

        result = analysis_api.run_rfpn_tn(self.libs, PLUGIN_PATH, mean, noise, mask)

        self.assertTrue(np.all(result["residual_map"] == 0.0))
        self.assertTrue(np.all(result["outlier_mask"] == 0))
        self.assertEqual(result["metrics"]["hf_rfpn_dn"], 0.0)
        self.assertEqual(result["metrics"]["ratio"], 0.0)
        self.assertAlmostEqual(result["metrics"]["tn_rms_dn"], 2.5, places=12)
        self.assertEqual(result["metrics"]["valid_count"], valid_count)

    def test_tn_rms_stays_stable_at_extreme_scales(self):
        """sqrt(mean(N^2)) must remain finite/non-zero for 1e-200 and 1e200."""
        mean = np.full((21, 23), 100.0, dtype=np.float64)
        mask = np.ones((21, 23), dtype=np.uint8)
        for scale in (1e-200, 1e200):
            with self.subTest(scale=scale):
                noise = np.full((21, 23), scale, dtype=np.float64)
                result = analysis_api.run_rfpn_tn(self.libs, PLUGIN_PATH, mean, noise, mask)
                tn_rms = float(result["metrics"]["tn_rms_dn"])
                self.assertTrue(np.all(result["residual_map"] == 0.0))
                self.assertTrue(np.all(result["outlier_mask"] == 0))
                self.assertEqual(result["metrics"]["hf_rfpn_dn"], 0.0)
                self.assertEqual(result["metrics"]["ratio"], 0.0)
                self.assertEqual(result["metrics"]["valid_count"], mean.size)
                self.assertTrue(np.isfinite(tn_rms) and tn_rms > 0.0, tn_rms)
                self.assertLessEqual(abs(tn_rms - scale) / scale, 1.0e-12)

    def test_misaligned_f64_inputs_are_realigned_before_host(self):
        mean, noise, mask = _synthetic_case()
        mean_view, mean_storage = _misaligned_f64(mean)
        noise_view, noise_storage = _misaligned_f64(noise)
        self.assertFalse(mean_view.flags.aligned)
        self.assertFalse(noise_view.flags.aligned)
        self.assertTrue(mean_view.flags.c_contiguous and noise_view.flags.c_contiguous)

        reference = _reference(mean, noise, mask)
        result = analysis_api.run_rfpn_tn(
            self.libs, PLUGIN_PATH, mean_view, noise_view, mask)

        # Keep the bytearray owners alive across the C call; the result must be values, not aliases.
        self.assertTrue(mean_storage and noise_storage)
        residual_error = float(np.max(np.abs(
            result["residual_map"] - reference["residual_map"])))
        outlier_mismatches = int(np.count_nonzero(
            result["outlier_mask"] != reference["outlier_mask"]))
        scalar_keys = ("hf_rfpn_dn", "tn_rms_dn", "ratio", "valid_count")
        scalar_error = max(
            abs(float(result["metrics"][key]) - float(reference["metrics"][key]))
            for key in scalar_keys)
        self.assertLessEqual(residual_error, 1.0e-12,
                             f"misaligned residual max abs error {residual_error:.3e}")
        self.assertEqual(outlier_mismatches, 0)
        self.assertLessEqual(scalar_error, 1.0e-12,
                             f"misaligned scalar max abs error {scalar_error:.3e}")

    def test_outlier_threshold_equality_is_not_strict_exceedance(self):
        # 2x5 all-window residual set {9.9, -1.1 x9}: mean 0, sigma 3.3, 3*sigma == 9.9.
        # Permute the bright pixel and include one zero-noise pixel so valid_count/TN are locked.
        noise = np.ones((2, 5), dtype=np.float64)
        noise[0, 1] = 0.0
        expected_tn = float(np.sqrt(9.0 / 10.0))
        for position in ((0, 0), (0, 4), (1, 2)):
            with self.subTest(position=position):
                mean = np.zeros((2, 5), dtype=np.float64)
                mean[position] = 11.0
                result = analysis_api.run_rfpn_tn(
                    self.libs, PLUGIN_PATH, mean, noise, np.ones((2, 5), dtype=np.uint8))
                self.assertTrue(np.all(result["outlier_mask"] == 0),
                                "3*sigma equality must not be a strict exceedance")
                self.assertEqual(result["metrics"]["valid_count"], 10)
                self.assertAlmostEqual(result["metrics"]["tn_rms_dn"], expected_tn, places=12)
                self.assertLessEqual(
                    abs(result["metrics"]["hf_rfpn_dn"] - 3.3) / 3.3, 1.0e-12)

        # Provably strict: 1x11 clipped 15x15 window has a bright residual well beyond 3*sigma.
        mean = np.zeros((1, 11), dtype=np.float64)
        mean[0, 0] = 11.0
        result = analysis_api.run_rfpn_tn(
            self.libs, PLUGIN_PATH, mean, np.ones((1, 11)), np.ones((1, 11), dtype=np.uint8))
        residual = result["residual_map"]
        sigma = float(np.std(residual, ddof=0))
        self.assertGreater(float(residual[0, 0]), 3.0 * sigma)
        self.assertEqual(int(np.count_nonzero(result["outlier_mask"])), 1)
        self.assertEqual(int(result["outlier_mask"][0, 0]), 1)
        self.assertEqual(result["metrics"]["valid_count"], 11)
        self.assertGreater(result["metrics"]["hf_rfpn_dn"], 0.0)

    def test_outlier_strict_gt_three_sigma_matches_exact_binary_criterion(self):
        # 4x5, two 10 DN pixels + eighteen 0 DN pixels: residual set {9,9,-1x18},
        # sigma=3 and the two bright residuals are exactly 3*sigma.
        spacing = np.spacing(10.0)
        base = np.zeros((4, 5), dtype=np.float64)
        base.flat[:2] = 10.0
        plus = base.copy()
        plus.flat[0] += 32.0 * spacing
        minus = base.copy()
        minus.flat[0] -= 32.0 * spacing
        permuted = np.zeros((4, 5), dtype=np.float64)
        permuted.flat[[0, 4]] = 10.0
        permuted.flat[0] += 32.0 * spacing

        cases = (
            ("equality", base, 0, None),
            ("plus_32_spacing", plus, 1, (0, 0)),
            ("minus_32_spacing", minus, 1, None),
            ("permuted_plus_32_spacing", permuted, 1, (0, 0)),
        )
        for name, mean, expected_count, must_mark in cases:
            with self.subTest(case=name):
                result = analysis_api.run_rfpn_tn(
                    self.libs, PLUGIN_PATH, mean, np.ones((4, 5)),
                    np.ones((4, 5), dtype=np.uint8))
                exact = _fraction_outlier_mask(result["residual_map"])
                self.assertTrue(
                    np.array_equal(result["outlier_mask"], exact),
                    f"{name}: plugin={result['outlier_mask'].ravel().tolist()} "
                    f"exact={exact.ravel().tolist()}")
                self.assertEqual(int(np.count_nonzero(exact)), expected_count)
                self.assertEqual(result["metrics"]["valid_count"], 20)
                if must_mark is not None:
                    self.assertEqual(int(result["outlier_mask"][must_mark]), 1)

    def test_exact_predicate_catches_sub_dd_bound_exceedance(self):
        # 1x53, only 18 masked pixels. The +1 residual is a real >3*sigma exceedance whose exact
        # squared difference (~9.5e-30) is below a fixed DD roundoff bound; the exact dyadic
        # fallback must still mark it. Fraction on the actual returned binary64 residual is truth.
        mean = np.zeros((1, 53), dtype=np.float64)
        noise = np.ones((1, 53), dtype=np.float64)
        mask = np.zeros((1, 53), dtype=np.uint8)
        indices = [0, 7, 14, 28, 29] + list(range(40, 53))
        mask[0, indices] = 1
        mean[0, 0] = mean[0, 14] = -(2.0 ** -100)
        mean[0, 28] = 1.0
        mean[0, 29] = -1.0

        result = analysis_api.run_rfpn_tn(self.libs, PLUGIN_PATH, mean, noise, mask)
        valid = mask != 0
        exact = _fraction_outlier_mask(result["residual_map"][valid])
        self.assertTrue(
            np.array_equal(result["outlier_mask"][valid], exact),
            f"plugin={result['outlier_mask'][valid].ravel().tolist()} "
            f"exact={exact.ravel().tolist()}")
        self.assertEqual(int(np.count_nonzero(exact)), 1)
        self.assertEqual(int(result["outlier_mask"][0, 28]), 1)
        self.assertEqual(result["metrics"]["valid_count"], 18)

    def test_hf_sigma_stays_stable_at_extreme_scales(self):
        # Same 2x5 equality pattern scaled to 1.1e-200 and 1.1e200.
        for scale in (1e-201, 1e199):
            with self.subTest(scale=scale):
                mean = np.zeros((2, 5), dtype=np.float64)
                mean[0, 0] = 11.0 * scale
                result = analysis_api.run_rfpn_tn(
                    self.libs, PLUGIN_PATH, mean, np.ones((2, 5)),
                    np.ones((2, 5), dtype=np.uint8))
                expected_sigma = 3.3 * scale
                self.assertTrue(np.isfinite(result["metrics"]["hf_rfpn_dn"]))
                self.assertGreater(result["metrics"]["hf_rfpn_dn"], 0.0)
                self.assertLessEqual(
                    abs(result["metrics"]["hf_rfpn_dn"] - expected_sigma) / expected_sigma,
                    1.0e-12)
                self.assertAlmostEqual(result["metrics"]["tn_rms_dn"], 1.0, places=12)
                self.assertEqual(result["metrics"]["valid_count"], 10)
                self.assertTrue(np.all(result["outlier_mask"] == 0))

    def test_plugin_matches_independent_numpy_reference(self):
        mean, noise, mask = _synthetic_case()
        reference = _reference(mean, noise, mask)
        result = analysis_api.run_rfpn_tn(
            self.libs, PLUGIN_PATH, mean, noise, mask, cancel_event=threading.Event())

        self.assertEqual(result["method"], "plugin:ir_quality.rfpn_tn")
        self.assertEqual(Path(result["plugin_path"]), PLUGIN_PATH.resolve())
        self.assertEqual(result["residual_map"].shape, mean.shape)
        self.assertEqual(result["outlier_mask"].shape, mean.shape)

        residual_error = float(np.max(np.abs(
            result["residual_map"] - reference["residual_map"])))
        outlier_mismatches = int(np.count_nonzero(
            result["outlier_mask"] != reference["outlier_mask"]))
        scalar_keys = ("hf_rfpn_dn", "tn_rms_dn", "ratio", "valid_count")
        scalar_error = max(
            abs(float(result["metrics"][key]) - float(reference["metrics"][key]))
            for key in scalar_keys)
        print(
            f"\n[rfpn_tn] plugin={PLUGIN_PATH.resolve()}\n"
            f"[rfpn_tn] residual_max_abs_error={residual_error:.3e} "
            f"outlier_mismatches={outlier_mismatches} "
            f"scalar_max_abs_error={scalar_error:.3e} "
            f"valid_count={result['metrics']['valid_count']}")

        self.assertLessEqual(residual_error, 1.0e-12,
                             f"residual max abs error {residual_error:.3e}")
        self.assertEqual(outlier_mismatches, 0)
        self.assertLessEqual(scalar_error, 1.0e-12,
                             f"scalar max abs error {scalar_error:.3e}")
        self.assertEqual(int(result["metrics"]["valid_count"]),
                         reference["metrics"]["valid_count"])
        self.assertGreater(int(result["metrics"]["valid_count"]), 0)
        self.assertGreater(float(result["metrics"]["hf_rfpn_dn"]), 0.0)
        self.assertGreater(float(result["metrics"]["tn_rms_dn"]), 0.0)
        self.assertGreater(int(np.count_nonzero(result["outlier_mask"])), 0)

    def test_all_invalid_and_zero_tn_are_rejected_without_publication(self):
        mean, noise, mask = _synthetic_case()

        all_invalid_mask = np.zeros_like(mask)
        with self.assertRaises(sdk_binding.SdkCallError) as invalid:
            analysis_api.run_rfpn_tn(self.libs, PLUGIN_PATH, mean, noise, all_invalid_mask)
        self.assertEqual(invalid.exception.status, irsdk.IR_COMPUTATION_FAILED)
        self.assertIn("valid", str(invalid.exception).lower())

        zero_noise = np.zeros_like(noise)
        with self.assertRaises(sdk_binding.SdkCallError) as zero_tn:
            analysis_api.run_rfpn_tn(self.libs, PLUGIN_PATH, mean, zero_noise, mask)
        self.assertEqual(zero_tn.exception.status, irsdk.IR_COMPUTATION_FAILED)
        self.assertIn("noise", str(zero_tn.exception).lower())

    def test_pre_cancelled_run_keeps_ir_cancelled_sdk_error(self):
        mean, noise, mask = _synthetic_case()
        cancel_event = threading.Event()
        cancel_event.set()
        with self.assertRaises(sdk_binding.SdkCallError) as cancelled:
            analysis_api.run_rfpn_tn(
                self.libs, PLUGIN_PATH, mean, noise, mask, cancel_event=cancel_event)
        self.assertEqual(cancelled.exception.status, irsdk.IR_CANCELLED)
        self.assertIn("cancel", str(cancelled.exception).lower())

    def test_cancel_probe_exception_fails_closed_with_diagnostic(self):
        class ExplodingCancel:
            def is_set(self):
                raise RuntimeError("cancel probe exploded")

        mean, noise, mask = _synthetic_case()
        with self.assertRaises(sdk_binding.SdkCallError) as failure:
            analysis_api.run_rfpn_tn(
                self.libs, PLUGIN_PATH, mean, noise, mask, cancel_event=ExplodingCancel())
        self.assertEqual(failure.exception.status, irsdk.IR_COMPUTATION_FAILED)
        self.assertIn("cancel probe exploded", str(failure.exception))


if __name__ == "__main__":
    unittest.main()
