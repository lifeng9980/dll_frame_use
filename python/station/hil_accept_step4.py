"""Step 4 live HIL acceptance: Case A (native CLI) + Case B (dual-supply power cycle, sim blackbody, 10x100 capture)."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

import os

STATION_DIR = Path(__file__).resolve().parent
USE_ROOT = STATION_DIR.parents[1]
SDK_ROOT = Path(os.environ.get("IR_SDK_ROOT") or (USE_ROOT.parent / "dll_frame"))
SIM_DIR = Path(os.environ.get("IR_SIM_DIR") or (SDK_ROOT / "simulators"))
sys.path.insert(0, str(STATION_DIR))
if str(SIM_DIR) not in sys.path:
    sys.path.insert(0, str(SIM_DIR))

from station_core import DEFAULT_STATION, Station, load_station  # noqa: E402  (Qt-free core)
from bench import sdk_connection_payload  # noqa: E402
from ir_sim_devices import Blackbody  # noqa: E402
from powers import expect_rating  # noqa: E402


def git_head(repo_dir: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            text=True,
        ).strip()
        dirty = bool(
            subprocess.check_output(["git", "-C", str(repo_dir), "status", "--porcelain"], text=True).strip()
        )
        return f"{out}{'-dirty' if dirty else ''}"
    except Exception:
        return "unknown"


def _require(condition, message):
    """Explicit acceptance check that ``python -O`` can never strip (unlike ``assert``)."""
    if not condition:
        raise RuntimeError(message)


#: Synthetic RAW replay geometry when no real replay directory is available.  The repository
#: sample ``dll_frame/examples/data/tc002a_640`` is untracked, so it must never be a default.
SYNTHETIC_RAW_FRAMES = 8
SYNTHETIC_RAW_WIDTH = 64
SYNTHETIC_RAW_HEIGHT = 64


def write_synthetic_raw_replay(directory, *, frames=SYNTHETIC_RAW_FRAMES,
                               width=SYNTHETIC_RAW_WIDTH, height=SYNTHETIC_RAW_HEIGHT):
    """Write a self-contained RAW16_LE replay set (``frames.raw`` + ``frames.csv``)."""
    import csv

    import numpy as np

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    pixels = np.arange(frames * height * width, dtype="<u2").reshape(frames, height, width)
    pixels.tofile(directory / "frames.raw")
    with (directory / "frames.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["frame_index", "width", "height", "stride_bytes", "pixel_format",
                         "bit_depth", "endianness", "sequence", "timestamp_ns", "time_origin",
                         "lost_frames"])
        for index in range(frames):
            writer.writerow([index, width, height, width * 2, "RAW16_LE", 16, "little",
                             index + 1, (index + 1) * 20_000_000, 1, 0])
    return directory


@contextmanager
def raw_replay_source(explicit=None):
    """Yield a usable RAW replay directory.

    An explicitly provided source (``--raw-source`` / ``IR_RAW_SOURCE_DIR``) is authoritative: when
    it does not exist or is not a directory this raises ``FileNotFoundError`` instead of silently
    measuring something else.  Only when nothing was specified is a temporary synthetic RAW16
    replay set generated (and removed again), so a checkout without the untracked
    ``examples/data/tc002a_640`` sample still runs the acceptance.
    """
    candidate = explicit if explicit is not None else os.environ.get("IR_RAW_SOURCE_DIR")
    if candidate:
        path = Path(candidate).resolve()
        if not path.is_dir():
            raise FileNotFoundError(f"RAW replay source 不存在或不是目录: {path}")
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="hil_raw_replay_") as tmp:
        yield write_synthetic_raw_replay(Path(tmp).resolve() / "raw_replay")


class SimBlackbodyServer:
    def __init__(self, temperature=20.0, stable=False):
        self.bb = Blackbody(tcp=True, temperature=temperature, stable=stable)
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def _serve(self):
        self.srv.settimeout(0.1)
        while not self.stop.is_set():
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.1)
                buf = b""
                while not self.stop.is_set():
                    try:
                        chunk = conn.recv(4096)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\r" in buf:
                        req, buf = buf.split(b"\r", 1)
                        reply = self.bb.handle(req)
                        if reply:
                            conn.sendall(reply)

    def close(self):
        self.stop.set()
        try:
            self.srv.close()
        except OSError:
            pass
        self.thread.join(2)


def build_native_cli_station(cfg: dict, raw_replay: Path, device_ids: tuple[str, ...]) -> dict:
    """Build native SDK station.json with one alias per physical device instance."""
    devices = {}
    for dev_id in device_ids:
        dev_cfg = cfg["devices"][dev_id]
        devices[dev_id] = {
            "kind": dev_cfg["driver"],
            "connection": sdk_connection_payload(dev_cfg),
        }
    return {
        "schemav": 1,
        "acquisition": {"backend": "raw_replay", "source": str(raw_replay), "valid_bits": 16},
        "devices": devices,
    }


def _rail_enabled_snapshot(cfg: dict) -> dict:
    """Read-only product-rail state (never writes; used to prove the CLI was read-only)."""
    station = Station(cfg, lambda _m: None)
    try:
        tel = station.telemetry()
    finally:
        station.close()
    return {role: bool(tel[role]["enabled"]) for role in ("detector_power", "cooler_power")}


def run_case_a_cli(cfg: dict, out_root: Path, raw_replay: Path | None = None) -> dict:
    """Case A (native CLI) against a guaranteed-usable RAW replay source."""
    with raw_replay_source(raw_replay) as replay:
        return _run_case_a_cli(cfg, out_root, replay)


def _run_case_a_cli(cfg: dict, out_root: Path, raw_replay: Path) -> dict:
    cli_exe = Path(cfg["sdk_dir"]) / "ir_run_recipe.exe"
    roles = cfg["roles"]
    det_role = roles["detector_power"]
    cool_role = roles["cooler_power"]
    dmm_role = roles["dmm"]

    station_obj = build_native_cli_station(
        cfg, raw_replay, tuple(dict.fromkeys((det_role["device"], cool_role["device"], dmm_role["device"])))
    )

    rails_before = _rail_enabled_snapshot(cfg)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        st_path = tmp_path / "station_cli.json"
        st_path.write_text(json.dumps(station_obj, indent=2), encoding="utf-8")

        checks = {}
        for role_name, role_cfg in (("detector_power", det_role), ("cooler_power", cool_role)):
            bad_rec = {
                "schemav": 1,
                "recipe_id": f"check-set-{role_name}",
                "limits": [],
                "steps": [
                    {
                        "id": "set_step",
                        "type": "power_set",
                        "device": role_cfg["device"],
                        "channel": role_cfg["channel"],
                        "voltage_v": 12.0,
                        "current_limit_a": 2.0,
                    }
                ],
            }
            rec_path = tmp_path / f"bad_{role_name}.json"
            rec_path.write_text(json.dumps(bad_rec), encoding="utf-8")
            proc = subprocess.run(
                [str(cli_exe), "--check", "--station", str(st_path), "--recipe", str(rec_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            _require(
                proc.returncode == 10,
                f"--check {role_name} expected 10 (IR_UNSUPPORTED), got {proc.returncode}: {proc.stderr}",
            )
            checks[role_name] = {"returncode": proc.returncode, "stderr": proc.stderr.strip()}

        # Read-only contract (same as the IT6332A Case A): the native CLI must NOT switch the
        # product rails -- every power transition goes through the interlocked Station (Case B).
        run_rec = {
            "schemav": 1,
            "recipe_id": "hil-case-a-cli-readonly",
            "limits": [],
            "steps": [
                {"id": "dp_rd1", "type": "power_read", "device": det_role["device"], "channel": det_role["channel"]},
                {"id": "udp_rd", "type": "power_read", "device": cool_role["device"], "channel": cool_role["channel"]},
                {"id": "dmm_rd", "type": "dmm_read", "device": dmm_role["device"], "mode": "diode", "set_mode": False},
                {"id": "cap", "type": "capture", "frames": 2, "frame_timeout_ms": 2000, "output": "batch"},
            ],
        }
        write_steps = [step for step in run_rec["steps"] if step["type"] in ("power_output", "power_set")]
        _require(not write_steps,
                 f"Case A 的产品电源必须只读，禁止 native 写步骤: {write_steps}")
        run_rec_path = tmp_path / "run_cli.json"
        run_rec_path.write_text(json.dumps(run_rec), encoding="utf-8")
        cli_out = out_root / "case_a_cli_out"
        proc = subprocess.run(
            [str(cli_exe), "--run", "--station", str(st_path), "--recipe", str(run_rec_path), "--output", str(cli_out)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        _require(proc.returncode == 0,
                 f"Case A CLI --run failed ({proc.returncode}): {proc.stdout}\n{proc.stderr}")
        cli_result = json.loads((cli_out / "result.json").read_text(encoding="utf-8"))
        _require(cli_result["run_status"] == "COMPLETED" and cli_result["cleanup_status"] == 0,
                 f"Case A CLI result is not COMPLETED/0: {cli_result.get('run_status')}/"
                 f"{cli_result.get('cleanup_status')}")

    # Read-only contract: the native CLI must not have changed either product rail.  The product
    # power switching itself is exercised by Case B (interlocked ``Station``) only.
    rails_after = _rail_enabled_snapshot(cfg)
    _require(rails_before == rails_after,
             f"Case A 的 native CLI 不得改变产品电源: before={rails_before} after={rails_after}")
    return {
        "checks_power_set_unsupported": checks,
        "run_recipe": run_rec,
        "rails_before": rails_before,
        "rails_after": rails_after,
        "cli_result": cli_result,
        "contract": "read_only_product_power",
    }


def run_case_a_mock_power_write(cfg: dict, out_root: Path,
                                raw_replay: Path | None = None) -> dict:
    """Pure-simulation acceptance of the native **general** power-write path.

    Case A keeps the product rails read-only, so the only place a native ``power_output`` write is
    exercised is the SDK's mock external-power plugin (``plugins/ir_test_power_driver.dll``).  No
    product device is present in this station: nothing real can be switched.

    Skipped (recorded, not failed) when the plugin is absent -- release customer packages do not
    ship it.
    """
    cli_exe = Path(cfg["sdk_dir"]) / "ir_run_recipe.exe"
    mock_dll = Path(cfg["sdk_dir"]) / "plugins" / "ir_test_power_driver.dll"
    if not cli_exe.is_file() or not mock_dll.is_file():
        return {"skipped": "native CLI or mock power plugin not available (development build only)"}

    def run_once(replay: Path) -> dict:
        station_obj = {
            "schemav": 1,
            "acquisition": {"backend": "raw_replay", "source": str(replay), "valid_bits": 16},
            "devices": {
                "mock_power": {
                    "kind": "external-power",
                    "connection": {"driver_path": str(mock_dll), "driver_id": "mock_power",
                                   "driver_config": {}},
                }
            },
        }
        recipe = {
            "schemav": 1,
            "recipe_id": "hil-case-a-mock-power-write",
            "limits": [],
            "steps": [
                {"id": "mock_rd1", "type": "power_read", "device": "mock_power", "channel": 1},
                {"id": "mock_on", "type": "power_output", "device": "mock_power", "channel": 1,
                 "enabled": True, "off_after_run": True},
                {"id": "mock_rd2", "type": "power_read", "device": "mock_power", "channel": 1},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            st_path = tmp_path / "station_mock_power.json"
            st_path.write_text(json.dumps(station_obj, indent=2), encoding="utf-8")
            rec_path = tmp_path / "run_mock_power.json"
            rec_path.write_text(json.dumps(recipe, indent=2), encoding="utf-8")
            cli_out = out_root / "case_a_mock_power_out"
            proc = subprocess.run(
                [str(cli_exe), "--run", "--station", str(st_path), "--recipe", str(rec_path),
                 "--output", str(cli_out)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            _require(proc.returncode == 0,
                     f"Mock power write --run failed ({proc.returncode}): "
                     f"{proc.stdout}\n{proc.stderr}")
            result = json.loads((cli_out / "result.json").read_text(encoding="utf-8"))
        _require(result["run_status"] == "COMPLETED" and result["cleanup_status"] == 0,
                 f"Mock power write result is not COMPLETED/0: "
                 f"{result.get('run_status')}/{result.get('cleanup_status')}")
        _require(result.get("command_ok") is True, "Mock power write did not acknowledge the write step")
        return {"run_recipe": recipe, "station_schema": station_obj, "cli_result": result}

    with raw_replay_source(raw_replay) as replay:
        return run_once(replay)



def run_case_a_it6332a_station(cfg: dict, out_root: Path, raw_replay: Path,
                               bench=None) -> dict:
    """Case A IT6332A read-only acceptance through the formal ``Station``/``Bench`` path.

    Contract (unchanged): one shared IT6332A instance, two distinct channels, product rails
    read-only, RAW16 replay for the frames, optional DMM read **before** the capture.

    Safety rules:
    * the caller's ``cfg`` is never mutated (a deep copy is adapted);
    * **every** power role must be safe for a read-only run: a shared device must already be
      ``attach`` (the run then takes no software lease) - a shared ``managed``/``manual`` role is
      refused with an explicit error instead of silently changing its authority;
    * pass/fail uses the **strict boolean** ``enabled`` only; the other readings are recorded and
      may legitimately drift (no setpoint contract exists on this path);
    * the original exception is propagated; ``close()`` failures never mask it.
    """
    from copy import deepcopy

    roles = cfg["roles"]
    det_role, cool_role = roles["detector_power"], roles["cooler_power"]
    if det_role["device"] != cool_role["device"]:
        raise ValueError(
            f"IT6332A Case A 要求 detector_power 与 cooler_power 共用同一物理实例，"
            f"当前为 {det_role['device']!r} 与 {cool_role['device']!r}")
    shared_dev_id = det_role["device"]
    if cfg["devices"][shared_dev_id]["driver"] != "it6332a":
        raise ValueError(
            f"IT6332A Case A 要求驱动为 'it6332a'，当前为 "
            f"{cfg['devices'][shared_dev_id]['driver']!r}")
    if det_role["channel"] == cool_role["channel"]:
        raise ValueError(
            f"IT6332A Case A 要求两路角色使用不同通道，当前均为 CH{det_role['channel']}")

    station_cfg = deepcopy(cfg)
    station_cfg["raw_source"] = str(raw_replay)
    station_cfg["allow_simulated_capture"] = True
    station_cfg["capture_requires_detector_power"] = False
    station_cfg["output_dir"] = str(Path(out_root) / "case_a_it6332a_station")

    station = Station(station_cfg, lambda _message: None)
    result = {"engine": "station",
              "channels": {"detector_power": det_role["channel"],
                           "cooler_power": cool_role["channel"]}}

    def _rail_enabled(role, reading):
        value = reading.get("enabled") if isinstance(reading, dict) else None
        if type(value) is not bool:  # noqa: E721 - bool identity is the contract
            raise RuntimeError(
                f"{role} 读回缺少布尔 enabled 字段（实际 {value!r}）；只读验收拒绝未知状态")
        return value

    try:
        devices_cfg = station_cfg.get("devices") or {}
        # A read-only run must be lease-free on *every* production power role.  A shared ``managed``
        # role would take a software write lease inside ``Station.run``, so it is refused instead of
        # being silently re-scoped.  ``Station.power_roles()`` is the real enumeration (no hardware).
        for role_name, role_cfg in station.power_roles().items():
            device_id = (role_cfg or {}).get("device")
            if device_id is None or not (devices_cfg.get(device_id) or {}).get("shared"):
                continue
            mode = (role_cfg or {}).get("mode", "managed")
            if mode != "attach":
                raise RuntimeError(
                    f"Case A 只读验收要求共享电源角色 {role_name} 为 attach 模式，当前为 {mode!r}；"
                    "拒绝在共享 managed 角色上运行（会建立软件写租约）。请显式改为 attach 后重试")
        if bench is not None:
            station.sdk = bench
        rails_before = {role: station.supply(role).read()
                        for role in ("detector_power", "cooler_power")}
        enabled_before = {role: _rail_enabled(role, reading) for role, reading in rails_before.items()}
        result["rails_before"] = rails_before
        dmm_role = (station_cfg.get("roles") or {}).get("dmm")
        # Optional DMM: only read through the historical diode (``set_mode=False``) semantics.
        result["dmm_before_capture_v"] = station.read_dmm() if dmm_role else None
        _pixels, report, attempt = station.run(
            [], {**station_cfg["settings"], "frames": 2, "discard": 0},
            station_cfg["profile"], point_id="case_a_it6332a_readonly",
            run_id="case_a_it6332a_readonly", archive_raw=False)
        rails_after = {role: station.supply(role).read()
                       for role in ("detector_power", "cooler_power")}
        result.update({
            "rails_after": rails_after,
            "enabled_before": enabled_before,
            "enabled_after": {role: _rail_enabled(role, rails_after[role])
                              for role in rails_after},
            "capture": {"status": report.get("status"),
                        "valid_frames": report.get("valid_frames"),
                        "attempt": str(attempt)},
            "archived": json.loads((attempt / "result.json").read_text(encoding="utf-8")),
        })
        _require(result["capture"]["status"] == "ok"
                 and result["capture"]["valid_frames"] == 2,
                 f"Station Case A 采集失败: {result['capture']}")
        # Only the strict boolean is a pass gate: the analogue readings may drift.
        _require(result["enabled_before"] == result["enabled_after"],
                 f"Case A 不得改变产品电源使能状态: {result['enabled_before']} -> "
                 f"{result['enabled_after']}")
        _require(not any(station.power_lease_held(role)
                         for role in station.power_roles()),
                 "Case A 只读运行不得持有软件写租约")
        result["leases_created"] = False
    except BaseException as primary_error:
        try:
            station.close()
        except Exception as close_error:  # recorded only; the primary error wins
            primary_error.add_note(f"Station close also failed: {close_error}")
        raise
    else:
        station.close()  # a failure here is a real, unmasked failure (non-zero exit)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--station", default=str(DEFAULT_STATION), help="Path to station config JSON")
    parser.add_argument("--case-a-it6332a", action="store_true",
                        help="Run only the read-only Station Case A for a multi-channel IT6332A")
    parser.add_argument("--raw-source", default=None, help="Optional RAW16 replay directory override")
    args = parser.parse_args(argv)

    t0_mono = time.monotonic()
    started_utc = datetime.now(timezone.utc).isoformat()
    free_bytes = shutil.disk_usage(USE_ROOT).free
    _require(free_bytes > 1024**3, f"Insufficient disk space: {free_bytes}")

    cfg = load_station(args.station)
    run_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    hil_root = USE_ROOT / "runs" / f"hil_step4_{run_tag}"
    hil_root.mkdir(parents=True)
    cfg["output_dir"] = str(hil_root / "attempts")
    (hil_root / "attempts").mkdir()

    if args.case_a_it6332a:
        raw_replay = Path(args.raw_source) if args.raw_source else None
        with raw_replay_source(raw_replay) as replay:
            res = run_case_a_it6332a_station(cfg, hil_root, replay)
        summary = {
            "started_utc": started_utc,
            # The read-only semantics are unchanged; the engine is now the Station/Bench path.
            "mode": "case_a_it6332a_readonly",
            "station": str(Path(args.station).resolve()),
            "case_a_it6332a_station": res,
            "finished_utc": datetime.now(timezone.utc).isoformat(),
            "total_duration_sec": round(time.monotonic() - t0_mono, 2),
        }
        summary_path = hil_root / "hil_summary.json"
        summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[PASS] Case A IT6332A read-only completed -> {summary_path}")
        return summary_path

    # 0. Initial read-only snapshot
    s0 = Station(cfg, lambda m: print(f"[SNAP] {m}"))
    try:
        initial_tel = s0.telemetry()
    finally:
        s0.close()
    for role in ("detector_power", "cooler_power"):
        _require(isinstance(initial_tel[role], dict), f"Initial {role} read failed: {initial_tel[role]}")
        expect_rating(initial_tel[role])
    initial_enabled = {
        "detector_power": bool(initial_tel["detector_power"]["enabled"]),
        "cooler_power": bool(initial_tel["cooler_power"]["enabled"]),
    }
    print(f"[INIT] initial_enabled={initial_enabled}, dmm={initial_tel['dmm']}")

    bb_srv = None
    station = None
    dp_dev_id = cfg["roles"]["detector_power"]["device"]
    summary = {
        "started_utc": started_utc,
        "versions": {
            "dll_frame_commit": git_head(SDK_ROOT),
            "dll_frame_use_commit": git_head(USE_ROOT),
            "dp100_bridge": str(cfg["devices"][dp_dev_id]["connection"].get("driver_path", "")),
        },
        "blackbody_source_notice": "Blackbody is simulated via dll_frame/simulators/ir_sim_devices.py (DOC058 TCP); all other devices (FX3, COM5, DP100, UDP6730 COM6, DMM6500) are real hardware.",
        "initial_telemetry": initial_tel,
        "case_a_cli": None,
        "case_b": {},
    }

    restore_errors = []
    try:
        # Case A: Native CLI
        print("=== Case A: Native ir_run_recipe.exe ===")
        raw_override = Path(args.raw_source) if args.raw_source else None
        summary["case_a_cli"] = run_case_a_cli(cfg, hil_root, raw_replay=raw_override)
        print("[PASS] Case A completed (read-only product power)")
        # The native general power-write path is accepted only against the mock plugin: no product
        # rail is switched outside the interlocked Station lifecycle.
        summary["case_a_mock_power_write"] = run_case_a_mock_power_write(
            cfg, hil_root, raw_replay=raw_override)
        if summary["case_a_mock_power_write"].get("skipped"):
            print(f"[SKIP] Mock power write: {summary['case_a_mock_power_write']['skipped']}")
        else:
            print("[PASS] Case A mock power write (pure simulation)")

        # Case B: Python Station HIL
        print("=== Case B: Python Station HIL ===")
        bb_srv = SimBlackbodyServer(temperature=20.0, stable=False).start()
        cfg["devices"]["blackbody_main"] = {
            "driver": "pcn7-lt",
            "source": "simulated",
            "connection": {"type": "tcp", "host": "127.0.0.1", "tcp_port": bb_srv.port},
        }
        cfg["roles"]["blackbody"] = {"device": "blackbody_main"}

        station = Station(cfg, lambda m: print(f"[HIL] {m}"))
        # B1: Dual-supply power-off & power-on recovery
        print("--- B1: Dual-supply power-off & power-on recovery ---")
        station.release_detector()
        tel_pre = station.telemetry()
        b1_log = {"pre": tel_pre}
        if tel_pre["detector_power"]["enabled"]:
            b1_log["detector_off"] = station.output("detector_power", False)
        if tel_pre["cooler_power"]["enabled"]:
            b1_log["cooler_off"] = station.output("cooler_power", False)

        # Power-on sequence: cooler first, wait + DMM read, then detector
        b1_log["cooler_on"] = station.output("cooler_power", True)
        time.sleep(2.0)
        dmm_id = cfg["roles"]["dmm"]["device"]
        b1_log["cooler_on_dmm_v"] = station.bench().read_dmm(dmm_id, cfg["devices"][dmm_id])
        b1_log["detector_on"] = station.output("detector_power", True)

        _, b1_rep, b1_att = station.run(
            cfg["steps"],
            {**cfg["settings"], "frames": 8, "discard": 12},
            cfg["profile"],
            point_id="B1_init",
            run_id=f"hil_{run_tag}",
            read_dmm=True,
        )
        _require(b1_rep["status"] == "ok" and b1_rep["valid_frames"] == 8,
                 f"B1 init failed: status={b1_rep.get('status')} valid_frames={b1_rep.get('valid_frames')}")
        _require(b1_rep["uniform_frame_indices"] == [],
                 f"Uniform frames in B1: {b1_rep['uniform_frame_indices']}")
        b1_log["init_attempt"] = str(b1_att)
        b1_log["init_report"] = b1_rep
        summary["case_b"]["b1_power_cycle_recovery"] = b1_log
        print(f"[PASS] B1: 8 frames OK, noise={b1_rep['temporal_noise_dn']:.3f} DN, dmm={b1_rep['dmm_voltage_v']:.5f} V")

        # B2: Simulated blackbody fault injection + re-stabilization ordering with live FX3
        print("--- B2: Simulated blackbody fault & re-stabilization ordering ---")
        bb_srv.bb.stable = False
        b2_unstable_err = None
        try:
            station.run(
                ["timing"],
                {**cfg["settings"], "frames": 4, "discard": 12},
                cfg["profile"],
                point_id="B2_bb_unstable",
                run_id=f"hil_{run_tag}",
                blackbody_target={
                    "target_c": 20.0,
                    "tolerance_c": 0.1,
                    "stable_window_ms": 200,
                    "timeout_ms": 500,
                    "require_device_stable": True,
                },
            )
        except Exception as err:
            b2_unstable_err = str(err)
        _require(b2_unstable_err is not None, "Expected unstable blackbody to fail")

        bb_srv.bb.stable = True
        bb_srv.bb.actual = 22.0

        def _recover_bb():
            time.sleep(0.35)
            bb_srv.bb.actual = 20.0

        rt = threading.Thread(target=_recover_bb, daemon=True)
        rt.start()
        _, b2_rep, b2_att = station.run(
            ["timing"],
            {**cfg["settings"], "frames": 4, "discard": 12},
            cfg["profile"],
            point_id="B2_bb_restabilized",
            run_id=f"hil_{run_tag}",
            blackbody_target={
                "target_c": 20.0,
                "tolerance_c": 0.1,
                "stable_window_ms": 250,
                "timeout_ms": 2500,
                "require_device_stable": True,
            },
            read_dmm=True,
        )
        rt.join(2)
        _require(b2_rep["status"] == "ok" and b2_rep["blackbody"]["source"] == "simulated",
                 f"B2 restabilized run failed: {b2_rep.get('status')} / {b2_rep.get('blackbody')}")
        _require(b2_rep["capture_started_mono_ns"] >= b2_rep["blackbody"]["stabilized_mono_ns"],
                 "B2 capture started before the blackbody stability window closed")
        summary["case_b"]["b2_blackbody_sim"] = {
            "unstable_error": b2_unstable_err,
            "restabilized_attempt": str(b2_att),
            "capture_started_mono_ns": b2_rep["capture_started_mono_ns"],
            "blackbody": b2_rep["blackbody"],
        }
        print("[PASS] B2: unstable blocked capture; re-stabilized first frame strictly after stable window")

        # B3: 10 batches x 100 frames (A=1000 -> B=5000 -> A=1000 -> 7x B=5000)
        print("--- B3: 10 batches x 100 frames live capture + power-preserving retest ---")
        off_baseline = {
            r: station.supply(r).power_off_commands for r in ("detector_power", "cooler_power")
        }
        plan = [
            ("B01_A_1000us", 1000),
            ("B02_B_5000us", 5000),
            ("B03_A_retest_1000us", 1000),
            *[(f"B{i:02d}_B_5000us", 5000) for i in range(4, 11)],
        ]
        batches_summary = []
        raw_bytes_total = 0
        pixel_ptrs = set()
        for pt_id, integ_us in plan:
            s_batch = {**cfg["settings"], "integration_us": integ_us, "frames": 100, "discard": 12}
            _, rep, att = station.run(
                ["timing"],
                s_batch,
                cfg["profile"],
                point_id=pt_id,
                run_id=f"hil_{run_tag}",
                blackbody_target={
                    "target_c": 20.0,
                    "tolerance_c": 0.1,
                    "stable_window_ms": 150,
                    "timeout_ms": 3000,
                    "require_device_stable": True,
                },
                read_dmm=True,
            )
            _require(rep["status"] == "ok" and rep["valid_frames"] == 100,
                     f"{pt_id} capture failed: status={rep.get('status')} "
                     f"valid_frames={rep.get('valid_frames')}")
            raw_size = (att / "frames.raw").stat().st_size
            raw_bytes_total += raw_size
            pixel_ptrs.add(station.bench()._batch_cache[1].ctypes.data)
            batches_summary.append({
                "point_id": pt_id,
                "integration_us": integ_us,
                "attempt_dir": str(att),
                "valid_frames": rep["valid_frames"],
                "raw_bytes": raw_size,
                "mean_dn": rep["mean_dn"],
                "temporal_noise_dn": rep["temporal_noise_dn"],
                "uniform_frame_indices": rep["uniform_frame_indices"],
                "dmm_voltage_v": rep["dmm_voltage_v"],
                "power_telemetry": rep["power_telemetry"],
                "blackbody_actual_c": rep["blackbody"]["actual_c"],
                "blackbody_source": rep["blackbody"]["source"],
                "acknowledged_commands": rep["acknowledged_commands"],
            })
            print(
                f"  [{pt_id}] 100 frames OK | mean={rep['mean_dn']:.1f} | "
                f"noise={rep['temporal_noise_dn']:.3f} DN | dmm={rep['dmm_voltage_v']:.5f} V"
            )

        off_after = {
            r: station.supply(r).power_off_commands for r in ("detector_power", "cooler_power")
        }
        off_delta = {r: off_after[r] - off_baseline[r] for r in off_baseline}
        _require(off_delta == {"detector_power": 0, "cooler_power": 0},
                 f"Unexpected power-off during B3: {off_delta}")
        _require(raw_bytes_total == 10 * 100 * 512 * 640 * 2,
                 f"Unexpected RAW total bytes: {raw_bytes_total}")
        _require(len(pixel_ptrs) == 1,
                 f"Expected single reused pixel buffer across 10 batches, got {len(pixel_ptrs)}")

        summary["case_b"]["b3_10x100_capture"] = {
            "total_batches": len(batches_summary),
            "total_valid_frames": sum(b["valid_frames"] for b in batches_summary),
            "total_raw_bytes": raw_bytes_total,
            "reused_pixel_buffer_count": len(pixel_ptrs),
            "power_off_commands_delta_during_b3": off_delta,
            "batches": batches_summary,
        }
        print(f"[PASS] B3: 10 batches x 100 frames = 1000 frames ({raw_bytes_total / (1024**2):.2f} MiB), off_delta={off_delta}")
    finally:
        # B4: Safe restore to initial power states
        print("--- B4: Restoring initial power states ---")
        try:
            if station is None:
                station = Station(cfg, lambda m: print(f"[RESTORE] {m}"))
            station.release_detector()
            cur = station.telemetry()
            cur_det = cur["detector_power"]["enabled"] if isinstance(cur["detector_power"], dict) else None
            cur_cool = cur["cooler_power"]["enabled"] if isinstance(cur["cooler_power"], dict) else None

            if cur_det is None or cur_cool is None:
                restore_errors.append(f"Cannot confirm supply state before restore: {cur}")
            else:
                if initial_enabled["cooler_power"] and not cur_cool:
                    station.output("cooler_power", True)
                if initial_enabled["detector_power"] and not cur_det:
                    station.output("detector_power", True)
                if not initial_enabled["detector_power"] and cur_det:
                    station.output("detector_power", False)
                if not initial_enabled["cooler_power"] and cur_cool:
                    station.output("cooler_power", False)
            summary["case_b"]["b4_restore_telemetry"] = station.telemetry()
        except Exception as err:
            restore_errors.append(str(err))
        finally:
            if station is not None:
                try:
                    station.close()
                except Exception as err:
                    restore_errors.append(str(err))
            if bb_srv is not None:
                bb_srv.close()
            summary["restore_errors"] = restore_errors
            summary["finished_utc"] = datetime.now(timezone.utc).isoformat()
            summary["total_duration_sec"] = round(time.monotonic() - t0_mono, 2)
            summary_path = hil_root / "hil_summary.json"
            summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"[DONE] HIL summary written to {summary_path} (duration={summary['total_duration_sec']}s)")

    if restore_errors:
        raise RuntimeError(f"Restore errors: {restore_errors}")


if __name__ == "__main__":
    main()
