"""Zero-Qt drivers for SR-800N (serial/UDP VIP), DCN1000 and Arui 200 (TCP).

These drivers bypass the frozen ``IR_station.dll`` C ABI so new blackbody controllers
can be added, tested, and cancelled safely in Python without modifying the SDK.
"""
from __future__ import annotations

import math
import socket
import struct
import threading
import time
from typing import Any, Callable


# --------------------------------------------------------------------------- helpers
def _check_cancelled(cancel_event: Any | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("黑体控温已取消")


def _wait_or_cancel(seconds: float, cancel_event: Any | None, sleep_fn: Callable[[float], None]) -> None:
    if seconds <= 0:
        return
    if cancel_event is not None:
        if cancel_event.wait(seconds):
            raise InterruptedError("黑体控温已取消")
        return
    sleep_fn(seconds)


# --------------------------------------------------------------------------- SR-800N (RS232 VIP)
SR800N_HARDWARE_TYPE = 0x0064
SR800N_MODEL_NAME = 0x177A
SR800N_BASE_CODES = {
    "stable": 0x07D5,
    "temperature": 0x07D7,
    "mode": 0x07F0,
    "set_command": 0x07F1,
    "setpoint": 0x07F3,
    "minimum": 0x0834,
    "maximum": 0x0835,
}
SR800N_FLOAT_CODES = frozenset(
    SR800N_BASE_CODES[name] + offset
    for name in ("temperature", "set_command", "setpoint", "minimum", "maximum")
    for offset in (0, 1000)
)


def sr800n_code(name: str, head: int = -1) -> int:
    """Return the VIP parameter ID for ``name`` and blackbody head (``-1/0`` or ``1``)."""
    if head not in (-1, 0, 1):
        raise ValueError(f"SR-800N 黑体头号无效: {head!r}（仅支持 -1 / 0 / 1）")
    return SR800N_BASE_CODES[name] + (1000 if head == 1 else 0)


def sr800n_frame(service: int, parameters: list[tuple[int, bytes]]) -> bytes:
    """Build one CI Systems VIP RS232 frame (document 6057060 Rev E)."""
    data = b"".join(
        item.to_bytes(2, "big") + len(value).to_bytes(2, "big") + value
        for item, value in parameters
    )
    size = len(data) + 2
    if size > 1020:
        raise ValueError(f"VIP 报文过长: {size} bytes")
    body = b"\xAA\x01" + size.to_bytes(2, "big") + bytes((service,)) + data
    return body + bytes((-sum(body) & 0xFF,))


def sr800n_parse_frame(data: bytes) -> tuple[int, dict[int, bytes]]:
    """Parse and strictly verify one CI Systems VIP RS232 response frame."""
    if len(data) < 6 or data[:2] != b"\xAA\x01":
        raise ValueError("VIP 帧头错误")
    size = int.from_bytes(data[2:4], "big")
    if size != len(data) - 4 or (sum(data) & 0xFF) != 0:
        raise ValueError("VIP 长度或校验和错误")
    values: dict[int, bytes] = {}
    offset = 5
    while offset < len(data) - 1:
        if offset + 4 > len(data) - 1:
            raise ValueError("VIP 参数头不完整")
        item = int.from_bytes(data[offset : offset + 2], "big")
        count = int.from_bytes(data[offset + 2 : offset + 4], "big")
        offset += 4
        # Rev E response example labels a 4-byte float with count=1.
        if item in SR800N_FLOAT_CODES and count == 1:
            count = 4
        if offset + count > len(data) - 1:
            raise ValueError("VIP 参数数据不完整")
        values[item] = data[offset : offset + count]
        offset += count
    return data[4], values


def _sr800n_required(values: dict[int, bytes], item: int, length: int) -> bytes:
    value = values.get(item)
    if value is None or len(value) != length:
        raise ValueError(f"SR-800N 参数 0x{item:04X} 缺失或长度错误")
    return value


def _default_serial_factory(port: str, baud_rate: int, timeout_s: float) -> Any:
    import serial  # type: ignore

    return serial.Serial(
        port=port,
        baudrate=baud_rate,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=timeout_s,
        write_timeout=max(1.0, timeout_s),
    )


class Sr800nBlackbodyDriver:
    """Thread-safe RS232 VIP driver for CI Systems SR-800N blackbodies."""

    def __init__(
        self,
        port: str,
        *,
        head: int = -1,
        baud_rate: int = 115200,
        timeout_s: float = 2.0,
        udp_host: str = "",
        udp_port: int = 5200,
        serial_factory: Callable[[str, int, float], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        settle_readback_s: float = 0.3,
    ) -> None:
        self.port_name = str(port or "").strip()
        self.udp_host = udp_host.strip()
        self.udp_port = int(udp_port)
        self._udp: socket.socket | None = None
        if self.udp_host and (self.port_name or not 1 <= self.udp_port <= 65535):
            raise ValueError("SR800N 请选择单一接口并核对 UDP 端口")
        if not self.port_name and not self.udp_host:
            raise ValueError("SR-800N 必须指定串口 port")
        if head not in (-1, 0, 1):
            raise ValueError(f"SR-800N 黑体头号无效: {head!r}")
        self.head = int(head)
        self.baud_rate = int(baud_rate)
        self.timeout_s = max(0.2, float(timeout_s))
        self._serial_factory = serial_factory or _default_serial_factory
        self._clock = clock
        self._sleep = sleep_fn
        self._settle_readback_s = max(0.0, float(settle_readback_s))
        self._lock = threading.RLock()
        self._serial: Any | None = None
        self._last_setpoint_c: float | None = None

    def _ensure_open(self) -> Any:
        if self._serial is None:
            self._serial = self._serial_factory(self.port_name, self.baud_rate, self.timeout_s)
        return self._serial

    def close(self) -> None:
        with self._lock:
            if self._udp is not None:
                self._udp.close()
                self._udp = None
            port = self._serial
            self._serial = None
        if port is not None:
            try:
                port.close()
            except Exception:
                pass

    def _exchange(
        self,
        service: int,
        parameters: list[tuple[int, bytes]],
        *,
        expect_response: bool,
    ) -> dict[int, bytes]:
        request = sr800n_frame(service, parameters)
        with self._lock:
            if self.udp_host:
                if self._udp is None:
                    self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    try:
                        self._udp.settimeout(self.timeout_s)
                        self._udp.connect((self.udp_host, self.udp_port))
                    except Exception:
                        self.close()
                        raise
                try:
                    self._udp.send(request)
                    if not expect_response:
                        return {}
                    response = self._udp.recv(1025)
                    if len(response) > 1024:
                        raise ValueError("SR800N UDP 数据报超过 1024 字节")
                except Exception:
                    self.close()
                    raise
            else:
                port = self._ensure_open()
                reset = getattr(port, "reset_input_buffer", None)
                if callable(reset):
                    reset()
                port.write(request)
                flush = getattr(port, "flush", None)
                if callable(flush):
                    flush()
                if not expect_response:
                    return {}
                header = port.read(4)
                if len(header) != 4:
                    raise TimeoutError("SR-800N 响应帧头超时")
                size = int.from_bytes(header[2:4], "big")
                if not 2 <= size <= 1020:
                    raise ValueError(f"SR-800N 响应长度无效: {size}")
                body = port.read(size)
                response = header + body
                if len(response) != 4 + size:
                    raise TimeoutError("SR-800N 响应数据超时")
        returned_service, values = sr800n_parse_frame(response)
        if returned_service != 0x06:
            raise ValueError(f"SR-800N 响应服务码无效: 0x{returned_service:02X}")
        return values

    def _get(self, parameter_ids: list[int]) -> dict[int, bytes]:
        return self._exchange(0x08, [(item, b"") for item in parameter_ids], expect_response=True)

    def _set(self, parameter_id: int, value: bytes) -> None:
        # CI Systems VIP manual: no response is sent for set-parameters (0x06).
        self._exchange(0x06, [(parameter_id, value)], expect_response=False)

    def read_status(self) -> dict[str, Any]:
        ids = [
            SR800N_HARDWARE_TYPE,
            SR800N_MODEL_NAME,
            sr800n_code("mode", self.head),
            sr800n_code("temperature", self.head),
            sr800n_code("setpoint", self.head),
            sr800n_code("stable", self.head),
            sr800n_code("minimum", self.head),
            sr800n_code("maximum", self.head),
        ]
        values = self._get(ids)
        hardware = int.from_bytes(_sr800n_required(values, SR800N_HARDWARE_TYPE, 4), "big")
        if hardware != 0x210:
            raise ValueError(f"SR-800N 硬件类型 0x{hardware:X} 不匹配 (预期 0x210)")
        model_data = values.get(SR800N_MODEL_NAME, b"")
        if not 1 <= len(model_data) <= 64:
            raise ValueError(f"SR-800N 型号参数 0x{SR800N_MODEL_NAME:04X} 长度无效: {len(model_data)}")
        model_name = model_data.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
        if "SR800N" not in model_name.upper().replace("-", ""):
            raise ValueError(f"控制器型号不符合 SR-800N 预期: {model_name}")

        def as_float(name: str) -> float:
            return float(struct.unpack(">f", _sr800n_required(values, sr800n_code(name, self.head), 4))[0])

        actual_c = as_float("temperature")
        setpoint_c = as_float("setpoint")
        minimum_c = as_float("minimum")
        maximum_c = as_float("maximum")
        if not all(math.isfinite(v) for v in (actual_c, setpoint_c, minimum_c, maximum_c)):
            raise ValueError("SR-800N 返回非有限温度数值")
        if minimum_c >= maximum_c:
            raise ValueError("SR-800N 返回的温度上下限无效")
        mode = _sr800n_required(values, sr800n_code("mode", self.head), 1)[0]
        if mode not in (1, 2):
            raise ValueError(f"SR-800N 工作模式无效: {mode}")
        stable = bool(int.from_bytes(_sr800n_required(values, sr800n_code("stable", self.head), 4), "big"))
        self._last_setpoint_c = setpoint_c
        return {
            "model": model_name,
            "mode": int(mode),
            "actual_c": actual_c,
            "setpoint_c": setpoint_c,
            "stable": stable,
            "minimum_c": minimum_c,
            "maximum_c": maximum_c,
            "head": self.head,
            "port": self.port_name,
            "source": "driver",
        }

    def set_temperature(self, target_c: float) -> float:
        target = float(target_c)
        if not math.isfinite(target):
            raise ValueError("SR-800N 目标温度必须是有限数值")
        before = self.read_status()
        if before["mode"] != 1:
            raise ValueError("SR-800N 当前不是绝对模式 (mode=1)，禁止设温")
        if not (before["minimum_c"] <= target <= before["maximum_c"]):
            raise ValueError(
                f"SR-800N 目标温度 {target:g}℃ 超出设备范围 "
                f"[{before['minimum_c']:g}, {before['maximum_c']:g}]℃"
            )
        self._set(sr800n_code("set_command", self.head), struct.pack(">f", target))
        if self._settle_readback_s > 0:
            self._sleep(self._settle_readback_s)
        readback = self._get([sr800n_code("setpoint", self.head)])
        actual_sp = float(
            struct.unpack(">f", _sr800n_required(readback, sr800n_code("setpoint", self.head), 4))[0]
        )
        if abs(actual_sp - target) > 0.01:
            raise ValueError(f"SR-800N 设温回读不一致: 请求 {target:g}℃，回读 {actual_sp:g}℃")
        self._last_setpoint_c = actual_sp
        return actual_sp

    def wait_stable(
        self,
        target_c: float,
        tolerance_c: float = 0.1,
        window_ms: int = 3000,
        timeout_ms: int = 60000,
        *,
        poll_interval_s: float = 0.5,
        cancel_event: Any | None = None,
    ) -> dict[str, Any]:
        target = float(target_c)
        tol = max(0.0, float(tolerance_c))
        window_s = max(0.0, float(window_ms) / 1000.0)
        timeout_s = max(0.0, float(timeout_ms) / 1000.0)
        _check_cancelled(cancel_event)
        readback_c = self.set_temperature(target)
        deadline = self._clock() + timeout_s
        stable_since: float | None = None
        last_status: dict[str, Any] = {}
        while True:
            _check_cancelled(cancel_event)
            last_status = self.read_status()
            in_band = abs(last_status["actual_c"] - target) <= tol
            now = self._clock()
            if in_band and last_status["stable"]:
                if stable_since is None:
                    stable_since = now
                if now - stable_since >= window_s:
                    return {
                        "target_readback_c": readback_c,
                        "actual_c": last_status["actual_c"],
                        "setpoint_c": last_status["setpoint_c"],
                        "stable": True,
                        "source": "driver",
                    }
            else:
                stable_since = None
            if now >= deadline:
                return {
                    "target_readback_c": readback_c,
                    "actual_c": last_status["actual_c"],
                    "setpoint_c": last_status["setpoint_c"],
                    "stable": False,
                    "source": "driver",
                }
            _wait_or_cancel(min(poll_interval_s, max(0.0, deadline - now)), cancel_event, self._sleep)


# --------------------------------------------------------------------------- Arui 200 (TCP ESC/CR)
_ARUI_ESC = b"\x1b"
_ARUI_CR = b"\x0d"
_ARUI_ACK = b"\x1bA\x06\x0d"


def arui200_encode_setpoint(target_c: float) -> bytes:
    """Encode an Arui 200 TCP temperature command (``1B 31 41 +/- XXXXXX 0D``)."""
    target = float(target_c)
    if not math.isfinite(target):
        raise ValueError("艾瑞 200 目标温度必须是有限数值")
    milli = int(round(target * 1000.0))
    if abs(milli) > 999_999:
        raise ValueError(f"艾瑞 200 目标温度超出协议编码范围: {target:g}℃")
    sign = b"-" if milli < 0 else b"+"
    digits = f"{abs(milli):06d}".encode("ascii")
    return b"\x1b1A" + sign + digits + _ARUI_CR


def arui200_parse_temperature(frame: bytes) -> float:
    """Parse an Arui 200 blackbody temperature reply (``1B 52 +/- XXXXXX 0D``)."""
    if len(frame) != 10 or frame[:2] != b"\x1bR" or frame[-1:] != _ARUI_CR:
        raise ValueError(f"艾瑞 200 黑体温度响应格式无效: {frame.hex(' ').upper()}")
    sign = frame[2:3]
    if sign not in (b"+", b"-"):
        raise ValueError(f"艾瑞 200 温度符号无效: {sign!r}")
    digits = frame[3:9]
    if not digits.isdigit():
        raise ValueError(f"艾瑞 200 温度数字字段无效: {digits!r}")
    value = int(digits.decode("ascii")) / 1000.0
    return -value if sign == b"-" else value


def arui200_parse_ambient(frame: bytes) -> float:
    """Parse an Arui 200 ambient temperature reply (``1B 74 <ASCII float> 0D``)."""
    if len(frame) < 4 or frame[:2] != b"\x1bt" or frame[-1:] != _ARUI_CR:
        raise ValueError(f"艾瑞 200 环境温度响应格式无效: {frame.hex(' ').upper()}")
    text = frame[2:-1].decode("ascii", errors="strict").strip()
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"艾瑞 200 环境温度非有限值: {text!r}")
    return value


def _default_tcp_factory(host: str, port: int, timeout_s: float) -> socket.socket:
    sock = socket.create_connection((host, port), timeout=timeout_s)
    sock.settimeout(timeout_s)
    return sock


class _TcpBlackbody:
    """Shared TCP lifecycle and cancellable stable-window polling."""

    def __init__(
        self,
        host: str,
        *,
        port: int = 2101,
        timeout_s: float = 2.0,
        min_temp_c: float = -60.0,
        max_temp_c: float = 200.0,
        socket_factory: Callable[[str, int, float], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.host = str(host or "").strip()
        if not self.host:
            raise ValueError("黑体必须指定 IP/host")
        self.port = int(port)
        if not (1 <= self.port <= 65535):
            raise ValueError(f"黑体 TCP 端口无效: {self.port}")
        self.timeout_s = max(0.2, float(timeout_s))
        self.min_temp_c = float(min_temp_c)
        self.max_temp_c = float(max_temp_c)
        self._socket_factory = socket_factory or _default_tcp_factory
        self._clock = clock
        self._sleep = sleep_fn
        self._lock = threading.RLock()
        self._sock: Any | None = None
        self._last_setpoint_c: float | None = None

    def _ensure_connected(self) -> Any:
        if self._sock is None:
            self._sock = self._socket_factory(self.host, self.port, self.timeout_s)
        return self._sock

    def close(self) -> None:
        with self._lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def wait_stable(
        self,
        target_c: float,
        tolerance_c: float = 0.1,
        window_ms: int = 3000,
        timeout_ms: int = 60000,
        *,
        poll_interval_s: float = 0.5,
        cancel_event: Any | None = None,
    ) -> dict[str, Any]:
        target = float(target_c)
        tol = max(0.0, float(tolerance_c))
        window_s = max(0.0, float(window_ms) / 1000.0)
        timeout_s = max(0.0, float(timeout_ms) / 1000.0)
        _check_cancelled(cancel_event)
        readback_c = self.set_temperature(target)
        deadline = self._clock() + timeout_s
        stable_since: float | None = None
        actual_c = float("nan")
        while True:
            _check_cancelled(cancel_event)
            actual_c = self.read_temperature()
            now = self._clock()
            if abs(actual_c - target) <= tol:
                if stable_since is None:
                    stable_since = now
                if now - stable_since >= window_s:
                    return {
                        "target_readback_c": readback_c,
                        "actual_c": actual_c,
                        "setpoint_c": target,
                        "stable": True,
                        "source": "driver",
                    }
            else:
                stable_since = None
            if now >= deadline:
                return {
                    "target_readback_c": readback_c,
                    "actual_c": actual_c,
                    "setpoint_c": target,
                    "stable": False,
                    "source": "driver",
                }
            _wait_or_cancel(min(poll_interval_s, max(0.0, deadline - now)), cancel_event, self._sleep)



class Arui200BlackbodyDriver(_TcpBlackbody):
    def _exchange(self, payload: bytes) -> bytes:
        with self._lock:
            last_exc: Exception | None = None
            for attempt in range(2):
                try:
                    sock = self._ensure_connected()
                    sock.sendall(payload)
                    buf = bytearray()
                    while len(buf) < 64:
                        chunk = sock.recv(64)
                        if not chunk:
                            raise ConnectionError("艾瑞 200 连接已断开")
                        buf.extend(chunk)
                        if _ARUI_CR in buf:
                            idx = buf.index(_ARUI_CR)
                            return bytes(buf[: idx + 1])
                    raise ValueError(f"艾瑞 200 响应缺少 CR 结束符: {bytes(buf).hex(' ').upper()}")
                except (OSError, ConnectionError) as exc:
                    last_exc = exc
                    self.close()
                    if attempt == 1:
                        break
            assert last_exc is not None
            raise last_exc

    def set_temperature(self, target_c: float) -> float:
        target = float(target_c)
        if not math.isfinite(target):
            raise ValueError("艾瑞 200 目标温度必须是有限数值")
        if not (self.min_temp_c <= target <= self.max_temp_c):
            raise ValueError(
                f"艾瑞 200 目标温度 {target:g}℃ 超出范围 [{self.min_temp_c:g}, {self.max_temp_c:g}]℃"
            )
        reply = self._exchange(arui200_encode_setpoint(target))
        if reply != _ARUI_ACK:
            raise RuntimeError(f"艾瑞 200 设温未收到 ACK (预期 1B 41 06 0D，实收 {reply.hex(' ').upper()})")
        self._last_setpoint_c = target
        return target

    def read_temperature(self) -> float:
        reply = self._exchange(b"\x1b0R\x0d")
        return arui200_parse_temperature(reply)

    def read_ambient_temp(self) -> float:
        reply = self._exchange(b"\x1b0t\x0d")
        return arui200_parse_ambient(reply)

    def read_status(self) -> dict[str, Any]:
        actual_c = self.read_temperature()
        ambient_c: float | None = None
        try:
            ambient_c = self.read_ambient_temp()
        except Exception:
            ambient_c = None
        return {
            "model": "Arui200",
            "actual_c": actual_c,
            "ambient_c": ambient_c,
            "setpoint_c": self._last_setpoint_c if self._last_setpoint_c is not None else actual_c,
            "stable": False,
            "host": self.host,
            "port": self.port,
            "source": "driver",
        }



class Dcn1000TcpDriver(_TcpBlackbody):
    """DOC058 over TCP, with zero-based protocol head and verified setpoint."""

    def __init__(self, host, *, head=0, expected_head_serial="", **kwargs):
        kwargs.setdefault("min_temp_c", -5.0)
        kwargs.setdefault("max_temp_c", 100.0)
        super().__init__(host, **kwargs)
        if head not in (0, 1):
            raise ValueError("DCN1000 协议头号必须为 0 或 1")
        self.head = head
        self.expected_head_serial = expected_head_serial
        self._next_command = 0.0

    def _request(self, function: int, target: float | None = None) -> str:
        sock = self._ensure_connected()
        delay = self._next_command - self._clock()
        if delay > 0:
            self._sleep(delay)
        value = "" if function in (135, 136) else str(self.head)
        if target is not None:
            value = f"{target:.3f},{self.head}"
        command = bytes((27, 48 if target is None else 49, function)) + value.encode() + b"\r"
        try:
            sock.sendall(command)
            self._next_command = self._clock() + 0.2
            reply = bytearray()
            deadline = self._clock() + self.timeout_s
            while len(reply) < 512 and self._clock() < deadline:
                part = sock.recv(1)
                if not part:
                    raise ConnectionError("DCN1000 已断开")
                reply.extend(part)
                if reply.endswith(b"\r"):
                    break
            if not reply.startswith(bytes((27, function))) or not reply.endswith(b"\r"):
                raise ValueError("DCN1000 响应帧无效")
            result = reply[2:-1].decode("ascii").strip()
            if result == "\x15":
                raise ValueError("DCN1000 拒绝指令")
            return result
        except Exception:
            self.close()
            raise

    def _number(self, function: int) -> float:
        fields = self._request(function).split(",")
        value = float(fields[0])
        if not math.isfinite(value) or len(fields) > 2 or (len(fields) == 2 and int(fields[1]) != self.head):
            raise ValueError("DCN1000 读数或头号无效")
        return value

    def _identify(self) -> None:
        if "DCN1000" not in self._request(135).upper():
            raise ValueError("控制器型号不是 DCN1000")
        head, serial = self._request(56).split(",")
        if int(head) != self.head or not serial.strip() or (
            self.expected_head_serial and serial.strip().casefold() != self.expected_head_serial.casefold()
        ):
            raise ValueError("DCN1000 黑体头不匹配")
        if self._number(73) != 0:
            raise ValueError("DCN1000 需要绝对温度模式")

    def set_temperature(self, target_c: float) -> float:
        with self._lock:
            if not self.min_temp_c <= target_c <= self.max_temp_c:
                raise ValueError("DCN1000 超出配置范围")
            self._identify()
            if not self._number(67) <= target_c <= self._number(66):
                raise ValueError("DCN1000 超出设备范围")
            if self._request(97, target_c) != "\x06":
                raise ValueError("DCN1000 未确认设温")
            actual = self._number(97)
            if abs(actual - target_c) > 0.01:
                raise ValueError("DCN1000 设定值回读不符")
            return actual

    def read_temperature(self) -> float:
        with self._lock:
            return self._number(114)

    def read_status(self) -> dict[str, Any]:
        with self._lock:
            self._identify()
            return {"actual_c": self.read_temperature(), "setpoint_c": self._number(97),
                    "stable": self._number(92) == 1, "source": "driver"}
