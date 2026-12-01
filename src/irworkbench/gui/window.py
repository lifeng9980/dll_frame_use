"""Workbench window with Designer controls and silx image views."""
from importlib.resources import as_file, files
from pathlib import Path
from time import monotonic

from PySide6 import QtCore, QtGui, QtUiTools, QtWidgets
from silx.gui.plot import ImageView, Plot1D, Plot2D, StackView

from irworkbench.storage import dataset_keys, load_dataset
from .live_canvas import LiveCanvas


_SCAN_POWER_ERROR = "扫描需要制冷机和探测器两路供电的有效回读。"


class _WindowLoader(QtUiTools.QUiLoader):
    """Populate a QMainWindow subclass from the packaged Designer document."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window

    def createWidget(self, class_name, parent=None, name=""):
        if parent is None and class_name == "QMainWindow":
            self.window.setObjectName(name)
            return self.window
        return super().createWidget(class_name, parent, name)


def _load_ui(name, parent=None, loader=None):
    loader = loader or QtUiTools.QUiLoader()
    loader.registerCustomWidget(LiveCanvas)
    with as_file(files(__package__).joinpath(name)) as path:
        source = QtCore.QFile(str(path))
        if not source.open(QtCore.QIODevice.OpenModeFlag.ReadOnly):
            raise RuntimeError(f"Cannot open UI resource: {name}")
        try:
            widget = loader.load(source, parent)
        finally:
            source.close()
    if widget is None:
        raise RuntimeError(f"Cannot load UI resource {name}: {loader.errorString()}")
    return widget


class WorkbenchWindow(QtWidgets.QMainWindow):
    """Emit dataset_loaded after an offline open and start capture only on request."""

    dataset_loaded = QtCore.Signal(object)

    def __init__(self):
        super().__init__()
        self.current_data = None
        self.current_path = None
        self._offline_input = None
        self._analysis = None
        self._analysis_inputs = {}
        self._analysis_maps = {}
        self._close_after_analysis = False
        self._analysis_close_epoch = 0
        self._initial_fit_scheduled = False
        self._compact_applied = False
        self.station_panel = None
        self._closing_station = False
        self._capture = self._station_config = None
        self._capture_ready = self._capture_pending = self._capture_stopping = False
        self._closing_capture = False
        self._capture_release_unknown = False
        self._capture_close_error = None
        self._offline_snapshot = None
        self._scan = self._scan_plan = None
        self._close_after_scan = False
        self._scan_x, self._scan_y = [], []
        _load_ui("window.ui", loader=_WindowLoader(self))
        self.pages = self.findChild(QtWidgets.QTabWidget, "pages")
        self.open_action = self.findChild(QtGui.QAction, "openAction")
        self._path_field = self.findChild(QtWidgets.QLineEdit, "pathField")
        self._preview_button = self.findChild(QtWidgets.QPushButton, "previewButton")
        self._acquire_button = self.findChild(QtWidgets.QPushButton, "acquireButton")
        self._cancel_capture_button = self.findChild(QtWidgets.QPushButton, "cancelCaptureButton")
        self._imaging_note = self.findChild(QtWidgets.QLabel, "imagingNote")
        self._scan_note = self.findChild(QtWidgets.QLabel, "scanNote")
        self._scan_plan_button = self.findChild(QtWidgets.QPushButton, "scanPlanButton")
        self._scan_start_button = self.findChild(QtWidgets.QPushButton, "scanStartButton")
        self._scan_stop_button = self.findChild(QtWidgets.QPushButton, "scanStopButton")
        self._empty_metadata = {
            name: self.findChild(QtWidgets.QLabel, name).text()
            for name in ("shapeLabel", "dtypeLabel", "keyLabel")
        }
        self._create_views()
        self.live_canvas = self.findChild(LiveCanvas, "liveCanvas")
        self._imaging_views = self.findChild(QtWidgets.QStackedWidget, "imagingViews")
        self._live_shape = None
        self.live_canvas.pixel_hovered.connect(self._live_pixel_hovered)
        self.findChild(QtWidgets.QCheckBox, "liveAutoLevels").toggled.connect(self._live_levels_changed)
        for name in ("liveLowSpin", "liveHighSpin"):
            self.findChild(QtWidgets.QDoubleSpinBox, name).valueChanged.connect(self._live_levels_changed)
        self._bind_actions()
        self._bind_analysis()
        self.statusBar().showMessage("离线 · 未打开数据")

    def showEvent(self, event):
        super().showEvent(event)
        if not self._initial_fit_scheduled:
            self._initial_fit_scheduled = True
            QtCore.QTimer.singleShot(0, self._fit_initial_frame)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "image_view"):
            self._collapse_optional_views()

    def _collapse_optional_views(self):
        if not self._compact_applied and self.width() < self.minimumSizeHint().width():
            self._compact_applied = True
            self.findChild(QtWidgets.QDockWidget, "devicesDock").hide()
            self.image_view.setSideHistogramDisplayed(False)

    def _fit_initial_frame(self):
        # Wait until native decorations exist; fit only once, preserving later user edits.
        screen = self.screen()
        if screen is None or self.isMaximized() or self.isFullScreen():
            return
        area = screen.availableGeometry()
        frame = self.frameGeometry()
        decoration = frame.size() - self.size()
        self.resize(self.size().boundedTo(area.size() - decoration))
        self._collapse_optional_views()
        frame = self.frameGeometry()
        x = max(area.left(), min(frame.x(), area.right() - frame.width() + 1))
        y = max(area.top(), min(frame.y(), area.bottom() - frame.height() + 1))
        self.move(self.pos() + QtCore.QPoint(x, y) - frame.topLeft())

    def _create_views(self):
        # Explicit CPU rendering keeps offline workstations independent of OpenGL.
        self.image_view = ImageView(parent=self, backend="matplotlib")
        # Leave room for profile tick multipliers while keeping the shared axes aligned.
        left, top, right, _ = self.image_view.getAxesMargins()
        bottom = 0.20
        self.image_view.setAxesMargins(left, top, right, bottom)
        self.image_view._histoHPlot.setAxesMargins(left, 0.20, right, 0.24)
        self.image_view._histoVPlot.setAxesMargins(0.28, top, right, bottom)
        self.scan_plot = Plot1D(parent=self, backend="matplotlib")
        self.scan_plot.setDataMargins(0.05, 0.05, 0.05, 0.05)
        self.analysis_plot = Plot2D(parent=self, backend="matplotlib")
        self.analysis_plot.setAxesMargins(0.15, 0.10, 0.10, 0.20)
        self.stack_view = StackView(parent=self, backend="matplotlib")
        for name, view in (
            ("imageLayout", self.image_view),
            ("scanLayout", self.scan_plot),
            ("analysisImageLayout", self.analysis_plot),
            ("analysisStackLayout", self.stack_view),
        ):
            self.findChild(QtWidgets.QVBoxLayout, name).addWidget(view)
        self.scan_plot.setGraphXLabel("Sample")
        self.scan_plot.setGraphYLabel("Value")

    def _bind_actions(self):
        self.open_action.triggered.connect(self._choose_file)
        self.findChild(QtGui.QAction, "stationAction").triggered.connect(self._choose_station)
        self.findChild(QtWidgets.QPushButton, "stationButton").clicked.connect(self._choose_station)
        self.findChild(QtGui.QAction, "exitAction").triggered.connect(self.close)
        self._preview_button.clicked.connect(self._toggle_capture)
        self._acquire_button.clicked.connect(self._acquire)
        self._cancel_capture_button.clicked.connect(self._cancel_capture)
        self._scan_plan_button.clicked.connect(self._choose_scan_plan)
        self._scan_start_button.clicked.connect(self._start_scan)
        self._scan_stop_button.clicked.connect(self._stop_scan)
        for prefix in ("devices", "dataset"):
            dock = self.findChild(QtWidgets.QDockWidget, f"{prefix}Dock")
            action = self.findChild(QtGui.QAction, f"{prefix}DockAction")
            action.toggled.connect(dock.setVisible)
            dock.visibilityChanged.connect(action.setChecked)

    def _choose_station(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "打开独占工位配置", "", "JSON (*.json)")
        if path:
            self.open_station(path)

    def open_station(self, path, *, controller_factory=None):
        """Read config and show the station panel; no automatic device connection."""
        if self.station_panel is not None and not self.station_panel.is_stopped:
            self.station_panel.show()
            self.station_panel.raise_()
            return self.station_panel
        if self._capture is not None or self._capture_release_unknown:
            self._message("停止预览并确认采集源释放后可打开另一工位。")
            return None
        try:
            from irworkbench.config import load_station_config
            from .station_panel import StationPanel
            config = load_station_config(path)
            panel = StationPanel(config, self, controller_factory=controller_factory)
        except Exception as error:
            self._message(f"无法打开工位配置：{error}")
            return None
        self.station_panel = panel
        panel.detector_write_guard = self._begin_detector_write
        panel.detector_write_finished.connect(self._end_detector_write)
        panel.controller.updated.connect(self._scan_station_updated)
        panel.controller.completed.connect(self._scan_setting_completed)
        panel.controller.failed.connect(self._scan_setting_failed)
        self._station_config = config
        station_sdk = getattr(config, "sdk_prefix", None)
        if self._analysis is None and station_sdk is not None:
            self.findChild(QtWidgets.QLineEdit, "analysisSdkPath").setText(str(station_sdk))
        self._refresh_capture_controls()
        capture = getattr(config, "capture", None)
        self._set_capture_note(f"采集源：{capture.name} · {capture.frames} 帧" if capture else "离线数据查看")
        panel.shutdown_finished.connect(self._station_stopped)
        panel.shutdown_failed.connect(self._station_close_failed)
        self.findChild(QtWidgets.QLabel, "offlineLabel").setText(f"工位：{config.station_id}")
        self.findChild(QtWidgets.QLabel, "deviceNote").setText("设备连接、轮询和记录由工位面板独立操作。")
        panel.show()
        return panel

    def _begin_detector_write(self):
        if self._capture_release_unknown or self._capture_pending or self._capture_stopping:
            return False
        if self._capture is None:
            return True
        return self._capture.set_configuration_active(True)

    def _end_detector_write(self):
        if self._capture is not None:
            self._capture.set_configuration_active(False)

    def _station_close_failed(self, message):
        self._closing_station = False
        self._message(f"工位关闭失败，可重试：{message}")

    def _station_stopped(self):
        if self._capture is not None or self._capture_release_unknown:
            self._capture_ready = False
            self._message("工位会话已失联，请先停止采集；保留供电保护。")
            self._refresh_capture_controls()
            return
        self._refresh_capture_controls()
        if self._closing_station:
            self._closing_station = False
            self.close()

    def _refresh_capture_controls(self):
        configured = getattr(self._station_config, "capture", None) is not None
        session = self._station_available()
        scanning = self._scan is not None
        self._preview_button.setEnabled(configured and session and not self._capture_stopping
                                        and not self._capture_release_unknown and not scanning)
        self._preview_button.setText("停止预览" if self._capture is not None else "开始预览")
        self._acquire_button.setEnabled(session and self._capture is not None and self._capture_ready
                                        and not self._capture_pending and not self._capture_stopping
                                        and not self._capture_release_unknown and not scanning)
        self._cancel_capture_button.setEnabled(self._capture_pending and not self._capture_stopping)
        self._scan_plan_button.setEnabled(not scanning)
        self._scan_start_button.setEnabled(self._can_scan())
        self._scan_stop_button.setEnabled(scanning and not self._scan.stopping)
        self._refresh_analysis_controls()

    def _can_scan(self):
        if (self._scan is not None or self._scan_plan is None or self._capture is None
                or self._capture_pending or self._capture_stopping or self._capture_release_unknown
                or not self._capture_ready or not self._station_available()
                or getattr(self._station_config, "detector", None) is None):
            return False
        return self._scan_power_ready(self.station_panel._state)

    @staticmethod
    def _scan_power_ready(state):
        expires = getattr(state, "detector_power_expires_at", None)
        return (getattr(state, "detector_state", "closed") == "ready"
                and getattr(state, "detector_power_ready", False)
                and expires is not None and monotonic() <= expires)

    @QtCore.Slot()
    def _choose_scan_plan(self):
        if self._scan is not None:
            return
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "打开扫描计划", "", "JSON (*.json)")
        if path and self._scan is None:
            from irworkbench.scan import load_scan_plan
            try:
                plan = load_scan_plan(path)
            except (OSError, ValueError) as error:
                self._message(f"无法打开扫描计划：{error}")
                return
            self._scan_plan = plan
            self._scan_note.setText(f"{plan.variable} · {len(plan)} 点 · {plan.frame_hz} Hz · 空读出 {plan.empty_us} µs")
            self._scan_note.setToolTip(str(path))
            self._refresh_capture_controls()

    @QtCore.Slot()
    def _start_scan(self):
        if not self._can_scan():
            return
        plan, panel, capture = self._scan_plan, self.station_panel, self._capture
        destination = QtWidgets.QFileDialog.getExistingDirectory(self, "选择扫描归档目录")
        if (not destination or not self._can_scan() or plan is not self._scan_plan
                or panel is not self.station_panel or capture is not self._capture):
            return
        from irworkbench.detector import DetectorProfile
        from .scan_runner import ScanRunner
        detector = self._station_config.detector
        try:
            profile = DetectorProfile.from_files(detector.profile, detector.features)
            if not panel.set_external_control_active(True):
                raise RuntimeError("工位操作正在进行")
            self._scan = ScanRunner(
                plan, destination, profile=profile, submit=panel.submit_detector, acquire=self._request_batch,
                cancel=capture.cancel, metadata={**panel.capture_context(), "station_id": self._station_config.station_id,
                    "dut": profile.model,
                    "measurement_class": "live" if self._station_config.capture.backend == "fx3" else "replay"}, parent=self,
                power_evidence=(getattr(panel.controller, "power_evidence", None)
                                if self._station_config.capture.backend == "fx3" else None),
            )
            self._scan.progress.connect(self._scan_progress)
            self._scan.point_completed.connect(self._scan_point_completed)
            self._scan.finished.connect(self._scan_finished)
            self._scan_x.clear()
            self._scan_y.clear()
            self.scan_plot.clear()
            self.scan_plot.setGraphXLabel({"tint": "Tint [µs]", "gpol": "GPOL [V]", "phase": "Phase [ns]"}[plan.variable])
            self.scan_plot.setGraphYLabel("Mean [DN]")
            self._refresh_capture_controls()
            self._scan.start()
        except Exception as error:
            self._release_scan()
            self._message(f"无法开始扫描：{error}")

    @QtCore.Slot(object, object)
    def _scan_station_updated(self, state, samples):
        if self._scan is not None and not self._scan_power_ready(state):
            self._scan.station_power_lost(_SCAN_POWER_ERROR)
        self._refresh_capture_controls()

    @QtCore.Slot(str, object)
    def _scan_setting_completed(self, operation, result):
        if self._scan is not None and self.sender() is self.station_panel.controller:
            self._scan.configuration_completed(operation)

    @QtCore.Slot(str, str)
    def _scan_setting_failed(self, operation, reason):
        if self._scan is not None and self.sender() is self.station_panel.controller:
            self._scan.configuration_failed(operation, reason)

    @QtCore.Slot()
    def _stop_scan(self):
        if self._scan is not None:
            self._scan_note.setText("正在停止扫描…")
            self._scan.stop()
            self._refresh_capture_controls()

    def _scan_progress(self, phase, point, total):
        stage = {"configuring": "设置", "settling": "稳定等待", "waiting": "等待新帧", "capturing": "采集"}[phase]
        self._scan_note.setText(f"{point}/{total} · {stage}")

    def _scan_point_completed(self, value, mean):
        self._scan_x.append(value)
        self._scan_y.append(mean)
        self.scan_plot.addCurve(self._scan_x, self._scan_y, legend="Mean [DN]", replace=True, symbol="o")

    def _release_scan(self):
        scan, self._scan = self._scan, None
        if scan is not None:
            scan.deleteLater()
        self.station_panel.set_external_control_active(False)
        self._refresh_capture_controls()

    def _scan_finished(self, status, directory, reason):
        if self.scan_plot.isVisible():
            self.scan_plot.replot()
        label = {"completed": "扫描已归档", "cancelled": "扫描已取消", "failed": "扫描失败"}[status]
        self._scan_note.setText(label)
        self._scan_note.setToolTip(str(directory))
        self._release_scan()
        self._message(f"{label} · {reason or directory}")
        if self._close_after_scan:
            self._close_after_scan = False
            QtCore.QTimer.singleShot(0, self, self.close)

    def _station_available(self):
        panel = self.station_panel
        return panel is not None and not panel.is_stopped and not panel._closing

    def _set_capture_note(self, text):
        self._imaging_note.setText(text)
        self._imaging_note.setToolTip(text)

    @QtCore.Slot()
    def _toggle_capture(self):
        if self._scan is not None:
            return
        if self._capture is not None:
            self._stop_capture()
            return
        if self._capture_release_unknown:
            self._message(self._capture_close_error or "采集源释放未知，供电保护保持。")
            return
        if getattr(self._station_config, "capture", None) is None or not self._station_available():
            return
        from .capture_worker import CaptureController
        panel = self.station_panel
        if not panel.lock_for_capture(protect_power=self._station_config.capture.backend == "fx3"):
            self._message("工位操作仍在进行或会话正在关闭。")
            return
        try:
            dependencies = {}
            if self._station_config.capture.backend == "fx3":
                for name in ("power_evidence", "ownership"):
                    value = getattr(panel.controller, name, None)
                    if value is not None:
                        dependencies[name] = value
            controller = CaptureController(self._station_config, self, **dependencies)
        except Exception as error:
            panel.unlock_power_after_capture()
            self._message(f"无法创建采集控制器：{error}")
            return
        self._offline_snapshot = (self.current_data, self.current_path, self._path_field.text(),
                                  self._path_field.toolTip(),
                                  {name: self.findChild(QtWidgets.QLabel, name).text()
                                   for name in self._empty_metadata})
        self._capture = controller
        self._capture_close_error = None
        self.current_data = self.current_path = None
        self.image_view.setImage(None)
        self.live_canvas.clear()
        self.live_canvas.reset_metrics()
        self._live_shape = None
        self._imaging_views.setCurrentIndex(1)
        self._path_field.setText(f"{self._station_config.capture.backend}：{self._station_config.capture.name}")
        self._path_field.setToolTip(self._path_field.text())
        for name, text in self._empty_metadata.items():
            self.findChild(QtWidgets.QLabel, name).setText(text)
        self.findChild(QtWidgets.QStackedWidget, "analysisViews").hide()
        self.open_action.setEnabled(False)
        self._capture.ready.connect(self._capture_readiness)
        self._capture.previewed.connect(self._show_capture_frame)
        self._capture.completed.connect(self._capture_completed)
        self._capture.failed.connect(self._capture_failed)
        self._capture.stopped.connect(self._capture_stopped)
        self._set_capture_note("正在打开采集源…")
        self._refresh_capture_controls()

    @QtCore.Slot(bool)
    def _capture_readiness(self, ready):
        self._capture_ready = ready and not self._capture_stopping and self._station_available()
        if not self._capture_stopping:
            self._set_capture_note("采集源就绪" if self._capture_ready else "等待最新帧…")
        self._refresh_capture_controls()
        if self._scan is not None:
            self._scan.source_ready(self._capture_ready)

    @QtCore.Slot()
    def _acquire(self):
        if not self._acquire_button.isEnabled():
            return
        controller, panel = self._capture, self.station_panel
        destination = QtWidgets.QFileDialog.getExistingDirectory(self, "选择批次归档目录")
        if destination and controller is self._capture and panel is self.station_panel and self._scan is None:
            try:
                self._request_batch(destination, {})
            except Exception as error:
                self._message(f"无法提交采集：{error}")

    def _request_batch(self, destination, metadata):
        if (not self._station_available() or not self._capture_ready or self._capture is None
                or self._capture_stopping or self._capture_pending or self._capture_release_unknown):
            return False
        panel = self.station_panel
        if not panel.set_batch_active(True):
            raise RuntimeError("探测器操作仍在进行，无法开始正式采集。")
        accepted = False
        try:
            # Replay scans retain their existing detector-control precondition.
            # Live rounds archive any power rejection at the owner read boundary.
            if (self._scan is not None and self._station_config.capture.backend == "raw_replay"
                    and not self._scan_power_ready(panel._state)):
                raise RuntimeError(_SCAN_POWER_ERROR)
            accepted = self._capture.acquire(destination, {**panel.capture_context(), **metadata})
        finally:
            if not accepted:
                panel.set_batch_active(False)
        if accepted:
            self._capture_pending = True
            self._set_capture_note(f"正在采集 {self._station_config.capture.frames} 帧…")
            self._refresh_capture_controls()
        return accepted

    @QtCore.Slot()
    def _cancel_capture(self):
        if self._capture is not None and self._capture.cancel():
            self._set_capture_note("正在取消批次…")
            self._cancel_capture_button.setEnabled(False)

    @QtCore.Slot(object)
    def _show_capture_frame(self, frame):
        if self._capture is None or self._capture_stopping:
            return
        try:
            self.live_canvas.submit_frame(frame)
            signature = (frame.shape, frame.dtype)
            if signature != self._live_shape:
                self._live_shape = signature
                self.findChild(QtWidgets.QLabel, "shapeLabel").setText(f"尺寸：{' × '.join(map(str, frame.shape))}")
                self.findChild(QtWidgets.QLabel, "dtypeLabel").setText(f"类型：{frame.dtype}")
        except Exception as error:
            self._message(f"无法显示采集图像：{error}")

    def _live_pixel_hovered(self, pixel):
        text = "像素：—" if pixel is None else f"X={pixel[0]} Y={pixel[1]} DN={pixel[2]}"
        self.findChild(QtWidgets.QLabel, "livePixelLabel").setText(text)

    def _live_levels_changed(self, *args):
        automatic = self.findChild(QtWidgets.QCheckBox, "liveAutoLevels").isChecked()
        low = self.findChild(QtWidgets.QDoubleSpinBox, "liveLowSpin")
        high = self.findChild(QtWidgets.QDoubleSpinBox, "liveHighSpin")
        low.setEnabled(not automatic)
        high.setEnabled(not automatic)
        try:
            self.live_canvas.set_levels() if automatic else self.live_canvas.set_levels(low.value(), high.value())
        except ValueError as error:
            self._message(f"灰度范围无效：{error}")

    @QtCore.Slot(object, object)
    def _capture_completed(self, directory, batch):
        self._capture_pending = False
        self.station_panel.set_batch_active(False)
        frames, height, width = batch.pixels.shape
        # The canvas detaches this slice from multi-frame acquisition storage.
        self._show_capture_frame(batch.pixels[-1])
        self._set_capture_note(f"已归档 {frames} 帧 · {width}×{height} · {batch.pixels.dtype}")
        self._message(f"批次已保存：{directory}")
        self._refresh_capture_controls()
        if self._scan is not None:
            self._scan.capture_completed(directory, batch)

    @QtCore.Slot(str, str)
    def _capture_failed(self, operation, reason):
        if operation == "close":
            self._capture_close_error = reason
        if operation in ("record", "cancel"):
            self._capture_pending = False
            self.station_panel.set_batch_active(False)
        label = "批次已取消" if operation == "cancel" else "采集操作失败"
        self._set_capture_note(label)
        self._message(f"{label}：{reason}")
        self._refresh_capture_controls()
        if self._scan is not None:
            self._scan.capture_failed(operation, reason)

    def _stop_capture(self):
        if self._capture is None or self._capture_stopping:
            return
        self._capture_stopping = True
        self._refresh_capture_controls()
        self._capture.close()

    @QtCore.Slot()
    def _capture_stopped(self):
        controller, self._capture = self._capture, None
        if controller is None:
            return
        self._capture_release_unknown = not controller.native_released
        controller.deleteLater()
        self.live_canvas.clear()
        self._capture_ready = self._capture_pending = self._capture_stopping = False
        if self._scan is not None:
            self._scan.source_stopped(self._capture_close_error or "Scan capture source stopped")
        if self._capture_release_unknown:
            self._closing_capture = False
            self._capture_close_error = self._capture_close_error or "采集源释放未知，FX3 供电保护保持。"
            self._set_capture_note("采集源释放未知")
            self._message(self._capture_close_error)
            self._refresh_capture_controls()
            return
        self.station_panel.unlock_power_after_capture()
        self._restore_offline()
        self._set_capture_note("预览已停止 · 离线数据查看")
        self._refresh_capture_controls()
        if self._closing_capture:
            self._closing_capture = False
            self.close()

    def _restore_offline(self):
        self._imaging_views.setCurrentIndex(0)
        snapshot, self._offline_snapshot = self._offline_snapshot, None
        self.open_action.setEnabled(True)
        if snapshot is None:
            return
        data, path, text, tooltip, labels = snapshot
        try:
            if data is not None:
                self._display_dataset(data)
            else:
                self.image_view.setImage(None)
                self.findChild(QtWidgets.QStackedWidget, "analysisViews").hide()
        except Exception as error:
            self._invalidate_display()
            self._message(f"无法恢复离线图像：{error}")
            return
        self.current_data, self.current_path = data, path
        self._path_field.setText(text)
        self._path_field.setToolTip(tooltip)
        for name, value in labels.items():
            self.findChild(QtWidgets.QLabel, name).setText(value)

    def closeEvent(self, event):
        self._analysis_close_epoch += 1
        if self._analysis is not None:
            event.ignore()
            self._close_after_analysis = True
            self._cancel_analysis()
            return
        if self._scan is not None:
            event.ignore()
            self._close_after_scan = True
            self._stop_scan()
            return
        if self._capture_release_unknown:
            event.ignore()
            self._message(self._capture_close_error or "采集源释放未知，供电保护保持。")
            return
        if self._capture is not None:
            event.ignore()
            self._closing_capture = True
            self._stop_capture()
            return
        if self.station_panel is not None and not self.station_panel.is_stopped:
            event.ignore()
            self._closing_station = True
            self.station_panel.close()
            return
        event.accept()

    def _bind_analysis(self):
        from irworkbench.sdk import DEFAULT_SDK_PREFIX
        self._analysis_operation = self.findChild(QtWidgets.QComboBox, "analysisOperation")
        self._analysis_operations = ("statistics", "nuc", "noise3d", "burst", "blind_threshold")
        self._analysis_sdk = self.findChild(QtWidgets.QLineEdit, "analysisSdkPath")
        self._analysis_sdk.setText(str(DEFAULT_SDK_PREFIX))
        self._analysis_map = self.findChild(QtWidgets.QComboBox, "analysisMap")
        self._analysis_operation.currentIndexChanged.connect(self._refresh_analysis_controls)
        self.findChild(QtWidgets.QPushButton, "analyzeButton").clicked.connect(self._start_analysis)
        self.findChild(QtWidgets.QPushButton, "analysisCancelButton").clicked.connect(self._cancel_analysis)
        self.findChild(QtWidgets.QPushButton, "analysisCurrentButton").clicked.connect(self._analysis_use_current)
        self.findChild(QtWidgets.QPushButton, "analysisSdkButton").clicked.connect(self._choose_analysis_sdk)
        self.findChild(QtWidgets.QPushButton, "analysisBlindClearButton").clicked.connect(self._clear_analysis_blind)
        for role in ("evaluation", "low", "high", "blind_mask"):
            self.findChild(QtWidgets.QPushButton, f"analysis_{role}Button").clicked.connect(
                lambda checked=False, role=role: self._choose_analysis_input(role))
        self.findChild(QtWidgets.QToolButton, "analysisOptionsButton").toggled.connect(
            self.findChild(QtWidgets.QScrollArea, "analysisOptionsScroll").setVisible)
        self._analysis_map.currentIndexChanged.connect(self._show_analysis_map)
        self._refresh_analysis_controls()

    def _refresh_analysis_controls(self, *args):
        if not hasattr(self, "_analysis_operation"):
            return
        busy = self._analysis is not None
        operation = self._analysis_operations[self._analysis_operation.currentIndex()]
        three_roles = operation in ("nuc", "burst", "blind_threshold")
        for role in ("low", "high"):
            self.findChild(QtWidgets.QWidget, f"analysis_{role}Row").setVisible(three_roles)
        for name, visible in (("analysisBurstOptions", operation == "burst"),
                              ("analysisBlindOptions", operation == "blind_threshold"),
                              ("analysisNucOptions", operation == "statistics")):
            self.findChild(QtWidgets.QWidget, name).setVisible(visible)
        self.findChild(QtWidgets.QScrollArea, "analysisOptionsScroll").setEnabled(not busy)
        self._analysis_operation.setEnabled(not busy)
        if not busy:
            guidance = {
                "statistics": "统计：评价帧须 U16/U32；可选总体 N 或样本 N−1。",
                "nuc": "两点校正：低点、高点可用二维均值图；评价输入须独立于校准输入。",
                "noise3d": "Noise3D：评价序列须 U16/U32，ORG / N−1 口径。",
                "burst": "综合指标：低点、高点、评价须 U16/U32；输入实际黑体温度与 V/DN；总体 N。",
                "blind_threshold": "阈值盲元：低/高可用二维均值图，响应=高−低；评价序列 U16/U32，总体 σ。",
            }
            self.findChild(QtWidgets.QLabel, "analysisHelp").setText(guidance[operation] + " 掩码 1=盲元。")
        self.findChild(QtWidgets.QPushButton, "analysisCurrentButton").setEnabled(
            not busy and self.current_path is not None and self._offline_input is not None)
        ready = "evaluation" in self._analysis_inputs and (not three_roles or
                    all(role in self._analysis_inputs for role in ("low", "high")))
        self.findChild(QtWidgets.QPushButton, "analyzeButton").setEnabled(not busy and ready)
        self.findChild(QtWidgets.QPushButton, "analysisCancelButton").setEnabled(busy and not self._close_after_analysis)

    def _choose_analysis_sdk(self):
        if self._analysis is not None:
            return
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "选择已安装 SDK 目录", self._analysis_sdk.text())
        if path and self._analysis is None:
            self._analysis_sdk.setText(path)

    def _choose_analysis_input(self, role):
        if self._analysis is not None:
            return
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, f"选择 {role} 离线输入", "", "探测器数据 (*.raw *.tif *.tiff *.npz);;所有文件 (*)")
        if path:
            self.set_analysis_input(role, path)

    def set_analysis_input(self, role, path, *, key=None, width=None, height=None, data_type="u16"):
        """Select a file role without loading or replacing the offline image."""
        if self._analysis is not None:
            return False
        if role not in ("evaluation", "low", "high", "blind_mask"):
            raise ValueError(f"Unknown analysis input role: {role}")
        path = Path(path)
        try:
            from irworkbench.analysis_run import AnalysisInput
            if path.suffix.lower() == ".raw" and (width is None or height is None):
                options = self._choose_raw_options(width, height, data_type)
                if options is None:
                    return False
                width, height, data_type = options
            if path.suffix.lower() == ".npz" and key is None:
                keys = dataset_keys(path)
                key = self._choose_npz_key(keys) if len(keys) > 1 else keys[0] if keys else None
                if key is None:
                    return False
            if self._analysis is not None:
                return False
            source = AnalysisInput(path, key=key, width=width, height=height, data_type=data_type)
            description = f"{path} · key={key or '—'}"
            if path.suffix.lower() == ".raw":
                description += f" · {width}×{height} · {data_type}"
        except Exception as error:
            self._message(f"无法选择分析输入：{error}")
            return False
        self._analysis_inputs[role] = source
        field = self.findChild(QtWidgets.QLineEdit, f"analysis_{role}Path")
        field.setText(description)
        field.setToolTip(description)
        self._refresh_analysis_controls()
        return True

    def _analysis_use_current(self):
        if self.current_path is not None and self._offline_input is not None:
            self.set_analysis_input("evaluation", **self._offline_input)

    def _clear_analysis_blind(self):
        if self._analysis is None:
            self._analysis_inputs.pop("blind_mask", None)
            field = self.findChild(QtWidgets.QLineEdit, "analysis_blind_maskPath")
            field.clear()
            field.setToolTip("")

    def _analysis_request(self):
        from math import isfinite
        from irworkbench.analysis_run import AnalysisRequest
        operation = self._analysis_operations[self._analysis_operation.currentIndex()]
        roles = {"evaluation": self._analysis_inputs.get("evaluation"),
                 "blind_mask": self._analysis_inputs.get("blind_mask")}
        if roles["evaluation"] is None:
            raise ValueError("请选择评价输入")
        if operation in ("nuc", "burst", "blind_threshold"):
            for role in ("low", "high"):
                roles[role] = self._analysis_inputs.get(role)
                if roles[role] is None:
                    raise ValueError("请选择低点和高点输入")
        parameters = {}
        names = {"burst": ("low_temp_c", "high_temp_c", "evaluation_temp_c", "volts_per_dn"),
                 "blind_threshold": ("response_min_dn", "response_max_dn", "noise_max_dn")}.get(operation, ())
        for name in names:
            text = self.findChild(QtWidgets.QLineEdit, f"analysis_{name}").text().strip()
            if not text and name == "evaluation_temp_c":
                continue
            if not text:
                raise ValueError(f"请填写 {name}")
            value = float(text)
            if not isfinite(value):
                raise ValueError(f"{name} 必须为有限数值")
            parameters[name] = value
        if operation == "burst":
            if parameters["volts_per_dn"] <= 0:
                raise ValueError("V / DN 换算系数必须为正数")
            if parameters["high_temp_c"] <= parameters["low_temp_c"]:
                raise ValueError("高黑体温度必须高于低黑体温度")
        if operation == "blind_threshold" and (parameters["response_max_dn"] < parameters["response_min_dn"]
                                               or parameters["noise_max_dn"] < 0):
            raise ValueError("响应上限不得小于下限，噪声上限不得为负")
        return AnalysisRequest(operation, **roles, **parameters,
            sample_std=(operation == "statistics" and self.findChild(QtWidgets.QCheckBox, "analysisSampleStd").isChecked()),
            dut=self.findChild(QtWidgets.QLineEdit, "analysisDut").text().strip() or None,
            save_maps=self.findChild(QtWidgets.QCheckBox, "analysisSaveMaps").isChecked())

    def _start_analysis(self):
        if self._analysis is not None or self._close_after_analysis:
            return
        close_epoch = self._analysis_close_epoch
        try:
            request = self._analysis_request()
            sdk = self._analysis_sdk.text().strip()
            if not sdk:
                raise ValueError("请选择已安装 SDK 目录")
        except Exception as error:
            self._message(f"无法开始分析：{error}")
            return
        destination = QtWidgets.QFileDialog.getExistingDirectory(self, "选择离线分析归档目录")
        if (not destination or self._analysis is not None
                or close_epoch != self._analysis_close_epoch):
            return
        try:
            if request != self._analysis_request() or sdk != self._analysis_sdk.text().strip():
                self._message("分析输入或参数已改变，请重新运行。")
                return
            from .analysis_worker import AnalysisWorker
            worker = AnalysisWorker(Path(sdk), request, Path(destination), self)
            worker.completed.connect(self._analysis_completed)
            worker.failed.connect(self._analysis_failed)
            worker.finished.connect(self._analysis_finished)
            self._analysis = worker
            self._analysis_maps = {}
            self._analysis_map.clear()
            self.findChild(QtWidgets.QPlainTextEdit, "analysisMetrics").clear()
            self.findChild(QtWidgets.QLabel, "analysisNote").setText("正在分析离线文件…")
            self._refresh_analysis_controls()
            worker.start()
        except Exception as error:
            self._analysis = None
            self._refresh_analysis_controls()
            self._analysis_failed(str(error))

    def _cancel_analysis(self):
        if self._analysis is not None:
            self._analysis.cancel()
            self.findChild(QtWidgets.QLabel, "analysisNote").setText("等待当前 SDK 调用返回并保存取消诊断…")

    @QtCore.Slot(object)
    def _analysis_completed(self, result):
        record = result.record
        status = record.get("status", "unknown")
        label = {"completed": "分析已完成", "failed": "分析失败", "cancelled": "分析已取消"}.get(status, str(status))
        operation = record.get("operation", "")
        self.findChild(QtWidgets.QLabel, "analysisNote").setText(f"{operation} · {label} · {result.directory}")
        metrics, units = record.get("metrics", {}), record.get("units", {})
        lines = [f"{name}: {value} {units.get(name, '')}".rstrip() for name, value in metrics.items()]
        if record.get("diagnostic"):
            lines.append(str(record["diagnostic"]))
        lines.append(str(result.directory))
        self.findChild(QtWidgets.QPlainTextEdit, "analysisMetrics").setPlainText("\n".join(lines))
        self._analysis_maps = result.maps
        self._analysis_map.clear()
        self._analysis_map.addItems(list(result.maps))
        if not result.maps:
            self.findChild(QtWidgets.QStackedWidget, "analysisViews").hide()
        self._message(f"{label} · {result.directory}")

    @QtCore.Slot(str)
    def _analysis_failed(self, reason):
        self.findChild(QtWidgets.QLabel, "analysisNote").setText("分析失败")
        self.findChild(QtWidgets.QPlainTextEdit, "analysisMetrics").setPlainText(reason)
        self._analysis_maps = {}
        self._analysis_map.clear()
        self.findChild(QtWidgets.QStackedWidget, "analysisViews").hide()
        self._message(f"分析失败：{reason}")

    @QtCore.Slot()
    def _analysis_finished(self):
        worker, self._analysis = self._analysis, None
        worker.deleteLater()
        self._refresh_analysis_controls()
        if self._close_after_analysis:
            self._close_after_analysis = False
            QtCore.QTimer.singleShot(0, self, self.close)

    def _show_analysis_map(self, *args):
        data = self._analysis_maps.get(self._analysis_map.currentText())
        if data is None:
            return
        views = self.findChild(QtWidgets.QStackedWidget, "analysisViews")
        try:
            if data.ndim == 3:
                self.stack_view.setStack(data, perspective=0)
                views.setCurrentIndex(1)
            else:
                self.analysis_plot.addImage(data, legend="analysis", replace=True, copy=False)
                self.analysis_plot.resetZoom()
                views.setCurrentIndex(0)
            views.show()
        except Exception as error:
            views.hide()
            self._message(f"结果已保存，但无法显示结果图：{error}")

    @QtCore.Slot()
    def _choose_file(self):
        dialog = QtWidgets.QFileDialog(self, "打开离线数据")
        dialog.setFileMode(QtWidgets.QFileDialog.FileMode.ExistingFile)
        dialog.setNameFilter("探测器数据 (*.raw *.tif *.tiff *.npz);;所有文件 (*)")
        # A native-free Qt dialog is testable offscreen and consistent on Windows/Linux.
        dialog.setOption(QtWidgets.QFileDialog.Option.DontUseNativeDialog, True)
        if self.current_path is not None:
            dialog.setDirectory(str(self.current_path.parent))
        try:
            if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
                selected = dialog.selectedFiles()
                if selected:
                    self.open_path(selected[0])
        finally:
            dialog.deleteLater()

    def _choose_raw_options(self, width, height, data_type):
        dialog = _load_ui("raw_options.ui", self)
        width_spin = dialog.findChild(QtWidgets.QSpinBox, "widthSpin")
        height_spin = dialog.findChild(QtWidgets.QSpinBox, "heightSpin")
        type_combo = dialog.findChild(QtWidgets.QComboBox, "typeCombo")
        if width is not None:
            width_spin.setValue(width)
        if height is not None:
            height_spin.setValue(height)
        type_combo.setCurrentIndex(("u16", "u32").index(data_type))
        try:
            if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
                return None
            return width_spin.value(), height_spin.value(), ("u16", "u32")[type_combo.currentIndex()]
        finally:
            dialog.deleteLater()

    def _choose_npz_key(self, keys):
        dialog = _load_ui("dataset_key.ui", self)
        combo = dialog.findChild(QtWidgets.QComboBox, "keyCombo")
        combo.addItems(keys)
        try:
            if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
                return None
            return combo.currentText()
        finally:
            dialog.deleteLater()

    def open_path(
        self,
        path: str | Path,
        *,
        key: str | None = None,
        width: int | None = None,
        height: int | None = None,
        data_type: str = "u16",
    ) -> bool:
        """Load through storage and show original pixels without dtype conversion.

        Missing RAW dimensions and ambiguous NPZ keys require explicit dialog
        confirmation. Return False on cancellation or read/display errors. Failed
        displays restore the previous data; if restoration fails, hide the invalid
        views and clear current data and metadata.
        """
        if self._capture is not None or self._capture_release_unknown:
            self._message("请先停止采集并确认释放后再打开离线文件。")
            return False
        path = Path(path)
        try:
            if path.suffix.lower() == ".raw" and (width is None or height is None):
                options = self._choose_raw_options(width, height, data_type)
                if options is None:
                    return False
                width, height, data_type = options
            if path.suffix.lower() == ".npz" and key is None:
                keys = dataset_keys(path)
                if len(keys) > 1:
                    key = self._choose_npz_key(keys)
                    if key is None:
                        return False
                elif keys:
                    key = keys[0]
            data = load_dataset(path, key=key, width=width, height=height, data_type=data_type)
        except Exception as error:
            self._message(f"无法打开 {path.name}：{error}")
            return False
        try:
            self._display_dataset(data)
        except Exception as error:
            message = f"无法显示 {path.name}：{error}"
            if self.current_data is None:
                self._invalidate_display()
            else:
                try:
                    self._display_dataset(self.current_data)
                except Exception as rollback_error:
                    self._invalidate_display()
                    message += f"；恢复失败，已清空当前数据：{rollback_error}"
            self._message(message)
            return False
        self.current_data = data
        self.current_path = path
        self._offline_input = dict(path=path, key=key, width=width, height=height, data_type=data_type)
        self._refresh_analysis_controls()
        self._path_field.setText(str(path))
        self._path_field.setToolTip(str(path))
        self.findChild(QtWidgets.QLabel, "shapeLabel").setText(f"尺寸：{' × '.join(map(str, data.shape))}")
        self.findChild(QtWidgets.QLabel, "dtypeLabel").setText(f"类型：{data.dtype}")
        self.findChild(QtWidgets.QLabel, "keyLabel").setText(f"键：{key if key is not None else '—'}")
        self._message(f"已打开 {path.name}")
        self.dataset_loaded.emit(data)
        return True

    def _display_dataset(self, data):
        # The shared browser now shows the file, not a selected analysis result map.
        self._analysis_map.setCurrentIndex(-1)
        views = self.findChild(QtWidgets.QStackedWidget, "analysisViews")
        if data.ndim == 3:
            self.stack_view.setStack(data, perspective=0)
            self.analysis_plot.clear()
            views.setCurrentIndex(1)
            frame = data[0]
        else:
            self.analysis_plot.addImage(data, legend="dataset", replace=True, copy=False)
            self.analysis_plot.resetZoom()
            self.stack_view.setStack(None)
            views.setCurrentIndex(0)
            frame = data
        self.image_view.setImage(frame, copy=False)
        self.image_view.show()
        views.show()

    def _invalidate_display(self):
        # A renderer that also failed rollback cannot be trusted to clear itself.
        self.image_view.hide()
        self.findChild(QtWidgets.QStackedWidget, "analysisViews").hide()
        self.current_data = self.current_path = None
        self._offline_input = None
        self._refresh_analysis_controls()
        self._path_field.clear()
        self._path_field.setToolTip("")
        for name, text in self._empty_metadata.items():
            self.findChild(QtWidgets.QLabel, name).setText(text)

    def _message(self, message):
        self.findChild(QtWidgets.QLabel, "messageLabel").setText(message)
        self.statusBar().showMessage(message)


def create_window() -> WorkbenchWindow:
    """Create the workbench after the caller has created QApplication."""
    return WorkbenchWindow()
