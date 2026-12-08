"""Tests for the WS-1000 theme loader (offscreen, no Qt resource bundles)."""
from __future__ import annotations

import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from ir_test_designer.gui.ws_theme import (
    ASSETS_DIR,
    ICONS_DIR,
    QSS_DIR,
    list_available_icons,
    load_designer_qss,
    load_runner_qss,
    ws_icon,
)

_URL_RE = re.compile(r"""url\(\s*(?P<quote>['"]?)(?P<path>[^'")]+)(?P=quote)\s*\)""", re.I)


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


# --------------------------------------------------------------------------- #
# Asset bundling
# --------------------------------------------------------------------------- #
def test_assets_dir_contains_original_qss_and_icons() -> None:
    assert ASSETS_DIR.is_dir(), f"missing bundled assets: {ASSETS_DIR}"
    for name in (
        "UcsDesigner.qss",
        "OpenSolutionDlg.qss",
        "Common.qss",
        "UcsRunner.qss",
        "UcsRunnerDark.qss",
    ):
        assert (QSS_DIR / name).is_file(), f"missing qss: {name}"
    for root in ("designer", "runner", "shared"):
        assert (ICONS_DIR / root).is_dir(), f"missing icon root: {root}"


def test_list_available_icons_covers_all_three_sets() -> None:
    names = list_available_icons()
    assert names == sorted(names)
    assert len(names) >= 150
    for root in ("designer/", "runner/", "shared/"):
        assert any(n.startswith(root) for n in names), f"no icons under {root}"


# --------------------------------------------------------------------------- #
# Designer stylesheet
# --------------------------------------------------------------------------- #
def test_load_designer_qss_contains_original_ws1000_rules() -> None:
    qss = load_designer_qss()
    assert "NaviBar" in qss
    assert "#404142" in qss
    # light WS-1000 / Qt Creator look
    assert "Microsoft YaHei UI" in qss
    assert "9pt" in qss
    assert "#f0f0f0" in qss
    assert "#ffffff" in qss


def test_load_designer_qss_has_no_unresolved_resource_urls() -> None:
    qss = load_designer_qss()
    assert "url(:/" not in qss
    assert "qrc:/" not in qss


# --------------------------------------------------------------------------- #
# Runner stylesheet
# --------------------------------------------------------------------------- #
def test_load_runner_qss_contains_tabbar_and_accent_color() -> None:
    qss = load_runner_qss()
    assert "#tabBar" in qss
    assert "#6877D4" in qss


def test_load_runner_qss_has_zero_unresolved_urls() -> None:
    qss = load_runner_qss()
    assert "url(:/" not in qss, "Qt resource URLs survived the rewrite"
    assert "qrc:/" not in qss

    # Every remaining url() must point at a real file inside the bundle.
    paths = [m.group("path") for m in _URL_RE.finditer(qss)]
    assert paths, "runner qss lost all of its image references"
    for path in paths:
        resolved = Path(path.replace("\\", "/"))
        assert resolved.is_absolute(), path
        assert resolved.is_file(), f"dangling stylesheet asset: {path}"
        assert ASSETS_DIR in resolved.parents or resolved.parent == ASSETS_DIR


def test_load_runner_qss_keeps_window_control_icons() -> None:
    qss = load_runner_qss()
    assert "topmenu_icon_close_def.png" in qss
    assert "topmenu_icon_zoom-out_def.png" in qss
    assert "topmenu_icon_zoom-in_def.png" in qss


def test_load_runner_qss_dark_variant_adds_dark_menu_rules() -> None:
    light = load_runner_qss()
    dark = load_runner_qss(dark=True)
    assert len(dark) > len(light)
    assert "#212228" in dark
    assert "url(:/" not in dark
    for match in _URL_RE.finditer(dark):
        assert Path(match.group("path")).is_file()


# --------------------------------------------------------------------------- #
# Icons
# --------------------------------------------------------------------------- #
def test_ws_icon_loads_real_designer_runner_and_shared_icons() -> None:
    _app()
    cases = {
        "designer": ("new.png", "publish.png", "new-large.png"),
        "runner": (
            "topmenu_icon_close_def.png",
            "topmenu_icon_zoom-out_sel.png",
            "popup/select_icon_down_def.png",
        ),
        "shared": ("pushbutton.png", "widget.png", "same-width.png"),
    }
    for group, names in cases.items():
        for name in names:
            icon = ws_icon(name)
            assert isinstance(icon, QIcon), name
            assert not icon.isNull(), f"{group} icon did not load: {name}"
            sizes = icon.availableSizes()
            assert sizes, f"{group} icon has no pixmap: {name}"
            assert sizes[0].width() > 0 and sizes[0].height() > 0


def test_ws_icon_accepts_stem_and_relative_paths() -> None:
    _app()
    assert not ws_icon("run").isNull()
    assert not ws_icon("run.png").isNull()
    assert not ws_icon("runner/favicon.ico").isNull()
    assert not ws_icon("shared/left.png").isNull()


def test_ws_icon_missing_returns_null_icon() -> None:
    _app()
    assert ws_icon("definitely-not-a-real-icon.png").isNull()
    assert ws_icon("").isNull()


# --------------------------------------------------------------------------- #
# Qt acceptance (no parse errors on apply)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("factory", [load_designer_qss, load_runner_qss])
def test_stylesheet_applies_to_widget(factory) -> None:
    _app()
    qss = factory()
    host = QWidget()
    host.setStyleSheet(qss)
    button = QPushButton("确定", host)
    assert host.styleSheet() == qss
    assert button.sizeHint().width() > 0
    host.deleteLater()
