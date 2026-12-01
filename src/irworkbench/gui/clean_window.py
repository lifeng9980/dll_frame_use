"""Visual drag-and-drop PySide6 + silx workbench window with StationController & bounded preview."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import numpy as np
from PySide6.QtCore import QObject, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import StationConfig, load_station_config
from ..steps import PythonScriptStep, StepContext, StepRegistry, TestStep, default_registry
from .capture_worker import CaptureController
from .design_canvas import CanvasItem, DesignCanvas
from .script_dialog import ScriptEditorDialog
from .station_worker import StationController

DEFAULT_POWER_POLICY: dict[str, Any] = {
    "cooler_startup_min_a": 0.1,
    "cooler_startup_samples": 3,
    "cooler_stable_max_a": 0.3,
    "cooler_stable_samples": 5,
    "cooler_stable_variation_a": 0.02,
    "detector_off_max_a": 0.01,
    "off_delay_ms": 5000,
    "sample_max_age_ms": 4000,
}

STATION_ACTIONS = (
    "step",
    "python_script",
    "station_connect_all",
    "station_disconnect_all",
    "station_cooler_on",
    "station_cooler_off",
    "station_detector_on",
    "station_detector_off",
    "station_custom_power",
    "detector_open",
    "detector_initialize",
    "detector_close",
    "detector_set_tint",
    "detector_set_gpol",
    "detector_set_phase",
    "capture_start_preview",
    "capture_stop_preview",
    "capture_acquire_batch",
    "serial_cmd",
    "stop",
)


def default_canvas_pages() -> list[dict[str, Any]]:
    return [
        {
            "id": "power_init",
            "title": "1. 供电与初始化",
            "widgets": [
                {"id": "btn_connect", "kind": "button", "title": "🔌 连接工位", "x": 16, "y": 16, "w": 135, "h": 44, "bind": {"action": "station_connect_all"}},
                {"id": "btn_cooler_on", "kind": "button", "title": "❄ 制冷机上电", "x": 162, "y": 16, "w": 135, "h": 44, "bind": {"action": "station_cooler_on"}},
                {"id": "btn_cooler_off", "kind": "button", "title": "❄ 制冷机断电", "x": 308, "y": 16, "w": 135, "h": 44, "bind": {"action": "station_cooler_off"}},
                {"id": "btn_det_on", "kind": "button", "title": "⚡ 探测器上电", "x": 454, "y": 16, "w": 135, "h": 44, "bind": {"action": "station_detector_on"}},
                {"id": "btn_det_off", "kind": "button", "title": "⚡ 探测器断电", "x": 600, "y": 16, "w": 135, "h": 44, "bind": {"action": "station_detector_off"}},
                {"id": "btn_det_open", "kind": "button", "title": "🔓 打开探测器", "x": 16, "y": 72, "w": 135, "h": 44, "bind": {"action": "detector_open"}},
                {"id": "btn_det_init", "kind": "button", "title": "⚙ 初始化探测器", "x": 162, "y": 72, "w": 145, "h": 44, "bind": {"action": "detector_initialize"}},
                {"id": "btn_det_close", "kind": "button", "title": "🔒 关闭探测器", "x": 318, "y": 72, "w": 135, "h": 44, "bind": {"action": "detector_close"}},
                {"id": "btn_disconnect", "kind": "button", "title": "🔌 断开工位", "x": 464, "y": 72, "w": 135, "h": 44, "bind": {"action": "station_disconnect_all"}},
                {"id": "log1", "kind": "log", "title": "运行与工位日志", "x": 16, "y": 132, "w": 1040, "h": 390, "bind": {}},
            ],
        },
        {
            "id": "live_imaging",
            "title": "2. 实时成像与调参",
            "widgets": [
                {"id": "btn_cap_prev", "kind": "button", "title": "📷 开启实时预览", "x": 16, "y": 16, "w": 145, "h": 44, "bind": {"action": "capture_start_preview"}},
                {"id": "btn_cap_batch", "kind": "button", "title": "📸 正式采一批", "x": 172, "y": 16, "w": 140, "h": 44, "bind": {"action": "capture_acquire_batch"}},
                {"id": "btn_det_tint", "kind": "button", "title": "⏱ 设置 Tint", "x": 324, "y": 16, "w": 135, "h": 44, "bind": {"action": "detector_set_tint", "integration_us": 1000.0, "frame_hz": 50.0, "empty_us": 200.0}},
                {"id": "btn_cap_stop", "kind": "button", "title": "⏹ 关闭预览", "x": 470, "y": 16, "w": 130, "h": 44, "bind": {"action": "capture_stop_preview"}},
                {"id": "kpi_mean", "kind": "kpi", "title": "最新均值 (DN)", "x": 620, "y": 12, "w": 175, "h": 92, "bind": {"metric": "mean_dn"}},
                {"id": "kpi_n3d", "kind": "kpi", "title": "3D 噪声 Δtotal", "x": 808, "y": 12, "w": 175, "h": 92, "bind": {"metric": "noise3d_total"}},
                {"id": "p2d", "kind": "plot2d", "title": "实时热像 (silx Plot2D)", "x": 16, "y": 116, "w": 520, "h": 390, "bind": {}},
                {"id": "p1d", "kind": "plot1d", "title": "实时出数曲线 (silx Plot1D)", "x": 548, "y": 116, "w": 510, "h": 390, "bind": {}},
            ],
        },
        {
            "id": "script_analysis",
            "title": "3. 脚本与离线分析",
            "widgets": [
                {"id": "btn_drift", "kind": "button", "title": "▶ 5h 温漂 (SDK)", "x": 16, "y": 16, "w": 160, "h": 44, "bind": {"action": "step", "step_id": "hm615_drift_replay"}},
                {"id": "btn_py", "kind": "button", "title": "▶ Python 脚本", "x": 188, "y": 16, "w": 150, "h": 44, "bind": {"action": "python_script", "code": ""}},
                {"id": "btn_stop", "kind": "button", "title": "⏹ 停止", "x": 350, "y": 16, "w": 110, "h": 44, "bind": {"action": "stop"}},
                {"id": "p2d_off", "kind": "plot2d", "title": "分析热像 (silx Plot2D)", "x": 16, "y": 74, "w": 520, "h": 320, "bind": {}},
                {"id": "p1d_off", "kind": "plot1d", "title": "分析趋势曲线 (silx Plot1D)", "x": 548, "y": 74, "w": 510, "h": 320, "bind": {}},
                {"id": "log_off", "kind": "log", "title": "分析与脚本日志", "x": 16, "y": 404, "w": 1042, "h": 120, "bind": {}},
            ],
        },
    ]


def default_canvas_layout() -> list[dict[str, Any]]:
    return list(default_canvas_pages()[0]["widgets"])


class _StepWorker(QObject):
    """Background step runner with producer-side bounded single-slot frame replacement."""

    frame_available = Signal()
    point_ready = Signal(dict)
    log_ready = Signal(str)
    finished = Signal(str)

    def __init__(self, step: TestStep, params: dict[str, Any], ctx_vars: dict[str, Any], ctx_hist: list[dict[str, Any]]) -> None:
        super().__init__()
        self._step = step
        self._params = params
        self._vars = ctx_vars
        self._hist = ctx_hist
        self._stop_flag = threading.Event()
        self._frame_lock = threading.Lock()
        self._latest_frame: np.ndarray | None = None
        self._frame_notified = False
        self.dropped_preview_frames = 0

    def request_stop(self) -> None:
        self._stop_flag.set()

    def push_frame(self, img: Any) -> None:
        arr = np.asarray(img)
        should_notify = False
        with self._frame_lock:
            if self._latest_frame is not None:
                self.dropped_preview_frames += 1
            self._latest_frame = arr
            if not self._frame_notified:
                self._frame_notified = True
                should_notify = True
        if should_notify:
            self.frame_available.emit()

    def take_frame(self) -> np.ndarray | None:
        with self._frame_lock:
            frame = self._latest_frame
            self._latest_frame = None
            self._frame_notified = False
            return frame

    def run(self) -> None:
        ctx = StepContext(
            vars=self._vars,
            history=self._hist,
            on_frame=self.push_frame,
            on_point=lambda row: self.point_ready.emit(row),
            on_log=lambda msg: self.log_ready.emit(msg),
            is_stopped=self._stop_flag.is_set,
        )
        try:
            self._step.run(ctx, self._params)
            self.finished.emit("COMPLETED")
        except Exception as exc:
            self.log_ready.emit(f"[ERROR] {exc}")
            self.finished.emit("ERROR")


class CleanWorkbenchWindow(QMainWindow):
    """Visual drag-and-drop PySide6 + silx workbench wired to StationController."""

    def __init__(
        self,
        registry: StepRegistry | None = None,
        *,
        station_config: StationConfig | None = None,
        station_controller: Any | None = None,
        station_config_path: Path | str | None = None,
        capture_controller_factory: Any | None = None,
        design_mode: bool = False,
    ) -> None:
        super().__init__()
        self.setWindowTitle("IR Workbench V5 · 运行态")
        self.resize(1380, 860)

        self.registry = registry or default_registry()
        self.station_config = station_config or self._try_load_station_config(station_config_path)
        self.station_controller = station_controller
        self._owns_controller = False
        self._last_station_state: Any | None = None
        self._capture_controller_factory = capture_controller_factory
        self.capture_controller: Any | None = None
        self._capture_ready = False
        self._capture_batch_active = False
        self._detector_fenced = False
        self._capture_release_unknown = False
        self.power_policy: dict[str, Any] = dict(DEFAULT_POWER_POLICY)
        self._layout_id: str = "tc002a_rd_default"
        self._design_mode_active = bool(design_mode)
        self._pages: list[dict[str, Any]] = []
        self._rendered_frames = 0
        self._coalesced_frames = 0
        self._dirty_plot_canvases: set[int] = set()

        self.shared_vars: dict[str, Any] = {}
        self.shared_history: list[dict[str, Any]] = []
        self._series_x: list[float] = []
        self._series_y: dict[str, list[float]] = {}
        self._thread: QThread | None = None
        self._worker: _StepWorker | None = None
        self._next_id = 1
        self._syncing_props = False

        self._pending_image: np.ndarray | None = None
        self._frame_timer = QTimer(self)
        self._frame_timer.setSingleShot(True)
        self._frame_timer.setInterval(33)
        self._frame_timer.timeout.connect(self._flush_pending_image)

        self.setStyleSheet(
            """
            QMainWindow { background: #edf1f7; }
            QMenuBar { background: #ffffff; border-bottom: 1px solid #cbd5e1; font-weight: 600; }
            QStatusBar { background: #ffffff; border-top: 1px solid #cbd5e1; color: #334155; font-size: 12px; }
            QTabWidget::pane { border: 1.5px solid #cbd5e1; border-radius: 6px; background: #ffffff; }
            QTabBar::tab {
                background: #e2e8f0; color: #334155; padding: 6px 14px; margin-right: 3px;
                border-top-left-radius: 5px; border-top-right-radius: 5px; font-weight: 600;
            }
            QTabBar::tab:selected { background: #0369a1; color: #ffffff; font-weight: 700; }
            QGroupBox {
                background: #ffffff; border: 1.5px solid #cbd5e1; border-radius: 6px;
                margin-top: 10px; padding-top: 12px; font-weight: 700; color: #0369a1;
            }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
            QPushButton {
                background: #ffffff; border: 1.5px solid #94a3b8; border-radius: 4px;
                padding: 5px 10px; font-weight: 600; color: #0f172a;
            }
            QPushButton:hover { border-color: #0369a1; background: #f0f9ff; }
            """
        )

        self._build_ui()
        self._build_menubar()
        self._build_statusbar()
        self.load_pages(default_canvas_pages(), layout_id="tc002a_rd_default")
        self.set_design_mode(self._design_mode_active)
        if self.station_controller is not None:
            self._wire_station_controller(self.station_controller)
        self._refresh_station_labels(None, ())
        self._refresh_statusbar()

    @staticmethod
    def _try_load_station_config(path: Path | str | None) -> StationConfig | None:
        candidate = Path(path) if path is not None else Path(__file__).resolve().parents[3] / "station.local.json"
        if not candidate.is_file():
            return None
        try:
            return load_station_config(candidate)
        except Exception:
            return None

    def _ensure_station_controller(self) -> Any:
        if self.station_controller is not None:
            return self.station_controller
        if self.station_config is None:
            raise RuntimeError("未找到 station.local.json 工位配置，无法建立实机工位会话")
        self.station_controller = StationController(self.station_config, parent=self)
        self._owns_controller = True
        self._wire_station_controller(self.station_controller)
        return self.station_controller

    def _wire_station_controller(self, ctrl: Any) -> None:
        ctrl.updated.connect(self._on_station_updated)
        ctrl.completed.connect(self._on_station_completed)
        ctrl.failed.connect(self._on_station_failed)

    def _build_ui(self) -> None:
        root = QWidget(self)
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)

        # Compact Single-Row High-Contrast Top HUD Evidence Strip (Always visible in Runtime & Design Mode)
        topbar = QFrame()
        topbar.setStyleSheet("QFrame { background: #ffffff; border: 1.5px solid #cbd5e1; border-radius: 6px; }")
        ev_bar = QHBoxLayout(topbar)
        ev_bar.setContentsMargins(10, 5, 10, 5)
        ev_bar.setSpacing(8)
        pill_idle = "padding:3px 9px; border-radius:4px; font-weight:700; background:#f1f5f9; color:#334155; border:1px solid #cbd5e1;"
        self.lbl_station_devices = QLabel("工位: 未配置")
        self.lbl_station_devices.setStyleSheet(pill_idle)
        self.lbl_station_readback = QLabel("读回: --")
        self.lbl_station_readback.setStyleSheet(pill_idle)
        self.lbl_detector_status = QLabel("探测器: closed · 供电未就绪 | FX3: 未开启")
        self.lbl_detector_status.setStyleSheet("padding:3px 9px; border-radius:4px; background:#f8fafc; color:#1e293b; font-weight:600; border:1px solid #e2e8f0;")
        self.lbl_interlock = QLabel("联锁: 待机")
        self.lbl_interlock.setStyleSheet(pill_idle)
        self.chk_power_hold = QCheckBox("保电锁")
        self.chk_power_hold.setChecked(True)
        self.lbl_status = QLabel("● IDLE")
        self.lbl_status.setStyleSheet("font-weight:700; color:#16a34a;")

        ev_bar.addWidget(self.lbl_station_devices)
        ev_bar.addWidget(self.lbl_station_readback, 1)
        ev_bar.addWidget(self.lbl_detector_status)
        ev_bar.addWidget(self.lbl_interlock)
        ev_bar.addWidget(self.chk_power_hold)
        ev_bar.addWidget(self.lbl_status)
        outer.addWidget(topbar)

        # Designer-Only Toolbar (Hidden in Runtime Mode)
        self.design_toolbar = QFrame()
        self.design_toolbar.setStyleSheet("QFrame { background: #e0f2fe; border: 1.5px solid #7dd3fc; border-radius: 6px; }")
        dt_lay = QHBoxLayout(self.design_toolbar)
        dt_lay.setContentsMargins(10, 4, 10, 4)
        dt_lay.setSpacing(8)
        lbl_studio = QLabel("🛠 工程设计模式")
        lbl_studio.setStyleSheet("font-weight:800; color:#0369a1; border:none; background:transparent;")
        btn_save = QPushButton("💾 保存方案")
        btn_load = QPushButton("📂 加载方案")
        btn_script = QPushButton("📝 脚本窗口")
        btn_exit_design = QPushButton("▶ 退出设计模式（进入运行态）")
        btn_exit_design.setStyleSheet("background:#16a34a; color:#fff; border-color:#15803d; font-weight:700;")
        btn_save.clicked.connect(self._save_layout_dialog)
        btn_load.clicked.connect(self._load_layout_dialog)
        btn_script.clicked.connect(self._open_standalone_script)
        btn_exit_design.clicked.connect(lambda: self.set_design_mode(False))
        dt_lay.addWidget(lbl_studio)
        for w in (btn_save, btn_load, btn_script):
            dt_lay.addWidget(w)
        dt_lay.addStretch(1)
        dt_lay.addWidget(btn_exit_design)
        outer.addWidget(self.design_toolbar)

        # Body: Left Palette | Center Multi-Page Tab Canvas | Right Property Inspector
        body = QHBoxLayout()
        body.setSpacing(8)
        outer.addLayout(body, 1)

        self.toolbox = QGroupBox("控件箱 (点击添加到画布)")
        self.toolbox.setFixedWidth(185)
        tl = QVBoxLayout(self.toolbox)
        for label, kind, w, h in (
            ("➕ 动作按钮", "button", 150, 44),
            ("➕ silx Plot2D 热像", "plot2d", 440, 340),
            ("➕ silx Plot1D 曲线", "plot1d", 420, 320),
            ("➕ 数值读回卡", "kpi", 170, 86),
            ("➕ 日志输出框", "log", 420, 120),
        ):
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, k=kind, lbl=label[2:], cw=w, ch=h: self._add_widget(k, lbl, cw, ch))
            tl.addWidget(b)
        tl.addStretch(1)
        body.addWidget(self.toolbox)

        self.tab_widget = QTabWidget()
        self.tab_widget.setDocumentMode(True)
        self.tab_widget.currentChanged.connect(self._on_tab_changed)

        self._tab_corner = QWidget(self.tab_widget)
        tc_lay = QHBoxLayout(self._tab_corner)
        tc_lay.setContentsMargins(0, 0, 4, 2)
        tc_lay.setSpacing(4)
        self.btn_add_page = QPushButton("+ 新增页")
        self.btn_rename_page = QPushButton("重命名")
        self.btn_del_page = QPushButton("删除页")
        for b in (self.btn_add_page, self.btn_rename_page, self.btn_del_page):
            b.setStyleSheet("padding:2px 8px; font-size:11px;")
            tc_lay.addWidget(b)
        self.btn_add_page.clicked.connect(lambda: self.add_canvas_page(f"新分页 {len(self._pages) + 1}"))
        self.btn_rename_page.clicked.connect(lambda: self.rename_current_page())
        self.btn_del_page.clicked.connect(self.remove_current_page)
        self.tab_widget.setCornerWidget(self._tab_corner)
        body.addWidget(self.tab_widget, 1)

        self.prop_box = QGroupBox("选中控件属性与事件绑定")
        self.prop_box.setFixedWidth(295)
        pl = QFormLayout(self.prop_box)

        self.ed_title = QLineEdit()
        self.sp_x = QSpinBox(); self.sp_x.setRange(0, 4000); self.sp_x.setSingleStep(10)
        self.sp_y = QSpinBox(); self.sp_y.setRange(0, 4000); self.sp_y.setSingleStep(10)
        self.sp_w = QSpinBox(); self.sp_w.setRange(80, 4000); self.sp_w.setSingleStep(10)
        self.sp_h = QSpinBox(); self.sp_h.setRange(40, 4000); self.sp_h.setSingleStep(10)

        self.cmb_action = QComboBox()
        self.cmb_action.addItems(list(STATION_ACTIONS))
        self.cmb_step = QComboBox()
        for s in self.registry.list_steps():
            self.cmb_step.addItem(f"{s.name} ({s.step_id})", s.step_id)
        self.ed_serial = QLineEdit("0x50 Tint=5ms")
        self.cmb_power_role = QComboBox()
        self.cmb_power_role.addItems(["detector", "cooler"])
        self.chk_power_enable = QCheckBox("开启输出 (OFF/ON)")
        self.chk_power_enable.setChecked(True)
        self.btn_edit_script = QPushButton("📝 打开脚本编辑器窗口…")
        self.btn_edit_script.clicked.connect(self._edit_selected_script)

        self.cmb_metric = QComboBox()
        self.cmb_metric.addItems(["mean_dn", "noise3d_total", "noise3d_t", "temporal_noise_dn"])

        self.sp_tint_us = QDoubleSpinBox(); self.sp_tint_us.setRange(1.0, 100000.0); self.sp_tint_us.setDecimals(1); self.sp_tint_us.setValue(1000.0)
        self.sp_frame_hz = QDoubleSpinBox(); self.sp_frame_hz.setRange(1.0, 1000.0); self.sp_frame_hz.setDecimals(2); self.sp_frame_hz.setValue(50.0)
        self.sp_empty_us = QDoubleSpinBox(); self.sp_empty_us.setRange(0.0, 50000.0); self.sp_empty_us.setDecimals(1); self.sp_empty_us.setValue(200.0)
        self.sp_gpol_v = QDoubleSpinBox(); self.sp_gpol_v.setRange(0.0, 10.0); self.sp_gpol_v.setDecimals(3); self.sp_gpol_v.setValue(3.0)
        self.sp_phase_ns = QDoubleSpinBox(); self.sp_phase_ns.setRange(-1000.0, 1000.0); self.sp_phase_ns.setDecimals(2); self.sp_phase_ns.setValue(0.0)

        pl.addRow("标题:", self.ed_title)
        pl.addRow("X:", self.sp_x)
        pl.addRow("Y:", self.sp_y)
        pl.addRow("宽 W:", self.sp_w)
        pl.addRow("高 H:", self.sp_h)
        pl.addRow("绑定动作:", self.cmb_action)
        pl.addRow("绑定步骤:", self.cmb_step)
        pl.addRow("自定义电源角色:", self.cmb_power_role)
        pl.addRow("自定义输出:", self.chk_power_enable)
        pl.addRow("积分时间 (us):", self.sp_tint_us)
        pl.addRow("帧频 (Hz):", self.sp_frame_hz)
        pl.addRow("空载时间 (us):", self.sp_empty_us)
        pl.addRow("GPOL (V):", self.sp_gpol_v)
        pl.addRow("Phase (ns):", self.sp_phase_ns)
        pl.addRow("串口命令:", self.ed_serial)
        pl.addRow("Python 脚本:", self.btn_edit_script)
        pl.addRow("KPI 指标:", self.cmb_metric)

        for w in (self.ed_title, self.ed_serial):
            w.editingFinished.connect(self._apply_props_to_selected)
        for sp in (self.sp_x, self.sp_y, self.sp_w, self.sp_h, self.sp_tint_us, self.sp_frame_hz, self.sp_empty_us, self.sp_gpol_v, self.sp_phase_ns):
            sp.valueChanged.connect(self._apply_props_to_selected)
        for cb in (self.cmb_action, self.cmb_step, self.cmb_power_role, self.cmb_metric):
            cb.currentIndexChanged.connect(self._apply_props_to_selected)
        self.chk_power_enable.toggled.connect(self._apply_props_to_selected)

        body.addWidget(self.prop_box)

    def _build_menubar(self) -> None:
        mb = self.menuBar()
        m_file = mb.addMenu("文件(&F)")
        m_file.addAction("切换：用户运行方案 (Operator)", lambda: self.load_builtin_profile("tc002a_operator.json"))
        m_file.addAction("切换：研发调试方案 (R&D)", lambda: self.load_builtin_profile("tc002a_rd_default.json"))
        m_file.addSeparator()
        m_file.addAction("加载方案文件...", self._load_layout_dialog)
        m_file.addAction("保存方案文件...", self._save_layout_dialog)
        m_file.addSeparator()
        m_file.addAction("退出", self.close)

        m_eng = mb.addMenu("工程(&E)")
        self.act_design_mode = m_eng.addAction("进入设计模式")
        self.act_design_mode.setCheckable(True)
        self.act_design_mode.toggled.connect(self.set_design_mode)
        m_eng.addSeparator()
        self.act_add_page = m_eng.addAction("新增分页...", lambda: self.add_canvas_page(f"新分页 {len(self._pages) + 1}"))
        self.act_rename_page = m_eng.addAction("重命名当前页...", lambda: self.rename_current_page())
        self.act_del_page = m_eng.addAction("删除当前页", self.remove_current_page)
        m_eng.addSeparator()
        m_eng.addAction("打开独立脚本窗口...", self._open_standalone_script)

        m_station = mb.addMenu("工位(&S)")
        m_station.addAction("连接工位并轮询", self._connect_station)
        m_station.addAction("断开工位（保电）", self._disconnect_station)

    def _build_statusbar(self) -> None:
        sb = QStatusBar(self)
        self.setStatusBar(sb)
        self.sb_page = QLabel("方案: --")
        self.sb_perf = QLabel("预览节流: 30Hz · 已绘 0 帧 / 合并 0 帧")
        self.sb_ack = QLabel("ACK(非物理读回): --")
        sb.addWidget(self.sb_page)
        sb.addPermanentWidget(self.sb_perf)
        sb.addPermanentWidget(self.sb_ack)

    def _refresh_statusbar(self) -> None:
        if not hasattr(self, "sb_page"):
            return
        idx = self.tab_widget.currentIndex()
        page_title = self._pages[idx]["title"] if 0 <= idx < len(self._pages) else "--"
        self.sb_page.setText(f"方案: {self._layout_id} · 当前页: {page_title} ({len(self._pages)} 页)")
        self.sb_perf.setText(f"预览节流: 30Hz · 已绘 {self._rendered_frames} 帧 / 合并 {self._coalesced_frames} 帧")

    @property
    def canvas(self) -> DesignCanvas:
        idx = self.tab_widget.currentIndex()
        if 0 <= idx < len(self._pages):
            return self._pages[idx]["canvas"]
        if self._pages:
            return self._pages[0]["canvas"]
        return self.add_canvas_page("默认页")

    def all_canvases(self) -> list[DesignCanvas]:
        return [p["canvas"] for p in self._pages]

    def all_items(self) -> list[CanvasItem]:
        items: list[CanvasItem] = []
        for c in self.all_canvases():
            items.extend(c.items)
        return items

    def add_canvas_page(
        self,
        title: str,
        widgets: list[dict[str, Any]] | None = None,
        page_id: str | None = None,
    ) -> DesignCanvas:
        c = DesignCanvas()
        c.set_design_mode(self._design_mode_active)
        if widgets:
            c.load_layout(widgets)
        c.selection_changed.connect(self._on_canvas_selection)
        c.geometry_changed.connect(self._on_canvas_geometry)
        c.action_triggered.connect(self._on_canvas_action)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(c)
        pid = page_id or f"page_{len(self._pages) + 1}"
        self._pages.append({"id": pid, "title": title, "canvas": c, "scroll": scroll})
        idx = self.tab_widget.addTab(scroll, title)
        self.tab_widget.setCurrentIndex(idx)
        self._refresh_statusbar()
        return c

    def load_pages(self, pages: list[dict[str, Any]], *, layout_id: str = "custom") -> None:
        self._layout_id = layout_id
        self.tab_widget.blockSignals(True)
        while self.tab_widget.count() > 0:
            self.tab_widget.removeTab(0)
        for p in self._pages:
            p["scroll"].deleteLater()
        self._pages.clear()
        self._dirty_plot_canvases.clear()
        for idx, page in enumerate(pages):
            title = str(page.get("title") or f"页 {idx + 1}")
            pid = str(page.get("id") or f"page_{idx + 1}")
            self.add_canvas_page(title, page.get("widgets") or [], page_id=pid)
        if self.tab_widget.count() > 0:
            self.tab_widget.setCurrentIndex(0)
        self.tab_widget.blockSignals(False)
        self._on_tab_changed(self.tab_widget.currentIndex())

    def rename_current_page(self, new_title: str | None = None) -> None:
        idx = self.tab_widget.currentIndex()
        if not (0 <= idx < len(self._pages)):
            return
        title = new_title
        if title is None:
            text, ok = QInputDialog.getText(self, "重命名画布页", "分页名称:", text=self._pages[idx]["title"])
            if not ok or not text.strip():
                return
            title = text.strip()
        self._pages[idx]["title"] = title
        self.tab_widget.setTabText(idx, title)
        self._refresh_statusbar()

    def remove_current_page(self) -> bool:
        if len(self._pages) <= 1:
            return False
        idx = self.tab_widget.currentIndex()
        if not (0 <= idx < len(self._pages)):
            return False
        page = self._pages.pop(idx)
        self._dirty_plot_canvases.discard(id(page["canvas"]))
        self.tab_widget.removeTab(idx)
        page["scroll"].deleteLater()
        self._refresh_statusbar()
        return True

    def _on_tab_changed(self, _index: int) -> None:
        if self._pages:
            active = self.canvas
            self._on_canvas_selection(active.selected_item)
            if self._pending_image is not None:
                self._flush_pending_image()
                self._dirty_plot_canvases.discard(id(active))
            elif id(active) in self._dirty_plot_canvases:
                self._dirty_plot_canvases.discard(id(active))
                for it in active.items:
                    if it.spec["kind"] == "plot2d" and getattr(it, "_last_image", None) is not None:
                        it.update_image(it._last_image)
        self._refresh_statusbar()

    def set_design_mode(self, enabled: bool) -> None:
        # Switching modes preserves active station connection and polling!
        self._design_mode_active = enabled
        for c in self.all_canvases():
            c.set_design_mode(enabled)
        self.design_toolbar.setVisible(enabled)
        self.toolbox.setVisible(enabled)
        self.prop_box.setVisible(enabled)
        self._tab_corner.setVisible(enabled)
        if hasattr(self, "act_design_mode"):
            self.act_design_mode.blockSignals(True)
            self.act_design_mode.setChecked(enabled)
            self.act_design_mode.blockSignals(False)
        for act in ("act_add_page", "act_rename_page", "act_del_page"):
            if hasattr(self, act):
                getattr(self, act).setEnabled(enabled)
        self.setWindowTitle("IR Workbench V5 · 工程设计态" if enabled else "IR Workbench V5 · 运行态")

    def load_builtin_profile(self, filename: str) -> None:
        path = Path(__file__).resolve().parents[3] / "config" / "canvas_layouts" / filename
        if not path.is_file():
            raise FileNotFoundError(f"未找到内置岗位方案: {filename}")
        self.load_layout_file(path)
        self.append_log(f"[PROFILE] 已切换岗位方案: {filename}")

    def _connect_station(self) -> None:
        try:
            ctrl = self._ensure_station_controller()
        except Exception as exc:
            self.lbl_interlock.setText(f"联锁/错误: {exc}")
            self.lbl_interlock.setStyleSheet("color:#dc2626; font-weight:700;")
            self.append_log(f"[STATION] {exc}")
            return
        if self.station_config is not None:
            for dev_id in self.station_config.devices:
                ctrl.submit("connect", dev_id)
        ctrl.submit("start_polling")

    def _disconnect_station(self) -> None:
        if self.station_controller is None:
            self.append_log("[STATION] 当前无活动工位会话。")
            return
        self.station_controller.submit("stop_polling")
        if self._last_station_state is not None and getattr(self._last_station_state, "connected", None):
            dev_ids = sorted(self._last_station_state.connected)
        elif self.station_config is not None:
            dev_ids = list(self.station_config.devices.keys())
        else:
            dev_ids = []
        for dev_id in dev_ids:
            self.station_controller.submit("disconnect", dev_id)

    def _on_station_updated(self, state: Any, samples: tuple[Any, ...]) -> None:
        self._last_station_state = state
        self._refresh_station_labels(state, samples)

    def _release_detector_fence(self) -> None:
        if self._detector_fenced:
            self._detector_fenced = False
            if self.capture_controller is not None:
                self.capture_controller.set_configuration_active(False)

    def _on_station_completed(self, op: str, res: Any) -> None:
        if op.startswith("detector_"):
            self._release_detector_fence()
        self.lbl_interlock.setText(f"联锁: {op} 完成")
        self.lbl_interlock.setStyleSheet(
            "padding:3px 9px; border-radius:4px; font-weight:700; "
            "background:#dcfce7; color:#166534; border:1px solid #86efac;"
        )
        if op == "set_power_output" and isinstance(res, dict) and (
            "output_enabled" in res or "measured_v" in res or "measured_a" in res
        ):
            out_flag = res.get("output_enabled")
            out_txt = "ON" if out_flag is True else ("OFF" if out_flag is False else "?")
            v = res.get("measured_v")
            a = res.get("measured_a")
            v_txt = "--" if v is None else f"{float(v):.2f}V"
            a_txt = "--" if a is None else f"{float(a):.3f}A"
            self.append_log(f"[STATION OK] {op} -> {out_txt} {v_txt} / {a_txt}")
        else:
            self.append_log(f"[STATION OK] {op}")

    def _on_station_failed(self, op: str, msg: str) -> None:
        if op.startswith("detector_"):
            self._release_detector_fence()
        self.lbl_interlock.setText(f"联锁拒绝 ({op}): {msg}")
        self.lbl_interlock.setStyleSheet(
            "padding:3px 9px; border-radius:4px; font-weight:700; "
            "background:#fee2e2; color:#991b1b; border:1px solid #ef4444;"
        )
        self.append_log(f"[STATION REJECT] {op}: {msg}")

    def _refresh_capture_status(self) -> str:
        if self._capture_release_unknown:
            return "FX3: 释放未确认(锁定)"
        if self.capture_controller is None:
            return "FX3: 未开启"
        if self._capture_batch_active:
            return "FX3: 正式采集中"
        if self._detector_fenced:
            return "FX3: 探测器写入保护中"
        return "FX3: 实时预览就绪" if self._capture_ready else "FX3: 等待连续新帧"

    def _refresh_station_labels(self, state: Any | None, samples: tuple[Any, ...]) -> None:
        if self.station_config is None:
            self.lbl_station_devices.setText("工位: 未加载配置 (离线演示)")
            self.lbl_station_devices.setStyleSheet(
                "padding:3px 9px; border-radius:4px; font-weight:700; background:#f1f5f9; color:#334155; border:1px solid #cbd5e1;"
            )
        else:
            dev_names = ", ".join(self.station_config.devices.keys())
            if state is None:
                self.lbl_station_devices.setText(f"工位 [{self.station_config.station_id}] ({dev_names}): 未连接")
                self.lbl_station_devices.setStyleSheet(
                    "padding:3px 9px; border-radius:4px; font-weight:700; background:#f1f5f9; color:#334155; border:1px solid #cbd5e1;"
                )
            else:
                conn = ", ".join(sorted(state.connected)) or "无"
                poll_txt = "轮询中" if state.polling else "未轮询"
                self.lbl_station_devices.setText(f"工位 [{self.station_config.station_id}] 已连: {conn} ({poll_txt})")
                bg, fg, bd = ("#dbeafe", "#1e40af", "#93c5fd") if state.connected else ("#f1f5f9", "#334155", "#cbd5e1")
                self.lbl_station_devices.setStyleSheet(
                    f"padding:3px 9px; border-radius:4px; font-weight:700; background:{bg}; color:{fg}; border:1px solid {bd};"
                )

        det_state = getattr(state, "detector_state", "closed") if state is not None else "closed"
        pwr_ready = bool(getattr(state, "detector_power_ready", False)) if state is not None else False
        boot_ms = getattr(state, "detector_boot_remaining_ms", None) if state is not None else None
        det_settings = dict(getattr(state, "detector_settings", {}) or {}) if state is not None else {}
        pwr_txt = "供电就绪" if pwr_ready else (f"启动等待 {boot_ms}ms" if boot_ms is not None else "供电未就绪")
        ack_txt = ", ".join(f"{k}={v}" for k, v in det_settings.items())
        ack_part = f" | ACK设定(非物理读回): {ack_txt}" if ack_txt else ""
        self.lbl_detector_status.setText(
            f"探测器: {det_state} · {pwr_txt}{ack_part} | {self._refresh_capture_status()}"
        )
        if hasattr(self, "sb_ack"):
            self.sb_ack.setText(f"ACK(非物理读回): {ack_txt or '--'}")

        if not samples:
            self.lbl_station_readback.setText("读回: --")
            self.lbl_station_readback.setStyleSheet(
                "padding:3px 9px; border-radius:4px; font-weight:700; background:#f1f5f9; color:#334155; border:1px solid #cbd5e1;"
            )
            return
        parts = []
        any_on = False
        any_bad = False
        for s in samples:
            vals = getattr(s, "values", None) or {}
            status = getattr(s, "status", "fresh")
            age = getattr(s, "age_s", None)
            age_txt = "--" if age is None else f"{age:.1f}s"
            if status != "fresh":
                any_bad = True
                parts.append(f"{s.device_id}: {status} (age {age_txt})")
            elif "measured_v" in vals or "measured_a" in vals or "output_enabled" in vals:
                out_flag = vals.get("output_enabled")
                if out_flag is True:
                    any_on = True
                out_txt = "ON" if out_flag is True else ("OFF" if out_flag is False else "?")
                v = vals.get("measured_v")
                a = vals.get("measured_a")
                v_txt = "--" if v is None else f"{float(v):.2f}V"
                a_txt = "--" if a is None else f"{float(a):.3f}A"
                parts.append(f"{s.device_id}[{out_txt}]: {v_txt}/{a_txt} (age {age_txt})")
            elif vals:
                summary = ", ".join(f"{k}={val}" for k, val in vals.items())
                parts.append(f"{s.device_id}: {summary} (age {age_txt})")
        self.lbl_station_readback.setText(" | ".join(parts) if parts else "读回: --")
        if any_bad:
            rb_bg, rb_fg, rb_bd = "#fee2e2", "#991b1b", "#ef4444"
        elif any_on:
            rb_bg, rb_fg, rb_bd = "#dcfce7", "#166534", "#4ade80"
        else:
            rb_bg, rb_fg, rb_bd = "#f1f5f9", "#334155", "#cbd5e1"
        self.lbl_station_readback.setStyleSheet(
            f"padding:3px 9px; border-radius:4px; font-weight:700; background:{rb_bg}; color:{rb_fg}; border:1px solid {rb_bd};"
        )

    def _confirm_power_off(self, role_name: str) -> bool:
        hold_note = "（当前“保电锁”已勾选）" if self.chk_power_hold.isChecked() else ""
        msg = (
            f"确认要直接关闭 {role_name} 电源输出吗？{hold_note}\n"
            "底层 PowerInterlock 仍会校验安全顺序（如先关探测器控制口再关电源）。"
        )
        reply = QMessageBox.question(
            self,
            "确认直接断电",
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _dispatch_power_role(self, role_name: str, enabled: bool) -> None:
        if self.station_config is None or self.station_config.power is None:
            self._on_station_failed("set_power_output", "工位未配置 power 角色")
            return
        role = getattr(self.station_config.power, role_name, None)
        if role is None:
            self._on_station_failed("set_power_output", f"未知电源角色: {role_name}")
            return
        if not enabled and not self._confirm_power_off(role_name):
            self.append_log(f"[STATION] 已取消下电: {role_name}")
            return
        ctrl = self._ensure_station_controller()
        ctrl.submit("set_power_output", role.device_id, role.channel, enabled)

    def _dispatch_detector_action(self, operation: str, *args: Any) -> None:
        try:
            ctrl = self._ensure_station_controller()
        except Exception as exc:
            self._on_station_failed(operation, str(exc))
            return
        if self._capture_batch_active:
            self._on_station_failed(operation, "正式采集中，禁止写入探测器")
            return
        if self.capture_controller is not None:
            if not self.capture_controller.set_configuration_active(True):
                self._on_station_failed(operation, "采集正在进行或关闭中，无法写入探测器")
                return
            self._detector_fenced = True
        accepted = ctrl.submit(operation, *args)
        if accepted is False:
            self._release_detector_fence()

    def _start_capture_preview(self) -> None:
        if self._capture_release_unknown:
            self._on_capture_failed("open", "采集源释放未确认，请重启后再打开")
            return
        if self.capture_controller is not None:
            self.append_log("[CAPTURE] 采集源已处于打开状态。")
            return
        if self.station_config is None or getattr(self.station_config, "capture", None) is None:
            self._on_capture_failed("open", "工位未配置 capture 采集源")
            return
        try:
            ctrl = self._ensure_station_controller()
        except Exception as exc:
            self._on_capture_failed("open", str(exc))
            return
        protect_power = self.station_config.capture.backend == "fx3"
        if not ctrl.lock_for_capture(protect_power=protect_power):
            self._on_capture_failed("open", "工位命令正在执行或会话已锁定")
            return
        kwargs: dict[str, Any] = {}
        if protect_power:
            for attr in ("power_evidence", "ownership"):
                val = getattr(ctrl, attr, None)
                if val is not None:
                    kwargs[attr] = val
        factory = self._capture_controller_factory or CaptureController
        try:
            cap = factory(self.station_config, self, **kwargs)
        except Exception as exc:
            ctrl.unlock_power_after_capture()
            self._on_capture_failed("open", str(exc))
            return
        self.capture_controller = cap
        self._capture_ready = False
        cap.ready.connect(self._on_capture_ready)
        cap.previewed.connect(self.update_image)
        cap.completed.connect(self._on_capture_completed)
        cap.failed.connect(self._on_capture_failed)
        cap.stopped.connect(self._on_capture_stopped)
        self.append_log(f"[CAPTURE] 正在打开采集源 ({self.station_config.capture.backend}: {self.station_config.capture.name})...")
        self._refresh_station_labels(self._last_station_state, ())

    def _stop_capture_preview(self) -> None:
        if self.capture_controller is None:
            self.append_log("[CAPTURE] 当前无活动采集源。")
            return
        self.append_log("[CAPTURE] 正在关闭采集源（保持供电不变）...")
        self.capture_controller.close()

    def _acquire_capture_batch(self, dest_dir: Path | str | None = None) -> None:
        if self.capture_controller is None or not self._capture_ready:
            self._on_capture_failed("record", "采集源未就绪，请先开启实时预览并等待连续新帧")
            return
        if self._capture_batch_active:
            self._on_capture_failed("record", "已有正式采集正在进行")
            return
        if self.station_controller is None or not self.station_controller.set_capture_active(True):
            self._on_capture_failed("record", "探测器或工位保护中，无法开始正式采集")
            return
        destination = Path(dest_dir) if dest_dir is not None else (Path(__file__).resolve().parents[3] / "output" / "canvas-batches")
        det_settings = dict(getattr(self._last_station_state, "detector_settings", {}) or {}) if self._last_station_state else {}
        metadata = {"source": "clean_canvas", "detector_settings": det_settings}
        if not self.capture_controller.acquire(destination, metadata):
            self.station_controller.set_capture_active(False)
            self._on_capture_failed("record", "CaptureController 拒绝开始正式采集")
            return
        self._capture_batch_active = True
        self.append_log(f"[CAPTURE] 开始正式采批 -> {destination}")
        self._refresh_station_labels(self._last_station_state, ())

    def _on_capture_ready(self, ready: bool) -> None:
        self._capture_ready = bool(ready)
        self.lbl_detector_status.setText(
            self.lbl_detector_status.text().rsplit("|", 1)[0].rstrip() + f" | {self._refresh_capture_status()}"
        )

    def _on_capture_completed(self, path: Any, batch: Any) -> None:
        self._capture_batch_active = False
        if self.station_controller is not None:
            self.station_controller.set_capture_active(False)
        pixels = getattr(batch, "pixels", None)
        if pixels is not None and len(pixels) > 0:
            self.update_image(pixels[-1])
            mean_dn = round(float(np.mean(pixels)), 2)
            self.append_point({"mean_dn": mean_dn, "name": "Mean DN", "value": mean_dn})
        self.lbl_interlock.setText("联锁: 正式采批完成")
        self.lbl_interlock.setStyleSheet("color:#16a34a; font-weight:700;")
        self.append_log(f"[CAPTURE OK] 正式批次已归档: {path}")

    def _on_capture_failed(self, op: str, msg: str) -> None:
        if op in ("record", "cancel") and self._capture_batch_active:
            self._capture_batch_active = False
            if self.station_controller is not None:
                self.station_controller.set_capture_active(False)
        self.lbl_interlock.setText(f"采集拒绝 ({op}): {msg}")
        self.lbl_interlock.setStyleSheet("color:#dc2626; font-weight:700;")
        self.append_log(f"[CAPTURE REJECT] {op}: {msg}")

    def _on_capture_stopped(self) -> None:
        cap = self.capture_controller
        released = bool(getattr(cap, "native_released", False)) if cap is not None else False
        self.capture_controller = None
        self._capture_ready = False
        self._capture_batch_active = False
        self._detector_fenced = False
        if released and self.station_controller is not None:
            self.station_controller.unlock_power_after_capture()
            self.append_log("[CAPTURE] 采集源已确认释放，工位锁已解除。")
        elif not released:
            self._capture_release_unknown = True
            self.lbl_interlock.setText("采集源释放未确认，保持工位占用直至进程退出")
            self.lbl_interlock.setStyleSheet("color:#dc2626; font-weight:700;")
            self.append_log("[CAPTURE WARN] 采集源释放未确认，保持工位锁定直至进程退出。")
        self._refresh_station_labels(self._last_station_state, ())

    def _add_widget(self, kind: str, title: str, w: int, h: int) -> None:
        idx = self._next_id
        self._next_id += 1
        bind: dict[str, Any] = {"action": "python_script", "code": ""} if kind == "button" else ({"metric": "mean_dn"} if kind == "kpi" else {})
        self.canvas.add_item({"id": f"{kind}_{idx}", "kind": kind, "title": title, "x": 30 + (idx % 5) * 20, "y": 30 + (idx % 5) * 20, "w": w, "h": h, "bind": bind})

    def _on_canvas_selection(self, item: CanvasItem | None) -> None:
        self._syncing_props = True
        try:
            self.prop_box.setEnabled(item is not None)
            if item is None:
                return
            self.ed_title.setText(item.spec["title"])
            self.sp_x.setValue(item.x())
            self.sp_y.setValue(item.y())
            self.sp_w.setValue(item.width())
            self.sp_h.setValue(item.height())
            bind = item.spec.get("bind") or {}
            i_act = self.cmb_action.findText(bind.get("action", "step"))
            if i_act >= 0:
                self.cmb_action.setCurrentIndex(i_act)
            i_sid = self.cmb_step.findData(bind.get("step_id", ""))
            if i_sid >= 0:
                self.cmb_step.setCurrentIndex(i_sid)
            i_role = self.cmb_power_role.findText(bind.get("role", "detector"))
            if i_role >= 0:
                self.cmb_power_role.setCurrentIndex(i_role)
            self.chk_power_enable.setChecked(bool(bind.get("enabled", True)))
            self.sp_tint_us.setValue(float(bind.get("integration_us", 1000.0)))
            self.sp_frame_hz.setValue(float(bind.get("frame_hz", 50.0)))
            self.sp_empty_us.setValue(float(bind.get("empty_us", 200.0)))
            self.sp_gpol_v.setValue(float(bind.get("gpol_v", 3.0)))
            self.sp_phase_ns.setValue(float(bind.get("phase_ns", 0.0)))
            self.ed_serial.setText(bind.get("serial_cmd", "0x50 Tint=5ms"))
            i_met = self.cmb_metric.findText(bind.get("metric", "mean_dn"))
            if i_met >= 0:
                self.cmb_metric.setCurrentIndex(i_met)
        finally:
            self._syncing_props = False

    def _on_canvas_geometry(self, item: CanvasItem) -> None:
        if item is self.canvas.selected_item:
            self._syncing_props = True
            self.sp_x.setValue(item.x())
            self.sp_y.setValue(item.y())
            self.sp_w.setValue(item.width())
            self.sp_h.setValue(item.height())
            self._syncing_props = False

    def _apply_props_to_selected(self) -> None:
        if self._syncing_props or not self._pages:
            return
        item = self.canvas.selected_item
        if item is None:
            return
        item.spec["title"] = self.ed_title.text()
        item.spec["x"], item.spec["y"] = self.sp_x.value(), self.sp_y.value()
        item.spec["w"], item.spec["h"] = self.sp_w.value(), self.sp_h.value()
        bind = dict(item.spec.get("bind") or {})
        if item.spec["kind"] == "button":
            bind["action"] = self.cmb_action.currentText()
            bind["step_id"] = self.cmb_step.currentData()
            bind["role"] = self.cmb_power_role.currentText()
            bind["enabled"] = self.chk_power_enable.isChecked()
            bind["integration_us"] = self.sp_tint_us.value()
            bind["frame_hz"] = self.sp_frame_hz.value()
            bind["empty_us"] = self.sp_empty_us.value()
            bind["gpol_v"] = self.sp_gpol_v.value()
            bind["phase_ns"] = self.sp_phase_ns.value()
            bind["serial_cmd"] = self.ed_serial.text()
        elif item.spec["kind"] == "kpi":
            bind["metric"] = self.cmb_metric.currentText()
        item.spec["bind"] = bind
        item.sync_from_spec()

    def _open_standalone_script(self) -> None:
        ScriptEditorDialog(
            shared_vars=self.shared_vars,
            shared_history=self.shared_history,
            on_point=self.append_point,
            on_log=self.append_log,
            parent=self,
        ).exec()

    def _edit_selected_script(self) -> None:
        item = self.canvas.selected_item
        if item is None:
            return
        bind = item.spec.setdefault("bind", {})
        dlg = ScriptEditorDialog(
            initial_code=bind.get("code", ""),
            shared_vars=self.shared_vars,
            shared_history=self.shared_history,
            on_point=self.append_point,
            on_log=self.append_log,
            parent=self,
        )
        if dlg.exec():
            bind["action"] = "python_script"
            bind["code"] = dlg.code()
            self._on_canvas_selection(item)

    def _on_canvas_action(self, item: CanvasItem) -> None:
        bind = item.spec.get("bind") or {}
        act = bind.get("action", "step")
        if act == "stop":
            if self._worker is not None:
                self._worker.request_stop()
                self.append_log("已发送步骤停止请求...")
            if self.capture_controller is not None:
                if self._capture_batch_active:
                    self.capture_controller.cancel()
                    self.append_log("已发送采批取消请求...")
                else:
                    self._stop_capture_preview()
            return
        if act == "station_connect_all":
            self._connect_station(); return
        if act == "station_disconnect_all":
            self._disconnect_station(); return
        if act == "station_cooler_on":
            self._dispatch_power_role("cooler", True); return
        if act == "station_cooler_off":
            self._dispatch_power_role("cooler", False); return
        if act == "station_detector_on":
            self._dispatch_power_role("detector", True); return
        if act == "station_detector_off":
            self._dispatch_power_role("detector", False); return
        if act == "station_custom_power":
            self._dispatch_power_role(str(bind.get("role", "detector")), bool(bind.get("enabled", True))); return
        if act in ("detector_open", "detector_initialize", "detector_close"):
            self._dispatch_detector_action(act); return
        if act == "detector_set_tint":
            self._dispatch_detector_action(
                act,
                float(bind.get("integration_us", 1000.0)),
                float(bind.get("frame_hz", 50.0)),
                float(bind.get("empty_us", 200.0)),
            ); return
        if act == "detector_set_gpol":
            self._dispatch_detector_action(act, float(bind.get("gpol_v", 3.0))); return
        if act == "detector_set_phase":
            self._dispatch_detector_action(act, float(bind.get("phase_ns", 0.0))); return
        if act == "capture_start_preview":
            self._start_capture_preview(); return
        if act == "capture_stop_preview":
            self._stop_capture_preview(); return
        if act == "capture_acquire_batch":
            self._acquire_capture_batch(); return
        if act == "serial_cmd":
            self.append_log(f"[串口 TX] {bind.get('serial_cmd', '')} -> [ACK≠物理证据]")
            return
        if act == "python_script":
            step = PythonScriptStep()
            self._start_worker(step, {"code": bind.get("code") or step.default_params["code"]})
            return
        step = self.registry.get(bind.get("step_id") or "hm615_drift_replay")
        self._start_worker(step, dict(step.default_params))

    def _start_worker(self, step: TestStep, params: dict[str, Any]) -> None:
        if self._thread is not None:
            self.append_log("已有任务正在运行，请先停止。")
            return
        self._series_x.clear()
        self._series_y.clear()
        for it in self.canvas.items:
            if it.spec["kind"] == "plot1d":
                it.plot1d.clear()
        self.append_log(f"开始执行: {step.name}")
        self.lbl_status.setText("● RUNNING")
        self.lbl_status.setStyleSheet("font-weight:700; color:#2563eb;")

        self._thread = QThread(self)
        self._worker = _StepWorker(step, params, self.shared_vars, self.shared_history)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.frame_available.connect(self._drain_worker_frame)
        self._worker.point_ready.connect(self.append_point)
        self._worker.log_ready.connect(self.append_log)
        self._worker.finished.connect(self._on_finished)
        self._thread.start()

    def _drain_worker_frame(self) -> None:
        if self._worker is None:
            return
        frame = self._worker.take_frame()
        if frame is not None:
            self.update_image(frame)

    def _on_finished(self, status: str) -> None:
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(2000)
            self._thread = None
            self._worker = None
        col = "#16a34a" if status == "COMPLETED" else "#dc2626"
        self.lbl_status.setText(f"● {status}")
        self.lbl_status.setStyleSheet(f"font-weight:700; color:{col};")

    def append_log(self, msg: str) -> None:
        for it in self.all_items():
            if it.spec["kind"] == "log" and hasattr(it, "log_box"):
                it.log_box.appendPlainText(msg)

    def update_image(self, img: np.ndarray) -> None:
        if self._pending_image is not None:
            self._coalesced_frames += 1
        self._pending_image = np.asarray(img)
        if not self._frame_timer.isActive():
            self._flush_pending_image()
            self._frame_timer.start()
        else:
            self._refresh_statusbar()

    def _flush_pending_image(self) -> None:
        if self._pending_image is None:
            return
        img = self._pending_image
        self._pending_image = None
        active = self.canvas
        for c in self.all_canvases():
            if c is active:
                for it in c.items:
                    if it.spec["kind"] == "plot2d":
                        it.update_image(img)
            else:
                has_p2d = False
                for it in c.items:
                    if it.spec["kind"] == "plot2d":
                        it._last_image = img
                        has_p2d = True
                if has_p2d:
                    self._dirty_plot_canvases.add(id(c))
        self._rendered_frames += 1
        self._refresh_statusbar()

    def append_point(self, row: dict[str, Any]) -> None:
        x = float(row.get("ordinal", len(self._series_x) + 1))
        self._series_x.append(x)
        for it in self.all_items():
            if it.spec["kind"] == "kpi" and hasattr(it, "kpi_val"):
                key = (it.spec.get("bind") or {}).get("metric", "mean_dn")
                if key in row:
                    it.kpi_val.setText(str(row[key]))
            elif it.spec["kind"] == "plot1d" and hasattr(it, "plot1d"):
                if "value" in row:
                    name = str(row.get("name", "Metric"))
                    self._series_y.setdefault(name, []).append(float(row["value"]))
                    it.plot1d.addCurve(self._series_x, self._series_y[name], legend=name)
                elif "noise3d_total" in row:
                    for key, label in (("noise3d_total", "Δtotal"), ("noise3d_t", "Δt"), ("temporal_noise_dn", "TN")):
                        if key in row:
                            self._series_y.setdefault(label, []).append(float(row[key]))
                            it.plot1d.addCurve(self._series_x, self._series_y[label], legend=label)

    def load_layout_file(self, path: Path | str) -> None:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and "pages" in data:
            if isinstance(data.get("power_policy"), dict):
                self.power_policy = dict(DEFAULT_POWER_POLICY) | data["power_policy"]
            self.load_pages(data["pages"], layout_id=str(data.get("layout_id", "custom")))
        elif isinstance(data, dict) and "widgets" in data:
            if isinstance(data.get("power_policy"), dict):
                self.power_policy = dict(DEFAULT_POWER_POLICY) | data["power_policy"]
            self.load_pages(
                [{"id": "main", "title": str(data.get("layout_id", "主画布")), "widgets": data["widgets"]}],
                layout_id=str(data.get("layout_id", "custom")),
            )
        elif isinstance(data, list):
            self.load_pages([{"id": "main", "title": "主画布", "widgets": data}], layout_id="custom")
        else:
            raise ValueError("Unsupported canvas layout JSON format")

    def save_layout_file(self, path: Path | str) -> None:
        payload = {
            "schema_version": 2,
            "layout_id": self._layout_id,
            "power_policy": dict(self.power_policy),
            "pages": [
                {"id": p["id"], "title": p["title"], "widgets": p["canvas"].export_layout()}
                for p in self._pages
            ],
        }
        Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _save_layout_dialog(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "保存画布方案", "canvas_layout.json", "JSON (*.json)")
        if path:
            self.save_layout_file(path)
            self.append_log(f"已保存画布方案: {path}")

    def _load_layout_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "加载画布方案", "", "JSON (*.json)")
        if path:
            self.load_layout_file(path)
            self.append_log(f"已加载画布方案: {path}")

    def closeEvent(self, event) -> None:
        if self.capture_controller is not None:
            self.capture_controller.close()
        if self._owns_controller and self.station_controller is not None:
            self.station_controller.close()
        super().closeEvent(event)


def create_clean_window(
    registry: StepRegistry | None = None,
    *,
    station_config: StationConfig | None = None,
    station_controller: Any | None = None,
    capture_controller_factory: Any | None = None,
    design_mode: bool = False,
) -> CleanWorkbenchWindow:
    return CleanWorkbenchWindow(
        registry=registry,
        station_config=station_config,
        station_controller=station_controller,
        capture_controller_factory=capture_controller_factory,
        design_mode=design_mode,
    )
