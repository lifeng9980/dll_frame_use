import os
import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import bench as bench_module
from bench import Bench, commands, read_profile
from sdk_binding import _directory_has_libraries, default_sdk_dir


def _resolve_sdk_and_raw():
    sdk_root = Path(os.environ.get("IR_SDK_ROOT") or (Path(__file__).resolve().parents[3] / "dll_frame"))
    sdk_dir = Path(default_sdk_dir())
    raw_dir = Path(os.environ.get("IR_RAW_SOURCE_DIR") or (sdk_root / "examples" / "data" / "tc002a_640"))
    return sdk_dir, raw_dir


class WireFormat(unittest.TestCase):
    def test_tc002a(self):
        tc002a = {
            "schema_version": 1,
            "voltage_config": {
                "fine": [3.6, 3.3, 5.0, 3.3],
                "normal": [1.5, 1.5, 1.5, 3.3],
                "bias": [2.75, 1.0, 3.3, 3.6, 0, 0, 0, 0, 2.0, 1.92, 1.92],
            },
            "config_data": {
                "command": "0x52", "byte_length": "0x20", "undefined_bit_value": 0,
                "fields": [
                    {"id": "size", "start_bit": 3, "bit_length": 2, "value": "11"},
                    {"id": "row_min", "start_bit": 23, "bit_length": 8, "value": "11111001"},
                    {"id": "row_max", "start_bit": 31, "bit_length": 9, "value": "111111111"},
                ],
            },
        }
        with TemporaryDirectory() as directory:
            source = Path(directory) / "detector.jsonc"
            source.write_text("// TC002A\n" + json.dumps(tc002a), encoding="utf-8")
            profile = read_profile(source)
        settings = {"clock_mhz": 10, "sample": 3, "phase_ns": 70}
        voltage = commands("voltage", settings, profile)
        self.assertEqual(len(voltage), 19)
        self.assertEqual(voltage[0], (0x11, bytes.fromhex("c101")))
        self.assertEqual(voltage[8], (0x21, bytes.fromhex("cc8c")))
        self.assertEqual(commands("config", settings, profile), [(0x52, bytes.fromhex("180080cfff") + bytes(27))])
        self.assertEqual(commands("clock", settings, profile), [(0x65, b"\x20")])
        self.assertEqual(commands("sample", settings, profile), [(0x62, b"\x03")])
        self.assertEqual(commands("phase", settings, profile), [(0x66, bytes.fromhex("cd0901"))])
        with self.assertRaises(ValueError):
            commands("sample", {**settings, "sample": 256}, profile)

    def test_close_attempts_remaining_handles_on_error(self):
        bench = Bench.__new__(Bench)
        bench.handles = {7: "detector", 6: "dmm"}
        bench.camera = None
        closed = []

        def close(_function, handle):
            closed.append(handle)
            if handle == "detector":
                raise RuntimeError("detector close failed")

        bench.call = close
        with self.assertRaisesRegex(RuntimeError, "detector close failed"):
            bench.close()
        self.assertEqual(closed, ["detector", "dmm"])

    def test_capture_reuses_batch_buffers(self):
        sdk_dir, raw_dir = _resolve_sdk_and_raw()
        if not _directory_has_libraries(sdk_dir):
            self.skipTest("SDK library pair not found; set IRSDK_DIR or IR_SDK_BIN_DIR")
        with TemporaryDirectory() as tmp:
            if not raw_dir.is_dir():
                import csv
                import numpy as np
                raw_dir = Path(tmp) / "raw_replay"
                raw_dir.mkdir()
                np.arange(8 * 4 * 4, dtype="<u2").reshape(8, 4, 4).tofile(raw_dir / "frames.raw")
                with (raw_dir / "frames.csv").open("w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format", "bit_depth",
                                "endianness", "sequence", "timestamp_ns", "time_origin", "lost_frames"])
                    for i in range(8):
                        w.writerow([i, 4, 4, 8, "RAW16_LE", 16, "little", i + 1, (i + 1) * 20_000_000, 1, 0])
            bench = Bench({"sdk_dir": str(sdk_dir), "raw_source": str(raw_dir), "camera": "FX3"})
            try:
                p1, _, _, _ = bench.capture(2, 0)
                cache1 = bench._batch_cache
                p2, _, _, _ = bench.capture(2, 0)
                cache2 = bench._batch_cache
                self.assertEqual(p1.ctypes.data, p2.ctypes.data)
                self.assertEqual(cache1[5].ctypes.data, cache2[5].ctypes.data)  # mean_map
                self.assertEqual(cache1[6].ctypes.data, cache2[6].ctypes.data)  # noise
                p3, _, _, _ = bench.capture(3, 0)
                self.assertNotEqual(p1.ctypes.data, p3.ctypes.data)
            finally:
                bench.close()



class _SdkStatusError(RuntimeError):
    """Official-shaped SDK status error: only ``.status`` is authoritative."""

    def __init__(self, function, status, text):
        self.function = function
        self.status = int(status)
        self.code = self.status
        self.text = text
        super().__init__(f"{function} ({self.status}) [x] {text}")


class CloseDeviceContract(unittest.TestCase):
    """``IR_CloseDevice`` five-status decision table (approved 2026-11-29 SDK package)."""

    def _bench(self, *, status=None, failing=False, text="driver refused"):
        bench = Bench.__new__(Bench)
        bench.handles = {"dev": "H1"}
        bench.handle_payloads = {"dev": "PAYLOAD"}
        bench._op_locks = {}
        bench.camera = None
        seen = []

        def call(function, *args):
            if function != "IR_CloseDevice":
                raise AssertionError(function)
            seen.append(args[0])
            if failing:
                raise _SdkStatusError(function, status, text)
            return 0

        bench.call = call
        return bench, seen

    def test_ok_evicts_the_handle_and_payload(self):
        bench, seen = self._bench()
        self.assertTrue(bench.close_device("dev"))
        self.assertEqual(seen, ["H1"])
        self.assertNotIn("dev", bench.handles)
        self.assertNotIn("dev", bench.handle_payloads)

    def test_io_error_consumes_the_handle_but_is_never_success_or_off(self):
        bench, _seen = self._bench(status=bench_module.CLOSE_DEVICE_IO_ERROR, failing=True)
        with self.assertRaises(bench_module.DeviceCloseError) as raised:
            bench.close_device("dev")
        self.assertEqual(raised.exception.status, bench_module.CLOSE_DEVICE_IO_ERROR)
        self.assertTrue(raised.exception.evicted)
        self.assertNotIn("dev", bench.handles, "IO_ERROR 已消费句柄，必须淘汰缓存")
        self.assertIn("status=6", str(raised.exception))

    def test_invalid_handle_evicts(self):
        bench, _seen = self._bench(status=bench_module.CLOSE_DEVICE_INVALID_HANDLE, failing=True)
        with self.assertRaises(bench_module.DeviceCloseError) as raised:
            bench.close_device("dev")
        self.assertTrue(raised.exception.evicted)
        self.assertNotIn("dev", bench.handles)

    def test_busy_and_bad_argument_keep_the_same_handle_for_a_retry(self):
        for status in (bench_module.CLOSE_DEVICE_BUSY, bench_module.CLOSE_DEVICE_BAD_ARGUMENT):
            with self.subTest(status=status):
                bench, seen = self._bench(status=status, failing=True)
                with self.assertRaises(bench_module.DeviceCloseError) as raised:
                    bench.close_device("dev")
                self.assertFalse(raised.exception.evicted)
                self.assertEqual(bench.handles["dev"], "H1", "必须保留同一 handle")
                self.assertEqual(bench.handle_payloads["dev"], "PAYLOAD", "必须保留同一 payload")
                # The retry uses the very same handle.
                bench.call = lambda function, *args: seen.append(args[0]) or 0
                self.assertTrue(bench.close_device("dev"))
                self.assertEqual(seen, ["H1", "H1"])
                self.assertNotIn("dev", bench.handles)

    def test_legacy_error_without_status_is_conservative(self):
        bench = Bench.__new__(Bench)
        bench.handles = {"dev": "H1"}
        bench.handle_payloads = {"dev": "PAYLOAD"}
        bench._op_locks = {}
        bench.camera = None

        def call(_function, _handle):
            # Old package: plain RuntimeError, the text still looks like a status. Never parsed.
            raise RuntimeError("IR_CloseDevice (6) [IR_IO_ERROR] legacy driver")

        bench.call = call
        with self.assertRaises(bench_module.DeviceCloseError) as raised:
            bench.close_device("dev")
        self.assertIsNone(raised.exception.status, "无 SdkCallError.status 时不得猜文本")
        self.assertFalse(raised.exception.evicted)
        self.assertEqual(bench.handles["dev"], "H1")
        self.assertEqual(bench.handle_payloads["dev"], "PAYLOAD")

    def test_unknown_status_is_conservative(self):
        bench, _seen = self._bench(status=7, failing=True)  # IR_TIMEOUT: outside the 5-code contract
        with self.assertRaises(bench_module.DeviceCloseError) as raised:
            bench.close_device("dev")
        self.assertEqual(raised.exception.status, 7)
        self.assertFalse(raised.exception.evicted)
        self.assertEqual(bench.handles["dev"], "H1")

    def test_no_cached_handle_is_a_noop(self):
        bench, seen = self._bench()
        bench.handles.clear()
        self.assertFalse(bench.close_device("dev"))
        self.assertEqual(seen, [])

    def test_bench_close_keeps_going_and_retains_busy_handles(self):
        bench = Bench.__new__(Bench)
        bench.handles = {"busy": "B1", "ok": "O1"}
        bench.handle_payloads = {"busy": "P1", "ok": "P2"}
        bench._op_locks = {}
        bench.camera = None

        def call(_function, handle):
            if handle == "B1":
                raise _SdkStatusError("IR_CloseDevice", bench_module.CLOSE_DEVICE_BUSY, "reserved")
            return 0

        bench.call = call
        with self.assertRaisesRegex(RuntimeError, "status=9"):
            bench.close()
        self.assertNotIn("ok", bench.handles)
        self.assertEqual(bench.handles["busy"], "B1", "BUSY 句柄必须保留待同一 handle 重试")
        self.assertEqual(bench.handle_payloads["busy"], "P1")


class CloseDeviceAgainstInstalledSdk(unittest.TestCase):
    """Real (new) package: the numeric contract is observable without any hardware."""

    def test_invalid_handle_status_from_the_installed_package(self):
        import ctypes as c
        import sdk_binding
        from sdk_binding import load_sdk

        sdk_dir, _raw = _resolve_sdk_and_raw()
        if not _directory_has_libraries(Path(sdk_dir)):
            self.skipTest("SDK library pair not found; set IRSDK_DIR or IR_SDK_BIN_DIR")
        # Support boundary: the 5-status contract needs a package whose bindings raise SdkCallError
        # (verify-20261129-010208-181 or newer).  An older 1.8.0 package is skipped, never assumed.
        sdk_error = getattr(sdk_binding, "SdkCallError", None)
        if sdk_error is None:
            self.skipTest("installed SDK bindings predate the 5-status close contract")
        libs = load_sdk(str(sdk_dir))
        err = c.create_string_buffer(256)
        status = libs.station.IR_CloseDevice(0, err, len(err))
        self.assertEqual(status, bench_module.CLOSE_DEVICE_INVALID_HANDLE)
        raised = sdk_error("IR_CloseDevice", status, "unknown handle")
        self.assertEqual(raised.status, bench_module.CLOSE_DEVICE_INVALID_HANDLE)


class ArchiveRoundTripAgainstReplay(unittest.TestCase):
    """App-written RAW16 archive must stay replay-readable by the same SDK package.

    Producer: ``Station.run(archive_raw=True)`` -> ``station_core`` writes ``frames.raw`` plus
    ``frames.csv`` inside the attempt directory.  Consumer: the SDK ``IR_RAW_REPLAY`` backend opens
    that directory *as written* (its CSV is never regenerated by the test).  Only publicly promised
    storage facts are asserted - frame count, pixel values/order, geometry, row bytes, storage
    format and the known ``valid_bits``; the CSV timestamp columns are not asserted because no
    public document promises them.
    """

    def _raw_source(self, root):
        import csv

        import numpy as np

        raw = Path(root) / "synthetic_raw"
        raw.mkdir()
        frames = np.arange(8 * 4 * 4, dtype="<u2").reshape(8, 4, 4)
        frames.tofile(raw / "frames.raw")
        with (raw / "frames.csv").open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format",
                             "bit_depth", "endianness", "sequence", "timestamp_ns", "time_origin",
                             "lost_frames"])
            for index in range(8):
                writer.writerow([index, 4, 4, 8, "RAW16_LE", 16, "little", index + 1,
                                 (index + 1) * 20_000_000, 1, 0])
        return raw

    def _profile(self, root):
        profile = Path(root) / "detector.jsonc"
        profile.write_text(json.dumps({
            "schema_version": 1,
            "detector": "G1-ROUNDTRIP",
            "voltage_config": {
                "fine": [3.6, 3.3, 5.0, 3.3],
                "normal": [1.5, 1.5, 1.5, 3.3],
                "bias": [2.75, 1.0, 3.3, 3.6, 0, 0, 0, 0, 2.0, 1.92, 1.92],
            },
            "config_data": {
                "command": "0x52", "byte_length": "0x20", "undefined_bit_value": 0,
                "fields": [{"id": "size", "start_bit": 3, "bit_length": 2, "value": "11"}],
            },
        }), encoding="utf-8")
        return str(profile)

    def test_case_a_direct_dual_channel_capture_never_writes_instruments(self):
        """Exercise the power gate for ON rails and explicit replay for OFF rails."""
        from unittest.mock import Mock

        import numpy as np

        from station_core import Station

        for enabled, currents in ((True, (0.25, 0.50)), (False, (0.0, 0.0))):
            with self.subTest(rails_enabled=enabled), TemporaryDirectory() as tmp:
                root = Path(tmp)
                settings = {"frames": 2, "discard": 0}
                cfg = {
                    "sdk_dir": str(default_sdk_dir()),
                    "raw_source": str(self._raw_source(root)),
                    "output_dir": str(root / "runs"),
                    "allow_simulated_capture": True,
                    "capture_requires_detector_power": enabled,
                    "roles": {
                        "detector_power": {"device": "supply", "channel": 1, "mode": "managed"},
                        "cooler_power": {"device": "supply", "channel": 2, "mode": "managed"},
                        "dmm": {"device": "meter", "mode": "managed"},
                    },
                    "devices": {
                        "supply": {"driver": "it6332a", "connection": {}},
                        "meter": {"driver": "dmm6500", "connection": {}},
                    },
                }
                bench = Bench(cfg)
                bench.open_device = Mock(side_effect=AssertionError("offline test opened an instrument"))
                bench.apply = Mock(side_effect=AssertionError("read-only test applied registers"))
                bench.read_dmm = Mock(return_value=0.6125)
                bench.read_power = Mock(side_effect=lambda _id, _cfg, channel: {
                    "enabled": enabled, "voltage": 12.0 if enabled else 0.0,
                    "current": currents[channel - 1],
                })
                station = Station(cfg, lambda _message: None)
                station.sdk = bench
                roles = ("detector_power", "cooler_power")

                def read_rails():
                    return {role: station.supply(role).read() for role in roles}

                try:
                    before = read_rails()
                    for role in roles:
                        self.assertIs(before[role]["enabled"], enabled)
                    self.assertEqual(tuple(before[role]["current"] for role in roles), currents)
                    frame, report, attempt = station.run(
                        [], settings, self._profile(root), read_dmm=True, archive_raw=False)
                    self.assertEqual(before, read_rails())
                finally:
                    station.close()

                read_calls = [(call.args[0], call.args[2])
                              for call in bench.read_power.call_args_list]
                expected_channels = [1, 2, 1, 1, 2] if enabled else [1, 2, 1, 2]
                self.assertEqual(read_calls, [("supply", channel) for channel in expected_channels])
                bench.read_dmm.assert_called_once_with("meter", cfg["devices"]["meter"])
                bench.open_device.assert_not_called()
                bench.apply.assert_not_called()
                self.assertIsNone(station._hub_port)
                self.assertEqual(station.state, "CLOSED")
                np.testing.assert_array_equal(frame,
                                              np.arange(16, 32, dtype=np.uint16).reshape(4, 4))
                archived = json.loads((attempt / "result.json").read_text(encoding="utf-8"))
                for result in (report, archived):
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual(result["valid_frames"], 2)
                    self.assertEqual(result["dmm_voltage_v"], 0.6125)
                    self.assertFalse(result["raw_archived"])
                self.assertFalse((attempt / "frames.raw").exists())

    def test_app_archive_is_replay_readable(self):
        import csv

        import numpy as np

        from config_loader import load_station
        from station_core import DEFAULT_STATION, Station

        with TemporaryDirectory() as tmp:
            cfg = load_station(DEFAULT_STATION)
            cfg["sdk_dir"] = str(default_sdk_dir())
            cfg["output_dir"] = str(Path(tmp) / "runs")
            cfg["raw_source"] = str(self._raw_source(tmp))
            cfg["profile"] = self._profile(tmp)
            cfg["allow_simulated_capture"] = True
            cfg["detector_boot_wait_sec"] = 0
            cfg["settings"] = {**cfg["settings"], "frames": 3, "discard": 0}

            bench = Bench(cfg)
            bench.read_power = lambda *_a: {"enabled": True, "set_voltage": 12.0,
                                            "set_current": 2.0, "voltage": 12.0, "current": 0.25}
            bench.apply = lambda *_a: None
            station = Station(cfg, lambda _message: None)
            station.sdk = bench
            try:
                _, report, attempt = station.run(["sample"], cfg["settings"], cfg["profile"],
                                                 point_id="A")
                self.assertEqual(report["status"], "ok")
                self.assertEqual(report["valid_frames"], 3)
                # Producer: the archive the App just wrote (never rewritten below).
                with (attempt / "frames.csv").open(newline="", encoding="utf-8") as file:
                    rows = list(csv.DictReader(file))
                self.assertEqual(len(rows), 3)
                for row in rows:
                    self.assertEqual((int(row["width"]), int(row["height"])), (4, 4))
                    self.assertEqual(int(row["stride_bytes"]), 4 * 2)
                    self.assertEqual(row["pixel_format"], "RAW16_LE")
                    self.assertEqual(int(row["bit_depth"]), 16)
                    self.assertEqual(row["endianness"], "little")
                self.assertEqual((attempt / "frames.raw").stat().st_size, 3 * 4 * 4 * 2)
            finally:
                station.close()

            # Consumer: same SDK package, the produced attempt as the replay source.
            reader_config = {**cfg, "raw_source": str(attempt)}
            reader = Bench(reader_config)
            try:
                reader.start_camera()
                self.assertEqual((reader.camera.width, reader.camera.height), (4, 4))
                self.assertEqual(reader.camera.valid_bits, 16)
                pixels, _stamps, _summary, _started = reader.capture(3, 0)
                expected = np.arange(8 * 4 * 4, dtype="<u2").reshape(8, 4, 4)[:3]
                self.assertEqual(pixels.dtype, np.uint16)
                np.testing.assert_array_equal(pixels, expected)
                # Two native capture stages close in order: stop the stream, then the source.
                reader.stop_frames()
            finally:
                reader.close_camera()
                reader.close()


if __name__ == "__main__":
    unittest.main()
