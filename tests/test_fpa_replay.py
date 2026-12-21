import json
from pathlib import Path

import numpy as np
import pytest

from ir_test_runner.drift_service import DriftPlan, load_recipe_json
from ir_test_runner.fpa_replay import replay, main


def test_chunked_fixed_reference_and_temporal_counts(tmp_path):
    data = np.zeros((10000, 4, 5), dtype=np.uint16)
    data[:, 1, 1] = 150
    data[32:36, 2, 3] = 200
    data[:, 0, 0] = 500
    data[:, 1, 2] = 70
    blind = np.zeros((4, 5), dtype=np.uint8)
    blind[0, 0] = 1
    path = tmp_path / "burst.npy"
    np.save(path, data)
    baseline = np.zeros_like(blind)
    expected = replay(data, baseline, blind, threshold_dn=70, min_hits=4, chunk_size=100)
    assert expected["temporal_pixels"] == 1
    assert expected["fixed_pixels"] == 1
    assert expected["reference_exceed_pixels"] == 2
    assert expected["transition_count"] == 2
    assert expected["valid_pixels"] == 19
    assert replay(np.load(path, mmap_mode="r"), baseline, blind, threshold_dn=70,
                  min_hits=4, chunk_size=32) == expected


def test_replay_cli_requires_independent_reference_and_no_overwrite(tmp_path):
    source = tmp_path / "frames.npy"
    output = tmp_path / "report.json"
    args = [str(source), str(output), "--threshold-dn", "70", "--min-hits", "5"]
    np.save(source, np.zeros((100, 4, 5), dtype=np.uint16))
    with pytest.raises(ValueError, match="200"):
        main(args)
    assert not output.exists()
    np.save(source, np.zeros((200, 4, 5), dtype=np.uint16))
    main(args)
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["eval_frames"] == 100
    assert result["source"] == "replay"
    assert result["reference"] == "first_100"
    with pytest.raises(FileExistsError):
        main(args)


def test_preheat_trial_and_long_run_budget():
    root = Path(__file__).resolve().parents[1] / "examples/ws1000-fpa-drift-flicker/recipe"
    plan = DriftPlan.from_dict(load_recipe_json(root / "warmup_10x100.sim.recipe.jsonc"))
    assert plan.slot_count == 10 and plan.slot_s == 120 and plan.preheat_s == 3600
    assert DriftPlan.from_dict(plan.to_dict()).preheat_hold_only
    assert plan.clock_source == "virtual" and not plan.save_raw_batches
    assert all(p.resolved_frames(plan) == 100 for p in plan.work_points)
    for interval, count in [(120, 150), (180, 100), (300, 60)]:
        data = load_recipe_json(root / "drift_flicker.recipe.jsonc")
        assert DriftPlan.from_dict(dict(data, slot_s=interval)).slot_count == count
