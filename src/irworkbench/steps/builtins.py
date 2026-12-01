"""Built-in starter steps: HM615 RAW drift replay (with frozen SDK) and Python script runner."""

from __future__ import annotations

import contextlib
import io
import time
from pathlib import Path
from typing import Any

import numpy as np

from ..analysis import frame_statistics, noise3d, noise3d_blind_pixels
from ..sdk import load_installed_sdk
from .base import StepCancelled, StepContext, TestStep

DEFAULT_D1_DIR = Path(
    r"E:\HM615Data\产品级测试\2511-09\温漂\1_环温20C_BB20C_帧频25Hz_Int37ms_5h测试\run_20260922_084654_534\int37000us_bb20p000C"
)
DEFAULT_D2_DIR = Path(
    r"E:\HM615Data\产品级测试\2511-09\温漂\2_环温20C_帧频25Hz_Int37ms_5h保温_黑体0-50°扫描\run_20260922_140028_629"
)
DEFAULT_SDK_PREFIX = Path(__file__).resolve().parents[3] / "dist" / "stage5" / "tc002a-bench-20261201" / "sdk"


def _load_u16_burst(burst_dir: Path, frames: int, height: int, width: int) -> np.ndarray:
    raw = np.fromfile(burst_dir / "frames.raw", dtype="<u2")
    expected = frames * height * width
    if raw.size != expected:
        raise ValueError(f"Unexpected raw size {raw.size} != {expected} in {burst_dir}")
    return raw.reshape((frames, height, width))


class Hm615DriftReplayStep(TestStep):
    """Stream 100-frame RAW bursts through frozen IR_analysis.dll."""

    step_id = "hm615_drift_replay"
    name = "5h 温漂百帧流式分析 (SDK)"
    description = "逐组读取百帧 frames.raw，可选 20/35°C 两点 K/B NUC，实时调用冻结 IR_analysis.dll 计算 3D 噪声。"
    default_params = {
        "data_dir": str(DEFAULT_D1_DIR),
        "calib_dir": str(DEFAULT_D2_DIR),
        "use_nuc": True,
        "interval_ms": 100,
        "max_bursts": 10,
    }

    def run(self, ctx: StepContext, params: dict[str, Any]) -> dict[str, Any]:
        data_dir = Path(params.get("data_dir") or DEFAULT_D1_DIR)
        calib_dir = Path(params.get("calib_dir") or DEFAULT_D2_DIR)
        use_nuc = bool(params.get("use_nuc", True))
        interval_s = max(0.0, float(params.get("interval_ms", 100)) / 1000.0)
        max_bursts = max(1, int(params.get("max_bursts", 10)))

        sdk_prefix = ctx.sdk_prefix or DEFAULT_SDK_PREFIX
        sdk = load_installed_sdk(sdk_prefix)
        ctx.on_log(f"Loaded SDK: {sdk.build_id}")

        burst_dirs = sorted(data_dir.glob("burst_*"))[:max_bursts]
        if not burst_dirs:
            raise FileNotFoundError(f"No burst_* directories found in {data_dir}")

        blind_mask = None
        calib = None
        if use_nuc and calib_dir.is_dir():
            if ctx.is_stopped():
                raise StepCancelled("HM615 drift replay cancelled")
            bb20 = sorted((calib_dir / "int37000us_bb20p000C").glob("burst_*"))[0]
            bb35 = sorted((calib_dir / "int37000us_bb35p000C").glob("burst_*"))[0]
            s20 = frame_statistics(sdk, _load_u16_burst(bb20, 100, 512, 640))
            if ctx.is_stopped():
                raise StepCancelled("HM615 drift replay cancelled")
            s35 = frame_statistics(sdk, _load_u16_burst(bb35, 100, 512, 640))
            if ctx.is_stopped():
                raise StepCancelled("HM615 drift replay cancelled")
            low_m, high_m, low_n = (s20.mean_map, s35.mean_map, s20.noise_map) if s35.mean_dn >= s20.mean_dn else (s35.mean_map, s20.mean_map, s35.noise_map)
            calib = noise3d_blind_pixels(
                sdk, low_m, high_m, low_n,
                response_lower_mul=0.5, response_upper_mul=1.5,
                noise_lower_mul=0.0, noise_upper_mul=2.0, k_epsilon=1e-6,
            )
            blind_mask = calib.total_blind_mask
            ctx.on_log(f"20/35°C NUC ready: blind={calib.bad_pixel_count}, b_avg={calib.b_avg_dn:.1f}")

        total = len(burst_dirs)
        for idx, bdir in enumerate(burst_dirs, start=1):
            if ctx.is_stopped():
                ctx.on_log("Stopped by user.")
                raise StepCancelled("HM615 drift replay cancelled")
            frames = _load_u16_burst(bdir, 100, 512, 640)
            stats = frame_statistics(sdk, frames)
            img = stats.mean_map
            if ctx.on_image is not None:
                ctx.on_image("analysis.org.mean_map", stats.mean_map)
            if calib is not None:
                img = calib.k_map * (img - calib.offset_reference_map) + calib.b_avg_dn
                if ctx.on_image is not None:
                    ctx.on_image("analysis.nuc.corrected", img)
            ctx.on_frame(img)

            n3d = noise3d(sdk, frames, blind_mask=blind_mask)
            row = {
                "ordinal": idx,
                "name": bdir.name,
                "mean_dn": round(stats.mean_dn, 2),
                "temporal_noise_dn": round(stats.temporal_noise_dn, 4),
                "noise3d_total": round(n3d.total_dn, 4),
                "noise3d_t": round(n3d.components_dn["t"], 4),
                "noise3d_basis": "raw_with_blind_mask",
            }
            ctx.history.append(row)
            ctx.on_point(row)
            ctx.on_progress(idx, total)
            ctx.on_log(f"[{idx}/{total}] {bdir.name}: mean={row['mean_dn']} DN, Δtotal={row['noise3d_total']}")
            if interval_s > 0 and idx < total:
                deadline = time.monotonic() + interval_s
                while time.monotonic() < deadline:
                    if ctx.is_stopped():
                        raise StepCancelled("HM615 drift replay cancelled")
                    time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))

        return {"completed": len(ctx.history), "total": total}


class PythonScriptStep(TestStep):
    """Execute user-supplied Python test script with NumPy and StepContext."""

    step_id = "python_script"
    name = "自定义 Python 测试脚本"
    description = "直接编写 Python 脚本访问 np、ctx.vars、ctx.history 与 ctx.emit_metric(name, val)。"
    default_params = {
        "code": (
            "# 可用变量: np, ctx, vars, history, emit_metric(name, val)\n"
            "x = np.linspace(1, 10, 10)\n"
            "for i, val in enumerate(x, start=1):\n"
            "    emit_metric('DemoCurve', float(val * 1.5), ordinal=i)\n"
            "vars['last_mean'] = float(x.mean())\n"
            "print(f'Executed {len(x)} points, mean={vars[\"last_mean\"]:.2f}')\n"
        )
    }

    def run(self, ctx: StepContext, params: dict[str, Any]) -> dict[str, Any]:
        if ctx.is_stopped():
            raise StepCancelled("Python script cancelled")
        code = str(params.get("code") or self.default_params["code"])
        env: dict[str, Any] = {
            "np": np,
            "ctx": ctx,
            "vars": ctx.vars,
            "history": ctx.history,
            "emit_metric": ctx.emit_metric,
            "is_stopped": ctx.is_stopped,
        }
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            exec(compile(code, "<irworkbench_step_script>", "exec"), env, env)
        out = buf.getvalue().strip()
        if out:
            for line in out.splitlines():
                ctx.on_log(line)
        if ctx.is_stopped():
            raise StepCancelled("Python script cancelled")
        return {"stdout": out, "vars": dict(ctx.vars)}
