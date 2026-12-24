"""Shared station selection for the Designer and Runner."""
from collections.abc import Iterator
import os
from pathlib import Path

MAX_STATION_SEARCH_PARENTS = 3


def _station_candidates(folder: Path, max_parents: int) -> Iterator[Path]:
    """Yield ``station*.json`` candidates in ``folder`` and up to ``max_parents`` parents."""
    current = folder
    for _ in range(max_parents + 1):
        yield current / "station.local.json"
        yield current / "config" / "station.local.json"
        yield current / "station.json"
        parent = current.parent
        if parent == current:
            break
        current = parent


def discover_station_config(
    *search_dirs: Path | str | None,
    max_parents: int = MAX_STATION_SEARCH_PARENTS,
) -> Path | None:
    """Locate a Workbench ``station.local.json`` without hardcoding any machine path.

    Search order: ``IR_STATION_CONFIG`` env var -> explicit dirs -> cwd ->
    ``Path.home()`` and its ``.ir_workbench`` / ``.ir_station`` sub dirs.
    Explicit dirs and the cwd are searched together with up to ``max_parents``
    parents (the same 3-level walk as
    ``ir_test_runner.direct_hardware.discover_local_station``), so a project nested
    below a solution root still finds the solution's ``station.local.json``.
    """
    env = os.environ.get("IR_STATION_CONFIG", "").strip()
    if env:
        candidate = Path(env).expanduser()
        if candidate.is_file():
            return candidate.resolve()

    walked: list[Path] = []
    for item in search_dirs:
        if item:
            walked.append(Path(item).resolve())
    walked.append(Path.cwd())
    home = Path.home()
    flat: list[Path] = [home / ".ir_workbench", home / ".ir_station", home]

    seen: set[str] = set()
    plan = [(folder, max_parents) for folder in walked] + [(folder, 0) for folder in flat]
    for folder, parents in plan:
        for candidate in _station_candidates(folder, parents):
            key = os.path.normcase(str(candidate))
            if key in seen:
                continue
            seen.add(key)
            if candidate.is_file():
                return candidate.resolve()
    return None
