"""Designer instrument panel; controller owns all instrument I/O and recording."""
from collections import deque
from datetime import datetime, timezone
import math
from time import monotonic
from types import SimpleNamespace

from PySide6 import QtCore, QtWidgets, QtUiTools
from silx.gui.plot import Plot1D

from .window import _load_ui


_UNITS = {"setpoint_v": "V", "current_limit_a": "A", "measured_v": "V",
          "measured_a": "A", "actual_c": "°C", "setpoint_c": "°C",
          "voltage_mv": "mV", "raw_value": "count"}
_POWER = {"dp100", "udp6730", "it6332a"}
_BLACKBODY = {"pcn7-lt", "dcn1000"}


def _unit(field, values):
    return str(values.get("unit", "")) if field == "value" else _UNITS.get(field, "")


def _values_text(sample):
    if sample.status != "fresh":
        return "无当前有效读数"
    return "\n".join(f"{name}: {value} {_unit(name, sample.values)}".rstrip()
                     for name, value in sample.values.items())


class _PanelLoader(QtUiTools.QUiLoader):
    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel

    def createWidget(self, class_name, parent=None, name=""):
        if parent is None and class_name == "QDialog":
            self.panel.setObjectName(name)
            return self.panel
        return super().createWidget(class_name, parent, name)


class StationPanel(QtWidgets.QDialog):
    """One configured station and one controller, retained until stopped is emitted.

    Construction never submits a device operation. `controller_factory` is injectable
    for offline acceptance. A real controller must emit stopped only after its thread
    has finished; close/reject/Escape all wait for that signal without blocking Qt.
    """

    shutdown_finished = QtCore.Signal()
    shutdown_failed = QtCore.Signal(str)
    detector_write_finished = QtCore.Signal()

    def __init__(self, config, parent=None, *, controller_factory=None):
        super().__init__(parent)
        _load_ui("station_panel.ui", loader=_PanelLoader(self))
        self.config = config
        self._state = SimpleNamespace(connected=frozenset(), polling=False, recording=False)
        self._samples = ()
        self._snapshot_received_at = monotonic()
        self._recording_path = None
        self._capture_active = False
        self._batch_active = False
        self._detector_fenced = False
        self._external_control_active = False
        self.detector_write_guard = lambda: True
        self._history = {}
        self._seen = {}
        self._pending = None
        self._closing = self.is_stopped = self._capture_owns_power_guard = False
        self._find(QtWidgets.QLabel, "stationLabel").setText(f"工位：{config.station_id} · 独占直接访问")
        self.devices = self._find(QtWidgets.QComboBox, "deviceCombo")
        self.channels = self._find(QtWidgets.QComboBox, "channelCombo")
        self.fields = self._find(QtWidgets.QComboBox, "fieldCombo")
        self.modes = self._find(QtWidgets.QComboBox, "modeCombo")
        for index, mode in enumerate(("dcv", "dci", "res", "diode")):
            self.modes.setItemData(index, mode)
        for device_id, device in config.devices.items():
            self.devices.addItem(f"{device_id} · {device.driver}", device_id)
        self.trend_plot = Plot1D(self, backend="matplotlib")
        self.trend_plot.setGraphXLabel("Elapsed [s]")
        self.trend_plot.setAxesMargins(0.15, 0.12, 0.1, 0.24)
        self._find(QtWidgets.QVBoxLayout, "trendLayout").addWidget(self.trend_plot)
        if controller_factory is None:
            from .station_worker import StationController
            controller_factory = StationController
        self.controller = controller_factory(config, parent=self)
        self.controller.updated.connect(self._updated)
        self.controller.completed.connect(self._completed)
        self.controller.failed.connect(self._failed)
        self.controller.stopped.connect(self._stopped)
        self._bind()
        self._device_changed()

    def _find(self, cls, name):
        return self.findChild(cls, name)

    def _bind(self):
        self.devices.currentIndexChanged.connect(self._device_changed)
        self.channels.currentIndexChanged.connect(self._selection_changed)
        self.fields.currentIndexChanged.connect(self._draw_trend)
        commands = {
            "detectorOpenButton": lambda: self._submit("detector_open"),
            "detectorInitButton": lambda: self._submit("detector_initialize"),
            "detectorCloseButton": lambda: self._submit("detector_close"),
            "setTintButton": lambda: self._submit("detector_set_tint",
                self._find(QtWidgets.QSpinBox, "tintSpin").value(),
                self._find(QtWidgets.QSpinBox, "frameRateSpin").value(),
                self._find(QtWidgets.QSpinBox, "emptySpin").value()),
            "setGpolButton": lambda: self._submit("detector_set_gpol", self._find(QtWidgets.QDoubleSpinBox, "gpolSpin").value()),
            "setPhaseButton": lambda: self._submit("detector_set_phase", self._find(QtWidgets.QSpinBox, "phaseSpin").value()),
            "connectDeviceButton": lambda: self._submit("connect", self.devices.currentData()),
            "disconnectDeviceButton": lambda: self._submit("disconnect", self.devices.currentData()),
            "readButton": lambda: self._submit("read", *self._source()),
            "setModeButton": lambda: self._submit("set_dmm_mode", self.devices.currentData(), self.modes.currentData()),
            "setBlackbodyButton": lambda: self._submit("set_blackbody", self.devices.currentData(), self._find(QtWidgets.QDoubleSpinBox, "targetSpin").value()),
            "powerOnButton": lambda: self._submit("set_power_output", *self._source(), True),
            "powerOffButton": lambda: self._submit("set_power_output", *self._source(), False),
            "startPollingButton": lambda: self._submit("start_polling"),
            "stopPollingButton": lambda: self._submit("stop_polling"),
            "startRecordingButton": lambda: self._submit("start_recording", self._find(QtWidgets.QLineEdit, "recordPathField").text().strip()),
            "stopRecordingButton": lambda: self._submit("stop_recording"),
            "browseRecordButton": self._browse_record,
        }
        for name, callback in commands.items():
            self._find(QtWidgets.QPushButton, name).clicked.connect(callback)
        self._find(QtWidgets.QLineEdit, "recordPathField").textChanged.connect(self._refresh_controls)
        self._find(QtWidgets.QDialogButtonBox, "closeButtonBox").rejected.connect(self.close)

    def _source(self):
        return self.devices.currentData(), self.channels.currentData()

    def _device_changed(self):
        device = self.config.devices.get(self.devices.currentData())
        self.channels.blockSignals(True)
        self.channels.clear()
        for channel in (device.channels if device else ()):
            self.channels.addItem(f"通道 {channel}", channel)
        if not self.channels.count():
            self.channels.addItem("设备", None)
        self.channels.blockSignals(False)
        if device:
            index = 0 if device.driver == "dmm6500" else 1 if device.driver in _POWER else 2 if device.driver in _BLACKBODY else 3
            self._find(QtWidgets.QStackedWidget, "deviceControls").setCurrentIndex(index)
            if device.driver in _BLACKBODY:
                limits = getattr(device, "connection", {})
                minimum, maximum = limits.get("min_setpoint_c"), limits.get("max_setpoint_c")
                if minimum is not None and maximum is not None:
                    self._find(QtWidgets.QDoubleSpinBox, "targetSpin").setRange(minimum, maximum)
            mode_index = self.modes.findData(device.dmm_mode)
            if mode_index >= 0:
                self.modes.setCurrentIndex(mode_index)
        self._selection_changed()

    def _selection_changed(self):
        self._refresh_controls()
        self._show_reading()
        self._refresh_fields()

    def _power_roles(self):
        if self.config.power is None:
            return []
        return [name for name in ("detector", "cooler")
                if (getattr(self.config.power, name).device_id,
                    getattr(self.config.power, name).channel) == self._source()]

    def set_external_control_active(self, active):
        if active and (self._pending is not None or self._batch_active or self._closing):
            return False
        self._external_control_active = bool(active)
        self._refresh_controls()
        return True

    def submit_detector(self, operation, *args):
        """Explicit automation entry; uses the same capture fence as manual writes."""
        if not operation.startswith("detector_"):
            raise ValueError("Expected a detector operation")
        return self._submit(operation, *args, _external=True)

    def set_batch_active(self, active):
        if active and (self._pending is not None or self._closing or self.is_stopped):
            return False
        try:
            accepted = self.controller.set_capture_active(active)
        except Exception as error:
            self._find(QtWidgets.QLabel, "operationLabel").setText(f"无法切换采集保护：{error}")
            return False
        if accepted is False:
            return False
        self._batch_active = active
        self._refresh_controls()
        return True

    def lock_for_capture(self, *, protect_power=False):
        if self._pending is not None or self._closing or self.is_stopped:
            return False
        if not self.controller.lock_for_capture(protect_power=protect_power):
            return False
        self._capture_active = True
        self._capture_owns_power_guard = protect_power
        self._refresh_controls()
        return True

    def lock_power_for_capture(self):
        return self.lock_for_capture(protect_power=True)

    def unlock_power_after_capture(self):
        if self._batch_active and not self.set_batch_active(False):
            return False
        if not self.controller.unlock_power_after_capture():
            return False
        self._capture_active = self._capture_owns_power_guard = False
        self._refresh_controls()
        return True

    def capture_context(self):
        elapsed = max(0.0, monotonic() - self._snapshot_received_at)
        snapshot = []
        stale_s = getattr(self.config, "stale_ms", 3000) / 1000
        for sample in self._samples:
            age = None if sample.age_s is None else sample.age_s + elapsed
            status = "stale" if sample.status == "fresh" and age is not None and age > stale_s else sample.status
            snapshot.append({
                "device_id": sample.device_id, "channel": sample.channel,
                "sampled_at_utc": sample.sampled_at_utc, "last_success_utc": sample.last_success_utc,
                "status": status, "age_s": age, "sequence": sample.sequence,
                "values": dict(sample.values) if status == "fresh" else {}, "error": sample.error,
            })
        return {"telemetry_snapshot_utc": datetime.now(timezone.utc).isoformat(),
                "detector_state": getattr(self._state, "detector_state", "closed"),
                "detector_settings": dict(getattr(self._state, "detector_settings", {})),
                "telemetry_csv": self._recording_path if self._state.recording else None,
                "telemetry_before": snapshot}

    def _refresh_cooler_status(self):
        label = self._find(QtWidgets.QLabel, "coolerStatusLabel")
        power = self.config.power
        label.setVisible(power is not None)
        if power is None:
            return
        text = getattr(self._state, "cooler_status", "") or "制冷机联锁：等待状态读回"
        missing = list(dict.fromkeys(role.device_id for role in (power.cooler, power.detector)
                                    if role.device_id not in self._state.connected))
        if missing:
            if "两路电源" not in text:
                text += "；请先连接两路电源，待连接：" + "、".join(missing)
        elif not self._state.polling and "开始轮询" not in text:
            text += "；请点击“开始轮询”以取得连续读回"
        label.setText(text)

    def _refresh_controls(self):
        self._refresh_cooler_status()
        device_id = self.devices.currentData()
        connected = device_id in self._state.connected
        ready = (not self._closing and not self.is_stopped and self._pending is None
                 and not self._external_control_active)
        roles = self._power_roles()
        device = self.config.devices.get(device_id)
        limits = getattr(device, "connection", {})
        has_range = limits.get("min_setpoint_c") is not None and limits.get("max_setpoint_c") is not None
        power_enabled = connected and bool(roles) and not self._capture_owns_power_guard
        on = self._find(QtWidgets.QPushButton, "powerOnButton")
        on.setText("制冷机上电／接管" if "cooler" in roles else "开启所选输出")
        on.setToolTip("已上电时可显式接管，再由连续读回验证启动与稳定条件。"
                      if "cooler" in roles else "")
        self._find(QtWidgets.QLabel, "powerRoleLabel").setText(
            "供电角色：" + ", ".join(roles) if roles else "未配置供电角色，输出控制禁用")
        self._find(QtWidgets.QLabel, "deviceStatusLabel").setText(
            f"{device_id or '无设备'} · {'已连接' if connected else '未连接'}")
        detector_configured = getattr(self.config, "detector", None) is not None
        detector_state = getattr(self._state, "detector_state", "closed")
        detector_power_ready = getattr(self._state, "detector_power_ready", False)
        detector_ready = (detector_configured and not self._batch_active
                          and not self._external_control_active and not getattr(self._state, "detector_busy", False))
        self._find(QtWidgets.QLabel, "detectorStatusLabel").setText(
            f"探测器：{detector_state} · {'供电就绪' if detector_power_ready else '供电未就绪'}"
            f" · 启动等待 {getattr(self._state, 'detector_boot_remaining_ms', None)} ms"
            if detector_configured else "未配置探测器")
        enabled = {
            "detectorOpenButton": detector_ready and detector_state == "closed",
            "detectorCloseButton": detector_ready and detector_state != "closed",
            "detectorInitButton": detector_ready and detector_state == "open" and detector_power_ready,
            "setTintButton": detector_ready and detector_state == "ready" and detector_power_ready,
            "setGpolButton": detector_ready and detector_state == "ready" and detector_power_ready,
            "setPhaseButton": detector_ready and detector_state == "ready" and detector_power_ready,
            "connectDeviceButton": not connected and device_id is not None,
            "disconnectDeviceButton": connected and not self._capture_active, "readButton": connected,
            "setModeButton": connected, "setBlackbodyButton": connected and has_range,
            "powerOnButton": power_enabled, "powerOffButton": power_enabled,
            "startPollingButton": bool(self._state.connected) and not self._state.polling,
            "stopPollingButton": self._state.polling and not self._capture_active,
            "startRecordingButton": not self._state.recording and bool(self._find(QtWidgets.QLineEdit, "recordPathField").text().strip()),
            "stopRecordingButton": self._state.recording and not self._capture_active, "browseRecordButton": not self._state.recording,
        }
        for name, condition in enabled.items():
            self._find(QtWidgets.QPushButton, name).setEnabled(ready and condition)
        for control in (self.devices, self.channels, self.modes):
            control.setEnabled(ready)
        self._find(QtWidgets.QLineEdit, "recordPathField").setEnabled(ready and not self._state.recording)
        self._find(QtWidgets.QDialogButtonBox, "closeButtonBox").setEnabled(not self._closing)
        self._find(QtWidgets.QLabel, "pollingLabel").setText("轮询中" if self._state.polling else "轮询已停止")
        self._find(QtWidgets.QLabel, "recordingLabel").setText("正在记录 CSV" if self._state.recording else "未记录 CSV")

    def _submit(self, operation, *args, _external=False):
        if self._closing or self._pending is not None or self.is_stopped:
            return False
        if self._external_control_active and not _external:
            return False
        if operation.startswith("detector_"):
            if self._batch_active:
                return False
            if not self.detector_write_guard():
                self._find(QtWidgets.QLabel, "operationLabel").setText("采集正在进行或停止中，无法执行探测器操作。")
                return False
            self._detector_fenced = True
        if self._capture_active and operation in ("disconnect", "stop_polling", "stop_recording", "close"):
            return False
        if operation == "set_power_output" and self._capture_owns_power_guard:
            return False
        self._pending = operation
        self._find(QtWidgets.QLabel, "operationLabel").setText(f"处理中：{operation}")
        self._refresh_controls()
        try:
            accepted = self.controller.submit(operation, *args)
            if accepted is False:
                if self._pending == operation:
                    self._failed(operation, "控制器拒绝了当前操作。")
                return False
        except Exception as error:
            self._failed(operation, str(error))
            return False
        return True

    def _completed(self, operation, result):
        if operation == self._pending:
            self._pending = None
            if self._detector_fenced:
                self._detector_fenced = False
                self.detector_write_finished.emit()
        if not self._closing:
            self._find(QtWidgets.QLabel, "operationLabel").setText(f"已完成：{operation}")
        self._refresh_controls()

    def _failed(self, operation, message):
        if operation == self._pending:
            self._pending = None
            if self._detector_fenced:
                self._detector_fenced = False
                self.detector_write_finished.emit()
        if operation == "close":
            self._closing = False
            self.shutdown_failed.emit(message)
        self._find(QtWidgets.QLabel, "operationLabel").setText(f"{operation} 失败：{message}")
        self._refresh_controls()

    def _updated(self, state, samples):
        self._state, self._samples = state, tuple(samples)
        self._snapshot_received_at = monotonic()
        self._recording_path = getattr(state, "recording_path", None)
        settings = dict(getattr(state, "detector_settings", {}))
        acks = getattr(state, "detector_acks", ())
        self._find(QtWidgets.QPlainTextEdit, "detectorReadback").setPlainText(
            "ACK 确认的请求参数（非独立测量读回）：\n" + repr(settings)
            + "\nACK 记录：\n" + "\n".join(map(str, acks)))
        table = self._find(QtWidgets.QTableWidget, "samplesTable")
        table.setRowCount(len(self._samples))
        for row, sample in enumerate(self._samples):
            cells = (f"{sample.device_id} / {sample.channel if sample.channel is not None else '—'}",
                     sample.status, sample.sequence, sample.sampled_at_utc, sample.last_success_utc,
                     f"{sample.age_s:.3f}" if sample.age_s is not None else None,
                     _values_text(sample), sample.error)
            for column, value in enumerate(cells):
                table.setItem(row, column, QtWidgets.QTableWidgetItem(str(value) if value is not None else "—"))
            self._append_history(sample)
        self._refresh_controls()
        self._show_reading()
        self._refresh_fields()

    def _show_reading(self):
        sample = next((s for s in self._samples if (s.device_id, s.channel) == self._source()), None)
        text = (f"{sample.status} · age {sample.age_s if sample.age_s is not None else '—'} s\n"
                f"{_values_text(sample)}\n{sample.error or ''}" if sample else "无当前有效读数")
        self._find(QtWidgets.QPlainTextEdit, "readingText").setPlainText(text)

    def _append_history(self, sample):
        source = sample.device_id, sample.channel
        token = sample.sequence, sample.status
        if self._seen.get(source) == token or not sample.sampled_at_utc:
            return
        self._seen[source] = token
        timestamp = datetime.fromisoformat(sample.sampled_at_utc).timestamp()
        if sample.status != "fresh":
            for key, points in self._history.items():
                if key[:2] == source:
                    points.append((timestamp, math.nan))
            return
        for field, value in sample.values.items():
            if type(value) not in (int, float) or not math.isfinite(value):
                continue
            key = (*source, field, _unit(field, sample.values))
            self._history.setdefault(key, deque(maxlen=2000)).append((timestamp, value))

    def _refresh_fields(self):
        previous = self.fields.currentData()
        self.fields.blockSignals(True)
        self.fields.clear()
        for key in self._history:
            if key[:2] == self._source():
                self.fields.addItem(f"{key[2]} [{key[3]}]", key)
        index = self.fields.findData(previous)
        if index >= 0:
            self.fields.setCurrentIndex(index)
        self.fields.blockSignals(False)
        self._draw_trend()

    def _draw_trend(self):
        self.trend_plot.clear()
        key = self.fields.currentData()
        if key in self._history:
            x, y = zip(*self._history[key])
            self.trend_plot.setGraphYLabel(self.fields.currentText())
            self.trend_plot.setGraphTitle(f"Since {datetime.fromtimestamp(x[0], timezone.utc).isoformat()}")
            self.trend_plot.addCurve([stamp - x[0] for stamp in x], y, legend="history", replace=True, symbol="o")
            self.trend_plot.setActiveCurve("history")

    def _browse_record(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "新的遥测 CSV", "", "CSV (*.csv)")
        if path:
            self._find(QtWidgets.QLineEdit, "recordPathField").setText(path)

    def closeEvent(self, event):
        if self.is_stopped:
            event.accept()
            return
        event.ignore()
        if self._capture_active:
            self._find(QtWidgets.QLabel, "operationLabel").setText("请先停止采集并确认采集源已释放；遥测与 CSV 将保持运行。")
            return
        if not self._closing:
            self._closing = True
            self._find(QtWidgets.QLabel, "operationLabel").setText("正在关闭：等待工作线程断开连接（不改变输出）…")
            self._refresh_controls()
            self.controller.close()

    def reject(self):
        self.close()

    def accept(self):
        self.close()

    def _stopped(self):
        if self.is_stopped:
            return
        self.is_stopped = True
        self._refresh_controls()
        super().accept()
        self.shutdown_finished.emit()
