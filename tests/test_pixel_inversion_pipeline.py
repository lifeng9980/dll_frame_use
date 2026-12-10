"""Single-source pixel inversion (``pixels_inverted``) across display, batch and statistics.

The station's ``image.pixels_inverted`` (optmeas-usb parity) is the one flag that governs
**three** consumers at once:

* the live display path (``pop_latest_display_frame`` — exactly one inversion, never two);
* the batch path (``capture_acquire_batch`` — frames are normalized before they are stored);
* ``analysis.frame_stats`` (consumes those canonical frames and only *reports* the polarity).

The invariant that ties them together: a fixed full-scale inversion is an affine reflection,
so ``mean_dn`` flips to ``65535 - mean_dn`` while the temporal RMS (a standard deviation)
is preserved.  A double inversion, a wrong orientation, or a second flip inside the
statistics module all break one of the assertions below.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from ir_test_runner.context import RunContext
from ir_test_runner.direct_hardware import DirectHardwareSession
from ir_test_runner.hardware_drivers import Fx3LiveCapture
from ir_test_runner.instrument_modules import build_ws1000_instrument_handlers

ROOT = Path(__file__).resolve().parents[1]
ZERO_QT_MODULES = (
    "src/ir_test_runner/direct_hardware.py",
    "src/ir_test_runner/hardware_drivers.py",
    "src/ir_test_runner/instrument_modules.py",
)
FULL_SCALE = 65535.0


# --------------------------------------------------------------------------- helpers
def _station_document(**image: Any) -> dict[str, Any]:
    """Minimal valid Workbench station profile, with an optional ``image`` block."""
    document: dict[str, Any] = {
        "station_id": "tc002a-pixel-polarity",
        "devices": {"cam_fx3": {"kind": "fx3", "connection": {"name": "FX3"}}},
        "power": {"detector": {"channel": 1, "voltage_v": 5.0, "current_limit_a": 0.8}},
        "detector": {"kind": "tc002a"},
        "capture": {"name": "FX3", "backend": "fx3", "height": 8, "width": 8},
    }
    if image:
        document["image"] = image
    return document


def _write_station(tmp_path: Path, document: dict[str, Any], name: str = "station.local.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _sim_session(tmp_path: Path, **image: Any) -> DirectHardwareSession:
    """Station-backed, simulation-executing session (config parsed, no hardware opened)."""
    path = _write_station(tmp_path, _station_document(**image))
    session = DirectHardwareSession(path, simulation=True)
    assert session.station, "station profile must be parsed even in simulation mode"
    return session


def _stats_handlers(session: Any) -> dict[str, Any]:
    return build_ws1000_instrument_handlers(session)


def _stats(session: Any, ctx: RunContext, batch_ref: str) -> dict[str, Any]:
    return _stats_handlers(session)["analysis.frame_stats"](
        ctx,
        {
            "batch_ref": batch_ref,
            "img_min": -1e18,
            "img_max": 1e18,
            "rms_min": -1e18,
            "rms_max": 1e18,
        },
    )


class _Uint16Capture:
    """Capture double returning one fixed RAW ``uint16`` batch (no display slot)."""

    def __init__(self, frames: np.ndarray) -> None:
        self.frames = frames
        self.polarity_calls: list[bool] = []

    def set_pixels_inverted(self, enabled: bool) -> bool:
        self.polarity_calls.append(bool(enabled))
        return bool(enabled)

    def acquire_batch(self, frame_count: int, discard_count: int, timeout_ms: int) -> np.ndarray:
        return self.frames

    def pop_latest_frame(self) -> None:
        return None


class _RecordingCapture:
    """Capture double that records polarity pushes and drained stale frames."""

    def __init__(self) -> None:
        self.values: list[bool] = []
        self.drains = 0

    def set_pixels_inverted(self, enabled: bool) -> bool:
        self.values.append(bool(enabled))
        return bool(enabled)

    def pop_latest_frame(self) -> None:
        self.drains += 1
        return None

    def pop_latest_display_frame(self, invert: bool | None = None) -> None:
        self.drains += 1
        return None


class _RawOnlyCapture:
    """Capture double with RAW frames only (the session must invert exactly once)."""

    def __init__(self, frames: list[np.ndarray]) -> None:
        self._frames = list(frames)

    def pop_latest_frame(self) -> np.ndarray | None:
        return self._frames.pop(0) if self._frames else None


class _PreInvertedCapture:
    """Capture double whose display slot is already inverted by the producer."""

    def __init__(self, raw: np.ndarray, display: np.ndarray) -> None:
        self.raw = raw
        self.display = display
        self.raw_pops = 0
        self.display_pops = 0

    def pop_latest_frame(self) -> np.ndarray:
        self.raw_pops += 1
        return self.raw

    def pop_latest_display_frame(self, invert: bool | None = None) -> np.ndarray:
        self.display_pops += 1
        return self.display


class _PreviewBackend:
    """``Fx3LiveCapture`` backend double: one ``(1, H, W)`` uint16 preview frame."""

    def __init__(self, value: int, shape: tuple[int, int] = (4, 5)) -> None:
        self.pixels = np.full((1, *shape), value, dtype=np.uint16)

    def preview(self) -> SimpleNamespace:
        return SimpleNamespace(pixels=self.pixels)


# --------------------------------------------------------------------------- zero Qt
@pytest.mark.parametrize("relative_path", ZERO_QT_MODULES)
def test_pixel_pipeline_modules_are_zero_qt_by_ast(relative_path: str) -> None:
    tree = ast.parse((ROOT / relative_path).read_text(encoding="utf-8"))
    banned: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = [module] + [f"{module}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in names:
            if name.split(".", 1)[0] in {"PySide6", "PyQt5", "PyQt6", "silx"}:
                banned.append(name)
            elif name == "ir_test_designer.gui" or name.startswith("ir_test_designer.gui."):
                banned.append(name)
    assert banned == [], f"{relative_path} 不得导入 Qt/GUI: {banned}"


# ------------------------------------------------------------------- station config truth
def test_station_image_pixels_inverted_false_is_honoured(tmp_path: Path) -> None:
    session = _sim_session(tmp_path, pixels_inverted=False)

    assert session.pixels_inverted is False
    # Station-scoped mirror, both accepted spellings.
    assert session.runtime_vars["pixels_inverted"] is False
    assert session.runtime_vars["pixel_inverted"] is False

    session.reset_runtime_state()
    assert session.pixels_inverted is False, "工程切换不得丢失工位极性"
    assert session.runtime_vars == {"pixel_inverted": False, "pixels_inverted": False}


def test_unconfigured_station_defaults_to_inverted(tmp_path: Path) -> None:
    session = _sim_session(tmp_path)

    assert session.pixels_inverted is True, "未配置 image.pixels_inverted 时必须默认 True (TC002A)"
    assert session.runtime_vars["pixels_inverted"] is True
    assert session.runtime_vars["pixel_inverted"] is True


def test_capture_section_flag_is_used_when_image_is_absent(tmp_path: Path) -> None:
    document = _station_document()
    document["capture"]["pixels_inverted"] = "false"  # text form must parse to False
    path = _write_station(tmp_path, document, "capture_flag.local.json")

    session = DirectHardwareSession(path, simulation=True)

    assert session.pixels_inverted is False


def test_image_section_wins_over_the_capture_section(tmp_path: Path) -> None:
    document = _station_document(pixels_inverted=True)
    document["capture"]["pixels_inverted"] = False
    path = _write_station(tmp_path, document, "both_flags.local.json")

    session = DirectHardwareSession(path, simulation=True)

    assert session.pixels_inverted is True


# ------------------------------------------------------------------- set_pixels_inverted
def test_set_pixels_inverted_pushes_capture_and_drops_stale_frames(tmp_path: Path) -> None:
    session = _sim_session(tmp_path)
    capture = _RecordingCapture()
    session._fx3 = capture

    assert session.set_pixels_inverted(False) is False
    assert capture.values[-1] is False, "采集层必须跟随会话极性"
    assert session.runtime_vars["pixel_inverted"] is False
    assert session.runtime_vars["pixels_inverted"] is False
    assert capture.drains >= 2, "切换极性必须丢弃旧极性的缓存帧（绝不误反）"

    assert session.set_pixels_inverted(True) is True
    assert capture.values[-1] is True
    # Property setter and method stay one single source of truth.
    session.pixels_inverted = False
    assert session.pixels_inverted is False
    assert capture.values[-1] is False


# ------------------------------------------------------------------------- batch polarity
def test_uint16_batch_polarity_relations_share_one_raw_batch(tmp_path: Path) -> None:
    """``mean`` flips to ``65535 - mean``, temporal RMS is conserved, ``rms²`` matches."""
    raw_frames = np.stack(
        [np.full((4, 5), 1000 + 17 * index, dtype=np.uint16) for index in range(6)]
    )
    session = _sim_session(tmp_path, pixels_inverted=False)
    session.mode = "hardware"  # force the capture branch without opening real drivers
    session._fx3 = _Uint16Capture(raw_frames)
    ctx = RunContext()

    raw_batch = session.capture_acquire_batch(ctx, {"frames": 6, "discard": 0})
    raw_stats = _stats(session, ctx, raw_batch["batch_ref"])

    session.set_pixels_inverted(True)
    inv_batch = session.capture_acquire_batch(ctx, {"frames": 6, "discard": 0})
    inv_stats = _stats(session, ctx, inv_batch["batch_ref"])

    # -- reported polarity -------------------------------------------------
    assert raw_batch["pixel_inverted"] is False
    assert inv_batch["pixel_inverted"] is True
    assert raw_stats["pixel_inverted"] is False
    assert inv_stats["pixel_inverted"] is True

    # -- exact uint16 conversion, applied once -----------------------------
    stored_raw = np.asarray(session._batches[raw_batch["batch_ref"]])
    stored_inv = np.asarray(session._batches[inv_batch["batch_ref"]])
    assert stored_raw.dtype == np.uint16 and stored_inv.dtype == np.uint16
    np.testing.assert_array_equal(stored_inv, np.subtract(np.uint16(65535), raw_frames))
    np.testing.assert_array_equal(stored_raw, raw_frames)

    # -- the required numeric relations ------------------------------------
    assert inv_stats["mean_dn"] == pytest.approx(FULL_SCALE - raw_stats["mean_dn"])
    assert inv_stats["rms_mean_dn"] == pytest.approx(raw_stats["rms_mean_dn"])
    assert inv_stats["rms2_mean_dn2"] == pytest.approx(inv_stats["rms_mean_dn"] ** 2)
    assert raw_stats["rms2_mean_dn2"] == pytest.approx(raw_stats["rms_mean_dn"] ** 2)
    # frame_stats never re-inverts: its images are the plain mean/std of the stored batch.
    np.testing.assert_allclose(
        inv_stats["mean_image"],
        stored_inv.astype("float64").mean(axis=0),
        rtol=0,
        atol=1e-4,
    )


def test_float_simulation_batch_is_inverted_and_clipped(tmp_path: Path) -> None:
    session = _sim_session(tmp_path)
    ctx = RunContext()
    params = {"frames": 5, "discard": 2, "seed": 20261209, "height": 6, "width": 7}

    session.set_pixels_inverted(False)
    raw_batch = session.capture_acquire_batch(ctx, params)
    raw_frames = np.asarray(session._batches[raw_batch["batch_ref"]], dtype="float64")
    raw_stats = _stats(session, ctx, raw_batch["batch_ref"])

    session.set_pixels_inverted(True)
    inv_batch = session.capture_acquire_batch(ctx, params)  # identical synthetic RAW frames
    inv_frames = np.asarray(session._batches[inv_batch["batch_ref"]], dtype="float64")
    inv_stats = _stats(session, ctx, inv_batch["batch_ref"])

    assert inv_batch["dtype"] == "float32"
    np.testing.assert_allclose(inv_frames, np.clip(FULL_SCALE - raw_frames, 0.0, FULL_SCALE))
    assert float(inv_frames.min()) >= 0.0 and float(inv_frames.max()) <= FULL_SCALE
    assert inv_stats["mean_dn"] == pytest.approx(FULL_SCALE - raw_stats["mean_dn"])
    # ``float32`` storage at ~62335 DN has ~0.004 DN resolution, so the reflection keeps the
    # RMS only to about 1e-4 relative precision (the uint16 path above is exact).
    assert inv_stats["rms_mean_dn"] == pytest.approx(raw_stats["rms_mean_dn"], rel=1e-4)
    assert inv_stats["rms2_mean_dn2"] == pytest.approx(inv_stats["rms_mean_dn"] ** 2)


def test_frame_stats_reads_polarity_from_ctx_vars_without_inverting(tmp_path: Path) -> None:
    frames = np.stack([np.full((3, 4), 700 + index, dtype=np.uint16) for index in range(3)])
    handlers = _stats_handlers(SimpleNamespace(_batches={"b": frames}, _last_batch_ref="b"))
    ctx = RunContext()
    ctx.vars["pixel_inverted"] = True

    outputs = handlers["analysis.frame_stats"](ctx, {"batch_ref": "b"})

    assert outputs["pixel_inverted"] is True
    np.testing.assert_allclose(
        outputs["mean_image"], frames.astype("float64").mean(axis=0), rtol=0, atol=1e-4
    )
    assert outputs["mean_dn"] == pytest.approx(float(frames.astype("float64").mean()))
    assert outputs["rms2_mean_dn2"] == pytest.approx(outputs["rms_mean_dn"] ** 2)


# ----------------------------------------------------------------------- display polarity
def test_display_frame_is_inverted_once_when_enabled(tmp_path: Path) -> None:
    session = _sim_session(tmp_path, pixels_inverted=True)
    raw = np.full((4, 5), 1000, dtype=np.uint16)
    session._fx3 = _RawOnlyCapture([raw.copy(), raw.copy()])

    inverted = session.pop_latest_display_frame()

    assert inverted is not None
    assert int(inverted[0, 0]) == 65535 - 1000, "显示路径必须正好反转一次"
    assert int(raw[0, 0]) == 1000, "会话不得就地修改采集层交出的 RAW 帧"


def test_display_frame_stays_raw_when_inversion_is_disabled(tmp_path: Path) -> None:
    session = _sim_session(tmp_path, pixels_inverted=False)
    raw = np.full((4, 5), 1000, dtype=np.uint16)
    session._fx3 = _RawOnlyCapture([raw.copy()])

    displayed = session.pop_latest_display_frame()

    assert displayed is not None
    assert int(displayed[0, 0]) == 1000, "关闭反转时绝不能再做 65535 - x"


def test_pre_inverted_capture_buffer_is_never_inverted_twice(tmp_path: Path) -> None:
    raw = np.full((4, 5), 1000, dtype=np.uint16)
    display = np.subtract(np.uint16(65535), raw)
    session = _sim_session(tmp_path, pixels_inverted=True)
    capture = _PreInvertedCapture(raw, display)
    session._fx3 = capture

    shown = session.pop_latest_display_frame()

    assert shown is display, "启用反转时必须直接复用采集层的预反转缓冲（零拷贝）"
    assert int(shown[0, 0]) == 65535 - 1000
    assert capture.raw_pops == 0

    # Disabled polarity bypasses the pre-inverted slot entirely: the RAW frame is returned.
    session.set_pixels_inverted(False)
    raw_capture = _PreInvertedCapture(raw, display)
    session._fx3 = raw_capture
    shown_raw = session.pop_latest_display_frame()
    assert int(shown_raw[0, 0]) == 1000
    assert raw_capture.raw_pops == 1

    # Flipping the flag on one pre-inverted buffer must never invert it twice.
    assert int(np.asarray(display)[0, 0]) == 65535 - 1000


def test_fx3_pop_latest_display_frame_supports_explicit_invert() -> None:
    capture = Fx3LiveCapture({"name": "FX3", "backend": "fx3"}, "sdk-prefix", backend=object())
    assert capture.pixels_inverted is True  # TC002A default

    capture._session = _PreviewBackend(1000)
    assert capture._preview() == (True, True)
    assert int(capture.pop_latest_display_frame()[0, 0]) == 65535 - 1000

    # Explicitly asking for the non-inverted view converts the RAW frame exactly once.
    capture._session = _PreviewBackend(2000)
    assert capture._preview() == (True, True)
    assert int(capture.pop_latest_display_frame(invert=False)[0, 0]) == 2000

    # A capture told not to pre-invert keeps RAW in its display pool.
    assert capture.set_pixels_inverted(False) is False
    capture._session = _PreviewBackend(3000)
    assert capture._preview() == (True, True)
    assert int(capture.pop_latest_display_frame()[0, 0]) == 3000
    assert int(capture.pop_latest_display_frame(invert=True)[0, 0]) == 65535 - 3000
