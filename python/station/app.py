"""PySide6 operator console for the TC002A bench."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime
import json
from pathlib import Path
import sys
import time
from uuid import uuid4

import numpy as np
from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from bench import Bench, STEPS, commands, read_profile
from powers import Dp100, Udp6730, expect_rating


DEFAULT_STATION = Path(__file__).resolve().parents[2] / "station.json"


def load_station(path):
    path = Path(path).resolve()
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    for key in ("sdk_dir", "profile", "output_dir", "raw_source"):
        if config.get(key):
            config[key] = str((path.parent / config[key]).resolve())
    config["dp100"]["dll_path"] = str((path.parent / config["dp100"]["dll_path"]).resolve())
    if not config["steps"] or len(set(config["steps"])) != len(config["steps"]) or set(config["steps"]) - STEPS.keys():
        raise ValueError("steps 必须为有效、无重复的步骤列表")
    return config


class Station:
    def __init__(self, config, log):
        self.config, self.log = config, log
        self.sdk = None
        self.supplies = {}
        self.applied = {}
        self.pending_discard = 0
        self.detector_ready_after = 0.0

    def bench(self):
        if self.sdk is None:
            self.sdk = Bench(self.config)
        return self.sdk

    def supply(self, key):
        if key not in self.supplies:
            self.supplies[key] = {"dp100": Dp100, "udp6730": Udp6730}[key](self.config[key])
        return self.supplies[key]

    def telemetry(self):
        result = {}
        for key in ("dp100", "udp6730", "dmm"):
            try:
                result[key] = self.bench().read_dmm() if key == "dmm" else self.supply(key).read()
                if key == "dp100" and not result[key]["enabled"]:
                    self.release_detector()
            except Exception as error:
                result[key] = str(error)
        return result

    def output(self, key, enabled):
        if key == "dp100":
            self.release_detector()
        state = self.supply(key).set_output(enabled)
        if key == "dp100" and enabled:
            self.detector_ready_after = time.monotonic() + self.config.get("detector_boot_wait_sec", 0)
        return {key: state}

    def release_detector(self):
        self.applied.clear()
        self.pending_discard = 0
        self.detector_ready_after = 0.0
        if self.sdk:
            try:
                self.sdk.close_camera()
            finally:
                self.sdk.close_detector()

    def run(self, steps, settings, profile_path):
        profile = read_profile(profile_path)
        wire = [(step, commands(step, settings, profile)) for step in steps]
        if wire:
            if self.config.get("raw_source"):
                raise RuntimeError("RAW 回放模式只提供采集和复算")
            for key in ("dp100", "udp6730"):
                state = self.supply(key).read()
                expect_rating(state)
                if not state["enabled"]:
                    if key == "dp100":
                        self.release_detector()
                    raise RuntimeError(f"{key} 输出未开启")
            remaining = self.detector_ready_after - time.monotonic()
            if remaining > 0:
                self.log(f"等待探测器上电启动 {remaining:.1f} 秒")
                time.sleep(remaining)
            self.pending_discard = settings["discard"]
        attempt = Path(self.config["output_dir"]) / (
            datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8])
        attempt.mkdir(parents=True)
        report = {"steps": steps, "settings": settings, "profile": str(profile_path),
                  "detector": profile["detector"], "events": [], "status": "error"}
        (attempt / "detector.json").write_text(json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8")

        def event(message):
            report["events"].append(message)
            self.log(message)

        try:
            for step, frames in wire:
                self.applied.pop(step, None)
                event(STEPS[step])
                self.bench().apply(frames, event)
                self.applied[step] = [[code, payload.hex()] for code, payload in frames]
            try:
                pixels, stamps, (mean, noise) = self.bench().capture(settings["frames"], settings["discard"])
            except RuntimeError as error:
                prefix = "配置命令已收到 ACK，" if wire else ""
                self.bench().close_camera()
                raise RuntimeError(f"{prefix}FX3 取图失败：{error}") from error
            self.pending_discard = 0
            pixels.astype("<u2", copy=False).tofile(attempt / "frames.raw")
            with (attempt / "frames.csv").open("w", newline="", encoding="utf-8") as file:
                rows = csv.writer(file)
                rows.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format", "bit_depth",
                               "endianness", "sequence", "timestamp_ns", "time_origin", "lost_frames"])
                for index, stamp in enumerate(stamps):
                    rows.writerow([index, pixels.shape[2], pixels.shape[1], pixels.shape[2] * 2,
                                   "RAW16_LE", self.sdk.camera.valid_bits or 16, "little",
                                   stamp.sequence, stamp.timestamp_ns, stamp.time_origin, stamp.lost_frames])
            uniform = np.flatnonzero(pixels.min(axis=(1, 2)) == pixels.max(axis=(1, 2))).tolist()
            report.update(status="ok", uniform_frame_indices=uniform,
                          shape=list(pixels.shape), mean_dn=mean, temporal_noise_dn=noise,
                          min_dn=int(pixels.min()), max_dn=int(pixels.max()))
            return pixels[-1], report, attempt
        except Exception as error:
            report["error"] = str(error)
            raise
        finally:
            report["acknowledged_commands"] = self.applied
            (attempt / "result.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    def preview(self):
        if self.pending_discard:
            self.bench().start_camera()
            self.bench().call("IR_FlushFrames", self.pending_discard, 2000, None)
            self.pending_discard = 0
        return self.bench().preview()

    def close(self):
        errors = []
        for device in [self.sdk, *self.supplies.values()]:
            if device is not None:
                try:
                    device.close()
                except Exception as error:
                    errors.append(str(error))
        if errors:
            raise RuntimeError(" / ".join(errors))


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
        self.closing = False
        self.poll = C.QTimer(self, interval=30)
        self.poll.timeout.connect(self.tick)
        self.poll.start()

        root = W.QWidget()
        self.setCentralWidget(root)
        outer = W.QVBoxLayout(root)
        header = W.QLabel("红外探测器工位")
        header.setObjectName("header")
        outer.addWidget(header)
        state = W.QLabel(f"{config['detector_port']}  ·  {config['camera']}  ·  黑体未安装")
        outer.addWidget(state)
        columns = W.QHBoxLayout()
        outer.addLayout(columns, 1)

        self.controls = []
        equipment = W.QGroupBox("设备状态")
        left = W.QVBoxLayout(equipment)
        self.power_labels = {}
        for key, name in (("dp100", "DP100 · 探测器供电"), ("udp6730", "UDP6730 · 制冷机供电"),
                          ("dmm", "DMM6500 · 二极管电压")):
            left.addWidget(W.QLabel(name))
            label = W.QLabel("待读取")
            label.setWordWrap(True)
            label.setMaximumWidth(245)
            self.power_labels[key] = label
            left.addWidget(label)
            if key != "dmm":
                pair = W.QHBoxLayout()
                self.button(pair, "开启输出", lambda key=key: self.toggle(key, True))
                self.button(pair, "关闭输出", lambda key=key: self.toggle(key, False))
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

        self.history = W.QPlainTextEdit(readOnly=True)
        self.history.document().setMaximumBlockCount(300)
        self.history.setMaximumHeight(135)
        outer.addWidget(self.history)
        self.logged.connect(self.log)

    def button(self, layout, name, callback):
        button = W.QPushButton(name)
        button.clicked.connect(lambda _checked: callback())
        self.controls.append(button)
        layout.addWidget(button)

    def pick_profile(self):
        file, _ = W.QFileDialog.getOpenFileName(self, "选择探测器配置", self.profile.text(), "配置 (*.jsonc *.json)")
        if file:
            self.profile.setText(file)

    def log(self, message):
        self.history.appendPlainText(f"{datetime.now():%H:%M:%S}  {message}")

    def submit(self, work, result, preview=False):
        if self.future:
            if self.preview_job and not preview:
                self.live.setChecked(False)
                C.QTimer.singleShot(40, lambda: self.submit(work, result) if not self.closing else None)
            return
        self.future = self.executor.submit(work)
        self.result = result
        self.preview_job = preview
        if not preview:
            for button in self.controls:
                button.setEnabled(False)

    def tick(self):
        if self.future and self.future.done():
            future, self.future = self.future, None
            try:
                self.result(future.result())
            except Exception as error:
                self.log(str(error))
                if self.preview_job:
                    self.live.setChecked(False)
                elif not self.closing:
                    W.QMessageBox.warning(self, "操作失败", str(error))
            for button in self.controls:
                button.setEnabled(not self.closing)
        if self.closing:
            if self.future is None:
                self.close()
        elif not self.future and self.live.isChecked():
            self.submit(self.station.preview, self.show_image, preview=True)

    def run(self, steps):
        if self.future and self.preview_job:
            self.live.setChecked(False)
            C.QTimer.singleShot(40, lambda: self.run(steps) if not self.closing else None)
            return
        settings = {key: field.value() for key, field in self.values.items()}
        profile = self.profile.text()
        self.submit(lambda: self.station.run(steps, settings, profile), self.show_capture)

    def toggle(self, key, enabled):
        self.live.setChecked(False)
        if self.future and self.preview_job:
            C.QTimer.singleShot(40, lambda: self.toggle(key, enabled) if not self.closing else None)
            return
        model = {"dp100": "DP100 探测器电源", "udp6730": "UDP6730 制冷机电源"}[key]
        action = "开启" if enabled else "关闭"
        if W.QMessageBox.question(self, "切换电源输出", f"{action} {model}输出？") == W.QMessageBox.StandardButton.Yes:
            self.submit(lambda: self.station.output(key, enabled), self.show_equipment)

    def show_equipment(self, result):
        for key, value in result.items():
            if isinstance(value, dict):
                output = "输出开启" if value["enabled"] else "输出关闭"
                value = (f"{output}\n设定 {value['set_voltage']:.2f} V / {value['set_current']:.3f} A\n"
                         f"实测 {value['voltage']:.2f} V / {value['current']:.3f} A")
            elif isinstance(value, float):
                value = f"{value:.7f} V"
            self.power_labels[key].setText(value)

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
        if report["uniform_frame_indices"]:
            self.log(f"发现像元完全同值的帧（从 0 编号）{report['uniform_frame_indices']}")
        self.log(f"已保存 {path}")

    def closeEvent(self, event):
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
    window = Window(load_station(args.station))
    window.show()
    if args.smoke:
        C.QTimer.singleShot(200, window.close)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
