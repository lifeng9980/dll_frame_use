"""WS-1000 Creator 1:1 Designer shell regression tests (offscreen, deterministic)."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QWidget

from ir_test_designer.__main__ import main as designer_main
from ir_test_designer.core.project import new_default_project
from ir_test_designer.gui.main_window import IrTestDesignerWindow
from ir_test_designer.gui.script_editor import ScriptEditor
from ir_test_designer.gui.ws_config_page import WsConfigPage, WsStepParamDialog
from ir_test_designer.gui.ws_navi_bar import NAVI_BAR_WIDTH, NaviBar


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _tree_texts(tree) -> list[str]:
    texts: list[str] = []

    def walk(item) -> None:
        texts.append(item.text(0))
        for index in range(item.childCount()):
            walk(item.child(index))

    for index in range(tree.topLevelItemCount()):
        walk(tree.topLevelItem(index))
    return texts


# --------------------------------------------------------------------- 主壳

def test_window_boots_with_navibar_and_switches_modes() -> None:
    _app()
    win = IrTestDesignerWindow()

    assert win.objectName() == "UcsDesignerClass"
    assert (win.width(), win.height()) == (1280, 720)

    navi = win.findChild(NaviBar, "NaviBar")
    assert navi is not None and navi is win.navi_bar
    assert NAVI_BAR_WIDTH == 36
    assert navi.width() == 36
    assert navi.count() == 2
    assert [button.toolTip() for button in navi.buttons] == ["配置", "界面设计"]
    assert all(button.isCheckable() for button in navi.buttons)

    # 5 WS-1000 顶级菜单
    assert [action.menu().title() for action in win.menuBar().actions() if action.menu()] == [
        "解决方案",
        "工具",
        "设置",
        "帮助",
        "辅助工具",
    ]

    # 紧凑工具栏：新建/打开/保存/撤销/重做/运行（无发布按钮）
    toolbar_texts = [action.text() for action in win.toolbar.actions() if action.text()]
    assert toolbar_texts == ["新建", "打开", "保存", "撤销", "重做", "运行 (WsRunner)"]

    # 模式 0 = 配置页，模式 1 = 三栏画布页
    assert isinstance(win.page_stack.widget(0), WsConfigPage)
    navi.buttons[0].click()
    assert win.page_stack.currentIndex() == 0
    assert win.navi_bar.current_index() == 0

    navi.buttons[1].click()
    assert win.page_stack.currentIndex() == 1
    assert win.navi_bar.current_index() == 1
    assert win.center_tabs.currentIndex() == 0

    # designer.dll 三栏工作区：扁平控件箱(24x24) | 画布(TabBarEx + 11 对齐) | 属性树
    assert win.widget_box.iconSize().width() == 24
    assert win.widget_box.topLevelItemCount() >= 12
    assert win.page_tabs.objectName() == "TabBarEx"
    assert len(win.align_actions) == 11
    assert win.inspector is not None and win.inspector.parent() is not None

    win.dirty = False
    win.close()


# --------------------------------------------------------------------- 配置页

def test_config_page_tree_matches_ws1000_sections() -> None:
    _app()
    win = IrTestDesignerWindow()
    page = win.config_page

    assert page.tree.isHeaderHidden() is True
    assert page.tree.indentation() == 12
    assert [page.tree.topLevelItem(i).text(0) for i in range(page.tree.topLevelItemCount())] == [
        "解决方案",
        "工程",
    ]
    texts = _tree_texts(page.tree)
    for expected in (
        "基础配置",
        "通信配置",
        "流程管理",
        "流程编排",
        "变量管理",
        "资源管理",
        "Python 脚本",
    ):
        assert expected in texts

    # 4 列中文变量表 / 2 列中文资源表 / 复用 ScriptEditor
    win.open_config_page("variables")
    headers = [page.variable_page.table.horizontalHeaderItem(i).text() for i in range(4)]
    assert headers == ["名称", "类型", "初始值", "单位"]

    win.open_config_page("resources")
    res_headers = [page.resource_page.table.horizontalHeaderItem(i).text() for i in range(2)]
    assert res_headers == ["仪器名称", "类别"]

    win.open_config_page("scripts")
    assert isinstance(page.script_editor, ScriptEditor)

    win.dirty = False
    win.close()


def test_resource_page_seeds_six_chinese_logical_instruments() -> None:
    _app()
    project = new_default_project()
    project.resources = []
    win = IrTestDesignerWindow(project=project)
    win.open_config_page("resources")

    page = win.config_page.resource_page
    assert page.table.rowCount() == 6
    names = [page.table.item(row, 0).text() for row in range(6)]
    assert names == ["探测器电源", "黑体", "探测器", "图像采集卡", "数字万用表", "工位串口"]
    categories = [page.table.cellWidget(row, 1).currentText() for row in range(6)]
    assert categories == ["电源", "黑体", "探测器", "采集卡", "数字万用表", "串口设备"]

    win.dirty = False
    win.close()

    # 已有部分资源的工程也会补齐 6 类标准逻辑仪器（自定义项保留）。
    default_win = IrTestDesignerWindow()
    default_win.open_config_page("resources")
    kinds = {res.kind for res in default_win.project.resources}
    assert {"power_supply", "blackbody", "detector", "camera", "dmm", "serial"} <= kinds
    assert len(default_win.project.resources) == 6
    default_win.dirty = False
    default_win.close()


# --------------------------------------------------------------------- 流程编排

def test_power_step_dialog_switches_type_and_hides_internal_names(monkeypatch) -> None:
    _app()
    win = IrTestDesignerWindow()
    win.open_config_page("proc_orch")
    orch = win.config_page.process_orch_page
    flow = win.project.flows[0]

    before = len(flow.nodes)
    node = orch.add_step("电源操作")
    assert node is not None
    assert node.module_id == "power.set_output"
    assert len(flow.nodes) == before + 1

    # 极简参数弹窗：类型下拉 + 中文参数行
    dialog = WsStepParamDialog(node, project=win.project, parent=win)
    assert dialog.windowTitle() == "电源参数"
    assert dialog.select_combo is not None
    options = [dialog.select_combo.itemText(i) for i in range(dialog.select_combo.count())]
    assert options == [
        "打开输出（保留当前设定）",
        "关闭输出",
        "设置电压限流并打开",
        "读取状态",
        "等待达稳",
    ]

    # 打开输出（保留当前设定）不需要值/限流
    dialog.select_combo.setCurrentIndex(options.index("打开输出（保留当前设定）"))
    assert dialog.editors["voltage_v"].isVisibleTo(dialog) is False
    dialog.accept()
    assert node.params.get("action") == "output_on"
    assert node.params.get("enabled") is True
    orch.rebuild()  # 应用内由命令式重建同步视图

    # 通过“设置”路径切换到“读取状态”：弹窗写回参数，页面重建步骤列表
    def _exec_read_status(self) -> int:
        labels = [self.select_combo.itemText(i) for i in range(self.select_combo.count())]
        self.select_combo.setCurrentIndex(labels.index("读取状态"))
        self.accept()
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(WsStepParamDialog, "exec", _exec_read_status, raising=True)
    assert orch.open_step_param_dialog() is not None
    current = orch.current_node()
    assert current is not None
    assert current.params.get("action") == "read_status"
    assert current.module_id == "power.read"
    assert "enabled" not in current.params
    assert current.name == "电源操作（读取状态）"

    # 步骤列表只显示中文：零英文 module_id / node_id / 参数键
    step_texts = _tree_texts(orch.tree)
    joined = " ".join(step_texts)
    assert "电源操作（读取状态）" in step_texts
    assert "power.set_output" not in joined
    assert "power.wait_stable" not in joined
    for internal in ("module_id", "node_", "action=", "enabled"):
        assert internal not in joined
    assert current.id not in joined

    win.dirty = False
    win.close()


def test_settings_button_opens_blackbody_dialog(monkeypatch) -> None:
    _app()
    win = IrTestDesignerWindow()
    win.open_config_page("proc_orch")
    orch = win.config_page.process_orch_page
    node = orch.add_step("黑体操作")
    assert node is not None and node.module_id == "blackbody.wait_stable"

    seen: dict[str, object] = {}

    def _fake_exec(self) -> int:  # noqa: ANN001 - Qt signature
        seen["title"] = self.windowTitle()
        seen["options"] = [self.select_combo.itemText(i) for i in range(self.select_combo.count())]
        return 0

    monkeypatch.setattr(WsStepParamDialog, "exec", _fake_exec, raising=True)
    dialog = orch.open_step_param_dialog()
    assert dialog is not None
    assert seen["title"] == "黑体参数"
    assert seen["options"] == ["待机", "读取绝对温度", "设置温度", "读取环境温度"]

    win.dirty = False
    win.close()


# --------------------------------------------------------------------- 运行入口

def test_run_action_opens_runner_without_publish_or_preflight(monkeypatch) -> None:
    _app()
    win = IrTestDesignerWindow()
    seen: dict[str, object] = {}

    class FakeRunner(QWidget):
        def __init__(self, project, station_path=None, parent=None) -> None:
            super().__init__(parent)
            seen["project"] = project
            seen["station_path"] = station_path

        def show(self) -> None:  # noqa: D102 - Qt override
            seen["shown"] = True

    module = types.ModuleType("ir_test_runner.ws_runner_window")
    module.WsRunnerWindow = FakeRunner  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ir_test_runner.ws_runner_window", module)

    win.act_run.trigger()
    assert seen.get("shown") is True
    assert seen.get("project") is win.project
    assert "station_path" in seen

    win.dirty = False
    win.close()


# --------------------------------------------------------------------- CLI

def test_python_m_designer_smoke_exits_zero() -> None:
    _app()
    assert designer_main(["--smoke"]) == 0

    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(root / "src"))
    proc = subprocess.run(
        [sys.executable, "-m", "ir_test_designer", "--smoke"],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr
