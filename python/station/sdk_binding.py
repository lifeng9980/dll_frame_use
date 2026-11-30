"""Official ``irsdk`` binding for the IR SDK pure C ABI, plus station-app traceability helpers.

Why this module exists
- The station app must never re-declare ``ctypes`` structures or DLL signature tables: the
  single source of truth is the SDK-shipped ``irsdk`` package
  (``<sdk-prefix>/bindings/python/irsdk``, installed with ``pip install <sdk>/bindings/python``).
- This module therefore *re-exports* every struct, enum, constant, ``EXPECTED_SIZES`` entry,
  signature table and loader from ``irsdk`` and adds only the station-app conveniences:
  short structure aliases (``Array`` / ``Batch`` / ``PowerReading`` ...), ``sdk_dir`` on the
  loaded library pair, and the run/report traceability helpers.

``irsdk`` discovery order
1. An already importable ``irsdk`` on ``sys.path`` (``pip install``-ed or set up by the caller).
2. ``$IRSDK_DIR`` / ``$IR_SDK_ROOT`` pointing at an installed SDK prefix; both
   ``<root>/bindings/python`` and the CMake package layouts (``<pkg>/cmake``,
   ``<prefix>/lib/cmake/IRSDK``) are accepted.
3. The sibling development checkout ``<this repo>/../dll_frame/bindings/python`` - only when
   neither environment variable is set.

Guarantees
- Zero duplicated ABI declarations here: no ``ctypes.Structure`` subclass and no signature
  table lives in this file (``python/station/test_sdk_binding.py`` enforces that).
- ``sdk_binding.BINDING_SOURCE == "irsdk"`` identifies the binding implementation in reports.
- ``sdk_versions()`` never raises, so traceability metadata is either a real value or an
  explicit ``None`` plus ``error``.

Nothing here talks to hardware: these are pure FFI declarations.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

BINDING_SOURCE = "irsdk"

_USE_REPO = Path(__file__).resolve().parents[2]
_DEV_CHECKOUT_BINDINGS = _USE_REPO.parent / "dll_frame" / "bindings" / "python"
_DEV_SDK_BIN_DIR = _USE_REPO.parent / "dll_frame" / "实验" / "build-release" / "bin"
_ENV_ROOTS = ("IRSDK_DIR", "IR_SDK_ROOT")


def _install_prefix(entry):
    """Map a CMake package path back to the install prefix that owns ``bindings/``.

    The standard install layout is checked **before** the generic
    ``IRSDKConfig.cmake`` probe: a real installed prefix ships
    ``<prefix>/lib/cmake/IRSDK/IRSDKConfig.cmake``, and treating that directory as an
    ``<archive>/cmake`` package would resolve the prefix to ``<prefix>/lib/cmake``.
    """
    path = Path(entry)
    if path.is_file() or path.suffix.lower() == ".cmake":
        path = path.parent
    if tuple(part.lower() for part in path.parts[-3:]) == ("lib", "cmake", "irsdk"):
        return path.parents[2]
    if (path / "IRSDKTargets.cmake").is_file() and len(path.parts) >= 3:
        # ``<prefix>/lib/cmake/<name>`` (the package dir name need not be exactly ``IRSDK``).
        if path.parent.name.lower() == "cmake" and path.parents[1].name.lower() == "lib":
            return path.parents[2]
    if (path / "IRSDKConfig.cmake").is_file() or path.name.lower() == "cmake":
        # ``<archive>/cmake`` layout (CMake package archive passed as -DIRSDK_DIR).
        return path.parent
    return path


def irsdk_search_paths():
    """Directories probed for the ``irsdk`` package, in discovery order."""
    paths = []
    for variable in _ENV_ROOTS:
        value = os.environ.get(variable)
        if not value:
            continue
        candidate = _install_prefix(value) / "bindings" / "python"
        if candidate not in paths:
            paths.append(candidate)
    if not paths:
        paths.append(_DEV_CHECKOUT_BINDINGS)
    return paths


def import_irsdk():
    """Import the official ``irsdk`` package (see the module docstring for the order)."""
    try:
        import irsdk  # noqa: F401 - probe only; re-imported below
    except ModuleNotFoundError as exc:
        if (exc.name or "") not in ("irsdk", "irsdk.abi", "irsdk.loader"):
            raise
    else:
        import irsdk
        return irsdk

    searched = []
    for candidate in irsdk_search_paths():
        searched.append(candidate)
        if not candidate.is_dir():
            continue
        text = str(candidate)
        sys.path.insert(0, text)
        try:
            import irsdk  # noqa: F811 - retried from the SDK-discovered path
        except ModuleNotFoundError:
            sys.path.remove(text)
            continue
        return irsdk

    raise ImportError(
        "The official IR SDK Python binding 'irsdk' was not found. Install it with "
        "`pip install <sdk-prefix>/bindings/python` or set IRSDK_DIR / IR_SDK_ROOT to an "
        "installed IR SDK prefix (the directory containing include/IR_station.h and "
        "bindings/python/irsdk). Searched: "
        + ", ".join(str(path) for path in searched))


_irsdk = import_irsdk()

from irsdk import *  # noqa: E402,F401,F403  (ABI structs, enums, constants, helpers)
from irsdk import (  # noqa: E402,F401  (explicit names so linters/readers see the dependency)
    D,
    DRIVER_KINDS,
    EXPECTED_SIZES,
    HANDLE,
    I,
    I64,
    P,
    STATUS_NAMES,
    STRUCT_SIZES,
    U8,
    U16,
    U32,
    U64,
    IRArrayView,
    IRBlackbodyReading,
    IRCaptureStats,
    IRDmmReading,
    IRFrameBatchView,
    IRFrameSourceInfo,
    IRFrameStamp,
    IRGeometry,
    IRMutableArrayView,
    IRPowerReading,
    bind_analysis_dll,
    bind_station_dll,
    call_sdk,
    error_text,
    load_analysis,
    load_station,
    resolve_sdk_library_dir,
    status_name,
    verify_struct_sizes,
)
from irsdk import load_sdk as _irsdk_load_sdk  # noqa: E402  (wrapped to add ``sdk_dir``)

# --------------------------------------------------------------------------- station aliases
# ``bench.py`` and the purposes historically used these short names; they point at the exact
# ``irsdk`` classes, so ``isinstance`` checks and struct-by-value reuse keep working.
Geometry = IRGeometry
Array = IRArrayView
Source = IRFrameSourceInfo
Stamp = IRFrameStamp
Batch = IRFrameBatchView
Dmm = IRDmmReading
PowerReading = IRPowerReading
BlackbodyReading = IRBlackbodyReading
CaptureStats = IRCaptureStats

# ``analysis_api`` predates this module and used the private name ``_call_analysis``.
_call_analysis = call_sdk


# --------------------------------------------------------------------------- DLL loading
_LIBRARY_SUBDIRS = (("windows-x64/bin", "bin") if os.name == "nt"
                    else ("linux-x86_64/lib", "lib"))


def _library_names():
    if os.name == "nt":
        return "IR_station.dll", "IR_analysis.dll"
    return "libIR_station.so", "libIR_analysis.so"


def _directory_has_libraries(directory):
    return all((Path(directory) / name).is_file() for name in _library_names())


def _requested_library_dir(directory):
    """Resolve an explicitly requested SDK directory *without* the environment fallback.

    A caller that names a directory (``station.json`` ``sdk_dir``) must get that SDK or a
    clear error - never a different SDK silently picked up from ``IRSDK_DIR``.  Accepted
    layouts: the directory itself, its platform sub-directories and the CMake package layouts
    (``<pkg>/cmake``, ``<prefix>/lib/cmake/IRSDK``) mapped back to their prefix.
    """
    requested = Path(directory)
    root = _install_prefix(requested)
    for candidate in (requested, *(root / subdir for subdir in _LIBRARY_SUBDIRS)):
        if _directory_has_libraries(candidate):
            return candidate
    return None


def is_cancelled_error(error):
    """True when a caught SDK ``RuntimeError`` came from ``IR_CANCELLED`` (status 8).

    ``call_sdk`` keeps the structured status in the message (``(8) [IR_CANCELLED] ...``); a future
    error object exposing ``status`` is also accepted.  Used to distinguish an operator cancel from
    a transient capture failure (only the latter may be retried).
    """
    status = getattr(error, "status", None)
    if status is not None:
        try:
            return int(status) == 8
        except (TypeError, ValueError):
            return False
    # Text fallback: only the exact ``call_sdk`` message shape counts
    # (``<api> (<status>) [<STATUS_NAME>] <err text>``), so an arbitrary "(8) [" substring in a
    # driver message can never be mistaken for a cancellation.
    return _CANCELLED_MESSAGE.search(str(error)) is not None


_CANCELLED_MESSAGE = re.compile(r"\(8\) \[IR_CANCELLED\]")


def default_sdk_dir():
    """Resolve the default SDK library directory through the **official** resolver.

    One authority: ``irsdk.resolve_sdk_library_dir()`` owns the default search order
    (``IR_SDK_LIB_DIR`` -> ``IR_SDK_BIN_DIR`` -> ``IRSDK_DIR`` -> ``IR_SDK_ROOT`` -> the package
    relative install layout).  The App keeps only its own policies around it: the binding
    bootstrap, an explicit ``station.json`` ``sdk_dir`` (strict, never falls back to the
    environment -- see :func:`_requested_library_dir`) and the last-resort sibling development
    checkout used by local development when nothing else resolves.

    Return a diagnostic path if no installation or development directory resolves.
    """
    try:
        return Path(_irsdk.resolve_sdk_library_dir())
    except FileNotFoundError:
        pass
    if _directory_has_libraries(_DEV_SDK_BIN_DIR):
        return _DEV_SDK_BIN_DIR
    # Nothing resolved: keep reporting the caller's own configuration for the load error.
    for variable in ("IR_SDK_BIN_DIR", "IR_SDK_LIB_DIR", *_ENV_ROOTS):
        value = os.environ.get(variable)
        if value:
            return Path(value)
    return _DEV_SDK_BIN_DIR


def load_sdk(sdk_dir=None):
    """Load (and cache per directory) the ``IR_station`` / ``IR_analysis`` pair via ``irsdk``."""
    if sdk_dir is None:
        target = default_sdk_dir()
    else:
        target = _requested_library_dir(sdk_dir)
        if target is None:
            raise FileNotFoundError(
                "IR SDK libraries (" + " / ".join(_library_names())
                + f") not found under the requested directory: {sdk_dir}")
    libraries = _irsdk_load_sdk(str(target))
    # ``irsdk`` names the attribute ``library_dir``; the station app reports ``sdk_dir``.
    libraries.sdk_dir = libraries.library_dir
    return libraries


def sdk_versions(sdk_dir=None):
    """Never-raising version probe for traceability (``None`` values plus ``error`` on failure)."""
    directory = Path(sdk_dir) if sdk_dir is not None else None
    try:
        libraries = load_sdk(directory)
    except Exception as exc:  # noqa: BLE001 - reports must never fail on a missing SDK
        text = str(directory) if directory is not None else None
        return {"sdk_dir": text, "library_dir": text, "station": None, "analysis": None,
                "abi_version": None, "build_id": None,
                "error": f"{type(exc).__name__}: {exc}"}
    return {"sdk_dir": str(libraries.sdk_dir),
            "library_dir": str(libraries.library_dir),
            "station": libraries.station_version,
            "analysis": libraries.analysis_version,
            # Already validated by the official loader's ABI/build gate; older bindings may
            # simply not expose them, which stays a ``None`` value (never a raise).
            "abi_version": getattr(libraries, "abi_version", None),
            "build_id": getattr(libraries, "build_id", None),
            "error": None}


# --------------------------------------------------------------------------- traceability
def canonical_json(payload):
    """Canonical JSON used for hashes: sorted keys, UTF-8, no pretty whitespace."""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      default=str)


def canonical_sha256(payload):
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# Run-scoped keys that are injected per execution (temp replay dir, run output dir).  They are
# excluded from the station fingerprint so the hash identifies the *bench configuration*.
VOLATILE_CONFIG_KEYS = ("output_dir", "raw_source")


def station_config_fingerprint(config, *, exclude=VOLATILE_CONFIG_KEYS):
    """SHA-256 of the canonical station config without run-scoped keys (``None`` if absent)."""
    if config is None:
        return None
    excluded = set(exclude or ())
    return canonical_sha256({key: value for key, value in config.items() if key not in excluded})


def statistics_mode(sample_std):
    """Map ``sample_std`` (0 = population N, non-zero = sample N-1) to a report label."""
    try:
        value = int(sample_std)
    except (TypeError, ValueError):
        return "sample" if sample_std else "population"
    return "sample" if value != 0 else "population"


def traceability_metadata(config=None, *, sample_std=0, profile=None, sdk_dir=None):
    """The traceability fields shared by ``result.json`` and ``summary.json``."""
    sdk_dir = sdk_dir if sdk_dir is not None else (config or {}).get("sdk_dir")
    versions = sdk_versions(sdk_dir)
    return {
        "sdk_station_version": versions["station"],
        "sdk_analysis_version": versions["analysis"],
        "sdk_abi_version": versions["abi_version"],
        "sdk_build_id": versions["build_id"],
        "sdk_version_error": versions["error"],
        "sdk_dir": versions["sdk_dir"],
        "station_config_hash": station_config_fingerprint(config),
        "detector_profile_hash": canonical_sha256(profile) if profile is not None else None,
        "statistics_mode": statistics_mode(sample_std),
    }
