"""Independent test-purpose scripts for the 2nd-class production test flow (13 items).

Each module exposes ``PURPOSE_ID``, ``TITLE``, ``run(ctx)`` and ``main(argv=None)``.
Run ``python -m purposes.pXX_name --help`` (with ``python/station`` on sys.path) for CLI.
"""
import importlib

PURPOSES = (
    ("p01", "p01_room_temp", "室温测试", 20.0),
    ("p02", "p02_cutoff", "关断测试", 20.0),
    ("p03", "p03_temp120", "120 度测试", 120.0),
    ("p04", "p04_gpol", "Gpol 测试", 70.0),
    ("p05", "p05_tint_scan", "积分时间扫描", 70.0),
    ("p06", "p06_half_well", "半阱查找", 20.0),
    ("p07", "p07_operating_point", "工作点测试", 20.0),
    ("p08", "p08_kb_nuc2", "KB 校正 2", 20.0),
    ("p09", "p09_power_consumption", "功耗计算", 20.0),
    ("p10", "p10_gjb_calc", "国军标计算", 20.0),
    ("p11", "p11_noise3d_calc", "3D 噪声计算", 20.0),
    ("p12", "p12_flicker", "闪元测试", 20.0),
    ("p13", "p13_shutdown", "停机", 20.0),
)

PURPOSE_IDS = tuple(item[0] for item in PURPOSES)


def purpose_module(purpose_id):
    for pid, module_name, _title, _temp in PURPOSES:
        if pid == purpose_id:
            return importlib.import_module(f"{__name__}.{module_name}")
    raise KeyError(f"unknown purpose {purpose_id!r}; expected one of {PURPOSE_IDS}")


def select(purpose_ids=None):
    if purpose_ids is None:
        return list(PURPOSES)
    wanted = set(purpose_ids)
    return [item for item in PURPOSES if item[0] in wanted]
