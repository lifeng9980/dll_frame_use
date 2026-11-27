import os
import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from bench import Bench, commands, read_profile


def _resolve_sdk_and_raw():
    sdk_root = Path(os.environ.get("IR_SDK_ROOT") or (Path(__file__).resolve().parents[3] / "dll_frame"))
    sdk_dir = Path(os.environ.get("IR_SDK_BIN_DIR") or (sdk_root / "实验" / "build-release" / "bin"))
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
        if not (sdk_dir / "IR_station.dll").is_file():
            self.skipTest("SDK bin not available; set IR_SDK_ROOT or IR_SDK_BIN_DIR")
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


if __name__ == "__main__":
    unittest.main()
