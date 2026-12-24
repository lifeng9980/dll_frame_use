"""WS-1000 Creator 1:1 Designer shell regression tests (offscreen, deterministic)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QTreeWidgetItem, QWidget

from ir_test_designer.__main__ import main as designer_main
from ir_test_designer.core.project import ResourceSpec, new_default_project
from ir_test_designer.gui import ws_config_page as ws_config
from ir_test_designer.gui.main_window import IrTestDesignerWindow
from ir_test_designer.gui.script_editor import ScriptEditor
from ir_test_designer.gui.ws_config_page import ResourcePage, WsConfigPage, WsStepParamDialog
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


def _find_child(item: QTreeWidgetItem, text: str) -> QTreeWidgetItem | None:
    """Depth-first lookup of the first descendant (or self) whose column 0 text matches."""
    if item.text(0) == text:
        return item
    for index in range(item.childCount()):
        found = _find_child(item.child(index), text)
        if found is not None:
            return found
    return None


class _FakeSolution:
    """Duck-typed solution: only ``projects`` / ``active_project_id`` are required."""

    def __init__(self, projects: list, active_project_id: str = "") -> None:
        self.projects = projects
        self.active_project_id = active_project_id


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
    # 解决方案（基础配置/通信配置）+ 每个工程一个可展开子树
    assert [page.tree.topLevelItem(i).text(0) for i in range(page.tree.topLevelItemCount())] == [
        "解决方案",
        win.project.name,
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

    # 4 列中文变量表 / 4 列中文资源表（仪器名称/类别/绑定连接/连接状态）/ 复用 ScriptEditor
    win.open_config_page("variables")
    headers = [page.variable_page.table.horizontalHeaderItem(i).text() for i in range(4)]
    assert headers == ["名称", "类型", "初始值", "单位"]

    win.open_config_page("resources")
    res_headers = [page.resource_page.table.horizontalHeaderItem(i).text() for i in range(4)]
    assert res_headers == ["仪器名称", "类别", "绑定连接（串口/VISA/采集卡）", "连接状态"]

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


# ---------------------------------------------------------------- 解决方案 / 多工程左树

def test_solution_tree_lists_each_project_and_emits_project_selected() -> None:
    _app()
    project_a = new_default_project("工程甲")
    project_b = new_default_project("工程乙")
    page = WsConfigPage(project_a)

    # 单工程调用方仍可用：解决方案组 + 当前工程子树
    assert [page.tree.topLevelItem(i).text(0) for i in range(page.tree.topLevelItemCount())] == [
        "解决方案",
        "工程甲",
    ]

    # 顶部 + 图标发出 new_project_requested
    requested: list[int] = []
    page.new_project_requested.connect(lambda: requested.append(1))
    page.btn_new_solution.click()
    assert requested == [1]

    # set_solution：每个工程一个可展开子树（流程[流程管理/流程编排]、变量管理、资源管理、Python 脚本）
    page.set_solution(_FakeSolution([project_a, project_b], project_a.project_id))
    assert [page.tree.topLevelItem(i).text(0) for i in range(page.tree.topLevelItemCount())] == [
        "解决方案",
        "工程甲",
        "工程乙",
    ]
    texts = _tree_texts(page.tree)
    assert texts.count("基础配置") == 1
    assert texts.count("通信配置") == 1
    for section in ("流程管理", "流程编排", "变量管理", "资源管理", "Python 脚本"):
        assert texts.count(section) == 2

    # 激活工程加粗展开，其余工程默认折叠
    assert page.tree.topLevelItem(1).font(0).bold() is True
    assert page.tree.topLevelItem(1).isExpanded() is True
    assert page.tree.topLevelItem(2).font(0).bold() is False
    assert page.tree.topLevelItem(2).isExpanded() is False

    # 点击第二个工程的“流程编排”发出 project_selected(project_id)
    selected: list[str] = []
    page.project_selected.connect(selected.append)
    project_b_node = page.tree.topLevelItem(2)
    orch_item = _find_child(project_b_node, "流程编排")
    assert orch_item is not None
    page.tree.setCurrentItem(orch_item)
    assert selected == [project_b.project_id]
    assert page.current_key == "proc_orch"
    assert page.tree.currentItem() is orch_item

    # set_project(解决方案内的工程)：保留多工程树，只移动激活标记，不重复发信号
    page.set_project(project_b)
    assert [page.tree.topLevelItem(i).text(0) for i in range(page.tree.topLevelItemCount())] == [
        "解决方案",
        "工程甲",
        "工程乙",
    ]
    assert page.tree.topLevelItem(2).font(0).bold() is True
    resources_item = _find_child(page.tree.topLevelItem(2), "资源管理")
    assert resources_item is not None
    page.tree.setCurrentItem(resources_item)
    assert selected == [project_b.project_id]
    assert page.current_key == "resources"

    # 不属于解决方案的工程：回退单工程树
    standalone = new_default_project("独立工程")
    page.set_project(standalone)
    assert [page.tree.topLevelItem(i).text(0) for i in range(page.tree.topLevelItemCount())] == [
        "解决方案",
        "独立工程",
    ]


# ---------------------------------------------------------------- 通信配置（解决方案级本机硬件池）

def test_comm_config_tabs_and_upward_station_discovery(tmp_path, monkeypatch) -> None:
    _app()
    monkeypatch.delenv("IR_STATION_CONFIG", raising=False)
    monkeypatch.setattr(ws_config, "enumerate_serial_ports", lambda: [("COM3", "USB-SERIAL CH340")])
    monkeypatch.setattr(ws_config, "enumerate_visa_resources", lambda: ["USB0::0x2A8D::0x1102::MY123::INSTR"])
    monkeypatch.setattr(
        ws_config,
        "load_pinned_connections",
        lambda kind: ["COM9"] if kind == "serial" else ["ASRL9::INSTR"],
    )
    saved: dict[str, list[str]] = {}
    monkeypatch.setattr(
        ws_config,
        "save_pinned_connections",
        lambda kind, values: saved.__setitem__(kind, list(values)) or True,
    )

    # station.local.json 在解决方案根，工程目录在其下三层
    root = tmp_path / "solution-root"
    nested = root / "projects" / "ir-proj" / "sub"
    nested.mkdir(parents=True)
    station = root / "station.local.json"
    station.write_text(
        json.dumps(
            {
                "station_id": "pc-1",
                "devices": {
                    "it6332a_main": {"kind": "power_supply", "driver": "python.simulated_station"},
                    "dmm_main": {"kind": "dmm", "driver": "python.simulated_station"},
                },
                "roles": {"detector_power": {"device_id": "it6332a_main", "params": {"channel": 2}}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    page = WsConfigPage()
    comm = page.comm_page
    assert [comm.tabs.tabText(i) for i in range(comm.tabs.count())] == [
        "串口设备（COM）",
        "VISA 仪器",
        "本机工位（Workbench）",
        "TCP / 网口设备",
    ]

    comm.set_project_dir(nested)
    assert comm.station_path == station.resolve()
    assert str(station.resolve()) in comm.path_label.text()
    assert page.station_path == station.resolve()

    serial_table = comm.connection_tables["serial"]
    assert [serial_table.item(row, 0).text() for row in range(serial_table.rowCount())] == ["COM3", "COM9"]
    assert "USB-SERIAL CH340" in serial_table.item(0, 1).text()
    assert [serial_table.item(row, 2).text() for row in range(serial_table.rowCount())] == ["本机枚举", "已固定"]
    visa_table = comm.connection_tables["visa"]
    assert [visa_table.item(row, 0).text() for row in range(visa_table.rowCount())] == [
        "USB0::0x2A8D::0x1102::MY123::INSTR",
        "ASRL9::INSTR",
    ]

    report = comm.report_box.toPlainText()
    assert "工位标识：pc-1" in report
    assert "工位:<设备或角色名>" in report

    # 固定 / 取消固定自定义连接串写入本机 QSettings
    comm.connection_combos["serial"].setCurrentText("COM7")
    assert comm.pin_connection("serial") is True
    assert saved["serial"] == ["COM9", "COM7"]
    assert "COM7" in [serial_table.item(row, 0).text() for row in range(serial_table.rowCount())]
    comm.connection_combos["serial"].setCurrentText("COM7")
    assert comm.unpin_connection("serial") is True
    assert saved["serial"] == ["COM9"]
    assert "COM7" not in [serial_table.item(row, 0).text() for row in range(serial_table.rowCount())]

    # 工位设备同样可作为绑定连接（工位:<设备名>）
    options = comm.connection_options()
    assert "COM3" in options
    assert "工位:it6332a_main" in options


# ---------------------------------------------------------------- 资源管理（绑定连接 + 检查连接）

def test_resource_page_binds_and_checks_connections_without_blocking(monkeypatch) -> None:
    _app()
    project = new_default_project()
    project.resources = [
        ResourceSpec(id="res_online", name="探测器", kind="detector", params={"address": "COM3"}),
        ResourceSpec(id="res_absent", name="黑体", kind="blackbody", params={"address": "COM99"}),
        ResourceSpec(
            id="res_visa",
            name="数字万用表",
            kind="dmm",
            params={"address": "USB0::0x1234::0x5678::MY001::INSTR"},
        ),
        ResourceSpec(id="res_unbound", name="工位串口", kind="serial"),
    ]
    monkeypatch.setattr(ws_config, "enumerate_serial_ports", lambda: [("COM3", "USB-SERIAL CH340")])
    monkeypatch.setattr(ws_config, "enumerate_visa_resources", lambda: ["USB0::0x1234::0x5678::MY001::INSTR"])
    monkeypatch.setattr(ws_config, "load_pinned_connections", lambda kind: [])
    monkeypatch.setattr(ws_config, "discover_station_config", lambda *args, **kwargs: None)
    page = ResourcePage(project)
    page.set_project(project)
    assert page.table.rowCount() == 6  # 4 台自定义仪器 + 补齐的电源/采集卡 2 类逻辑仪器

    # 绑定连接列是可编辑下拉，含本机实时枚举到的 COM / VISA
    combo = page.table.cellWidget(0, 2)
    assert combo.isEditable() is True
    options = [combo.itemText(i) for i in range(combo.count())]
    assert "COM3" in options
    assert "USB0::0x1234::0x5678::MY001::INSTR" in options
    assert combo.currentText() == "COM3"

    results = page.check_connections()
    by_address = dict(results)
    assert by_address["COM3"] == ws_config.CONNECTION_ONLINE
    assert by_address["COM99"] == ws_config.CONNECTION_MISSING
    assert by_address[""] == ws_config.CONNECTION_UNBOUND

    assert page.table.item(0, 3).text() == "已连接"
    assert page.table.item(0, 3).foreground().color().name() == ws_config.CONNECTION_STATE_COLORS[
        ws_config.CONNECTION_ONLINE
    ]
    assert page.table.item(1, 3).text() == "未检测到，请检查控制线或先上电"
    assert page.table.item(1, 3).foreground().color().name() == ws_config.CONNECTION_STATE_COLORS[
        ws_config.CONNECTION_MISSING
    ]
    assert page.table.item(2, 3).text() == "已连接"
    assert "未绑定" in page.table.item(3, 3).text()

    # 检查连接不阻断：名称与绑定连接仍可编辑，并写回工程模型
    page.table.item(0, 0).setText("探测器A")
    assert project.resources[0].name == "探测器A"
    address_combo = page.table.cellWidget(0, 2)
    address_combo.setCurrentText("COM99")
    assert project.resources[0].params["address"] == "COM99"
    assert page.table.item(0, 3).text() == "未检查（点击「检查连接」）"
    address_combo.setCurrentText("")
    assert "address" not in project.resources[0].params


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
        def __init__(self, project, station_path=None, parent=None, project_dir=None) -> None:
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
