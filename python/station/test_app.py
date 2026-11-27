"""Verify the real Qt button signal preserves each station supply binding."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app import DEFAULT_STATION, Station, W, Window, load_station


class PowerButtons(unittest.TestCase):
    def test_each_button_targets_its_own_supply(self):
        app = W.QApplication.instance() or W.QApplication([])
        window = Window(load_station(DEFAULT_STATION))
        try:
            requests = []
            window.station.output = lambda key, enabled: requests.append((key, enabled))
            window.submit = lambda command, _result: command()
            with patch.object(W.QMessageBox, "question", return_value=W.QMessageBox.StandardButton.Yes) as confirm:
                for button in window.controls[:4]:
                    button.click()
            self.assertEqual(requests, [
                ("dp100", True), ("dp100", False), ("udp6730", True), ("udp6730", False),
            ])
            self.assertEqual([call.args[2] for call in confirm.call_args_list], [
                "开启 DP100 探测器电源输出？", "关闭 DP100 探测器电源输出？",
                "开启 UDP6730 制冷机电源输出？", "关闭 UDP6730 制冷机电源输出？",
            ])
        finally:
            window.close()
            app.processEvents()


class DetectorPowerSession(unittest.TestCase):
    def test_dp100_releases_detector_and_capture_before_output_change(self):
        actions = []
        station = Station({}, lambda _message: None)
        station.sdk = SimpleNamespace(
            close_camera=lambda: actions.append("camera"),
            close_detector=lambda: actions.append("detector"),
        )
        station.applied["voltage"] = "acknowledged"
        station.pending_discard = 12
        station.supply = lambda key: SimpleNamespace(
            set_output=lambda enabled: actions.append((key, enabled)),
        )

        station.output("udp6730", False)
        self.assertEqual(actions, [("udp6730", False)])
        self.assertIn("voltage", station.applied)

        station.output("dp100", False)
        self.assertEqual(actions[1:], ["camera", "detector", ("dp100", False)])
        self.assertEqual(station.applied, {})
        self.assertEqual(station.pending_discard, 0)
