"""L3.5 thin PySide6 shell: preview/metrics, manual controls, purpose entry and manual review.

The GUI holds **no** hardware state machine; it only renders :class:`station_core.Station` and
submits work to a single background worker (one capture owner thread at a time).  It also wires the
L4 second-class production-test purposes (``purposes/``) and the operator manual-review write-back
(:func:`purposes.common.record_manual_review`) for ``p01`` / ``p02`` visual & RMS verdicts.

Head-less smoke test: ``QT_QPA_PLATFORM=offscreen python gui.py --smoke``.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import inspect
import json
from pathlib import Path
import sys
import threading

import numpy as np
from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from bench import STEPS
from config_loader import load_station
from purposes import PURPOSE_IDS, PURPOSES
from station_core import DEFAULT_STATION, Station
from purposes import common as purpose_common
from purposes import purpose_module, run_all_purposes


def _accepts(handler, name):
    """True when ``handler`` accepts the keyword ``name`` (explicitly or via ``**kwargs``)."""
    try:
        parameters = inspect.signature(handler).parameters
    except (TypeError, ValueError):  # pragma: no cover - signatures are static for our runners
        return False
    return name in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())


def real_bench_target(target):
    """``live`` and ``hil`` both drive the real bench (power/serial/FX3)."""
    return str(target) in ("live", "hil")


def latest_summary_path(artifacts, state_file=None):
    """``summary.json`` to open for a purpose root (F04: the state commit is the publication fact).

    With ``state_file`` the attempt comes from the committed ``published.<purpose>`` index, so GUI and
    business readers cannot disagree with the published state.  A legacy domain (no commit index)
    still resolves through ``latest.json``; an attempt dir always resolves to its own summary.
    """
    if not artifacts:
        return None
    path = Path(str(artifacts))
    if path.name.startswith("attempt_") and path.parent.name == "attempts":
        return path / "summary.json"
    return purpose_common.latest_summary_path(path, state_path=state_file)


def build_purpose_argv(purpose_ids, *, target="sim-fpa", out_dir="runs/purposes",
                       state_file=None, frames=0, fast=False, skip=False, profile="FPA",
                       dut_id=None):
    """Return ``(kind, argv)``: ``kind`` is ``"purpose"`` for one id and ``"suite"`` for many."""
    ids = [str(pid) for pid in purpose_ids]
    if not ids:
        raise ValueError("至少选择一个测试目的")
    base = ["--target", str(target), "--profile", str(profile), "--out-dir", str(out_dir),
            "--frames", str(int(frames))]
    if dut_id:
        # APP-D2: the identity registered for THIS run travels with the invocation.
        base += ["--dut-id", str(dut_id)]
    if state_file:
        base += ["--state-file", str(state_file)]
    if fast:
        base.append("--fast")
    if skip:
        base.append("--skip")
    if len(ids) == 1:
        return "purpose", base
    base += ["--only", ",".join(pid.lstrip("p") for pid in ids)]
    return "suite", base


def purpose_runner(purpose_ids, *, target="sim-fpa", out_dir="runs/purposes", state_file=None,
                   frames=0, fast=False, skip=False, profile="FPA", dut_id=None, log=None,
                   cancel_event=None, station=None):
    """Execute purposes against a purpose-scoped ``Station``.

    ``station`` (the GUI's authoritative session for ``--station``/``--system``) is published via
    ``station_scope`` so every ``p01..p13`` module reuses it — including its handoff ledger,
    ownership epochs, isolation state, ``write_uncertain`` flag and Hub leases — and never closes
    it.  ``cancel_event`` is honoured between purposes and inside the cancellable waits: a cancelled
    suite still runs every strict safe power-off.
    """
    kind, argv = build_purpose_argv(purpose_ids, target=target, dut_id=dut_id,
                                    out_dir=out_dir, state_file=state_file,
                                    frames=frames, fast=fast, skip=skip, profile=profile)
    with purpose_common.cancel_scope(cancel_event), purpose_common.station_scope(station):
        if kind == "suite":
            return run_all_purposes.main(argv, cancel_event=cancel_event, station=station)
        summary = purpose_module(str(purpose_ids[0])).main(argv)
    if log is not None:
        log(f"[{purpose_ids[0]}] {summary.get('status')} -> {summary.get('_artifacts_dir')}")
    return {"purposes": [{"purpose_id": purpose_ids[0], "status": summary.get("status"),
                          "artifacts": summary.get("_artifacts_dir")}],
            "status": summary.get("status")}


class TrendPlot(W.QWidget):
    """Minimal attempt trend curve (mean DN / temporal noise) without extra Qt modules."""

    MAX_POINTS = 40

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(110)
        self.setToolTip("最近采集批次的均值与时域噪声趋势")
        self.series = []

    def add_point(self, mean_dn, temporal_noise_dn):
        self.series.append({"mean_dn": float(mean_dn), "temporal_noise_dn": float(temporal_noise_dn)})
        del self.series[:-self.MAX_POINTS]
        self.update()

    def _polyline(self, painter, values, rect, colour):
        if len(values) < 2:
            return
        low, high = min(values), max(values)
        span = high - low if high > low else 1.0
        left, top, width, height = rect
        step = width / (len(values) - 1)
        points = [C.QPointF(left + index * step, top + height - (value - low) / span * height)
                  for index, value in enumerate(values)]
        painter.setPen(G.QPen(colour, 1.6))
        painter.drawPolyline(points)

    def paintEvent(self, _event):
        painter = G.QPainter(self)
        painter.fillRect(self.rect(), G.QColor("#f8fbff"))
        painter.setPen(G.QPen(G.QColor("#bcc8d4"), 1))
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))
        painter.setPen(G.QPen(G.QColor("#182638"), 1))
        painter.drawText(6, 14, f"趋势：{len(self.series)} 批次（- 均值 DN / - 时域噪声 DN）")
        box = (8.0, 20.0, max(1.0, self.width() - 16.0), max(1.0, self.height() - 28.0))
        self._polyline(painter, [item["mean_dn"] for item in self.series], box,
                       G.QColor("#1f77b4"))
        self._polyline(painter, [item["temporal_noise_dn"] for item in self.series], box,
                       G.QColor("#d62728"))
        if not self.series:
            painter.setPen(G.QPen(G.QColor("#596a7c"), 1))
            painter.drawText(self.rect().adjusted(0, 0, 0, 0), C.Qt.AlignmentFlag.AlignCenter, "未采集")
        painter.end()


class Window(W.QMainWindow):
    logged = C.Signal(str)

    def __init__(self, config):
        super().__init__()
        self.setWindowTitle("红外探测器工位")
        self.resize(1280, 790)
        self.config = config
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.station = Station(config, self.logged.emit)
        self.future = None
        self.preview_job = False
        self.closing = False
        # Bound strictly to the currently submitted purpose job (never to a queued/deferred one):
        # the operator cancel button and closeEvent signal it and every purpose stops at the next
        # cancellable wait.
        self._purpose_cancel_event = None
        # Reserved submission while an in-flight preview drains: tick() starts it synchronously the
        # instant the preview finishes, so no other job can jump the queue in a timer gap.
        self._queued_action = None
        self.poll = C.QTimer(self, interval=30)
        self.poll.timeout.connect(self.tick)
        self.poll.start()

        root = W.QWidget()
        self.setCentralWidget(root)
        outer = W.QVBoxLayout(root)
        header = W.QLabel("红外探测器工位")
        header.setObjectName("header")
        outer.addWidget(header)
        roles = self.station.config["roles"]
        devices = self.station.config["devices"]
        bb_text = "黑体已配置" if "blackbody" in roles else "黑体未安装"
        det_id = (roles.get("detector") or {}).get("device")
        det_conn = devices[det_id]["connection"] if det_id is not None and det_id in devices else {}
        det_label = det_conn.get("port") or det_conn.get("host") or ("人工/未绑定" if "detector" in roles else "")
        state = W.QLabel(f"{det_label}  ·  {config['camera']}  ·  {bb_text}")
        outer.addWidget(state)
        columns = W.QHBoxLayout()
        outer.addLayout(columns, 1)

        self.controls = []
        self.power_buttons = {}
        equipment = W.QGroupBox("设备状态")
        left = W.QVBoxLayout(equipment)
        self.power_labels = {}
        role_items = [(role, cfg.get("label") or role) for role, cfg in self.station.power_roles().items()]
        for key, name in (*role_items, ("dmm", "DMM6500 · 二极管电压")):
            mode = self.station._role_mode(key)
            suffix = "" if mode == "managed" else f" [{mode}]"
            left.addWidget(W.QLabel(f"{name}{suffix}"))
            label = W.QLabel("人工控制" if mode == "manual" and key != "dmm" and roles.get(key, {}).get("device") is None else "待读取")
            label.setWordWrap(True)
            label.setMaximumWidth(245)
            self.power_labels[key] = label
            left.addWidget(label)
            if key != "dmm":
                pair = W.QHBoxLayout()
                unbound_manual = (mode == "manual" and roles.get(key, {}).get("device") is None)
                on_btn = self.button(pair, "开启输出", lambda key=key: self.toggle(key, True))
                off_btn = self.button(pair, "确认已断电" if unbound_manual else "关闭输出",
                                      lambda key=key: self.toggle(key, False))
                self.power_buttons[key] = (on_btn, off_btn)
                left.addLayout(pair)
        self.button(left, "刷新设备读数", lambda: self.submit(self.station.telemetry, self.show_equipment))
        left.addStretch()
        columns.addWidget(equipment)

        center = W.QGroupBox("FX3 图像")
        middle = W.QVBoxLayout(center)
        self.image = W.QLabel("等待新图像", alignment=C.Qt.AlignmentFlag.AlignCenter)
        self.image.setObjectName("image")
        self.image.setMinimumSize(470, 340)
        self.image.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Expanding)
        middle.addWidget(self.image, 1)
        self.metrics = W.QLabel("未采集")
        middle.addWidget(self.metrics)
        self.trend = TrendPlot()
        middle.addWidget(self.trend)
        self.live = W.QCheckBox("实时预览")
        self.live.setEnabled(not config.get("raw_source"))
        middle.addWidget(self.live)
        self.button(middle, "采集并保存一批", lambda: self.run([]))
        columns.addWidget(center, 1)

        setup = W.QGroupBox("探测器初始化")
        right = W.QVBoxLayout(setup)
        self.profile = W.QLineEdit(config["profile"])
        self.profile.setMinimumWidth(220)
        right.addWidget(self.profile)
        self.button(right, "选择探测器 JSONC", self.pick_profile)
        self.step_list = W.QListWidget()
        for step in [*config["steps"], *(step for step in STEPS if step not in config["steps"])]:
            item = W.QListWidgetItem(STEPS[step])
            item.setData(C.Qt.ItemDataRole.UserRole, step)
            self.step_list.addItem(item)
        self.step_list.setCurrentRow(0)
        right.addWidget(self.step_list)
        self.values = {}
        form = W.QFormLayout()
        for key, title, minimum, maximum in (
            ("clock_mhz", "时钟 MHz", 2, 320), ("sample", "采样点", 0, 255),
            ("phase_ns", "相位 ns", 0, 1828), ("frame_hz", "帧频 Hz", 1, 1000000),
            ("integration_us", "积分 µs", 1, 1000000), ("empty_us", "空白 µs", 0, 0xFFFFFF),
            ("frames", "批次帧数", 1, 100), ("discard", "过渡弃帧", 0, 1000),
        ):
            field = W.QSpinBox()
            field.setRange(minimum, maximum)
            field.setValue(config["settings"][key])
            self.values[key] = field
            form.addRow(title, field)
        right.addLayout(form)
        self.button(right, "执行选中步骤并取图",
                    lambda: self.run([self.step_list.currentItem().data(C.Qt.ItemDataRole.UserRole)]))
        self.button(right, "按配置初始化并取图", lambda: self.run(config["steps"]))
        columns.addWidget(setup)

        # lower row: L4 purpose entry + operator manual review (keeps the 3-column bench layout intact)
        lower = W.QHBoxLayout()
        outer.addLayout(lower)

        # ---- L4 second-class production-test purpose entry (runs its own purpose-scoped Station)
        purpose_box = W.QGroupBox("二类测试目的")
        purpose_layout = W.QVBoxLayout(purpose_box)
        self.purpose_list = W.QListWidget()
        for purpose_id, _module, title, temperature in PURPOSES:
            item = W.QListWidgetItem(f"{purpose_id} {title} ({temperature:g} °C)")
            item.setData(C.Qt.ItemDataRole.UserRole, purpose_id)
            item.setFlags(item.flags() | C.Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(C.Qt.CheckState.Unchecked)
            self.purpose_list.addItem(item)
        self.purpose_list.setCurrentRow(0)
        self.purpose_list.setMaximumHeight(150)
        purpose_layout.addWidget(self.purpose_list)
        purpose_form = W.QFormLayout()
        self.purpose_target = W.QComboBox()
        self.purpose_target.addItems(["sim-fpa", "live", "hil"])
        self.purpose_target.setToolTip(
            "sim-fpa：全虚拟（合成 RAW）；live：真实台架 + 真实/人工黑体；\n"
            "hil：真实探测器/FX3/电源 + 进程内仿真黑体，整套产物记为 HIL，不计作实机测量。")
        purpose_form.addRow("目标", self.purpose_target)
        self.purpose_dut = W.QLineEdit("")
        self.purpose_dut.setPlaceholderText("本次被测样件序列号（同型号换样件必填）")
        self.purpose_dut.setToolTip(
            "APP-D2：本次运行登记的被测样件身份，优先于旧 state.dut_id；"
            "旧样件的运行点缓存会因身份不符被拒绝。")
        purpose_form.addRow("被测样件", self.purpose_dut)
        self.purpose_out = W.QLineEdit(str(Path("runs/purposes")))
        purpose_form.addRow("输出目录", self.purpose_out)
        self.purpose_state = W.QLineEdit(str(Path("runs/purposes/state.json")))
        purpose_form.addRow("状态文件", self.purpose_state)
        purpose_layout.addLayout(purpose_form)
        self.purpose_runner = purpose_runner
        self.button(purpose_layout, "运行所选目的", self.run_selected_purpose)
        self.button(purpose_layout, "运行全部 13 项套件", self.run_purpose_suite)
        # Its own widget (not in ``self.controls``): enabled ONLY while a purpose job is active.
        self.purpose_cancel = W.QPushButton("取消当前目的")
        self.purpose_cancel.setEnabled(False)
        self.purpose_cancel.clicked.connect(lambda _checked: self.cancel_running_purpose())
        purpose_layout.addWidget(self.purpose_cancel)
        self.purpose_status = W.QLabel("未运行")
        self.purpose_status.setWordWrap(True)
        purpose_layout.addWidget(self.purpose_status)
        lower.addWidget(purpose_box, 1)

        # ---- operator manual review write-back (p01 / p02 visual & RMS verdict)
        review_box = W.QGroupBox("人工判定复核")
        review_layout = W.QVBoxLayout(review_box)
        review_form = W.QFormLayout()
        self.review_summary = W.QLineEdit()
        self.review_summary.setMinimumWidth(220)
        review_form.addRow("summary.json", self.review_summary)
        self.review_decision = W.QComboBox()
        self.review_decision.addItems(list(purpose_common.REVIEW_DECISIONS))
        review_form.addRow("判定", self.review_decision)
        self.review_operator = W.QLineEdit()
        self.review_operator.setPlaceholderText("操作员")
        review_form.addRow("操作员", self.review_operator)
        self.review_note = W.QLineEdit()
        self.review_note.setPlaceholderText("目视/RMS 复核说明（可选）")
        review_form.addRow("说明", self.review_note)
        review_layout.addLayout(review_form)
        self.button(review_layout, "选择 summary.json", self.pick_review_summary)
        self.button(review_layout, "提交人工判定", self.submit_manual_review)
        self.review_status = W.QLabel("未提交")
        self.review_status.setWordWrap(True)
        review_layout.addWidget(self.review_status)
        lower.addWidget(review_box, 1)

        self.history = W.QPlainTextEdit(readOnly=True)
        self.history.document().setMaximumBlockCount(300)
        self.history.setMaximumHeight(135)
        outer.addWidget(self.history)
        self.logged.connect(self.log)
        self._refresh_control_states()

    def _refresh_control_states(self):
        busy = bool(self.future is not None and not self.preview_job)
        enabled = (not self.closing) and (not busy) and (self._queued_action is None)
        power_btn_set = {btn for pair in self.power_buttons.values() for btn in pair}
        for button in self.controls:
            if button not in power_btn_set:
                button.setEnabled(enabled)
        if getattr(self, "purpose_cancel", None) is not None:
            self.purpose_cancel.setEnabled(self._purpose_cancel_event is not None)
        for key, (on_btn, off_btn) in self.power_buttons.items():
            own = self.station.ownership.get(key)
            role_cfg = (self.station.config.get("roles") or {}).get(key) or {}
            # An unbound manual supply has no readback instrument: OFF is an operator attestation.
            unbound_manual = (own is not None and own.mode == "manual" and not own.isolated
                              and role_cfg.get("device") is None)
            can_write = (own.mode == "managed" and own.write_authority and not own.isolated) if own else (
                self.station._role_mode(key) == "managed"
            )
            on_btn.setEnabled(enabled and can_write)
            off_btn.setEnabled((enabled and can_write) or (enabled and unbound_manual))

    def button(self, layout, name, callback):
        button = W.QPushButton(name)
        button.clicked.connect(lambda _checked: callback())
        self.controls.append(button)
        layout.addWidget(button)
        return button

    def pick_profile(self):
        file, _ = W.QFileDialog.getOpenFileName(self, "选择探测器配置", self.profile.text(), "配置 (*.jsonc *.json)")
        if file:
            self.profile.setText(file)

    def log(self, message):
        self.history.appendPlainText(f"{datetime.now():%H:%M:%S}  {message}")

    def submit(self, work, result, preview=False, cancel_event=None):
        if self.future:
            if self.preview_job and not preview:
                # Reserve the single-worker queue: tick() starts this the instant the preview ends.
                self.live.setChecked(False)
                if self._queued_action is None:
                    self._queued_action = lambda: self.submit(
                        work, result, cancel_event=cancel_event)
                    self._refresh_control_states()
            return
        self.future = self.executor.submit(work)
        self.result = result
        self.preview_job = preview
        # Bind the cancel handle to THIS future; tick() clears it when that future completes.
        self._purpose_cancel_event = cancel_event
        self._refresh_control_states()

    def tick(self):
        if self.future and self.future.done():
            future, self.future = self.future, None
            was_preview = self.preview_job
            was_purpose = self._purpose_cancel_event is not None
            self.preview_job = False
            # Pop the reservation before any result callback can submit: zero displacement window.
            queued, self._queued_action = self._queued_action, None
            try:
                self.result(future.result())
            except Exception as error:
                self.log(str(error))
                cleanup_error = getattr(error, "cleanup_error", None)
                # Only a clean cancel (no failed safe-off) may be reported quietly.
                quiet_cancel = (isinstance(error, purpose_common.PurposeCancelledError)
                                and not cleanup_error)
                if was_purpose:
                    self.purpose_status.setText(
                        "已取消" if quiet_cancel else
                        (f"错误（安全断电失败）：{error}" if cleanup_error else f"错误：{error}"))
                if was_preview:
                    self.live.setChecked(False)
                elif cleanup_error:
                    # A failed safe-off must alert EVEN while the operator closes the window.
                    W.QMessageBox.critical(self, "安全断电失败", str(error))
                elif not self.closing and not quiet_cancel:
                    W.QMessageBox.critical(self, "目的执行失败", str(error))
            finally:
                # The handle belongs to the future that just finished; a drain preview never has one.
                self._purpose_cancel_event = None
            self._refresh_control_states()
            if queued is not None:
                if self.closing:
                    queued = None  # closing: drop the reservation without running it
                elif self.future is None:
                    queued()  # start the reserved job synchronously (no timer gap)
                    self._refresh_control_states()
                    return
                else:  # a result callback already submitted work: retry after it finishes
                    self._queued_action = queued
                    self._refresh_control_states()
        if self.closing:
            if self.future is None:
                self.close()
        elif not self.future and self.live.isChecked():
            self.submit(self.station.preview, self.show_image, preview=True)

    def run(self, steps):
        """Confirm the manual detector re-initialisation gate before a full re-init write."""
        if self.future and self.preview_job:
            self.live.setChecked(False)
            C.QTimer.singleShot(40, lambda: self.run(steps) if not self.closing else None)
            return
        ack = False
        if steps and self.station.write_uncertain:
            if set(steps) >= set(self.config.get("steps", [])):
                if W.QMessageBox.question(
                    self, "确认重新初始化", "上次寄存器写入状态未知，确认按配置重新完整初始化？"
                ) != W.QMessageBox.StandardButton.Yes:
                    return
                ack = True
        settings = {key: field.value() for key, field in self.values.items()}
        profile = self.profile.text()
        self.submit(lambda: self.station.run(steps, settings, profile, acknowledge_uncertain=ack), self.show_capture)

    def toggle(self, key, enabled):
        self.live.setChecked(False)
        if self.future and self.preview_job:
            C.QTimer.singleShot(40, lambda: self.toggle(key, enabled) if not self.closing else None)
            return
        role_cfg = self.station.config["roles"][key]
        model = role_cfg.get("label") or key
        if not enabled and self.station._role_mode(key) == "manual" and role_cfg.get("device") is None:
            operator, accepted = W.QInputDialog.getText(
                self, "确认已断电", f"请输入操作员姓名以确认 {model} 已断电：")
            if not accepted:
                return
            operator = (operator or "").strip()
            if not operator:
                W.QMessageBox.warning(self, "确认已断电", "操作员姓名不能为空")
                return
            self.submit(
                lambda: {key: self.station.confirm_manual_power_off(
                    key, operator=operator, manual_confirmed=True)},
                self.show_equipment)
            return
        action = "开启" if enabled else "关闭"
        if W.QMessageBox.question(self, "切换电源输出", f"{action} {model}输出？") == W.QMessageBox.StandardButton.Yes:
            self.submit(lambda: self.station.output(key, enabled), self.show_equipment)

    def show_equipment(self, result):
        for key, value in result.items():
            if isinstance(value, dict) and "enabled" in value:
                output = "输出开启" if value["enabled"] else "输出关闭"
                value = (f"{output}\n设定 {value['set_voltage']:.2f} V / {value['set_current']:.3f} A\n"
                         f"实测 {value['voltage']:.2f} V / {value['current']:.3f} A")
            elif isinstance(value, dict) and ("last_reading" in value or "status" in value):
                lr = value.get("last_reading")
                st = value.get("status", "unknown")
                src = value.get("source", "")
                if isinstance(lr, dict) and "enabled" in lr:
                    output = "输出开启" if lr["enabled"] else "输出关闭"
                    value = (f"[{src}/{st}] {output}\n"
                             f"设定 {lr['set_voltage']:.2f} V / {lr['set_current']:.3f} A\n"
                             f"实测 {lr['voltage']:.2f} V / {lr['current']:.3f} A")
                else:
                    value = f"[{src}/{st}] 待人工确认"
            elif isinstance(value, dict):
                value = json.dumps(value, ensure_ascii=False)
            elif isinstance(value, float):
                value = f"{value:.7f} V"
            self.power_labels[key].setText(str(value))
        self._refresh_control_states()

    def show_image(self, frame):
        if frame is None:
            return
        lo, hi = int(frame.min()), int(frame.max())
        scaled = ((frame.astype(np.float32) - lo) * (255 / max(1, hi - lo))).astype(np.uint8)
        height, width = scaled.shape
        pixels = G.QImage(scaled.data, width, height, scaled.strides[0], G.QImage.Format.Format_Grayscale8)
        self.image.setPixmap(G.QPixmap.fromImage(pixels).scaled(
            self.image.size(), C.Qt.AspectRatioMode.KeepAspectRatio, C.Qt.TransformationMode.FastTransformation))

    def show_capture(self, result):
        frame, report, path = result
        self.show_image(frame)
        count, height, width = report["shape"]
        self.metrics.setText(f"{width} × {height} · {count} 帧 · 均值 {report['mean_dn']:.2f} DN · "
                             f"时域噪声 {report['temporal_noise_dn']:.3f} DN")
        self.trend.add_point(report["mean_dn"], report["temporal_noise_dn"])
        if report["uniform_frame_indices"]:
            self.log(f"发现像元完全同值的帧（从 0 编号）{report['uniform_frame_indices']}")
        self.log(f"已保存 {path}")

    # ---------------------------------------------------------------- purposes (L4)

    def selected_purpose_ids(self):
        """Checked purposes win; an empty selection falls back to the highlighted row."""
        checked = []
        for row in range(self.purpose_list.count()):
            item = self.purpose_list.item(row)
            if item.checkState() == C.Qt.CheckState.Checked:
                checked.append(item.data(C.Qt.ItemDataRole.UserRole))
        if checked:
            return checked
        current = self.purpose_list.currentItem()
        return [current.data(C.Qt.ItemDataRole.UserRole)] if current is not None else []

    def run_selected_purpose(self):
        self.run_purposes(self.selected_purpose_ids())

    def run_purpose_suite(self):
        if W.QMessageBox.question(
            self, "运行全部目的套件",
            f"将按顺序执行 {len(PURPOSE_IDS)} 条二类测试目的（每条独立上下电循环）。确认继续？"
        ) != W.QMessageBox.StandardButton.Yes:
            return
        # Never bypass the live confirmation: the suite also needs operator sign-off.
        self.run_purposes(list(PURPOSE_IDS), confirm_live=True)

    def cancel_running_purpose(self):
        event = self._purpose_cancel_event
        if event is None:
            return
        event.set()
        # Route the stop request to the *current run owner*: the purposes run on the authoritative
        # Station for live/hil, so its ``IR_RequestStop`` reaches the blocking SDK call.  The owner
        # keeps handle ownership: cancelling never closes a device.
        try:
            delivered = bool(self.station.request_stop())
        except Exception as exc:  # pragma: no cover - a failed stop must not break the UI
            self.log(f"[warn] 取消请求未能送达当前执行者: {exc}")
            delivered = False
        if delivered:
            self.log("已向当前执行者发送 IR_RequestStop，等待安全断电收尾")
        self.purpose_status.setText("取消中：等待当前步骤与安全断电收尾…")
        self.log("已请求取消当前测试目的，等待安全断电收尾")

    def _require_safe_gui_handoff(self):
        """Refuse to hand the bench to an independent Station while this session is unsafe."""
        isolated = [own.role for own in self.station.ownership.values() if own.isolated]
        if isolated:
            raise RuntimeError(
                f"工位存在故障隔离角色 ({', '.join(isolated)})，禁止切换到独立实机目的会话")
        if self.station.write_uncertain:
            raise RuntimeError("工位寄存器写入状态未知 (write_uncertain)，禁止切换到独立实机目的会话")
        # ``release_all_handles`` also refuses when active Hub leases would be orphaned.
        self.station.release_all_handles()

    def _purpose_job(self, purpose_ids, cancel_event, request):
        """Worker-thread body: route real-bench (``live``/``hil``) runs onto the authoritative Station."""
        runner = self.purpose_runner
        target = request.get("target")
        accepts_station = _accepts(runner, "station")
        station = self.station if (real_bench_target(target) and accepts_station) else None
        if real_bench_target(target):
            # Station-wide preflight BEFORE any provider/hardware call: a paused, busy, isolated or
            # write_uncertain session must never power-cycle the bench (also for the reused Station).
            assert_operable = getattr(self.station, "assert_operable", None)
            if callable(assert_operable):
                assert_operable("live purpose")
        if real_bench_target(target) and not accepts_station:
            # A custom runner opens its own Station: drop this session's handles/leases first.
            self._require_safe_gui_handoff()
            self.logged.emit("已释放本工位硬件句柄，交其实机目的会话")
        kwargs = {}
        if accepts_station:
            kwargs["station"] = station
        if _accepts(runner, "cancel_event"):
            kwargs["cancel_event"] = cancel_event
        with purpose_common.cancel_scope(cancel_event), purpose_common.station_scope(station):
            return runner(purpose_ids, **request, **kwargs)

    def focus_purpose_summary(self, summary_path):
        """Pre-fill the manual-review panel with an archive produced by the purpose run."""
        self.review_summary.setText(str(summary_path))

    def live_confirmation_text(self, target, purpose_ids):
        """Confirm a real-bench run and state upfront whether its thermal condition can be met."""
        lines = ["实机目的将独立打开探测器串口/电源/采图卡，并与本工位分时互斥。",
                 "确认本工位已停止取图且现场安全？"]
        if target == "hil":
            lines.append("\n注意：HIL 目标使用进程内仿真黑体，整套产物记为 HIL，"
                         "不计作实机测量。")
        elif target == "live" and purpose_common.blackbody_source(self.station.config) not in ("real", "manual"):
            lines.append("\n注意：工位没有真实/人工黑体（或来源为 simulated/replay）。"
                         "需黑体的目的（p01–p09、p12）将在任何上下电/串口写之前被拒绝；"
                         "分析/停机目的（p10/p11/p13）只在归档校验通过时运行。")
        return "\n".join(lines)

    def run_purposes(self, purpose_ids, *, confirm_live=True):
        if not purpose_ids:
            W.QMessageBox.warning(self, "未选择目的", "请先勾选至少一个二类测试目的")
            return
        target = self.purpose_target.currentText()
        out_dir = self.purpose_out.text().strip() or "runs/purposes"
        state_file = self.purpose_state.text().strip() or None
        if confirm_live and real_bench_target(target) and W.QMessageBox.question(
            self, "确认实机执行", self.live_confirmation_text(target, purpose_ids)
        ) != W.QMessageBox.StandardButton.Yes:
            return
        if self.future is not None and not self.preview_job:
            W.QMessageBox.warning(self, "工位忙", "当前仍有操作在运行，请稍后再启动测试目的")
            return
        request = dict(target=target, out_dir=out_dir, state_file=state_file)
        dut_id = (self.purpose_dut.text() or "").strip()
        if dut_id:
            # Only an explicit registration adds the key, so custom/legacy runners keep the shape.
            request["dut_id"] = dut_id
        cancel_event = threading.Event()
        self.live.setChecked(False)
        self.purpose_status.setText(f"运行中：{', '.join(str(pid) for pid in purpose_ids)}（可取消）")
        purpose_ids = list(purpose_ids)
        self.submit(lambda: self._purpose_job(purpose_ids, cancel_event, request),
                    self.show_purpose_result, cancel_event=cancel_event)
        self._refresh_control_states()

    def show_purpose_result(self, suite):
        purposes = (suite or {}).get("purposes") or []
        failed = [item for item in purposes if item.get("status") not in ("ok", "skipped")]
        for item in purposes:
            self.log(f"[目的] {item.get('purpose_id')} {item.get('status')} -> {item.get('artifacts')}")
        self.purpose_status.setText(
            f"{(suite or {}).get('status', 'unknown')}：{len(purposes)} 条，失败 {len(failed)} 条"
        )
        if purposes and purposes[-1].get("artifacts"):
            # Resolve through ``latest.json`` (purpose dir) or the exact completed attempt dir, so the
            # operator always inspects the attempt the manifest points at — never a stale root view.
            candidate = latest_summary_path(purposes[-1]["artifacts"],
                                            state_file=suite.get("state_file"))
            if candidate is not None and candidate.is_file():
                self.focus_purpose_summary(candidate)
        self._refresh_control_states()

    # ---------------------------------------------------------------- manual review

    def pick_review_summary(self):
        file, _selected = W.QFileDialog.getOpenFileName(
            self, "选择 summary.json", self.review_summary.text() or str(Path("runs")), "汇总 (*.json)")
        if file:
            self.review_summary.setText(file)

    def review_payload(self):
        note = self.review_note.text().strip()
        return {
            "summary_path": self.review_summary.text().strip(),
            "decision": self.review_decision.currentText(),
            "operator": self.review_operator.text().strip(),
            "note": note or None,
        }

    def submit_manual_review(self):
        payload = self.review_payload()
        if not payload["summary_path"]:
            W.QMessageBox.warning(self, "缺少 summary.json", "请先选择目的产物中的 summary.json")
            return
        self.submit(lambda: purpose_common.record_manual_review(
            payload["summary_path"], decision=payload["decision"], operator=payload["operator"],
            note=payload["note"]), self.show_review)

    def review_view(self, summary_path):
        """Compose the measurement summary with its independent review sidecar (read-only)."""
        return purpose_common.load_manual_review(summary_path)

    def show_review(self, review):
        record = (review or {}).get("manual_review") or {}
        history = (review or {}).get("manual_review_history") or []
        self.review_status.setText(
            f"{record.get('decision', '?')} · {record.get('operator', '?')} · "
            f"{record.get('reviewed_utc', '?')}（历史 {len(history)} 条）")
        self.log(f"人工判定已写入 {review.get('manual_review_json', review.get('summary_json', '?'))}"
                 "（独立 sidecar，未改动测量产物/最新指针）")
        self._refresh_control_states()

    def closeEvent(self, event):
        """Close direct handles, request shared software shutdown, and isolate frozen handoffs."""
        if self._purpose_cancel_event is not None:
            # Cancelling first lets the purpose finish its strict safe power-off and exit promptly.
            self._purpose_cancel_event.set()
        if self.future:
            self.closing = True
            event.ignore()
            return
        self.poll.stop()
        try:
            self.executor.submit(self.station.close).result()
        except Exception as error:
            print(error, file=sys.stderr)
        finally:
            self.executor.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--station", default=DEFAULT_STATION)
    parser.add_argument("--system", default=None, help="System ID when loading multi-system bench JSONC")
    parser.add_argument("--smoke", action="store_true", help="open and close the layout without touching hardware")
    args = parser.parse_args()
    app = W.QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    app.setStyleSheet("""
        QWidget { background: #eef1f5; color: #182638; font-size: 14px; }
        QLabel#header { font-size: 25px; font-weight: 700; padding: 8px 0; }
        QLabel#image { background: #152335; color: #e9f1f8; border-radius: 5px; }
        QGroupBox { border: 1px solid #bcc8d4; border-radius: 6px; margin-top: 12px; padding: 12px 6px 6px; }
        QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; font-weight: bold; }
        QLineEdit, QSpinBox, QListWidget, QPlainTextEdit { background: white; }
        QPushButton { padding: 6px 8px; border: 1px solid #94abbf; border-radius: 4px; background: #f8fbff; }
        QPushButton:hover { background: #dbeeff; }
        QPushButton:disabled { color: #596a7c; background: #e4e9ef; }
    """)
    window = Window(load_station(args.station, system_id=args.system))
    window.show()
    if args.smoke:
        C.QTimer.singleShot(200, window.close)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
