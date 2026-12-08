"""TCP / 网口设备 support tests (offscreen, deterministic, machine-local QSettings isolated)."""
from __future__ import annotations

import json
import os
import socket

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from ir_test_designer.core.project import ResourceSpec, new_default_project
from ir_test_designer.gui import ws_config_page as ws_config
from ir_test_designer.gui.ws_config_page import CommCfgPage, ResourcePage


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def isolated_settings(tmp_path, monkeypatch):
    """Point every ``QSettings("IR Test Platform", "local")`` read/write at a temp INI file."""
    path = tmp_path / "local-settings.ini"

    def factory() -> QSettings:
        return QSettings(str(path), QSettings.Format.IniFormat)

    monkeypatch.setattr(ws_config, "_qsettings", factory)
    return path


@pytest.fixture()
def tcp_listener():
    """A real ephemeral TCP listener on 127.0.0.1:0 that accepts one connect."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    host, port = server.getsockname()
    try:
        yield host, int(port)
    finally:
        try:
            server.close()
        except OSError:
            pass


def _closed_port() -> int:
    """Bind an ephemeral port, then close it so connects are refused."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = int(probe.getsockname()[1])
    probe.close()
    return port


def _quiet_local_enumeration(monkeypatch) -> None:
    monkeypatch.setattr(ws_config, "enumerate_serial_ports", lambda: [])
    monkeypatch.setattr(ws_config, "enumerate_visa_resources", lambda: [])
    monkeypatch.setattr(ws_config, "load_pinned_connections", lambda kind: [])
    monkeypatch.setattr(ws_config, "discover_station_config", lambda *args, **kwargs: None)


# --------------------------------------------------------------------- 地址解析

@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("tcp://192.168.1.50:502", ("192.168.1.50", 502)),
        ("192.168.1.50:5000", ("192.168.1.50", 5000)),
        ("  tcp://10.0.0.7:2000  ", ("10.0.0.7", 2000)),
        ("TCP://127.0.0.1:1", ("127.0.0.1", 1)),
    ],
)
def test_parse_tcp_address_accepts_tcp_and_bare_forms(address, expected) -> None:
    assert ws_config.parse_tcp_address(address) == expected


@pytest.mark.parametrize(
    "address",
    [
        "",
        "   ",
        "COM3",
        "USB0::0x1234::0x5678::MY001::INSTR",
        "192.168.1.50",
        "tcp://192.168.1.50",
        "tcp://:502",
        ":502",
        "192.168.1.50:0",
        "192.168.1.50:70000",
        "192.168.1.50:abc",
        "tcp://192.168.1.50:502/extra",
        "visa://192.168.1.50:502",
    ],
)
def test_parse_tcp_address_rejects_invalid_input(address) -> None:
    assert ws_config.parse_tcp_address(address) is None


def test_format_tcp_address_is_canonical() -> None:
    assert ws_config.format_tcp_address(" 192.168.1.50 ", 502) == "tcp://192.168.1.50:502"


# --------------------------------------------------------------------- 探活

def test_probe_tcp_endpoint_reports_reachable_listener(tcp_listener) -> None:
    host, port = tcp_listener
    reachable, detail = ws_config.probe_tcp_endpoint(host, port, timeout_s=1.0)
    assert reachable is True
    assert detail.startswith("TCP 可达")
    assert "ms" in detail


def test_probe_tcp_endpoint_reports_closed_port_as_unreachable() -> None:
    reachable, detail = ws_config.probe_tcp_endpoint("127.0.0.1", _closed_port(), timeout_s=0.5)
    assert reachable is False
    assert detail == "连接超时/拒绝"


# --------------------------------------------------------------------- 通信配置：TCP 分页

def test_comm_tcp_tab_adds_persists_and_tests_endpoints(isolated_settings, monkeypatch) -> None:
    _app()
    _quiet_local_enumeration(monkeypatch)
    monkeypatch.setattr(ws_config, "list_local_ipv4_addresses", lambda: ["192.168.1.10"])

    page = CommCfgPage()
    tabs = [page.tabs.tabText(i) for i in range(page.tabs.count())]
    assert tabs.count("TCP / 网口设备") == 1
    assert tabs.index("TCP / 网口设备") == 3

    hint = page.tcp_ip_hint.text()
    assert "本机网卡 IP" in hint and "192.168.1.10" in hint and "同网段" in hint
    assert page.tcp_host_edit.placeholderText() == "192.168.1.100"
    assert page.tcp_port_spin.minimum() == 1
    assert page.tcp_port_spin.maximum() == 65535
    assert page.tcp_port_spin.value() == 502

    # 添加并固定一台 TCP 黑体
    page.tcp_label_edit.setText("主黑体 DCN1000")
    page.tcp_host_edit.setText("192.168.1.100")
    page.tcp_port_spin.setValue(502)
    assert page.add_tcp_connection() is True
    table = page.tcp_table
    assert table.rowCount() == 1
    assert table.item(0, 0).text() == "主黑体 DCN1000"
    assert table.item(0, 1).text() == "tcp://192.168.1.100:502"
    assert table.item(0, 2).text() == "未检查（点击「检查连接」）"
    assert page.tcp_addresses() == ["tcp://192.168.1.100:502"]
    assert "tcp://192.168.1.100:502" in page.available_connections()

    # 立即写进本机 QSettings（JSON，键 connections/tcp）
    stored = isolated_settings and QSettings(str(isolated_settings), QSettings.Format.IniFormat)
    raw = stored.value("connections/tcp", "")
    payload = json.loads(raw if isinstance(raw, str) else json.dumps(raw))
    assert payload == [{"label": "主黑体 DCN1000", "address": "tcp://192.168.1.100:502"}]

    # 非法输入不落盘
    page.tcp_host_edit.setText("")
    assert page.add_tcp_connection() is False
    page.tcp_host_edit.setText("192.168.1.101")

    # 新实例从 QSettings 还原
    restarted = CommCfgPage()
    assert restarted.tcp_pinned_connections() == [
        {"label": "主黑体 DCN1000", "address": "tcp://192.168.1.100:502"}
    ]
    assert restarted.tcp_table.item(0, 1).text() == "tcp://192.168.1.100:502"

    # 测试全部连通性：可达绿色 / 不可达琥珀色（探活被替换为确定性假实现）
    restarted.tcp_label_edit.setText("二号黑体")
    restarted.tcp_host_edit.setText("192.168.1.101")
    restarted.tcp_port_spin.setValue(502)
    assert restarted.add_tcp_connection() is True

    calls: list[tuple[str, int]] = []

    def fake_probe(host: str, port: int, timeout_s: float = 0.5):
        calls.append((host, port))
        if host == "192.168.1.100":
            return True, "TCP 可达 (3 ms)"
        return False, "连接超时/拒绝"

    monkeypatch.setattr(ws_config, "probe_tcp_endpoint", fake_probe)
    results = restarted.test_tcp_connections()
    assert calls == [("192.168.1.100", 502), ("192.168.1.101", 502)]
    assert results == [
        ("tcp://192.168.1.100:502", ws_config.CONNECTION_ONLINE),
        ("tcp://192.168.1.101:502", ws_config.CONNECTION_MISSING),
    ]
    ok_row, bad_row = 0, 1
    assert "TCP 可达" in restarted.tcp_table.item(ok_row, 2).text()
    assert (
        restarted.tcp_table.item(ok_row, 2).foreground().color().name()
        == ws_config.CONNECTION_STATE_COLORS[ws_config.CONNECTION_ONLINE]
    )
    assert "未检测到" in restarted.tcp_table.item(bad_row, 2).text()
    assert (
        restarted.tcp_table.item(bad_row, 2).foreground().color().name()
        == ws_config.CONNECTION_STATE_COLORS[ws_config.CONNECTION_MISSING]
    )

    # 删除选中行后持久化随之更新
    restarted.tcp_table.selectRow(0)
    assert restarted.remove_tcp_connection() is True
    assert restarted.tcp_addresses() == ["tcp://192.168.1.101:502"]
    assert ws_config.load_pinned_tcp_connections() == [
        {"label": "二号黑体", "address": "tcp://192.168.1.101:502"}
    ]


# --------------------------------------------------------------------- 资源管理：TCP 绑定

def test_resource_page_offers_and_checks_tcp_bindings(isolated_settings, monkeypatch, tcp_listener) -> None:
    _app()
    _quiet_local_enumeration(monkeypatch)
    host, live_port = tcp_listener
    dead_port = _closed_port()

    assert ws_config.save_pinned_tcp_connections(
        [{"label": "主黑体 DCN1000", "address": "tcp://192.168.1.100:502"}]
    ) is True

    project = new_default_project()
    project.resources = [
        ResourceSpec(
            id="res_tcp_on",
            name="主黑体",
            kind="blackbody",
            params={"address": f"tcp://{host}:{live_port}"},
        ),
        ResourceSpec(
            id="res_tcp_off",
            name="备黑体",
            kind="blackbody",
            params={"address": f"tcp://127.0.0.1:{dead_port}"},
        ),
        ResourceSpec(id="res_unbound", name="工位串口", kind="serial"),
    ]

    page = ResourcePage(project)
    page.set_project(project)

    combo = page.table.cellWidget(0, 2)
    options = [combo.itemText(i) for i in range(combo.count())]
    assert "tcp://192.168.1.100:502" in options
    assert combo.currentText() == f"tcp://{host}:{live_port}"

    probed: list[tuple[str, int]] = []

    def fake_probe(host_text: str, port: int, timeout_s: float = 0.5):
        probed.append((host_text, int(port)))
        if int(port) == live_port:
            return True, "TCP 可达 (2 ms)"
        return False, "连接超时/拒绝"

    monkeypatch.setattr(ws_config, "probe_tcp_endpoint", fake_probe)
    results = page.check_connections()
    assert probed == [(host, live_port), ("127.0.0.1", dead_port)]

    by_address = dict(results)
    assert by_address[f"tcp://{host}:{live_port}"] == ws_config.CONNECTION_ONLINE
    assert by_address[f"tcp://127.0.0.1:{dead_port}"] == ws_config.CONNECTION_MISSING
    assert by_address[""] == ws_config.CONNECTION_UNBOUND

    online_item = page.table.item(0, 3)
    assert "已连接" in online_item.text() and "TCP 可达" in online_item.text()
    assert online_item.foreground().color().name() == ws_config.CONNECTION_STATE_COLORS[
        ws_config.CONNECTION_ONLINE
    ]
    offline_item = page.table.item(1, 3)
    assert offline_item.text() == "未检测到，请检查网线/IP 或先上电"
    assert offline_item.foreground().color().name() == ws_config.CONNECTION_STATE_COLORS[
        ws_config.CONNECTION_MISSING
    ]

    # 只作提示：检查后名称与绑定连接仍可编辑并写回工程模型
    page.table.item(0, 0).setText("主黑体 DCN1000")
    assert project.resources[0].name == "主黑体 DCN1000"
    address_combo = page.table.cellWidget(1, 2)
    address_combo.setCurrentText("tcp://192.168.1.77:5000")
    assert project.resources[1].params["address"] == "tcp://192.168.1.77:5000"
    assert page.table.item(1, 3).text() == "未检查（点击「检查连接」）"

    # 新固定的 TCP 端点在资源页再次显示时自动出现在绑定连接下拉里
    assert ws_config.save_pinned_tcp_connections(
        [
            {"label": "主黑体 DCN1000", "address": "tcp://192.168.1.100:502"},
            {"label": "二号黑体", "address": "tcp://192.168.1.101:502"},
        ]
    ) is True
    page.show()
    try:
        combo = page.table.cellWidget(0, 2)
        options = [combo.itemText(i) for i in range(combo.count())]
        assert "tcp://192.168.1.101:502" in options
    finally:
        page.hide()
