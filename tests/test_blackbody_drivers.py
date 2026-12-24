"""Offline unit tests for pure-Python SR-800N and Arui 200 blackbody drivers."""
from __future__ import annotations

import ast
import os
import struct
import threading
from pathlib import Path

import pytest

from ir_test_runner.blackbody_drivers import (
    SR800N_HARDWARE_TYPE,
    SR800N_MODEL_NAME,
    Arui200BlackbodyDriver,
    Sr800nBlackbodyDriver,
    arui200_encode_setpoint,
    arui200_parse_ambient,
    arui200_parse_temperature,
    sr800n_code,
    sr800n_frame,
    sr800n_parse_frame,
)
from ir_test_runner.context import RunContext
from ir_test_runner.direct_hardware import (
    DirectHardwareSession,
    merge_station_overrides,
)


class _VirtualClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


def _sr800n_status_frame(
    *,
    head: int = -1,
    hardware: int = 0x210,
    model: bytes = b"SR800N\x00",
    mode: int = 1,
    temp_c: float = 25.0,
    setpoint_c: float = 25.0,
    stable: bool = True,
    min_c: float = -20.0,
    max_c: float = 120.0,
    rev_e_float_len1: bool = False,
) -> bytes:
    def flt(val: float) -> bytes:
        return struct.pack(">f", val)

    params: list[tuple[int, bytes]] = [
        (SR800N_HARDWARE_TYPE, hardware.to_bytes(4, "big")),
        (SR800N_MODEL_NAME, model),
        (sr800n_code("mode", head), bytes((mode,))),
        (sr800n_code("temperature", head), flt(temp_c)),
        (sr800n_code("setpoint", head), flt(setpoint_c)),
        (sr800n_code("stable", head), (1 if stable else 0).to_bytes(4, "big")),
        (sr800n_code("minimum", head), flt(min_c)),
        (sr800n_code("maximum", head), flt(max_c)),
    ]
    if rev_e_float_len1:
        # Build a frame where temperature encodes length=1 but carries 4 bytes.
        parts = []
        temp_id = sr800n_code("temperature", head)
        for item, value in params:
            declared = 1 if item == temp_id else len(value)
            parts.append(item.to_bytes(2, "big") + declared.to_bytes(2, "big") + value)
        data = b"".join(parts)
        body = b"\xAA\x01" + (len(data) + 2).to_bytes(2, "big") + b"\x06" + data
        return body + bytes((-sum(body) & 0xFF,))
    return sr800n_frame(0x06, params)


class _FakeSerial:
    def __init__(self, responder) -> None:
        self._responder = responder
        self._rx = bytearray()
        self.tx_log: list[bytes] = []
        self.closed = False

    def reset_input_buffer(self) -> None:
        self._rx.clear()

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        self.tx_log.append(raw)
        reply = self._responder(raw)
        if reply:
            self._rx.extend(reply)
        return len(raw)

    def flush(self) -> None:
        return None

    def read(self, size: int) -> bytes:
        chunk = bytes(self._rx[:size])
        del self._rx[:size]
        return chunk

    def close(self) -> None:
        self.closed = True


class _FakeTcpSocket:
    def __init__(self, responder) -> None:
        self._responder = responder
        self._rx = bytearray()
        self.tx_log: list[bytes] = []
        self.closed = False

    def sendall(self, data: bytes) -> None:
        raw = bytes(data)
        self.tx_log.append(raw)
        reply = self._responder(raw)
        if reply:
            self._rx.extend(reply)

    def recv(self, size: int) -> bytes:
        chunk = bytes(self._rx[:size])
        del self._rx[:size]
        return chunk

    def close(self) -> None:
        self.closed = True


# --------------------------------------------------------------------------- hygiene
def test_blackbody_drivers_are_zero_qt() -> None:
    path = Path("src/ir_test_runner/blackbody_drivers.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("PySide6", "silx", "ir_test_designer.gui"))
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(("PySide6", "silx", "ir_test_designer.gui"))


# --------------------------------------------------------------------------- SR-800N
def test_sr800n_udp_datagram_and_station_dispatch(monkeypatch):
    from ir_test_runner import blackbody_drivers as bb

    class Datagram:
        def settimeout(self, timeout):
            assert timeout > 0
        def connect(self, addr):
            assert addr == ("unit.example", 5200)
        def send(self, data):
            assert data.startswith(bytes([170, 1])) and data[4] == 8
            return len(data)
        def recv(self, size):
            assert size == 1025
            return _sr800n_status_frame()
        def close(self):
            self.closed = True

    sock = Datagram()
    monkeypatch.setattr(bb.socket, "socket", lambda family, kind: sock)
    session = DirectHardwareSession(None)
    session.station = merge_station_overrides({}, {
        "blackbody_driver": "sr800n", "blackbody_transport": "udp",
        "blackbody_host": "unit.example", "blackbody_port": "5200"})
    assert session.station_config_snapshot()["blackbody_transport"] == "udp"
    driver = session._ensure_python_blackbody({})
    assert driver.read_status()["actual_c"] == 25
    driver.close()
    assert sock.closed


def test_dcn_tcp_checks_identity_head_and_setpoint_before_accepting():
    from ir_test_runner.blackbody_drivers import Dcn1000TcpDriver
    clock = _VirtualClock()
    class Link:
        def __init__(self):
            self.sent = []
            self.rx = bytearray()
            self.model = b"DCN1000"
        def sendall(self, msg):
            self.sent.append(msg)
            code = msg[2]
            value = {135: self.model, 56: b"0,A", 73: b"0,0", 67: b"-5,0",
                     66: b"100,0", 97: b"25,0", 114: b"25,0"}[code]
            if msg[1] == 49:
                assert msg == bytes([27]) + b"1a25.000,0\r"
                value = bytes([6])
            self.rx.extend(bytes([27, code]) + value + b"\r")
        def recv(self, n):
            b = bytes(self.rx[:n])
            del self.rx[:n]
            return b
        def close(self):
            pass
    link = Link()
    d = Dcn1000TcpDriver("unit.example", socket_factory=lambda *_: link,
                         clock=clock, sleep_fn=clock.sleep)
    assert d.wait_stable(25, window_ms=0)["stable"]
    link.model = b"wrong"
    with pytest.raises(ValueError, match="型号"):
        d.set_temperature(25)
    assert sum(m[1] == 49 for m in link.sent) == 1


def test_sr800n_frame_roundtrip_and_rev_e_quirk() -> None:
    assert sr800n_code("temperature", -1) == 0x07D7
    assert sr800n_code("temperature", 0) == 0x07D7
    assert sr800n_code("temperature", 1) == 0x07D7 + 1000
    with pytest.raises(ValueError):
        sr800n_code("temperature", 2)

    raw = _sr800n_status_frame(temp_c=35.25, rev_e_float_len1=True)
    service, values = sr800n_parse_frame(raw)
    assert service == 0x06
    assert struct.unpack(">f", values[sr800n_code("temperature", -1)])[0] == pytest.approx(35.25)

    corrupted = bytearray(raw)
    corrupted[-1] ^= 0xFF
    with pytest.raises(ValueError, match="校验和"):
        sr800n_parse_frame(bytes(corrupted))


def test_sr800n_driver_status_set_and_safety_checks() -> None:
    state = {"mode": 1, "temp": 25.0, "sp": 25.0, "stable": True, "hardware": 0x210}
    ports: list[_FakeSerial] = []

    def respond(req: bytes) -> bytes:
        service, params = sr800n_parse_frame(req)
        if service == 0x06:
            sp_id = sr800n_code("set_command", 1)
            state["sp"] = struct.unpack(">f", params[sp_id])[0]
            return b""
        if len(params) == 1 and sr800n_code("setpoint", 1) in params:
            return sr800n_frame(0x06, [(sr800n_code("setpoint", 1), struct.pack(">f", state["sp"]))])
        return _sr800n_status_frame(
            head=1,
            hardware=state["hardware"],
            mode=state["mode"],
            temp_c=state["temp"],
            setpoint_c=state["sp"],
            stable=state["stable"],
        )

    def make_serial(_port: str, _baud: int, _timeout: float) -> _FakeSerial:
        dev = _FakeSerial(respond)
        ports.append(dev)
        return dev

    clock = _VirtualClock()
    driver = Sr800nBlackbodyDriver(
        "COM_TEST",
        head=1,
        serial_factory=make_serial,
        clock=clock,
        sleep_fn=clock.sleep,
        settle_readback_s=0.0,
    )
    status = driver.read_status()
    assert status["actual_c"] == pytest.approx(25.0)
    assert status["head"] == 1
    assert status["source"] == "driver"

    assert driver.set_temperature(35.0) == pytest.approx(35.0)
    # Reuses the same serial handle across calls.
    assert len(ports) == 1

    with pytest.raises(ValueError, match="超出设备范围"):
        driver.set_temperature(200.0)

    state["mode"] = 2
    with pytest.raises(ValueError, match="绝对模式"):
        driver.set_temperature(30.0)

    state["mode"] = 1
    state["hardware"] = 0x999
    with pytest.raises(ValueError, match="硬件类型"):
        driver.read_status()

    driver.close()
    assert ports[0].closed is True


def test_sr800n_wait_stable_and_cancel() -> None:
    reads = {"n": 0}
    clock = _VirtualClock()

    def respond(req: bytes) -> bytes:
        service, params = sr800n_parse_frame(req)
        if service == 0x06:
            return b""
        if len(params) == 1 and sr800n_code("setpoint", -1) in params:
            return sr800n_frame(0x06, [(sr800n_code("setpoint", -1), struct.pack(">f", 35.0))])
        reads["n"] += 1
        # Warm up for the first two polls, then settle.
        temp = 30.0 if reads["n"] <= 3 else 35.02
        return _sr800n_status_frame(temp_c=temp, setpoint_c=35.0, stable=(reads["n"] > 3))

    driver = Sr800nBlackbodyDriver(
        "COM_TEST",
        serial_factory=lambda *_: _FakeSerial(respond),
        clock=clock,
        sleep_fn=clock.sleep,
        settle_readback_s=0.0,
    )
    res = driver.wait_stable(35.0, tolerance_c=0.1, window_ms=1000, timeout_ms=10000, poll_interval_s=0.5)
    assert res["stable"] is True
    assert res["actual_c"] == pytest.approx(35.02)
    assert res["source"] == "driver"

    ev = threading.Event()
    ev.set()
    with pytest.raises(InterruptedError, match="取消"):
        driver.wait_stable(35.0, cancel_event=ev)


# --------------------------------------------------------------------------- Arui 200
def test_arui200_protocol_encode_and_parse() -> None:
    assert arui200_encode_setpoint(25.0) == bytes.fromhex("1B 31 41 2B 30 32 35 30 30 30 0D")
    assert arui200_encode_setpoint(-5.0) == bytes.fromhex("1B 31 41 2D 30 30 35 30 30 30 0D")
    assert arui200_parse_temperature(bytes.fromhex("1B 52 2B 30 32 35 30 30 30 0D")) == pytest.approx(25.0)
    assert arui200_parse_temperature(bytes.fromhex("1B 52 2D 30 30 35 30 30 30 0D")) == pytest.approx(-5.0)
    assert arui200_parse_ambient(b"\x1bt17.0\x0d") == pytest.approx(17.0)

    with pytest.raises(ValueError):
        arui200_parse_temperature(b"\x1bR+02500\x0d")
    with pytest.raises(ValueError):
        arui200_parse_ambient(b"\x1btBAD\x0d")


def test_arui200_driver_status_wait_stable_and_cancel() -> None:
    temps = iter([22.0, 24.95, 25.02, 24.8, 25.01, 25.00, 25.01])
    clock = _VirtualClock()
    sockets: list[_FakeTcpSocket] = []

    def respond(req: bytes) -> bytes:
        if req.startswith(b"\x1b1A"):
            return b"\x1bA\x06\x0d"
        if req == b"\x1b0R\x0d":
            t = next(temps, 25.0)
            milli = int(round(t * 1000))
            sign = b"-" if milli < 0 else b"+"
            return b"\x1bR" + sign + f"{abs(milli):06d}".encode("ascii") + b"\x0d"
        if req == b"\x1b0t\x0d":
            return b"\x1bt21.5\x0d"
        return b""

    def make_sock(_host: str, _port: int, _timeout: float) -> _FakeTcpSocket:
        sock = _FakeTcpSocket(respond)
        sockets.append(sock)
        return sock

    driver = Arui200BlackbodyDriver(
        "127.0.0.1",
        port=2101,
        socket_factory=make_sock,
        clock=clock,
        sleep_fn=clock.sleep,
    )
    status = driver.read_status()
    assert status["actual_c"] == pytest.approx(22.0)
    assert status["ambient_c"] == pytest.approx(21.5)
    assert status["source"] == "driver"

    res = driver.wait_stable(25.0, tolerance_c=0.1, window_ms=1000, timeout_ms=10000, poll_interval_s=0.5)
    assert res["stable"] is True
    assert res["source"] == "driver"
    assert len(sockets) == 1

    ev = threading.Event()
    ev.set()
    with pytest.raises(InterruptedError, match="取消"):
        driver.wait_stable(25.0, cancel_event=ev)

    driver.close()
    assert sockets[0].closed is True


def test_direct_hardware_dispatches_python_blackbody_without_sdk() -> None:
    station = merge_station_overrides(
        {"devices": {}, "detector": {}, "power": {}, "capture": {}},
        {
            "blackbody_driver": "arui200",
            "blackbody_host": "127.0.0.1",
            "blackbody_port": "2101",
        },
    )
    assert station["blackbody"]["driver"] == "arui200"
    assert station["blackbody"]["connection"] == {"host": "127.0.0.1", "port": 2101}

    session = DirectHardwareSession(None)
    session.mode = "hardware"
    session.station = station
    snap = session.station_config_snapshot()
    assert snap["blackbody_driver"] == "arui200"
    assert snap["blackbody_host"] == "127.0.0.1"
    assert snap["blackbody_port"] == "2101"

    class _StubBlackbody:
        def wait_stable(self, target_c, tolerance_c, window_ms, timeout_ms, *, cancel_event=None):
            return {
                "target_readback_c": target_c,
                "actual_c": target_c,
                "setpoint_c": target_c,
                "stable": True,
                "source": "driver",
            }

        def close(self) -> None:
            return None

    session._blackbody_driver = _StubBlackbody()
    session._blackbody_key = ("arui200", "127.0.0.1", 2101)
    result = session.blackbody_wait_stable(RunContext(), {"target_c": 35.0})
    assert result["stable"] is True
    assert result["source"] == "driver"
    assert session._sdk is None  # Frozen SDK was never touched.


def test_station_config_dialog_lists_sr800n_and_arui200() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from ir_test_runner.station_config_dialog import StationConfigDialog

    _app = QApplication.instance() or QApplication([])
    dlg = StationConfigDialog(
        {"blackbody_driver": "sr800n", "blackbody_host": "COM7", "blackbody_port": ""},
        enumerator=lambda: {"com_ports": ["COM7"], "visa_resources": [], "fx3_devices": ["0"]},
    )
    items = [dlg.blackbody_driver_combo.itemText(i) for i in range(dlg.blackbody_driver_combo.count())]
    assert "sr800n" in items
    assert "arui200" in items
    assert dlg.overrides()["blackbody_driver"] == "sr800n"
    assert dlg.overrides()["blackbody_host"] == "COM7"
    dlg.close()
