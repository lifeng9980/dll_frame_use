"""Visual multi-page PySide6 + silx workbench wired to Runtime & Station/Capture Core."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import numpy as np
from PySide6.QtCore import QObject, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import StationConfig, load_station_config
from ..runtime import (
    CommandRegistry,
    CommandSpec,
    DataStore,
    ParamSpec,
    resolve_command_binding,
    resolve_kpi_source,
    resolve_plot1d_binding,
    resolve_plot2d_source,
    validate_layout_schema,
)
from ..steps import PythonScriptStep, StepCancelled, StepContext, StepRegistry, TestStep, default_registry
from .capture_worker import CaptureController
from .design_canvas import CanvasItem, DesignCanvas
from .inspector import PropertyInspector
from .script_dialog import ScriptEditorDialog
from .station_worker import StationController


class _StepWorker(QObject):
    """Background step runner with producer-side bounded single-slot frame replacement per source."""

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
        self._latest_images: dict[str, np.ndarray] = {}
        self._frame_notified = False
        self.dropped_preview_frames = 0

    def request_stop(self) -> None:
        self._stop_flag.set()

    def push_image(self, source_id: str, img: Any) -> None:
        arr = np.asarray(img)
        should_notify = False
        with self._frame_lock:
            if source_id in self._latest_images:
                self.dropped_preview_frames += 1
            self._latest_images[source_id] = arr
            if not self._frame_notified:
                self._frame_notified = True
                should_notify = True
        if should_notify:
            self.frame_available.emit()

    def take_images(self) -> dict[str, np.ndarray]:
        with self._frame_lock:
            images = dict(self._latest_images)
            self._latest_images.clear()
            self._frame_notified = False
            return images

    def run(self) -> None:
        ctx = StepContext(
            vars=self._vars,
            history=self._hist,
            publish_image=self.push_image,
            on_point=lambda row: self.point_ready.emit(row),
            on_log=lambda msg: self.log_ready.emit(msg),
            is_stopped=self._stop_flag.is_set,
        )
        try:
            self._step.run(ctx, self._params)
            if self._stop_flag.is_set():
                self.log_ready.emit("[CANCELLED] 步骤已取消")
                self.finished.emit("CANCELLED")
            else:
                self.finished.emit("COMPLETED")
        except StepCancelled as exc:
            self.log_ready.emit(f"[CANCELLED] {exc}")
            self.finished.emit("CANCELLED")
        except BaseException as exc:
            self.log_ready.emit(f"[ERROR] {exc}")
            self.finished.emit("ERROR")


class CleanWorkbenchWindow(QMainWindow):
    """Multi-page Designer/Runner workbench wired to CommandRegistry, DataStore, Station & Capture."""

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
        self._closing = False
        self._close_confirmed = False
        self._station_stopped = False

        self._trusted_role: str = "rd_debug" if design_mode else "operator"
        self._layout_id: str = "tc002a_rd_default" if design_mode else "tc002a_operator"
        self._design_mode_active = bool(design_mode)
        self._pages: list[dict[str, Any]] = []
        self._rendered_frames = 0
        self._coalesced_frames = 0
        self._dirty_sources_by_canvas: dict[int, set[str]] = {}
        self._dirty_plot1d_canvases: set[int] = set()
        self._last_point_row: dict[str, Any] | None = None
        self._event_ordinal = 0

        self.data_store = DataStore()
        self.command_registry = CommandRegistry()
        self._register_builtin_commands()

        self.shared_vars: dict[str, Any] = {}
        self.shared_history: list[dict[str, Any]] = []
        self._thread: QThread | None = None
        self._worker: _StepWorker | None = None
        self._next_id = 1
        self._pending_images: dict[str, np.ndarray] = {}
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
        self.load_builtin_profile("tc002a_rd_default.json" if design_mode else "tc002a_operator.json")
        self.set_design_mode(self._design_mode_active)
        if self.station_controller is not None:
            self._wire_station_controller(self.station_controller)
        self._refresh_station_labels(None, ())
        self._sync_capabilities()
        self._refresh_statusbar()

    @staticmethod
    def _layout_dir() -> Path:
        return Path(__file__).resolve().parents[3] / "config" / "canvas_layouts"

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
        if hasattr(ctrl, "stopped"):
            ctrl.stopped.connect(self._on_station_stopped)

    def _build_ui(self) -> None:
        root = QWidget(self)
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)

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

        for w in (self.lbl_station_devices,):
            ev_bar.addWidget(w)
        ev_bar.addWidget(self.lbl_station_readback, 1)
        ev_bar.addWidget(self.lbl_detector_status)
        ev_bar.addWidget(self.lbl_interlock)
        ev_bar.addWidget(self.chk_power_hold)
        ev_bar.addWidget(self.lbl_status)
        outer.addWidget(topbar)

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
        btn_exit = QPushButton("▶ 退出设计模式")
        btn_exit.setStyleSheet("background:#16a34a; color:#fff; border-color:#15803d; font-weight:700;")
        btn_save.clicked.connect(self._save_layout_dialog)
        btn_load.clicked.connect(self._load_layout_dialog)
        btn_script.clicked.connect(self._open_standalone_script)
        btn_exit.clicked.connect(lambda: self.set_design_mode(False))
        dt_lay.addWidget(lbl_studio)
        for w in (btn_save, btn_load, btn_script):
            dt_lay.addWidget(w)
        dt_lay.addStretch(1)
        dt_lay.addWidget(btn_exit)
        outer.addWidget(self.design_toolbar)

        body = QHBoxLayout()
        body.setSpacing(8)
        outer.addLayout(body, 1)

        self.toolbox = QGroupBox("控件箱 (点击添加)")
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

        self.prop_box = PropertyInspector(self.command_registry, on_edit_script=self._edit_selected_script, parent=self)
        self.prop_box.item_changed.connect(lambda _it: self._sync_capabilities())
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
        self.act_design_mode.setEnabled(self._trusted_role == "rd_debug")
        self.act_design_mode.toggled.connect(self.set_design_mode)
        m_eng.addSeparator()
        self.act_add_page = m_eng.addAction("新增分页...", lambda: self.add_canvas_page(f"新分页 {len(self._pages) + 1}"))
        self.act_rename_page = m_eng.addAction("重命名当前页...", lambda: self.rename_current_page())
        self.act_del_page = m_eng.addAction("删除当前页", self.remove_current_page)
        m_eng.addSeparator()
        self.act_script_window = m_eng.addAction("打开独立脚本窗口...", self._open_standalone_script)
        self.act_script_window.setEnabled(self._trusted_role == "rd_debug")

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
        self.sb_page.setText(f"方案: {self._layout_id} ({self._trusted_role}) · 当前页: {page_title} ({len(self._pages)} 页)")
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

    def add_canvas_page(self, title: str, widgets: list[dict[str, Any]] | None = None, page_id: str | None = None) -> DesignCanvas:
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
        self._dirty_sources_by_canvas.clear()
        self._dirty_plot1d_canvases.clear()
        for idx, page in enumerate(pages):
            title = str(page.get("title") or f"页 {idx + 1}")
            pid = str(page.get("id") or f"page_{idx + 1}")
            self.add_canvas_page(title, page.get("widgets") or [], page_id=pid)
        if self.tab_widget.count() > 0:
            self.tab_widget.setCurrentIndex(0)
        self.tab_widget.blockSignals(False)
        self._on_tab_changed(self.tab_widget.currentIndex())
        self._sync_capabilities()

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
        self._dirty_sources_by_canvas.pop(id(page["canvas"]), None)
        self._dirty_plot1d_canvases.discard(id(page["canvas"]))
        self.tab_widget.removeTab(idx)
        page["scroll"].deleteLater()
        self._refresh_statusbar()
        return True

    def _on_tab_changed(self, _index: int) -> None:
        if self._pages:
            active = self.canvas
            self._on_canvas_selection(active.selected_item)
            if self._pending_images:
                self._flush_pending_image()
            dirty_sources = self._dirty_sources_by_canvas.pop(id(active), set())
            if dirty_sources:
                rendered_any = False
                for it in active.items:
                    if it.spec["kind"] == "plot2d":
                        src = resolve_plot2d_source(it.spec.get("bind"))
                        if src in dirty_sources:
                            _, img = self.data_store.get_image(src)
                            if img is not None:
                                it.update_image(img)
                                rendered_any = True
                if rendered_any:
                    self._rendered_frames += 1
            if id(active) in self._dirty_plot1d_canvases:
                self._dirty_plot1d_canvases.discard(id(active))
                self._render_plot1d_items(active.items, self._last_point_row or {})
        self._refresh_statusbar()

    def set_design_mode(self, enabled: bool) -> None:
        if enabled and self._trusted_role != "rd_debug":
            if hasattr(self, "act_design_mode"):
                self.act_design_mode.blockSignals(True)
                self.act_design_mode.setChecked(False)
                self.act_design_mode.blockSignals(False)
            self._on_station_failed("permission", "当前启动身份为操作员 (Runner)，禁止进入设计模式")
            return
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
        self._sync_capabilities()

    def load_builtin_profile(self, filename: str) -> None:
        path = self._layout_dir() / filename
        if not path.is_file():
            raise FileNotFoundError(f"未找到内置岗位方案: {filename}")
        self.load_layout_file(path)
        self.append_log(f"[PROFILE] 已加载方案: {filename}")

    def _connect_station(self) -> None:
        try:
            ctrl = self._ensure_station_controller()
        except Exception as exc:
            self._on_station_failed("connect", str(exc))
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
        self._sync_capabilities()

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
        if op == "set_power_output" and isinstance(res, dict) and ("output_enabled" in res or "measured_v" in res or "measured_a" in res):
            out_flag = res.get("output_enabled")
            out_txt = "ON" if out_flag is True else ("OFF" if out_flag is False else "?")
            v, a = res.get("measured_v"), res.get("measured_a")
            self.append_log(f"[STATION OK] {op} -> {out_txt} {'--' if v is None else f'{float(v):.2f}V'} / {'--' if a is None else f'{float(a):.3f}A'}")
        else:
            self.append_log(f"[STATION OK] {op}")
        self._sync_capabilities()
        if self._closing:
            self._continue_close()

    def _on_station_failed(self, op: str, msg: str) -> None:
        if op.startswith("detector_"):
            self._release_detector_fence()
        self.lbl_interlock.setText(f"联锁拒绝 ({op}): {msg}")
        self.lbl_interlock.setStyleSheet(
            "padding:3px 9px; border-radius:4px; font-weight:700; "
            "background:#fee2e2; color:#991b1b; border:1px solid #ef4444;"
        )
        self.append_log(f"[STATION REJECT] {op}: {msg}")
        self._sync_capabilities()
        if self._closing:
            self._continue_close()

    def _on_station_stopped(self) -> None:
        self._station_stopped = True
        if self._closing:
            self._continue_close()

    def _sync_capabilities(self) -> None:
        state = self._last_station_state
        pwr_ready = bool(getattr(state, "detector_power_ready", False)) if state is not None else False
        capture_cfg = getattr(self.station_config, "capture", None) if self.station_config is not None else None
        backend = str(getattr(capture_cfg, "backend", "") or "").lower()
        need_live_power = (
            self.station_config is not None
            and getattr(self.station_config, "power", None) is not None
            and backend == "fx3"
        )
        if self._closing:
            cap_ok, cap_reason = False, "窗口正在关闭"
        elif self.capture_controller is None:
            cap_ok, cap_reason = False, "请先开启实时预览"
        elif self._capture_batch_active:
            cap_ok, cap_reason = False, "正式采集正在进行中"
        elif self._detector_fenced:
            cap_ok, cap_reason = False, "探测器写入保护中"
        elif not self._capture_ready:
            cap_ok, cap_reason = False, "等待 FX3 连续新帧就绪"
        elif need_live_power and not pwr_ready:
            cap_ok, cap_reason = False, "探测器供电证据未就绪"
        else:
            cap_ok, cap_reason = True, ""
        self.data_store.publish_state("capability.capture.acquire.available", cap_ok)
        self.data_store.publish_state("capability.capture.acquire.available.reason", cap_reason)

        for it in self.all_items():
            if it.spec["kind"] != "button" or not isinstance(it.inner_widget, QPushButton):
                continue
            cmd_id = str((it.spec.get("bind") or {}).get("command") or "")
            if not cmd_id:
                continue
            try:
                spec = self.command_registry.get(cmd_id)
            except Exception:
                continue
            if self._closing:
                it.inner_widget.setEnabled(False)
                it.inner_widget.setToolTip("窗口正在关闭")
                continue
            if spec.role_scope == "rd_debug" and self._trusted_role != "rd_debug":
                it.inner_widget.setEnabled(self._design_mode_active)
                it.inner_widget.setToolTip("" if self._design_mode_active else "当前角色无权执行研发调试命令")
                continue
            if spec.capability_key:
                avail = self.data_store.get_state(spec.capability_key, None) is True
                reason = str(self.data_store.get_state(f"{spec.capability_key}.reason", "") or "")
                it.inner_widget.setEnabled(avail or self._design_mode_active)
                it.inner_widget.setToolTip("" if avail else reason)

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
            self.lbl_station_devices.setStyleSheet("padding:3px 9px; border-radius:4px; font-weight:700; background:#f1f5f9; color:#334155; border:1px solid #cbd5e1;")
        else:
            dev_names = ", ".join(self.station_config.devices.keys())
            if state is None:
                self.lbl_station_devices.setText(f"工位 [{self.station_config.station_id}] ({dev_names}): 未连接")
                self.lbl_station_devices.setStyleSheet("padding:3px 9px; border-radius:4px; font-weight:700; background:#f1f5f9; color:#334155; border:1px solid #cbd5e1;")
            else:
                conn = ", ".join(sorted(state.connected)) or "无"
                self.lbl_station_devices.setText(f"工位 [{self.station_config.station_id}] 已连: {conn} ({'轮询中' if state.polling else '未轮询'})")
                bg, fg, bd = ("#dbeafe", "#1e40af", "#93c5fd") if state.connected else ("#f1f5f9", "#334155", "#cbd5e1")
                self.lbl_station_devices.setStyleSheet(f"padding:3px 9px; border-radius:4px; font-weight:700; background:{bg}; color:{fg}; border:1px solid {bd};")

        det_state = getattr(state, "detector_state", "closed") if state is not None else "closed"
        pwr_ready = bool(getattr(state, "detector_power_ready", False)) if state is not None else False
        boot_ms = getattr(state, "detector_boot_remaining_ms", None) if state is not None else None
        det_settings = dict(getattr(state, "detector_settings", {}) or {}) if state is not None else {}
        pwr_txt = "供电就绪" if pwr_ready else (f"启动等待 {boot_ms}ms" if boot_ms is not None else "供电未就绪")
        ack_txt = ", ".join(f"{k}={v}" for k, v in det_settings.items())
        ack_part = f" | ACK设定(非物理读回): {ack_txt}" if ack_txt else ""
        self.lbl_detector_status.setText(f"探测器: {det_state} · {pwr_txt}{ack_part} | {self._refresh_capture_status()}")
        if hasattr(self, "sb_ack"):
            self.sb_ack.setText(f"ACK(非物理读回): {ack_txt or '--'}")

        if not samples:
            self.lbl_station_readback.setText("读回: --")
            self.lbl_station_readback.setStyleSheet("padding:3px 9px; border-radius:4px; font-weight:700; background:#f1f5f9; color:#334155; border:1px solid #cbd5e1;")
            return
        parts, any_on, any_bad = [], False, False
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
                any_on = any_on or (out_flag is True)
                out_txt = "ON" if out_flag is True else ("OFF" if out_flag is False else "?")
                v, a = vals.get("measured_v"), vals.get("measured_a")
                parts.append(f"{s.device_id}[{out_txt}]: {'--' if v is None else f'{float(v):.2f}V'}/{'--' if a is None else f'{float(a):.3f}A'} (age {age_txt})")
            elif vals:
                parts.append(f"{s.device_id}: {', '.join(f'{k}={val}' for k, val in vals.items())} (age {age_txt})")
        self.lbl_station_readback.setText(" | ".join(parts) if parts else "读回: --")
        rb_bg, rb_fg, rb_bd = ("#fee2e2", "#991b1b", "#ef4444") if any_bad else (("#dcfce7", "#166534", "#4ade80") if any_on else ("#f1f5f9", "#334155", "#cbd5e1"))
        self.lbl_station_readback.setStyleSheet(f"padding:3px 9px; border-radius:4px; font-weight:700; background:{rb_bg}; color:{rb_fg}; border:1px solid {rb_bd};")

    def _confirm_power_off(self, role_name: str) -> bool:
        hold_note = "（当前“保电锁”已勾选）" if self.chk_power_hold.isChecked() else ""
        reply = QMessageBox.question(
            self,
            "确认直接断电",
            f"确认要直接关闭 {role_name} 电源输出吗？{hold_note}\n底层 PowerInterlock 仍会校验安全顺序。",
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
        self._ensure_station_controller().submit("set_power_output", role.device_id, role.channel, enabled)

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
        if ctrl.submit(operation, *args) is False:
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
        cap.previewed.connect(lambda img: self.update_image(img, source_id="capture.latest_raw"))
        cap.completed.connect(self._on_capture_completed)
        cap.failed.connect(self._on_capture_failed)
        cap.stopped.connect(self._on_capture_stopped)
        self.append_log(f"[CAPTURE] 正在打开采集源 ({self.station_config.capture.backend}: {self.station_config.capture.name})...")
        self._refresh_station_labels(self._last_station_state, ())
        self._sync_capabilities()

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
        if not self.capture_controller.acquire(destination, {"source": "clean_canvas", "detector_settings": det_settings}):
            self.station_controller.set_capture_active(False)
            self._on_capture_failed("record", "CaptureController 拒绝开始正式采集")
            return
        self._capture_batch_active = True
        self.append_log(f"[CAPTURE] 开始正式采批 -> {destination}")
        self._refresh_station_labels(self._last_station_state, ())
        self._sync_capabilities()

    def _on_capture_ready(self, ready: bool) -> None:
        self._capture_ready = bool(ready)
        self.lbl_detector_status.setText(self.lbl_detector_status.text().rsplit("|", 1)[0].rstrip() + f" | {self._refresh_capture_status()}")
        self._sync_capabilities()

    def _on_capture_completed(self, path: Any, batch: Any) -> None:
        self._capture_batch_active = False
        if self.station_controller is not None:
            self.station_controller.set_capture_active(False)
        pixels = getattr(batch, "pixels", None)
        if pixels is not None and len(pixels) > 0:
            self.update_image(pixels[-1], source_id="capture.latest_raw")
            mean_dn = round(float(np.mean(pixels)), 2)
            self.append_point({"mean_dn": mean_dn, "name": "Mean DN", "value": mean_dn})
        self.lbl_interlock.setText("联锁: 正式采批完成")
        self.lbl_interlock.setStyleSheet("padding:3px 9px; border-radius:4px; font-weight:700; background:#dcfce7; color:#166534; border:1px solid #86efac;")
        self.append_log(f"[CAPTURE OK] 正式批次已归档: {path}")
        self._sync_capabilities()

    def _on_capture_failed(self, op: str, msg: str) -> None:
        if op in ("record", "cancel") and self._capture_batch_active:
            self._capture_batch_active = False
            if self.station_controller is not None:
                self.station_controller.set_capture_active(False)
        self.lbl_interlock.setText(f"采集拒绝 ({op}): {msg}")
        self.lbl_interlock.setStyleSheet("padding:3px 9px; border-radius:4px; font-weight:700; background:#fee2e2; color:#991b1b; border:1px solid #ef4444;")
        self.append_log(f"[CAPTURE REJECT] {op}: {msg}")
        self._sync_capabilities()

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
            self.lbl_interlock.setStyleSheet("padding:3px 9px; border-radius:4px; font-weight:700; background:#fee2e2; color:#991b1b; border:1px solid #ef4444;")
            self.append_log("[CAPTURE WARN] 采集源释放未确认，保持工位锁定直至进程退出。")
        self._refresh_station_labels(self._last_station_state, ())
        self._sync_capabilities()
        if self._closing:
            self._continue_close()

    def _add_widget(self, kind: str, title: str, w: int, h: int) -> None:
        idx = self._next_id
        self._next_id += 1
        if kind == "button":
            bind: dict[str, Any] = {"command": "python.script", "args": {"code": ""}}
        elif kind == "kpi":
            bind = {"source": "analysis.mean_dn"}
        elif kind == "plot2d":
            bind = {"source": "capture.latest_raw"}
        else:
            bind = {}
        self.canvas.add_item({"id": f"{kind}_{idx}", "kind": kind, "title": title, "x": 30 + (idx % 5) * 20, "y": 30 + (idx % 5) * 20, "w": w, "h": h, "bind": bind})
        self._sync_capabilities()

    def _on_canvas_selection(self, item: CanvasItem | None) -> None:
        self.prop_box.set_item(item)

    def _on_canvas_geometry(self, item: CanvasItem) -> None:
        self.prop_box.sync_geometry(item)

    def _open_standalone_script(self) -> None:
        if self._trusted_role != "rd_debug":
            self._on_station_failed("permission", "操作员模式禁止打开脚本窗口")
            return
        ScriptEditorDialog(shared_vars=self.shared_vars, shared_history=self.shared_history, on_point=self.append_point, on_log=self.append_log, parent=self).exec()

    def _edit_selected_script(self) -> None:
        item = self.canvas.selected_item
        if item is None:
            return
        bind = item.spec.setdefault("bind", {})
        args = dict(bind.get("args") or {})
        dlg = ScriptEditorDialog(initial_code=str(args.get("code", "")), shared_vars=self.shared_vars, shared_history=self.shared_history, on_point=self.append_point, on_log=self.append_log, parent=self)
        if dlg.exec():
            item.spec["bind"] = {"command": "python.script", "args": {"code": dlg.code()}}
            self._on_canvas_selection(item)

    def _register_builtin_commands(self) -> None:
        reg = self.command_registry
        reg.register(CommandSpec("station.connect_all", "连接工位并轮询"), lambda _a: self._connect_station())
        reg.register(CommandSpec("station.disconnect_all", "断开工位（保电）"), lambda _a: self._disconnect_station())
        reg.register(
            CommandSpec("power.enable", "电源角色开关", params=(ParamSpec("role", "str", default="detector", choices=("cooler", "detector")), ParamSpec("enabled", "bool", default=True))),
            lambda a: self._dispatch_power_role(str(a["role"]), bool(a["enabled"])),
        )
        reg.register(
            CommandSpec("power.custom", "自定义电源动作", params=(ParamSpec("role", "str", default="detector", choices=("cooler", "detector")), ParamSpec("enabled", "bool", default=True)), role_scope="rd_debug"),
            lambda a: self._dispatch_power_role(str(a["role"]), bool(a["enabled"])),
        )
        reg.register(CommandSpec("detector.open", "打开探测器"), lambda _a: self._dispatch_detector_action("detector_open"))
        reg.register(CommandSpec("detector.initialize", "初始化探测器"), lambda _a: self._dispatch_detector_action("detector_initialize"))
        reg.register(CommandSpec("detector.close", "关闭探测器"), lambda _a: self._dispatch_detector_action("detector_close"))
        reg.register(
            CommandSpec("detector.set_timing", "设置积分时间与帧频", params=(ParamSpec("integration_us", "int", default=1000, unit="us"), ParamSpec("frame_hz", "int", default=50, unit="Hz"), ParamSpec("empty_us", "int", default=200, unit="us"))),
            lambda a: self._dispatch_detector_action("detector_set_tint", a["integration_us"], a["frame_hz"], a["empty_us"]),
        )
        reg.register(CommandSpec("detector.set_gpol", "设置 GPOL", params=(ParamSpec("gpol_v", "float", default=3.0, unit="V"),)), lambda a: self._dispatch_detector_action("detector_set_gpol", a["gpol_v"]))
        reg.register(CommandSpec("detector.set_phase", "设置 Phase", params=(ParamSpec("phase_ns", "float", default=0.0, unit="ns"),)), lambda a: self._dispatch_detector_action("detector_set_phase", a["phase_ns"]))
        reg.register(CommandSpec("capture.start_preview", "开启实时预览"), lambda _a: self._start_capture_preview())
        reg.register(CommandSpec("capture.stop_preview", "关闭实时预览"), lambda _a: self._stop_capture_preview())
        reg.register(CommandSpec("capture.acquire", "正式采一批", capability_key="capability.capture.acquire.available"), lambda _a: self._acquire_capture_batch())
        reg.register(CommandSpec("serial.cmd", "串口测试命令", params=(ParamSpec("serial_cmd", "str", default=""),), role_scope="rd_debug"), lambda a: self.append_log(f"[串口 TX] {a.get('serial_cmd', '')} -> [ACK≠物理证据]"))
        reg.register(CommandSpec("python.script", "执行 Python 脚本", params=(ParamSpec("code", "str", default=""),), role_scope="rd_debug"), self._run_python_script_cmd)
        reg.register(CommandSpec("runner.stop", "停止当前任务"), lambda _a: self._stop_active_tasks())
        reg.register(CommandSpec("step.run", "执行注册步骤", params=(ParamSpec("step_id", "str", default="hm615_drift_replay"),)), self._run_registered_step_cmd)

    def _run_python_script_cmd(self, args: dict[str, Any]) -> None:
        step = PythonScriptStep()
        self._start_worker(step, {"code": str(args.get("code") or step.default_params["code"])})

    def _run_registered_step_cmd(self, args: dict[str, Any]) -> None:
        step_id = str(args.get("step_id") or "hm615_drift_replay")
        if step_id == "python_script" and self._trusted_role != "rd_debug":
            raise PermissionError("python_script requires rd_debug role")
        step = self.registry.get(step_id)
        self._start_worker(step, dict(step.default_params))

    def _stop_active_tasks(self) -> None:
        if self._worker is not None:
            self._worker.request_stop()
            self.append_log("已发送步骤停止请求...")
        if self.capture_controller is not None:
            if self._capture_batch_active:
                self.capture_controller.cancel()
                self.append_log("已发送采批取消请求...")
            else:
                self._stop_capture_preview()

    def _on_canvas_action(self, item: CanvasItem) -> None:
        bind = item.spec.get("bind") or {}
        try:
            cmd_id, args = resolve_command_binding(bind)
            self.command_registry.execute(cmd_id, args, role=self._trusted_role, state_provider=self.data_store.get_state)
        except PermissionError as exc:
            self._on_station_failed("permission", str(exc))
        except Exception as exc:
            self._on_station_failed("command", str(exc))

    def _start_worker(self, step: TestStep, params: dict[str, Any]) -> None:
        if self._thread is not None:
            self.append_log("已有任务正在运行，请先停止。")
            return
        self.data_store.clear_run_data(run_id=step.step_id)
        self._event_ordinal = 0
        self._last_point_row = None
        for it in self.all_items():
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
        for source_id, frame in self._worker.take_images().items():
            self.update_image(frame, source_id=source_id)

    def _on_finished(self, status: str) -> None:
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(5000)
            if not self._thread.isRunning():
                self._thread = None
                self._worker = None
        col = "#16a34a" if status == "COMPLETED" else ("#d97706" if status == "CANCELLED" else "#dc2626")
        self.lbl_status.setText(f"● {status}")
        self.lbl_status.setStyleSheet(f"font-weight:700; color:{col};")
        if self._closing:
            self._continue_close()

    def append_log(self, msg: str) -> None:
        for it in self.all_items():
            if it.spec["kind"] == "log" and hasattr(it, "log_box"):
                it.log_box.appendPlainText(msg)

    def update_image(self, img: np.ndarray, source_id: str = "capture.latest_raw") -> None:
        arr = np.asarray(img)
        self.data_store.publish_image(source_id, arr)
        if source_id in self._pending_images:
            self._coalesced_frames += 1
        self._pending_images[source_id] = arr
        if not self._frame_timer.isActive():
            self._flush_pending_image()
            self._frame_timer.start()
        else:
            self._refresh_statusbar()

    def _flush_pending_image(self) -> None:
        if not self._pending_images:
            return
        batch = dict(self._pending_images)
        self._pending_images.clear()
        active = self.canvas
        rendered_any = False
        for source_id, img in batch.items():
            for c in self.all_canvases():
                if c is active:
                    dirty_set = self._dirty_sources_by_canvas.get(id(c))
                    if dirty_set is not None:
                        dirty_set.discard(source_id)
                    for it in c.items:
                        if it.spec["kind"] == "plot2d" and resolve_plot2d_source(it.spec.get("bind")) == source_id:
                            it.update_image(img)
                            rendered_any = True
                else:
                    matched = False
                    for it in c.items:
                        if it.spec["kind"] == "plot2d" and resolve_plot2d_source(it.spec.get("bind")) == source_id:
                            it._last_image = img
                            matched = True
                    if matched:
                        self._dirty_sources_by_canvas.setdefault(id(c), set()).add(source_id)
        if rendered_any:
            self._rendered_frames += 1
        self._refresh_statusbar()

    def _render_plot1d_items(self, items: list[CanvasItem], row: dict[str, Any]) -> None:
        for it in items:
            if it.spec["kind"] != "plot1d" or not hasattr(it, "plot1d"):
                continue
            bind = it.spec.get("bind") or {}
            px_key, series_specs = resolve_plot1d_binding(bind)
            plotted_y: set[str] = set()
            for s in series_specs:
                xs, ys = self.data_store.get_series(px_key, s["y"])
                if xs:
                    it.plot1d.addCurve(xs, ys, legend=s.get("label") or s["y"])
                    plotted_y.add(s["y"])
            if "value" in row and not bind.get("series"):
                metric_name = str(row.get("source") or row.get("name") or "Metric")
                if metric_name not in plotted_y:
                    xs, ys = self.data_store.get_series(px_key, metric_name)
                    if xs:
                        it.plot1d.addCurve(xs, ys, legend=metric_name)

    def append_point(self, row: dict[str, Any]) -> None:
        self._event_ordinal += 1
        self._last_point_row = dict(row)
        x_ord = float(row.get("ordinal", self._event_ordinal))
        y_map: dict[str, float] = {}
        for src_id, row_key in (("analysis.mean_dn", "mean_dn"), ("analysis.noise3d.total", "noise3d_total"), ("analysis.noise3d.temporal", "noise3d_t"), ("analysis.temporal_noise_dn", "temporal_noise_dn")):
            if row_key in row:
                y_map[src_id] = float(row[row_key])
                self.data_store.publish_scalar(src_id, row[row_key])
        if "value" in row:
            metric_name = str(row.get("source") or row.get("name") or "Metric")
            y_map[metric_name] = float(row["value"])
            self.data_store.publish_scalar(metric_name, row["value"])
        if y_map:
            self.data_store.append_event("run.ordinal", x_ord, y_map)
            if "elapsed_s" in row:
                self.data_store.append_event("run.elapsed_s", float(row["elapsed_s"]), y_map)

        active = self.canvas
        for c in self.all_canvases():
            for it in c.items:
                bind = it.spec.get("bind") or {}
                if it.spec["kind"] == "kpi" and hasattr(it, "kpi_val") and bind:
                    try:
                        src = resolve_kpi_source(bind)
                    except Exception:
                        continue
                    val = self.data_store.get_scalar(src)
                    if val is not None:
                        it.kpi_val.setText(str(val))
            if c is active:
                self._render_plot1d_items(c.items, row)
            elif any(it.spec["kind"] == "plot1d" for it in c.items):
                self._dirty_plot1d_canvases.add(id(c))

    def load_layout_file(self, path: Path | str) -> None:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        validate_layout_schema(data, self.command_registry)
        if isinstance(data, dict) and "pages" in data:
            self.load_pages(data["pages"], layout_id=str(data.get("layout_id", "custom")))
        elif isinstance(data, dict) and "widgets" in data:
            self.load_pages([{"id": "main", "title": str(data.get("layout_id", "主画布")), "widgets": data["widgets"]}], layout_id=str(data.get("layout_id", "custom")))
        elif isinstance(data, list):
            self.load_pages([{"id": "main", "title": "主画布", "widgets": data}], layout_id="custom")

    def save_layout_file(self, path: Path | str) -> None:
        payload = {
            "schema_version": 2,
            "layout_id": self._layout_id,
            "role": self._trusted_role,
            "pages": [{"id": p["id"], "title": p["title"], "widgets": p["canvas"].export_layout()} for p in self._pages],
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

    def _continue_close(self) -> None:
        if not self._closing or self._close_confirmed:
            return
        if self._thread is not None and self._thread.isRunning():
            return
        if self._detector_fenced:
            return
        if self.capture_controller is not None:
            self.capture_controller.close()
            return
        if self._owns_controller and self.station_controller is not None and not self._station_stopped:
            if self._capture_release_unknown:
                self.append_log("[CLOSE] 采集释放未确认，保留工位互斥锁定并退出窗口")
            elif hasattr(self.station_controller, "stopped"):
                self.station_controller.close()
                return
            else:
                self.station_controller.close()
        self._close_confirmed = True
        self.close()

    def closeEvent(self, event) -> None:
        if self._close_confirmed:
            super().closeEvent(event)
            return
        self._frame_timer.stop()
        if self._worker is not None:
            self._worker.request_stop()
        worker_running = self._thread is not None and self._thread.isRunning()
        cap_active = self.capture_controller is not None
        station_active = (
            self._owns_controller
            and self.station_controller is not None
            and not self._station_stopped
            and not self._capture_release_unknown
            and hasattr(self.station_controller, "stopped")
        )
        if worker_running or cap_active or station_active or self._detector_fenced:
            self._closing = True
            self._sync_capabilities()
            event.ignore()
            self._continue_close()
            return
        if self._owns_controller and self.station_controller is not None and not self._capture_release_unknown:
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
