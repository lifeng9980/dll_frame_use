"""Editable production station project and independent operator window."""
import argparse
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
from PySide6.QtCore import QStandardPaths, QTimer
from PySide6.QtWidgets import QApplication, QPushButton, QMessageBox
from irworkbench.gui.clean_window import CleanWorkbenchWindow


ROOT = Path(__file__).resolve().parent


class Studio(CleanWorkbenchWindow):
    def __init__(self, project, designer, demo):
        super().__init__(design_mode=designer)
        self.load_layout_file(project)
        self.setWindowTitle(("产测工程设计器" if designer else "产测运行器") + (" · 模拟演练" if demo else " · FX3 工位"))
        self.demo_frame = 0
        self.demo_timer = QTimer(self)
        self.demo_timer.timeout.connect(self.next_demo_frame)
        if designer:
            for title, simulate in (("发布并运行", False), ("发布并演练", True)):
                button = QPushButton(title)
                self.design_toolbar.layout().insertWidget(1, button)
                button.clicked.connect(lambda _, mode=simulate: self.publish(mode))
        elif demo:
            self.demo_timer.start(200)

    def publish(self, demo):
        directory = Path(QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)) / "published"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".json")
            self.save_layout_file(target)
            launch(target, demo)
            self.append_log(f"已发布 {target.name}")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "发布失败", str(exc))

    def _connect_station(self):
        if options.demo:
            self.append_log("模拟演练使用合成帧。")
            return
        super()._connect_station()

    def _dispatch_detector_action(self, operation, *args):
        if options.demo:
            self.append_log("演练：" + operation)
            return
        super()._dispatch_detector_action(operation, *args)

    def _start_capture_preview(self):
        if options.demo:
            self.demo_timer.start(200)
        else:
            super()._start_capture_preview()

    def _stop_capture_preview(self):
        self.demo_timer.stop()
        if not options.demo:
            super()._stop_capture_preview()

    def _ensure_station_controller(self):
        if options.demo:
            raise RuntimeError("演练模式不能连接工位")
        return super()._ensure_station_controller()

    def next_demo_frame(self):
        self.demo_frame += 1
        y, x = np.ogrid[:144, :192]
        image = 28000 + 7000 * np.exp(-((x-96-45*np.sin(self.demo_frame/16))**2 + (y-72)**2)/720)
        self.update_image(image.astype(np.uint16))

    def update_image(self, img, source_id="capture.latest_raw"):
        pixels = np.uint16(65535) - img
        super().update_image(pixels, source_id)
        self.append_point({"mean_dn": float(pixels.mean())})


def launch(project, demo):
    args = [sys.executable, str(Path(__file__).resolve()), "--run", str(project)]
    if demo:
        args.append("--demo")
    subprocess.Popen(args, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


parser = argparse.ArgumentParser()
parser.add_argument("--run", type=Path)
parser.add_argument("--demo", action="store_true")
options = parser.parse_args()
app = QApplication(sys.argv[:1])
app.setOrganizationName("QDL")
app.setApplicationName("Production Studio")
window = Studio(options.run or ROOT / "layout.json", options.run is None, options.demo)
window.show()
sys.exit(app.exec())
