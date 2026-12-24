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

import json
import os
from pathlib import Path
import re
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QEnterEvent, QFontMetrics, QMouseEvent
from PySide6.QtWidgets import QApplication, QPushButton

from ir_test_designer.core.project import (
    PageSpec,
    ParamSpec,
    ProjectSpec,
    ResourceSpec,
    WidgetSpec,
    load_project,
)
from ir_test_designer.gui.ws_theme import ws_icon
from ir_test_runner import telemetry_monitor as telemetry_monitor_module
from ir_test_runner import ws_runner_dialogs as ws_runner_dialogs_module
from ir_test_runner.context import RunContext
from ir_test_runner.engine import RunReport, RunnerState
from ir_test_runner.ws_runner_dialogs import LoginDlg, SelectProjDlg
from ir_test_runner.ws_runner_window import (
    MORE_MENU_ABOUT,
    MORE_MENU_DEBUG,
    MORE_MENU_PROCESS_DEBUG,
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

#: Project resource shared by the A/B switch tests (same id, different station role).
PARITY_RESOURCE_ID = "res_detector_power"


def _write_parity_station(tmp_path: Path) -> Path:
    """Station profile where only the ``power`` section pins the cooler channel."""
    path = tmp_path / "station.local.json"
    path.write_text(
        json.dumps(
            {
                "station_id": "runner-parity",
                "devices": {"dp100_main": {"kind": "dp100", "connection": {}}},
                "roles": {
                    "detector_power": {
                        "device_id": "dp100_main",
                        "params": {"channel": 1},
                    },
                    # Deliberately no channel here: the channel comes from power.cooler.
                    "cooler_power": {"device_id": "dp100_main", "params": {}},
                },
                "power": {
                    "detector": {"channel": 1},
                    "cooler": {"channel": 2},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _mean_dn_page(page_id: str, title: str) -> PageSpec:
    return PageSpec(
        id=page_id,
        title=title,
        widgets=[
            WidgetSpec(
                id="w_mean_dn",
                kind="kpi",
                title="mean_dn",
                x=24,
                y=24,
                w=200,
                h=80,
                bind={"source": "mean_dn"},
            )
        ],
    )


def _parity_project(
    name: str,
    *,
    role: str,
    mean_dn_default: float,
    page: PageSpec | None = None,
) -> ProjectSpec:
    return ProjectSpec(
        project_id=f"proj_{name}",
        name=name,
        resources=[
            ResourceSpec(
                id=PARITY_RESOURCE_ID,
                name="探测器电源",
                kind="power_supply",
                role=role,
            )
        ],
        parameters=[ParamSpec(id="prm_mean_dn", name="mean_dn", default=mean_dn_default)],
        pages=[page or _mean_dn_page(f"page_{name}", f"{name}页面")],
    )


def _plot2d_page(page_id: str, title: str) -> PageSpec:
    return PageSpec(
        id=page_id,
        title=title,
        widgets=[
            WidgetSpec(
                id="w_live",
                kind="plot2d",
                title="实时图像",
                x=24,
                y=24,
                w=320,
                h=240,
                bind={"source": "live"},
            )
        ],
    )


def _clean_project(name: str, page: PageSpec | None = None) -> ProjectSpec:
    """Project with no station resources (telemetry cannot restart for it)."""
    return ProjectSpec(
        project_id=f"proj_{name}",
        name=name,
        pages=[page or _mean_dn_page(f"page_{name}", f"{name}页面")],
        parameters=[ParamSpec(id="prm_mean_dn", name="mean_dn", default=3.0)],
    )


def _malformed_project() -> ProjectSpec:
    """A project whose page cannot be built (``int("abc")`` in ``number_input``)."""
    return ProjectSpec(
        project_id="proj_broken",
        name="损坏工程",
        pages=[
            PageSpec(
                id="page_broken",
                title="损坏页面",
                widgets=[
                    WidgetSpec(
                        id="w_broken",
                        kind="number_input",
                        title="非法数值",
                        x=24,
                        y=24,
                        w=160,
                        h=44,
                        props={"min_val": "abc", "max_val": 10},
                    )
                ],
            )
        ],
    )


def _resolved_power_channel(session) -> int:
    """Resolve the physical power channel the session uses for the shared resource."""
    outputs = session.power_set_output(
        RunContext(), {"resource_id": PARITY_RESOURCE_ID, "enabled": False}
    )
    return int(outputs["channel"])


def _kpi_value(window: WsRunnerWindow) -> str:
    record = next(record for record in window.bound_widgets if record.spec.kind == "kpi")
    assert record.value_label is not None
    return record.value_label.text()


def _last_rule(qss: str, selector: str) -> str:
    matches = re.findall(rf"(?m)^{re.escape(selector)}\s*\{{([^}}]*)\}}", qss)
    assert matches, f"missing rule: {selector}"
    return matches[-1]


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


def test_runner_theme_has_a_single_source_and_dark_content_frame(window: WsRunnerWindow) -> None:
    from ir_test_designer.gui.ws_theme import load_runner_qss

    light = load_runner_theme(dark=False)
    dark = load_runner_theme(dark=True)

    # ``load_runner_theme`` is a thin alias: no second conflicting override layer.
    assert light == load_runner_qss(dark=False)
    assert dark == load_runner_qss(dark=True)

    dark_frame = _last_rule(dark, "#contentFrame")
    assert "#212228" in dark_frame
    assert "#FFFFFF" not in dark_frame.upper(), "dark runner kept a white content frame"

    light_frame = _last_rule(light, "#contentFrame")
    assert "#FFFFFF" in light_frame

    assert window.styleSheet() == light
    assert window.toggle_theme() is True
    assert window.styleSheet() == dark
    window.toggle_theme()


# --------------------------------------------------------------------------- §5.4 menu + dialogs


def test_more_menu_follows_ws1000_order(window: WsRunnerWindow) -> None:
    menu = window._build_more_menu()
    assert menu.objectName() == "moreMenu"
    assert [action.text() for action in menu.actions()] == [
        MORE_MENU_SELECT_PROJ,
        MORE_MENU_DEBUG,
    MORE_MENU_PROCESS_DEBUG,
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

    # The password is compared verbatim: surrounding spaces are not silently trimmed.
    dialog.password_edit.setText(" 1234 ")
    dialog.accept()
    assert dialog.result() == 0
    assert dialog.hint_label.text() == "密码错误。"

    dialog.password_edit.setText("1234")
    dialog.accept()
    assert dialog.authenticated is True
    assert dialog.result() == 1
    dialog.close()


# --------------------------------------------------------------------------- project switching


def test_project_switch_isolates_channels_defaults_and_measurements(tmp_path: Path) -> None:
    """A -> B must resolve B exactly like a standalone B and leak no A measurement."""
    _app()
    station = _write_parity_station(tmp_path)
    project_a = _parity_project(
        "工程A", role="detector_power", mean_dn_default=111.0, page=_mean_dn_page("a", "A页")
    )
    project_b = _parity_project(
        "工程B", role="cooler_power", mean_dn_default=7.0, page=_mean_dn_page("b", "B页")
    )

    switched = WsRunnerWindow(project_a, station_path=station, simulation=True)
    switched.show()
    QApplication.processEvents()
    try:
        assert _resolved_power_channel(switched.session) == 1

        # Project A measurement bait that must never survive the switch.
        switched.session.runtime_vars["mean_dn"] = 99999.0
        switched.last_report = RunReport(
            run_id="run_a",
            flow_id="flow_a",
            state=RunnerState.COMPLETED,
            trace=[],
            vars={"mean_dn": 99999.0},
        )
        switched.last_reports.append(switched.last_report)
        switched._apply_values(switched._initial_values())
        assert _kpi_value(switched) == "99999"

        assert switched.set_project(project_b) is True
        QApplication.processEvents()
        switched_channel = _resolved_power_channel(switched.session)

        standalone = WsRunnerWindow(project_b, station_path=station, simulation=True)
        standalone.show()
        QApplication.processEvents()
        try:
            standalone_channel = _resolved_power_channel(standalone.session)
            assert switched_channel == standalone_channel == 2
            assert switched.session.resource_channels == standalone.session.resource_channels
            assert switched.session.resource_roles == standalone.session.resource_roles

            assert switched.project is project_b
            assert switched.title_label.text() == project_b.name
            assert _kpi_value(switched) == "7", "Project B default must win"
            assert "99999" not in _kpi_value(switched), "Project A mean_dn leaked into B"
            assert "mean_dn" not in switched.session.runtime_vars
            assert switched.last_report is None
            assert switched.last_reports == []
        finally:
            standalone.close()
            QApplication.processEvents()
    finally:
        switched.close()
        QApplication.processEvents()


def test_failed_project_build_keeps_previous_project_and_widgets(tmp_path: Path) -> None:
    """A malformed Project B must fail atomically: A's whole UI and state stay intact."""
    _app()
    station = _write_parity_station(tmp_path)
    project_a = _parity_project("工程A", role="detector_power", mean_dn_default=111.0)
    window = WsRunnerWindow(project_a, station_path=station, simulation=True)
    window.show()
    QApplication.processEvents()
    try:
        old_content = window._content
        old_tabs = window.tab_widget
        old_records = window.bound_widgets
        old_mappings = dict(window.session.resource_channels)
        old_title = window.windowTitle()
        window.session.runtime_vars["mean_dn"] = 123.0

        assert window.set_project(_malformed_project()) is False
        QApplication.processEvents()

        assert window.project is project_a
        assert window.title_label.text() == project_a.name
        assert window.windowTitle() == old_title
        assert window._content is old_content
        assert window._content.parent() is window.central_widget
        assert window.tab_widget is old_tabs
        assert window.bound_widgets is old_records
        assert window.session.resource_channels == old_mappings
        assert window.session.runtime_vars["mean_dn"] == 123.0
        assert "工程加载失败" in window.status_label.toolTip()
    finally:
        window.close()
        QApplication.processEvents()


def test_late_power_telemetry_after_project_switch_never_pollutes_b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-4: a blocked Project A ``power_read`` waking after A -> B must be dropped."""
    _app()
    station = _write_parity_station(tmp_path)
    project_a = _parity_project("工程A", role="detector_power", mean_dn_default=1.0)
    # No resources at all: B never restarts the power telemetry monitor.
    project_b = _clean_project("工程B")

    window = WsRunnerWindow(project_a, station_path=station, simulation=True)
    window.show()
    QApplication.processEvents()
    telemetry_threads_before = {
        thread.ident for thread in threading.enumerate() if thread.name.startswith("ir-telemetry")
    }
    started = threading.Event()
    release = threading.Event()

    def blocked_power_status(params):
        started.set()
        release.wait(5.0)
        return {"source": "driver", "output_enabled": True, "voltage_v": 7.25, "current_a": 0.5}

    monitor = None
    try:
        monkeypatch.setattr(window.session, "power_status", blocked_power_status)
        # Simulate the bounded join timing out while the hardware read is still blocked.
        monkeypatch.setattr(telemetry_monitor_module, "_JOIN_TIMEOUT_S", 0.05)
        # Only the offscreen guard string is read here; the test app stays offscreen.
        monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
        window.session.mode = "hardware"

        window._sync_initial_hardware_state()
        monitor = window.telemetry
        assert monitor is not None and monitor.is_power_polling()
        assert started.wait(2.0), "the power poll never reached the blocked read"

        assert window.set_project(project_b) is True
        assert window.project is project_b
        assert window.telemetry is None

        # The old read wakes up after ``set_project(B)`` already returned ``True``.
        release.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            late_threads = [
                thread
                for thread in threading.enumerate()
                if thread.name.startswith("ir-telemetry")
                and thread.ident not in telemetry_threads_before
            ]
            if not late_threads:
                break
            time.sleep(0.01)
        QApplication.processEvents()
        assert not [
            thread
            for thread in threading.enumerate()
            if thread.name.startswith("ir-telemetry")
            and thread.ident not in telemetry_threads_before
        ], "the late telemetry thread outlived the switch"

        runtime = window.session.runtime_vars
        assert "detector_on" not in runtime, "A's late detector_on leaked into B"
        assert "detector_voltage" not in runtime, "A's late detector voltage leaked into B"
        assert not any(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and float(value) == 7.25
            for value in runtime.values()
        )
        assert "7.25" not in _kpi_value(window)
    finally:
        release.set()
        if monitor is not None:
            monitor.close()
        window.close()
        QApplication.processEvents()


def test_queued_live_frame_from_project_a_never_paints_project_b() -> None:
    """P2-1: a ``_live_frame_ready`` queued on A must not paint a frame into B."""
    np = pytest.importorskip("numpy")
    _app()
    project_a = _parity_project("工程A", role="detector_power", mean_dn_default=1.0)
    project_b = _clean_project("工程B", page=_plot2d_page("page_b_live", "B实时页"))

    window = WsRunnerWindow(project_a, simulation=True)
    window.show()
    QApplication.processEvents()
    # Timer-driven polling would legitimately consume a new frame; isolate the queued signal.
    window._poll_timer.stop()
    window._frame_timer.stop()

    class _CachedCapture:
        """One cached A frame plus a would-be late frame for the stale queued signal."""

        def __init__(self) -> None:
            self.frames = [
                np.zeros((8, 8), dtype=np.uint16),
                np.ones((8, 8), dtype=np.uint16),
            ]
            self.pops = 0

        def pop_latest_display_frame(self):
            self.pops += 1
            return self.frames.pop(0) if self.frames else None

        def stop(self) -> None:
            pass

        def close(self) -> None:
            pass

    capture = _CachedCapture()
    window.session._fx3 = capture
    try:
        # Queued while Project A is active; delivered only after the switch.
        window._live_frame_ready.emit(window._project_generation)

        assert window.set_project(project_b) is True
        QApplication.processEvents()

        assert capture.pops == 1, "reset_runtime_state must drain A's cached frame"
        live_plot = next(record for record in window.bound_widgets if record.spec.kind == "plot2d")
        assert live_plot.image_ready is False
        assert window._live_frame_count == 0
    finally:
        window.close()
        QApplication.processEvents()


# --------------------------------------------------------------------------- project dialog paths


def test_select_project_dialog_typed_path_wins_over_highlighted_row(window: WsRunnerWindow) -> None:
    dialog = window.open_select_project_dialog()
    assert isinstance(dialog, SelectProjDlg)
    dialog.set_project_paths([FPA_PROJECT, BENCH_PROJECT])
    assert dialog.project_list.currentRow() == 0

    # Operator types another directory instead of using the highlighted row.
    dialog.path_edit.setText(str(BENCH_PROJECT))
    dialog.path_edit.textEdited.emit(str(BENCH_PROJECT))
    assert dialog.project_list.currentRow() == -1
    assert dialog.selected_project() == BENCH_PROJECT

    dialog.accept()
    QApplication.processEvents()
    assert window.project_dir == BENCH_PROJECT
    assert window.project.name == load_project(BENCH_PROJECT).name
    dialog.close()


def test_select_project_dialog_browse_selects_already_listed_row(
    monkeypatch: pytest.MonkeyPatch, window: WsRunnerWindow
) -> None:
    dialog = SelectProjDlg(parent=window)
    dialog.set_project_paths([BENCH_PROJECT, FPA_PROJECT])
    monkeypatch.setattr(
        ws_runner_dialogs_module.QFileDialog,
        "getExistingDirectory",
        staticmethod(lambda *args, **kwargs: str(BENCH_PROJECT)),
    )

    dialog._on_browse_clicked()

    assert dialog.project_list.count() == 2, "an already listed directory must not be duplicated"
    assert dialog.project_list.currentRow() == 0, "select the real row, not the last one"
    assert dialog.selected_project() == BENCH_PROJECT
    dialog.close()


def test_max_button_icon_tracks_window_state(window: WsRunnerWindow) -> None:
    window.showMaximized()
    QApplication.processEvents()
    assert window.max_btn.toolTip() == "还原"

    window.showNormal()
    QApplication.processEvents()
    assert window.max_btn.toolTip() == "最大化"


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
