import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from bench import Bench, commands, read_profile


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


if __name__ == "__main__":
    unittest.main()
