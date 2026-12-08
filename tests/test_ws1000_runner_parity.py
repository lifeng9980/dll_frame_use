"""WS-1000 ``UcsRunnerClass`` 1:1 parity tests (offscreen, no hardware).

Covers ``tmp/ws1000-ui-blueprint.md`` §5.1–§5.4 for the operator runner:

* §5.1 window geometry: ``UcsRunnerClass`` 1073×796, ``#centralWidget`` 2/2/2/2 + spacing 0,
  ``#titleBar`` fixed 40 px (margins 9,0,5,0 / spacing 6) and the four 30×30 window buttons;
* §5.2 title-bar icons: the real extracted ``topmenu_icon_*`` PNGs through ``ws_icon``
  (with a text fallback when an asset is missing), title-bar dragging and double-click
  maximize/restore, and ``#statusLabel`` elision so long VISA/hardware texts never push the
  window buttons off-screen;
* §5.3 light/dark theme sync for every runner region;
* §5.4 ``moreBtn`` menu order (``工程选择…`` / ``调试指令…`` / theme / ``版本信息`` / ``关于…``),
  ``SelectProjDlg`` project reload and ``LoginDlg`` validation.
"""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QEnterEvent, QFontMetrics, QMouseEvent
from PySide6.QtWidgets import QApplication, QPushButton

from ir_test_designer.core.project import load_project
from ir_test_designer.gui.ws_theme import ws_icon
from ir_test_runner.ws_runner_dialogs import LoginDlg, SelectProjDlg
from ir_test_runner.ws_runner_window import (
    MORE_MENU_ABOUT,
    MORE_MENU_DEBUG,
    MORE_MENU_SELECT_PROJ,
    MORE_MENU_THEME,
    MORE_MENU_VERSION,
    STATUS_MAX_WIDTH,
    TITLE_BAR_HEIGHT,
    TITLE_BUTTON_SIZE,
    WINDOW_HEIGHT,
    WINDOW_WIDTH,
    WsRunnerWindow,
    load_runner_theme,
)

#: Repository-relative example projects (no machine specific path is ever hard-coded).
EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"
FPA_PROJECT = EXAMPLES_DIR / "ws1000-fpa-production"
BENCH_PROJECT = EXAMPLES_DIR / "ws1000-real-bench"

#: All 30×30 title-bar window buttons in WS-1000 order.
TITLE_BUTTON_NAMES = ("moreBtn", "minBtn", "maxBtn", "closeBtn")

LONG_VISA_ERROR = (
    "VISA: VI_ERROR_TMO (-1073807339) 仪器读取超时；"
    "请检查通讯链路、波特率、终端电阻、供电与联锁状态后重试，"
    "或切换到离线仿真模式确认工程逻辑。"
)


def _longer_than_status_budget(window: WsRunnerWindow) -> str:
    """A hardware error message that is provably wider than the status label budget."""
    metrics = QFontMetrics(window.status_label.font())
    text = LONG_VISA_ERROR
    while metrics.horizontalAdvance(text) <= STATUS_MAX_WIDTH * 2:
        text += " " + LONG_VISA_ERROR
    return text


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def project():
    return load_project(FPA_PROJECT)


@pytest.fixture
def window(project):
    _app()
    win = WsRunnerWindow(project, simulation=True)
    win.show()
    QApplication.processEvents()
    try:
        yield win
    finally:
        win.close()
        QApplication.processEvents()


def _title_button(win: WsRunnerWindow, object_name: str) -> QPushButton:
    button = win.findChild(QPushButton, object_name)
    assert button is not None, object_name
    return button


def _send_mouse(bar, event_type: QEvent.Type, local: QPointF, glob: QPointF, *, buttons, button):
    QApplication.sendEvent(
        bar,
        QMouseEvent(
            event_type,
            local,
            glob,
            button,
            buttons,
            Qt.KeyboardModifier.NoModifier,
        ),
    )


# --------------------------------------------------------------------------- §5.1 geometry


def test_window_geometry_and_titlebar_metrics_match_ws1000(window: WsRunnerWindow) -> None:
    assert window.objectName() == "UcsRunnerClass"
    assert (window.width(), window.height()) == (WINDOW_WIDTH, WINDOW_HEIGHT) == (1073, 796)

    central = window.findChild(type(window.central_widget), "centralWidget")
    assert central is not None and central is window.central_widget
    margins = central.layout().contentsMargins()
    assert (margins.left(), margins.top(), margins.right(), margins.bottom()) == (2, 2, 2, 2)
    assert central.layout().spacing() == 0

    title_bar = window.findChild(type(window.title_bar), "titleBar")
    assert title_bar is not None and title_bar is window.title_bar
    assert title_bar.minimumHeight() == TITLE_BAR_HEIGHT == 40
    assert title_bar.maximumHeight() == TITLE_BAR_HEIGHT
    title_margins = title_bar.layout().contentsMargins()
    assert (title_margins.left(), title_margins.top(), title_margins.right(), title_margins.bottom()) == (
        9,
        0,
        5,
        0,
    )
    assert title_bar.layout().spacing() == 6

    # §5.1 order inside the title bar: ... moreBtn, minBtn, maxBtn, closeBtn.
    layout = title_bar.layout()
    order = [
        item.widget().objectName()
        for index in range(layout.count())
        if (item := layout.itemAt(index)) is not None and item.widget() is not None
    ]
    tail = [name for name in order if name in TITLE_BUTTON_NAMES]
    assert tail == list(TITLE_BUTTON_NAMES)

    for name in TITLE_BUTTON_NAMES:
        button = _title_button(window, name)
        assert (button.width(), button.height()) == (TITLE_BUTTON_SIZE, TITLE_BUTTON_SIZE) == (30, 30)


# --------------------------------------------------------------------------- §5.2 title bar


def test_titlebar_buttons_use_extracted_ws1000_icons(window: WsRunnerWindow) -> None:
    icon_assets = {
        "moreBtn": "runner/topmenu_icon_more_def.png",
        "minBtn": "runner/topmenu_icon_zoom-out_def.png",
        "maxBtn": "runner/topmenu_icon_zoom-in_def.png",
        "closeBtn": "runner/topmenu_icon_close_def.png",
    }
    for name, asset in icon_assets.items():
        button = _title_button(window, name)
        extracted = ws_icon(asset)
        if extracted.isNull():
            # Clean text fallback instead of an empty 30×30 hole.
            assert button.text().strip()
            continue
        assert not button.icon().isNull(), name
        assert button.text() == "", f"{name} must be icon-only like WS-1000"
        assert (button.iconSize().width(), button.iconSize().height()) == (16, 16)

    # Hover swaps to the ``*_sel`` asset (§5.2) and leaving restores the ``*_def`` one.
    min_btn = window.min_btn
    if min_btn.def_icon is not None and min_btn.sel_icon is not None:
        def_key = min_btn.def_icon.cacheKey()
        origin = QPointF(0, 0)
        min_btn.enterEvent(QEnterEvent(origin, origin, origin))
        assert min_btn.icon().cacheKey() == min_btn.sel_icon.cacheKey()
        min_btn.leaveEvent(QEvent(QEvent.Type.Leave))
        assert min_btn.icon().cacheKey() == def_key


def test_titlebar_drag_moves_window_and_double_click_toggles_maximize(window: WsRunnerWindow) -> None:
    window.move(200, 150)
    QApplication.processEvents()
    bar = window.title_bar
    start = QPointF(bar.mapToGlobal(QPoint(40, 20)))

    _send_mouse(
        bar,
        QEvent.Type.MouseButtonPress,
        QPointF(40, 20),
        start,
        buttons=Qt.MouseButton.LeftButton,
        button=Qt.MouseButton.LeftButton,
    )
    moved = QPointF(start.x() + 25, start.y() + 12)
    _send_mouse(
        bar,
        QEvent.Type.MouseMove,
        QPointF(65, 32),
        moved,
        buttons=Qt.MouseButton.LeftButton,
        button=Qt.MouseButton.NoButton,
    )
    assert (window.pos().x(), window.pos().y()) == (225, 162)
    _send_mouse(
        bar,
        QEvent.Type.MouseButtonRelease,
        QPointF(65, 32),
        moved,
        buttons=Qt.MouseButton.NoButton,
        button=Qt.MouseButton.LeftButton,
    )
    assert window._drag_offset is None

    maximized_before = window.isMaximized()
    _send_mouse(
        bar,
        QEvent.Type.MouseButtonDblClick,
        QPointF(40, 20),
        start,
        buttons=Qt.MouseButton.LeftButton,
        button=Qt.MouseButton.LeftButton,
    )
    QApplication.processEvents()
    assert window.isMaximized() is not maximized_before
    _send_mouse(
        bar,
        QEvent.Type.MouseButtonDblClick,
        QPointF(40, 20),
        start,
        buttons=Qt.MouseButton.LeftButton,
        button=Qt.MouseButton.LeftButton,
    )
    QApplication.processEvents()
    assert window.isMaximized() is maximized_before


def test_status_label_elides_long_error_and_keeps_window_buttons_on_screen(window: WsRunnerWindow) -> None:
    assert window.status_label.text() == "就绪"
    assert window.status_label.maximumWidth() == STATUS_MAX_WIDTH

    long_text = _longer_than_status_budget(window)
    window._set_status(long_text, error=True)
    QApplication.processEvents()
    shown = window.status_label.text()
    assert shown != long_text, "a long VISA/hardware error must be elided"
    assert shown.endswith("…")
    assert window.status_label.toolTip() == long_text, "full text stays in the tooltip"
    assert window.status_label.width() <= STATUS_MAX_WIDTH

    # The 30×30 window buttons still end inside the title bar (nothing pushed off-screen).
    bar = window.title_bar
    for name in TITLE_BUTTON_NAMES:
        button = _title_button(window, name)
        right = button.geometry().x() + button.width()
        assert 0 <= button.geometry().x() < right <= bar.width(), name

    # A short status is shown verbatim (no gratuitous ellipsis).
    window._set_status("完成：读取万用表")
    QApplication.processEvents()
    assert window.status_label.text() == "完成：读取万用表"


# --------------------------------------------------------------------------- §5.3 themes


def test_light_and_dark_themes_sync_every_runner_region(window: WsRunnerWindow) -> None:
    light = load_runner_theme(dark=False)
    dark = load_runner_theme(dark=True)
    assert light != dark

    for qss in (light, dark):
        for selector in (
            "#UcsRunnerClass",
            "#titleBar",
            "#tabBar > QPushButton",
            "#contentFrame",
            "#pageScroll",
            "#stopBtn",
            "#switchStationBtn",
        ):
            assert selector in qss, selector

    # Dark palette: checked tab #3F404B with the shared #6877D4 bottom bar.
    assert "background: #3F404B;" in dark
    assert dark.count("#6877D4") >= 2
    # Light palette: crisp #F3F4F6 tab bar, #FFFFFF checked tab, same #6877D4 bottom bar.
    assert "#F3F4F6" in light
    assert "background: #FFFFFF;" in light
    assert light.count("#6877D4") >= 2

    assert window.styleSheet() == light
    assert window.toggle_theme() is True
    assert window.styleSheet() == dark
    assert window.theme_action.toolTip() == "当前：深色主题"
    assert window.toggle_theme() is False
    assert window.styleSheet() == light
    assert window.theme_action.toolTip() == "当前：浅色主题"


# --------------------------------------------------------------------------- §5.4 menu + dialogs


def test_more_menu_follows_ws1000_order(window: WsRunnerWindow) -> None:
    menu = window._build_more_menu()
    assert menu.objectName() == "moreMenu"
    assert [action.text() for action in menu.actions()] == [
        MORE_MENU_SELECT_PROJ,
        MORE_MENU_DEBUG,
        MORE_MENU_THEME,
        MORE_MENU_VERSION,
        MORE_MENU_ABOUT,
    ]
    menu.close()

    popup = window._show_more_menu()
    assert popup.objectName() == "moreMenu"
    assert [action.text() for action in popup.actions()][0] == "工程选择…"
    popup.close()


def test_select_project_dialog_reloads_another_project(window: WsRunnerWindow) -> None:
    original_tabs = window.tab_widget.tab_titles()
    dialog = window.open_select_project_dialog()
    assert isinstance(dialog, SelectProjDlg)
    assert dialog.objectName() == "SelectProjDlg"
    assert dialog.windowTitle() == "工程选择"
    assert dialog.project_list.count() >= 1, "example projects are offered as candidates"

    dialog.set_project_paths([BENCH_PROJECT])
    assert dialog.selected_project() == BENCH_PROJECT
    dialog.accept()
    QApplication.processEvents()

    assert window.project_dir == BENCH_PROJECT
    assert window.tab_widget.tab_titles() != original_tabs
    assert window.tab_widget.pages.count() >= 1
    assert window.title_label.text() == window.project.name
    assert window.status_label.toolTip().startswith("工程已加载")
    assert window.bound_widgets, "the rebuilt pages keep their live widget bindings"
    dialog.close()


def test_select_project_dialog_rejects_missing_project(window: WsRunnerWindow) -> None:
    dialog = SelectProjDlg(parent=window)
    missing = EXAMPLES_DIR / "no-such-project"
    dialog.set_project_paths([missing])
    dialog.accept()
    assert dialog.result() == 0, "a missing project.json must not be accepted"
    assert dialog.hint_label.text() == "工程不存在。"
    assert window.load_project_dir(missing) is False
    assert "工程不存在" in window.status_label.toolTip()
    dialog.close()


def test_login_dialog_validates_password(window: WsRunnerWindow) -> None:
    _app()
    dialog = LoginDlg(parent=window)
    assert dialog.objectName() == "LoginDlg"
    assert dialog.windowTitle() == "登录"

    dialog.accept()
    assert dialog.result() == 0
    assert dialog.hint_label.text() == "密码不能为空。"

    dialog.set_expected_password("1234")
    dialog.password_edit.setText("0000")
    dialog.accept()
    assert dialog.result() == 0
    assert dialog.hint_label.text() == "密码错误。"

    dialog.password_edit.setText("1234")
    dialog.accept()
    assert dialog.authenticated is True
    assert dialog.result() == 1
    dialog.close()


# --------------------------------------------------------------------------- API stability


def test_public_api_surface_stays_intact(window: WsRunnerWindow) -> None:
    """Existing behaviour hooks (signals, attributes, actions) must keep working."""
    for attribute in (
        "project",
        "session",
        "registry",
        "bound_widgets",
        "presenter",
        "last_report",
        "last_reports",
        "tab_widget",
        "status_label",
        "stop_btn",
        "switch_station_btn",
        "station_label",
        "title_label",
        "more_btn",
        "min_btn",
        "max_btn",
        "close_btn",
        "debug_action",
        "theme_action",
        "about_action",
    ):
        assert hasattr(window, attribute), attribute

    assert hasattr(window, "flow_finished")
    assert hasattr(window, "_live_frame_ready")
    for method in (
        "run_flow",
        "stop_run",
        "wait_for_idle",
        "toggle_theme",
        "open_debug_dialog",
        "open_about_dialog",
        "open_select_project_dialog",
        "switch_station",
        "set_station_path",
    ):
        assert callable(getattr(window, method)), method

    assert window.station_label.text() == window.session.describe()
    assert window.stop_btn.isEnabled() is False
    assert window.is_running is False
