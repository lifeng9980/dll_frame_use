"""Independent output control and readback for the two station supplies."""
from pathlib import Path
from queue import Empty, Queue
import time

import serial


def expect_rating(state):
    if abs(state["set_voltage"] - 12.0) > 0.005 or abs(state["set_current"] - 2.0) > 0.0005:
        raise RuntimeError("请先在设备上确认设定为 12.00 V、2.000 A")


class Udp6730:
    def __init__(self, config):
        self.port = serial.Serial(config["port"], baudrate=config.get("baudrate", 9600),
                                  timeout=1.5, write_timeout=1.5)
        try:
            self.identity = self.query("*IDN?")
            if "UDP6730" not in self.identity.upper():
                raise RuntimeError(f"预期 UDP6730，实际为 {self.identity}")
        except Exception:
            self.close()
            raise

    def write(self, command):
        self.port.write((command + "\n").encode("ascii"))

    def query(self, command):
        self.port.reset_input_buffer()
        self.write(command)
        reply = self.port.readline().decode("ascii").strip()
        if not reply:
            raise TimeoutError(f"UDP6730 {command} 无应答")
        return reply

    def read(self):
        output = self.query("OUTPut?").upper()
        if output not in ("ON", "OFF", "1", "0"):
            raise RuntimeError(f"UDP6730 输出状态无效 {output}")
        return dict(enabled=output in ("ON", "1"),
                    set_voltage=float(self.query("VOLTage?")), set_current=float(self.query("CURRent?")),
                    voltage=float(self.query("MEASure:VOLTage?")), current=float(self.query("MEASure:CURRent?")))

    def set_output(self, enabled):
        if enabled:
            expect_rating(self.read())
        self.write("OUTPut ON" if enabled else "OUTPut OFF")
        state = self.read()
        if state["enabled"] != enabled:
            raise RuntimeError("UDP6730 输出开关回读不符")
        if enabled:
            expect_rating(state)
        return state

    def close(self):
        self.port.close()


class Dp100:
    def __init__(self, config):
        import clr
        from System import Byte, UInt16

        path = Path(config["dll_path"]).resolve()
        clr.AddReference(str(path))
        from ATK_DP100DLL import ATKDP100API

        self.byte, self.word = Byte, UInt16
        self.api = ATKDP100API()
        self.samples = Queue()
        self.api.ReceBasicInfoEvent = ATKDP100API.ReceBasicInfo(self.on_reading)
        try:
            if not self.api.ConnState:
                self.api.DevOpenOrClose()
            if not self.api.ConnState:
                raise RuntimeError("DP100 USB HID 无法打开")
            ok, kind, _, version, sn, _ = self.api.GetDevInfo("", "", "", "", "")
            if not ok or "DP100" not in kind or sn.upper() != config["serial"].upper():
                raise RuntimeError(f"DP100 身份校验失败 {kind} {sn}")
            self.identity = f"{kind} {sn} V{version}"
        except Exception:
            self.close()
            raise

    def on_reading(self, millivolts, milliamps):
        self.samples.put_nowait((float(millivolts) / 1000, float(milliamps) / 1000))

    def status(self):
        ok, group, enabled, mv, ma, _, _ = self.api.GetCurrentBasic(
            self.byte(0), self.byte(0), self.word(0), self.word(0), self.word(0), self.word(0))
        if not ok:
            raise RuntimeError("DP100 无法读取设定值")
        return group, dict(enabled=bool(enabled), set_voltage=float(mv) / 1000, set_current=float(ma) / 1000)

    def read(self):
        _, state = self.status()
        while not self.samples.empty():
            self.samples.get_nowait()
        self.api.GetBasicInfo()
        try:
            state["voltage"], state["current"] = self.samples.get(timeout=1.5)
        except Empty as error:
            raise TimeoutError("DP100 实测电压、电流无应答") from error
        return state

    def set_output(self, enabled):
        group, state = self.status()
        if enabled:
            expect_rating(state)
        action = self.api.OpenOut if enabled else self.api.CloseOut
        if not action(self.byte(group), self.word(round(state["set_current"] * 1000)),
                      self.word(round(state["set_voltage"] * 1000))):
            raise RuntimeError("DP100 输出开关请求失败")
        time.sleep(0.15)
        state = self.read()
        if state["enabled"] != enabled:
            raise RuntimeError("DP100 输出开关回读不符")
        if enabled:
            expect_rating(state)
        return state

    def close(self):
        self.api.ReceBasicInfoEvent = None
        if self.api.ConnState:
            self.api.DevOpenOrClose()
