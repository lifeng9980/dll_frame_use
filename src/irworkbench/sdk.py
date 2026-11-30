"""Lazy access to the one frozen, installed official IR SDK pair."""
from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import os
from pathlib import Path
import sys
import threading
from types import ModuleType
from typing import Any

FROZEN_SDK_COMMIT = "24dc33abc50783ba61bd34c65a7549f2ec851338"
DEFAULT_SDK_PREFIX = Path(os.environ.get("TEMP", os.environ.get("TMP", "/tmp"))) / (
    "ir-adr03-sdk-24dc33a-win/install-windows-release")
_IMPORT_LOCK = threading.RLock()


@dataclass(frozen=True)
class InstalledSdk:
    binding: ModuleType
    libraries: Any
    build_id: str


def _installed_binding(package: Path) -> ModuleType:
    """Import by installed path, without changing sys.path or replacing resident bindings."""
    for name, module in tuple(sys.modules.items()):
        if name != "irsdk" and not name.startswith("irsdk."):
            continue
        relative = name.split(".")[1:]
        expected = package.joinpath(*relative).with_suffix(".py") if relative else package / "__init__.py"
        origin = getattr(module, "__file__", None)
        if origin is None or Path(origin).resolve() != expected.resolve():
            raise ImportError(
                f"{name} is already loaded from {origin!r}; expected {expected}. "
                "Restart the process to use the frozen installed SDK.")
        if name == "irsdk":
            paths = getattr(module, "__path__", ())
            if [Path(p).resolve() for p in paths] != [package]:
                raise ImportError(f"irsdk is already loaded with a foreign package path: {paths}")
    if "irsdk" in sys.modules:
        return sys.modules["irsdk"]
    spec = importlib.util.spec_from_file_location(
        "irsdk", package / "__init__.py", submodule_search_locations=[str(package)])
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot import official SDK binding from {package}")
    module = importlib.util.module_from_spec(spec)
    previous = set(sys.modules)
    sys.modules["irsdk"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        for name in set(sys.modules) - previous:
            if name == "irsdk" or name.startswith("irsdk."):
                del sys.modules[name]
        raise
    return module


def load_installed_sdk(prefix: Path | str) -> InstalledSdk:
    """Load the installed official binding and pair; no discovery or legacy fallback.

    The official loader verifies the native modules' actual on-disk locations, ABI and
    paired Build ID. The workbench additionally pins the clean source commit. Call only
    from an operation needing the SDK; importing this module performs no native loading.
    """
    prefix = Path(prefix).expanduser().resolve()
    package = prefix / "bindings/python/irsdk"
    library_dir = prefix / "bin"
    required = [package / name for name in ("__init__.py", "abi.py", "loader.py")]
    required += [library_dir / name for name in ("IR_station.dll", "IR_analysis.dll")]
    for path in required:
        if not path.is_file():
            raise FileNotFoundError(f"Frozen SDK install is incomplete at {prefix}: missing {path}")
    with _IMPORT_LOCK:
        binding = _installed_binding(package)
        libraries = binding.load_sdk(library_dir)
        if Path(libraries.library_dir).resolve() != library_dir.resolve():
            raise RuntimeError(
                f"SDK loaded from incorrect directory {libraries.library_dir}; expected {library_dir}")
        build_id = libraries.build_id
        tokens = build_id.split("|") if isinstance(build_id, str) else []
        if len(tokens) != 6 or tokens[1] != FROZEN_SDK_COMMIT[:12]:
            raise RuntimeError(
                f"Expected clean frozen SDK {FROZEN_SDK_COMMIT[:12]}, got Build ID {build_id!r}")
        return InstalledSdk(binding, libraries, build_id)
