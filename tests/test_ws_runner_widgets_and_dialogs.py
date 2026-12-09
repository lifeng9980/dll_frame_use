"""WS-1000 runner widget binding, ``moreBtn`` menu, theme toggle and debug dialog tests.

Everything runs offscreen: no station profile, no hardware, no visible window.
"""
from __future__ import annotations

import os
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QRadioButton,
    QSpinBox,
    QTableWidget,
    QWidget,
)

from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    PageSpec,
    ParamSpec,
    ProjectSpec,
    WidgetSpec,
)
from ir_test_designer.gui.widget_factory import ValueSlider
from ir_test_runner.engine import RunnerState
from ir_test_runner.ws_runner_dialogs import (
    DIRECTION_RECV,
    DIRECTION_SEND,
    LOG_HEADERS,
    PROTOCOL_ITEMS,
    AboutDlg,
    CmdDebugDlg,
)
from ir_test_runner.ws_runner_window import (
    MORE_MENU_ABOUT,
    MORE_MENU_DEBUG,
    MORE_MENU_PROCESS_DEBUG,
    MORE_MENU_SELECT_PROJ,
    MORE_MENU_THEME,
    MORE_MENU_VERSION,
    WsRunnerWindow,
    load_runner_theme,
)

TIMESTAMP_RE = re.compile(r"^\[\d{2}:\d{2}:\d{2}\] ")


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _node(node_id: str, module_id: str, name: str, **params) -> FlowNodeSpec:
    return FlowNodeSpec(id=node_id, module_id=module_id, name=name, params=params)


def _binding_project() -> ProjectSpec:
    """One page with every editable widget kind plus table/log/histogram displays."""
    return ProjectSpec(
        project_id="proj_ws_controls",
        name="WS-1000 控件绑定测试",
        parameters=[
            ParamSpec(id="p_text", name="mode_text", type="str", default="自动"),
            ParamSpec(id="p_wait", name="wait_ms", type="int", default=0),
            ParamSpec(id="p_channel", name="channel", type="str", default="通道 A"),
            ParamSpec(id="p_enable", name="enable", type="bool", default=False),
            ParamSpec(id="p_radio", name="loop_mode", type="bool", default=False),
            ParamSpec(id="p_level", name="level", type="int", default=10),
        ],
        pages=[
            PageSpec(
                id="page_ctl",
                title="控件",
                widgets=[
                    WidgetSpec(
                        id="w_text", kind="text_input", title="模式",
                        x=24, y=24, w=200, h=34, bind={"param_id": "p_text"},
                    ),
                    WidgetSpec(
                        id="w_wait", kind="number_input", title="等待",
                        x=240, y=24, w=160, h=34, bind={"param_id": "p_wait"},
                    ),
                    WidgetSpec(
                        id="w_combo", kind="combo", title="通道",
                        x=24, y=70, w=200, h=34, bind={"param_id": "p_channel"},
                        props={"items": "通道 A,通道 B,通道 C"},
                    ),
                    WidgetSpec(
                        id="w_check", kind="checkbox", title="启用",
                        x=240, y=70, w=140, h=34, bind={"param_id": "p_enable"},
                    ),
                    WidgetSpec(
                        id="w_radio", kind="radio", title="循环",
                        x=400, y=70, w=140, h=34, bind={"param_id": "p_radio"},
                    ),
                    WidgetSpec(
                        id="w_slider", kind="slider", title="增益",
                        x=24, y=116, w=240, h=34, bind={"param_id": "p_level"},
                        props={"min_val": 0, "max_val": 100, "value": 10},
                    ),
                    WidgetSpec(
                        id="w_table", kind="table", title="参数表",
                        x=24, y=160, w=340, h=180, bind={"source": "table_data"},
                    ),
                    WidgetSpec(id="w_log", kind="log", title="运行日志", x=380, y=160, w=320, h=180),
                    WidgetSpec(
                        id="w_log_bound", kind="log", title="绑定日志",
                        x=380, y=350, w=320, h=120, bind={"source": "log_lines"},
                    ),
                    WidgetSpec(
                        id="w_hist", kind="histogram", title="噪声分布",
                        x=24, y=360, w=340, h=200, bind={"source": "frame_data"},
                    ),
                ],
            ),
        ],
        flows=[
            FlowSpec(
                id="flow_wait",
                name="等待流程",
                nodes=[
                    _node(
                        "n_wait", "flow.countdown", "等待",
                        duration_ms="${wait_ms}",
                        _mode="${mode_text}",
                        _channel="${channel}",
                        _enable="${enable}",
                        _loop="${loop_mode}",
                        _level="${level}",
                    )
                ],
            )
        ],
    )


def _window() -> WsRunnerWindow:
    return WsRunnerWindow(_binding_project(), simulation=True)


def _record(window: WsRunnerWindow, widget_id: str):
    return next(record for record in window.bound_widgets if record.spec.id == widget_id)


def _histogram_data(widget):
    """Return ``(counts, edges)`` from a silx ``Plot1D`` histogram, else ``None``."""
    getter = getattr(widget, "getHistogram", None)
    if not callable(getter):
        return None
    item = getter()
    if item is None:
        return None
    counts, edges, _align = item.getData()
    return np.asarray(counts, dtype=float), np.asarray(edges, dtype=float)


# --------------------------------------------------------------------------- inputs


def test_input_widgets_publish_edits_into_runtime_vars_and_run_context() -> None:
    _app()
    window = _window()
    try:
        text = _record(window, "w_text").widget
        wait = _record(window, "w_wait").widget
        combo = _record(window, "w_combo").widget
        check = _record(window, "w_check").widget
        radio = _record(window, "w_radio").widget
        slider = _record(window, "w_slider").widget

        assert isinstance(text, QLineEdit) and isinstance(wait, QSpinBox)
        assert isinstance(combo, QComboBox) and isinstance(check, QCheckBox)
        assert isinstance(radio, QRadioButton) and isinstance(slider, ValueSlider)

        # The project parameter defaults are rendered into the editable widgets.
        assert text.text() == "自动"
        assert wait.value() == 0
        assert combo.currentText() == "通道 A"
        assert check.isChecked() is False
        assert slider.value() == 10

        # Operator edits flow straight into the session runtime vars.
        text.setText("手动")
        wait.setValue(120)
        combo.setCurrentText("通道 C")
        check.click()
        radio.click()
        slider.setValue(55)

        runtime = window.session.runtime_vars
        assert runtime["mode_text"] == "手动"
        assert runtime["wait_ms"] == 120
        assert runtime["channel"] == "通道 C"
        assert runtime["enable"] is True
        assert runtime["loop_mode"] is True
        assert runtime["level"] == 55

        # ... and the next flow run reads exactly those edited values from RunContext.
        window.run_flow("flow_wait")
        assert window.wait_for_idle(20000) is True
        report = window.last_report
        assert report is not None and report.state == RunnerState.COMPLETED, report.error
        params = report.trace[0].params
        assert params["duration_ms"] == 120
        assert params["_mode"] == "手动"
        assert params["_channel"] == "通道 C"
        assert params["_enable"] is True
        assert params["_loop"] is True
        assert params["_level"] == 55
    finally:
        window.close()


def test_render_value_updates_inputs_without_emitting_user_edits() -> None:
    _app()
    window = _window()
    try:
        window._apply_values(
            {
                "mode_text": "远程",
                "wait_ms": "250",
                "channel": "通道 B",
                "enable": True,
                "loop_mode": True,
                "level": 80,
            }
        )
        text = _record(window, "w_text").widget
        wait = _record(window, "w_wait").widget
        combo = _record(window, "w_combo").widget
        check = _record(window, "w_check").widget
        radio = _record(window, "w_radio").widget
        slider = _record(window, "w_slider").widget

        assert text.text() == "远程"
        assert wait.value() == 250
        assert combo.currentText() == "通道 B"
        assert check.isChecked() is True
        assert radio.isChecked() is True
        assert slider.value() == 80
        # Programmatic rendering must not write back into the runtime vars.
        assert "mode_text" not in window.session.runtime_vars
        assert "level" not in window.session.runtime_vars
    finally:
        window.close()


# --------------------------------------------------------------------------- displays


def test_table_widget_renders_bound_list_of_dicts_and_dict() -> None:
    _app()
    window = _window()
    try:
        table = _record(window, "w_table").widget
        assert isinstance(table, QTableWidget)

        window._apply_values(
            {
                "table_data": [
                    {"参数": "功率", "数值": 5.0},
                    {"参数": "温度", "数值": 25},
                ]
            }
        )
        assert (table.rowCount(), table.columnCount()) == (2, 2)
        assert [table.horizontalHeaderItem(i).text() for i in range(2)] == ["参数", "数值"]
        assert table.item(0, 0).text() == "功率"
        assert table.item(1, 1).text() == "25"

        # A plain dict renders as 参数 | 数值 rows.
        window._apply_values({"table_data": {"功率": 5.0, "温度": 25, "电压": 3.3}})
        assert (table.rowCount(), table.columnCount()) == (3, 2)
        assert [table.horizontalHeaderItem(i).text() for i in range(2)] == ["参数", "数值"]
        assert table.item(0, 0).text() == "功率"
        assert table.item(2, 1).text() == "3.3"
    finally:
        window.close()


def test_log_widget_appends_timestamped_lines_and_flow_result() -> None:
    _app()
    window = _window()
    try:
        bound_log = _record(window, "w_log_bound").widget
        run_log = _record(window, "w_log").widget
        assert isinstance(bound_log, QPlainTextEdit) and isinstance(run_log, QPlainTextEdit)

        window._apply_values({"log_lines": ["采集开始", "采集完成"]})
        lines = bound_log.toPlainText().splitlines()
        assert [TIMESTAMP_RE.sub("", line) for line in lines] == ["采集开始", "采集完成"]
        assert all(TIMESTAMP_RE.match(line) for line in lines)

        # Re-rendering the same payload must not duplicate lines.
        window._apply_values({"log_lines": ["采集开始", "采集完成"]})
        assert len(bound_log.toPlainText().splitlines()) == 2

        # A new element only appends the new line.
        window._apply_values({"log_lines": ["采集开始", "采集完成", "已导出"]})
        assert [TIMESTAMP_RE.sub("", line) for line in bound_log.toPlainText().splitlines()] == [
            "采集开始",
            "采集完成",
            "已导出",
        ]

        # The unbound log receives one concise completion line per finished flow.
        assert run_log.toPlainText() == ""
        window.run_flow("flow_wait")
        assert window.wait_for_idle(20000) is True
        assert window.last_report is not None
        assert window.last_report.state == RunnerState.COMPLETED
        run_lines = run_log.toPlainText().splitlines()
        assert len(run_lines) == 1
        assert TIMESTAMP_RE.match(run_lines[0])
        assert "完成：等待流程" in run_lines[0]
    finally:
        window.close()


def test_histogram_widget_plots_bound_1d_and_2d_arrays() -> None:
    _app()
    window = _window()
    try:
        histogram = _record(window, "w_hist").widget

        samples_1d = [float(value) for value in range(0, 4096, 7)]
        window._apply_values({"frame_data": samples_1d})
        data = _histogram_data(histogram)
        assert data is not None, "histogram widget must expose getHistogram()"
        counts, edges = data
        assert counts.shape == (64,)
        assert edges.shape == (65,)
        assert counts.sum() == pytest.approx(len(samples_1d))

        samples_2d = np.arange(24 * 16, dtype=float).reshape(24, 16)
        window._apply_values({"frame_data": samples_2d})
        data = _histogram_data(histogram)
        assert data is not None
        counts, edges = data
        assert counts.shape == (64,)
        assert counts.sum() == pytest.approx(samples_2d.size)

        # Non-numeric / empty payloads are ignored instead of raising.
        window._apply_values({"frame_data": []})
        window._apply_values({"frame_data": "不是数组"})
    finally:
        window.close()


# --------------------------------------------------------------------------- moreBtn


def test_more_button_menu_opens_debug_dialog_about_and_toggles_theme(tmp_path) -> None:
    _app()
    window = _window()
    try:
        title_bar = window.findChild(QWidget, "titleBar")
        assert title_bar is not None
        more_btn = window.more_btn
        assert more_btn.objectName() == "moreBtn"
        assert (more_btn.width(), more_btn.height()) == (30, 30)
        assert more_btn.toolTip() == "更多"

        # WS-1000 order: moreBtn sits right before minBtn.
        layout = title_bar.layout()
        order = [
            item.widget().objectName()
            for index in range(layout.count())
            if (item := layout.itemAt(index)) is not None and item.widget() is not None
        ]
        assert order.index("moreBtn") < order.index("minBtn")
        assert order.index("minBtn") < order.index("maxBtn") < order.index("closeBtn")

        menu = window._build_more_menu()
        assert [action.text() for action in menu.actions()] == [
            MORE_MENU_SELECT_PROJ,
            MORE_MENU_DEBUG,
    MORE_MENU_PROCESS_DEBUG,
            MORE_MENU_THEME,
            MORE_MENU_VERSION,
            MORE_MENU_ABOUT,
        ]

        # Theme toggle swaps the WS-1000 light/dark runner stylesheets.
        light_qss = load_runner_theme(dark=False)
        dark_qss = load_runner_theme(dark=True)
        assert dark_qss != light_qss
        assert window.styleSheet() == light_qss
        window.theme_action.trigger()
        assert window._dark_theme is True
        assert window.styleSheet() == dark_qss
        window.toggle_theme()
        assert window._dark_theme is False
        assert window.styleSheet() == light_qss

        # 调试指令 opens CmdDebugDlg bound to the live session.
        window.debug_action.trigger()
        dialog = window.debug_dialog
        assert isinstance(dialog, CmdDebugDlg)
        assert dialog.session is window.session
        assert dialog.target_combo.currentText() == PROTOCOL_ITEMS[0]
        assert dialog.log_table.columnCount() == len(LOG_HEADERS)
        assert [dialog.log_table.horizontalHeaderItem(index).text() for index in range(4)] == list(LOG_HEADERS)

        # Sending in simulation records a [发送] line plus a simulated [接收] diagnostic.
        dialog.command_edit.setText("PWR:ON")
        dialog.send_btn.click()
        rows = dialog.log_records()
        assert len(rows) == 2
        assert rows[0][1] == DIRECTION_SEND and rows[0][3] == "PWR:ON"
        assert rows[1][1] == DIRECTION_RECV
        assert "仿真" in rows[1][3] and "未下发硬件" in rows[1][3]
        assert dialog.log_table.rowCount() == 2

        # HEX payloads are validated instead of crashing.
        dialog.hex_check.setChecked(True)
        dialog.command_edit.setText("0xABC")
        dialog.send_btn.click()
        assert "长度不合法" in dialog.hint_label.text()
        dialog.command_edit.setText("0A 1B 2C")
        dialog.send_btn.click()
        assert dialog.log_records()[-2][3] == "0A 1B 2C"

        csv_path = dialog.export_log(tmp_path / "cmd_debug.csv")
        assert csv_path.is_file()
        exported = csv_path.read_text(encoding="utf-8-sig")
        assert ",".join(LOG_HEADERS) in exported
        assert "PWR:ON" in exported and "0A 1B 2C" in exported

        txt_path = dialog.export_log(tmp_path / "cmd_debug.txt")
        assert txt_path.is_file()
        assert "PWR:ON" in txt_path.read_text(encoding="utf-8")

        # 清除 empties both the model and the table.
        dialog.clear_btn.click()
        assert dialog.log_records() == []
        assert dialog.log_table.rowCount() == 0

        # 关于 shows the WS-1000 version + open-source statement labels.
        window.about_action.trigger()
        about = window.about_dialog
        assert isinstance(about, AboutDlg)
        assert about.project_name == window.project.name
        assert about.host_version_label.text().startswith("上位机软件版本：")
        assert about.runner_version_label.text().startswith("运行器版本：")
        assert "开源" in about.license_text()
        assert about.findChild(QLabel, "aboutOpenSourceCaption").text() == "软件开源声明"
    finally:
        window.close()


def test_more_button_click_pops_menu_without_running_a_flow() -> None:
    _app()
    window = _window()
    try:
        # The real title-bar button wiring pops the menu (no flow is triggered).
        window.more_btn.click()
        menu = window.more_menu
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
        assert window.is_running is False
        assert window.last_report is None
    finally:
        window.close()
