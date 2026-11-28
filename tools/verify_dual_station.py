"""Run the same application acceptance against either local virtual HIL profile.

This lives in the station-app repository (``dll_frame_use``) because it drives the station
application itself, not the SDK: it imports :class:`station_core.Station`, the ctypes
``PowerReading`` from :mod:`sdk_binding` and talks to the virtual station's loopback HTTP
control port. HTTP(S) proxies are bypassed for ``127.0.0.1`` so a corporate proxy cannot
intercept the local control API.

Every check goes through :func:`_require` (``RuntimeError``) instead of ``assert`` so that
``python -O`` cannot strip the virtual-HIL or power-off safety checks.

The script consumes a dedicated **virtual HIL** station profile (``connection.type`` values
mapped onto the loopback serial/TCP endpoints created by ``ir_virtual_station.py --mode
serial-map``), e.g. ``<virtual-hil>\\station.split-pcn.json`` for the split-PCN topology and
``<virtual-hil>\\station.fpa-dcn.json`` for the single-supply FPA topology.

``config/bench.example.jsonc`` is the real dual-system bench template, not a virtual profile:
it only becomes usable here after selecting one of its systems with ``--system-id``
(``split_station`` / ``fpa_station``) *and* pointing its endpoints at the virtual station.

Usage (start ``ir_virtual_station.py --mode serial-map`` first):

    python tools/verify_dual_station.py split <virtual-hil>\\station.split-pcn.json
    python tools/verify_dual_station.py fpa   <virtual-hil>\\station.fpa-dcn.json \\
        --output out/verification.fpa.json
"""

import argparse
import ctypes as c
import json
import math
import os
from pathlib import Path
import sys
from urllib.request import Request, build_opener, ProxyHandler


def _resolve_station_app(explicit):
    if explicit:
        return Path(explicit).resolve()
    env = os.environ.get("IR_STATION_APP")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parents[1]


# Loopback control API: never route through an environment-configured HTTP proxy.
_OPENER = build_opener(ProxyHandler({}))


def _require(condition, message):
    """Raise ``RuntimeError`` when a virtual-HIL expectation fails (never stripped by ``-O``)."""
    if not condition:
        raise RuntimeError(message)


def control(base_url, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    with _OPENER.open(Request(base_url + path, data=data), timeout=3) as reply:
        return json.load(reply)


def reject(action, expected):
    try:
        action()
    except RuntimeError as error:
        if expected not in str(error):
            raise
        return str(error)
    _require(False, "expected RuntimeError: " + expected)
    return ""  # unreachable: _require always raises here


def check_virtual_config(cfg, layout, endpoints):
    def device(role):
        return cfg["devices"][cfg["roles"][role]["device"]]

    for role, client, server in (("detector", "COM16", "COM17"), ("dmm", "COM14", "COM15")):
        _require(device(role)["connection"].get("port") == client,
                 f"{role} must be mapped to the virtual serial endpoint {client}")
        _require(endpoints[role]["port"] == server,
                 f"{role} virtual server must listen on {server}")
    _require(device("cooler_power")["connection"].get("port") == "COM10",
             "cooler_power must be mapped to the virtual serial endpoint COM10")
    _require(endpoints["power"]["port"] == "COM11", "power virtual server must listen on COM11")
    det, bb = device("detector_power"), device("blackbody")
    channels = tuple(cfg["roles"][role]["channel"] for role in ("cooler_power", "detector_power"))
    _require(cfg["capture_requires_detector_power"] and cfg["allow_simulated_capture"],
             "capture_requires_detector_power and allow_simulated_capture must be enabled")
    if layout == "split":
        _require(channels == (1, 1), f"split layout channels must be (1, 1), got {channels}")
        _require(det["driver"] == "external-power", "split detector_power must use external-power")
        _require(det["connection"]["driver_id"] == "mock_power",
                 "split detector_power driver_id must be mock_power")
        _require(Path(det["connection"]["driver_path"]).name.lower() == "ir_test_power_driver.dll",
                 "split detector_power driver_path must be ir_test_power_driver.dll")
        _require(device("cooler_power")["driver"] == "udp6730",
                 "split cooler_power must use udp6730")
        _require(device("cooler_power")["connection"]["baud_rate"] == 9600,
                 "split cooler_power baud_rate must be 9600")
        _require(bb["driver"] == "pcn7-lt", "split blackbody must use pcn7-lt")
        _require(bb["connection"]["host"] == "127.0.0.1", "split blackbody host must be 127.0.0.1")
        _require(bb["connection"]["tcp_port"] == 2101, "split blackbody tcp_port must be 2101")
    else:
        _require(channels == (1, 2), f"fpa layout channels must be (1, 2), got {channels}")
        _require(det["driver"] == "it6332a", "fpa detector_power must use it6332a")
        _require(det is device("cooler_power"),
                 "fpa layout must share one it6332a device across both power roles")
        _require(det["connection"]["baud_rate"] == 115200, "fpa it6332a baud_rate must be 115200")
        _require(cfg["roles"]["detector_power"]["expected_current_a"] == 1.5,
                 "fpa detector_power expected_current_a must be 1.5")
        _require(bb["driver"] == "dcn1000", "fpa blackbody must use dcn1000")
        _require(bb["connection"]["port"] == "COM20", "fpa blackbody port must be COM20")
        _require(endpoints["blackbody"]["port"] == "COM21",
                 "fpa blackbody virtual server must listen on COM21")


def verify(cfg, layout, station, base_url):
    settings = dict(cfg["settings"], discard=0)
    results = {"layout": layout, "raw_source": cfg["raw_source"]}
    bench = station.bench()
    roles = cfg["roles"]
    devices = cfg["devices"]

    def run(point, steps=(), count=8, **kwargs):
        _, report, attempt = station.run(
            list(steps), dict(settings, frames=count), cfg["profile"], point_id=point, **kwargs
        )
        _require(report["valid_frames"] == count,
                 f"{point}: expected {count} valid frames, got {report['valid_frames']}")
        return report, attempt

    def detector_write_timeout():
        det_id = roles["detector"]["device"]
        handle = bench.open_device(det_id, devices[det_id])
        try:
            byte = (c.c_uint8 * 1)(8)
            return reject(lambda: bench.call("IR_SetDetectorRegister", handle, 0x65, byte, 1), "(7)")
        finally:
            bench.close_detector(det_id)

    frames_before = control(base_url, "/state")["detector"]["frames_received"]
    for role in ("cooler_power", "detector_power"):
        ref = roles[role]
        supply_id = ref["device"]
        if layout == "fpa":
            handle = bench.open_device(supply_id, devices[supply_id])
            first = PowerReading()
            bench.call("IR_SetPowerChannel", handle, ref["channel"], ref["expected_voltage_v"],
                       ref["expected_current_a"], c.byref(first))
        state = station.supply(role).read()
        _require(not state["enabled"], f"{role} must start disabled")
        _require(math.isclose(state["set_current"], ref["expected_current_a"]),
                 f"{role} set_current must be {ref['expected_current_a']}, got "
                 f"{state['set_current']}")
    _require(abs(station.telemetry()["dmm"] - 0.500) < 1e-6,
             "DMM diode voltage must read 0.500 V with all outputs off")
    results["control_while_off"] = detector_write_timeout()

    cooler = station.output("cooler_power", True)["cooler_power"]
    _require(cooler["enabled"], "cooler_power must be enabled after output('cooler_power', True)")
    _require(not station.supply("detector_power").read()["enabled"],
             "detector_power must stay off when only the cooler is enabled")
    _require(abs(station.telemetry()["dmm"] - 1.080) < 1e-6,
             "DMM diode voltage must read 1.080 V with the cooler on")
    station.output("detector_power", True)
    power_id = roles["detector_power"]["device"]
    if layout == "split":
        bench.call("IR_CloseDevice", bench.handles.pop(power_id))
        _require(station.supply("detector_power").read()["enabled"],
                 "split detector_power must stay enabled after the bridge handle is dropped")
        _require(control(base_url, "/state")["detector"]["powered"],
                 "virtual detector must report powered in the split layout")
    else:
        _require(list(bench.handles).count(power_id) == 1,
                 "fpa layout must hold exactly one shared it6332a handle")

    report, _ = run("initialize", cfg["steps"], read_dmm=True)
    _require(report["dmm_voltage_v"] == 1.080,
             f"initialize dmm_voltage_v must be 1.080, got {report['dmm_voltage_v']}")
    _require(report["blackbody"]["source"] == "simulated",
             "virtual HIL blackbody must report source == 'simulated'")
    _require(report["capture_started_mono_ns"] >= report["blackbody"]["stabilized_mono_ns"],
             "capture must start after the blackbody reports stable")
    acknowledged = sum(map(len, report["acknowledged_commands"].values()))
    _require(acknowledged == 25, f"initialize must acknowledge 25 commands, got {acknowledged}")
    received = control(base_url, "/state")["detector"]["frames_received"]
    _require(received == frames_before + 25,
             f"virtual detector must receive 25 frames, got {received - frames_before}")
    results["power"] = report["power_telemetry"]
    results["blackbody"] = {key: report["blackbody"][key]
                            for key in ("target_c", "actual_c", "device_stable")}
    results["dmm_cooler_on_v"] = report["dmm_voltage_v"]
    repeat, _ = run("powered_retest")
    results["retest_off_delta"] = {
        role: repeat["power_commands"][role]["off_commands"] - report["power_commands"][role]["off_commands"]
        for role in ("cooler_power", "detector_power")
    }
    _require(results["retest_off_delta"] == {"cooler_power": 0, "detector_power": 0},
             f"powered retest must not cycle power, got {results['retest_off_delta']}")

    control(base_url, "/fault", {"blackbody_unstable": True})
    try:
        fault_cfg = dict(cfg["blackbody_target"], timeout_ms=600)
        results["blackbody_fault"] = reject(
            lambda: run("blackbody_fault", blackbody_target=fault_cfg), "IR_WaitBlackbodyStable"
        )
    finally:
        control(base_url, "/fault", {"reset": True})

    station.output("detector_power", False)
    _require(station.supply("cooler_power").read()["enabled"],
             "cooler_power must stay enabled after detector_power is switched off")
    _require(abs(station.telemetry()["dmm"] - 1.080) < 1e-6,
             "DMM diode voltage must still read 1.080 V with only the cooler on")
    det = control(base_url, "/state")["detector"]
    _require(not det["powered"], "virtual detector must report powered == false")
    _require(not det["registers"], "virtual detector registers must be cleared after power off")
    _require(not station.applied, "station must clear applied command state after power off")
    # Prior detector power-off closed the camera; start_camera() reopens raw_source from frame 0.
    _require(bench.camera is None,
             "detector power-off must close the capture source (bench.camera is not None)")
    _require(roles["detector"]["device"] not in bench.handles,
             "detector power-off must release the detector device handle")
    results["control_after_power_off"] = detector_write_timeout()
    results["capture_while_off"] = reject(lambda: run("powered_off"), "detector_power")
    results["preview_while_off"] = reject(station.preview, "detector_power")

    station.output("detector_power", True)
    rerun, attempt = run("reinitialize_1000", cfg["steps"], count=1000)
    acknowledged = sum(map(len, rerun["acknowledged_commands"].values()))
    _require(acknowledged == 25,
             f"reinitialize must acknowledge 25 commands, got {acknowledged}")
    _require((attempt / "frames.raw").stat().st_size == 655360000,
             "reinitialize_1000 must archive exactly 655,360,000 bytes of RAW16")
    received = control(base_url, "/state")["detector"]["frames_received"]
    _require(received == frames_before + 50,
             f"virtual detector must receive 50 frames in total, got {received - frames_before}")
    results["recovery"] = {"frames": rerun["valid_frames"], "init_ack": 25, "attempt": str(attempt)}
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("layout", choices=("split", "fpa"))
    parser.add_argument("station", type=Path,
                        help="Virtual HIL station json (e.g. <virtual-hil>/station.split-pcn.json)")
    parser.add_argument("--station-app", default=None,
                        help="Path to station app repo (or set IR_STATION_APP)")
    parser.add_argument("--system-id", default=None,
                        help="Select config['systems'][<id>]; required by multi-system templates "
                             "such as config/bench.example.jsonc (split_station / fpa_station)")
    parser.add_argument("--control-port", type=int, default=29101,
                        help="Virtual station HTTP control port")
    parser.add_argument("--output", type=Path, default=None,
                        help="Optional summary JSON output path")
    args = parser.parse_args(argv)

    app_root = _resolve_station_app(args.station_app)
    sys.path.insert(0, str(app_root / "python" / "station"))
    from station_core import Station, load_station
    global PowerReading
    from sdk_binding import PowerReading

    base_url = f"http://127.0.0.1:{args.control_port}"
    cfg = load_station(args.station, system_id=args.system_id)
    initial = control(base_url, "/state")
    check_virtual_config(cfg, args.layout, initial["endpoints"])
    _require(not initial["detector"]["powered"], "virtual detector must start powered == false")
    _require(initial["dmm"]["value"] == 0.5, "virtual DMM must start at 0.5 V")
    station = Station(cfg, lambda _message: None)
    try:
        summary = verify(cfg, args.layout, station, base_url)
    finally:
        try:
            station.output("detector_power", False)
        finally:
            try:
                station.output("cooler_power", False)
            finally:
                station.close()

    final = control(base_url, "/state")
    _require(not final["detector"]["powered"], "detector must be off at the end of the run")
    _require(not final["detector"]["registers"], "detector registers must be cleared at the end")
    _require(final["dmm"]["value"] == 0.5, "DMM must return to 0.5 V at the end of the run")
    summary["final"] = {"detector_off": True, "cooler_off": True, "dmm_diode_v": final["dmm"]["value"]}
    path = args.output or (args.station.resolve().parent / f"verification.{args.layout}.json")
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"VIRTUAL_HIL_PASS {args.layout} {path}")


if __name__ == "__main__":
    main()
