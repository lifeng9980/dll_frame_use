"""SDK provenance gates; real installed pair is exercised without hardware."""
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest

from irworkbench.sdk import DEFAULT_SDK_PREFIX, InstalledSdk, load_installed_sdk

BUILD_ID = "abi1|24dc33abc507|Release|MSVC-19.44|AMD64|0123456789abcdef"


@pytest.fixture
def installed_prefix(tmp_path, monkeypatch):
    package = tmp_path / "bindings/python/irsdk"
    package.mkdir(parents=True)
    for name in ("__init__.py", "abi.py", "loader.py"):
        (package / name).write_text("", encoding="utf-8")
    native = tmp_path / "bin"
    native.mkdir()
    for name in ("IR_station.dll", "IR_analysis.dll"):
        (native / name).write_bytes(b"test placeholder")
    for name in tuple(sys.modules):
        if name == "irsdk" or name.startswith("irsdk."):
            monkeypatch.delitem(sys.modules, name)
    binding = ModuleType("irsdk")
    binding.__file__ = str(package / "__init__.py")
    binding.__path__ = [str(package)]
    libraries = SimpleNamespace(library_dir=native, build_id=BUILD_ID)
    binding.load_sdk = lambda directory: libraries
    monkeypatch.setitem(sys.modules, "irsdk", binding)
    return tmp_path, binding, libraries


def test_explicit_install_returns_official_module_and_pair(installed_prefix):
    prefix, binding, libraries = installed_prefix
    calls = []
    binding.load_sdk = lambda directory: calls.append(directory) or libraries
    sdk = load_installed_sdk(str(prefix))
    assert isinstance(sdk, InstalledSdk)
    assert sdk.binding is binding and sdk.libraries is libraries
    assert sdk.build_id == BUILD_ID
    assert [Path(p).resolve() for p in calls] == [(prefix / "bin").resolve()]


def test_missing_install_reports_requested_path_and_does_not_use_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("IR_SDK_LIB_DIR", str(DEFAULT_SDK_PREFIX / "bin"))
    with pytest.raises(FileNotFoundError, match="missing-install"):
        load_installed_sdk(tmp_path / "missing-install")


def test_incomplete_pair_fails_before_official_loader(installed_prefix):
    prefix, binding, _ = installed_prefix
    (prefix / "bin/IR_analysis.dll").unlink()
    binding.load_sdk = lambda _: pytest.fail("must not search fallback directories")
    with pytest.raises(FileNotFoundError, match="IR_analysis.dll"):
        load_installed_sdk(prefix)


@pytest.mark.parametrize("name", ["irsdk", "irsdk.abi", "irsdk.loader"])
def test_rejects_already_imported_foreign_binding(installed_prefix, monkeypatch, name):
    prefix, binding, _ = installed_prefix
    foreign = ModuleType(name)
    foreign.__file__ = str(prefix / "legacy" / (name.rsplit(".", 1)[-1] + ".py"))
    monkeypatch.setitem(sys.modules, name, foreign)
    binding.load_sdk = lambda _: pytest.fail("foreign binding must be refused before loading")
    with pytest.raises(ImportError, match="already loaded"):
        load_installed_sdk(prefix)


@pytest.mark.parametrize("build_id", [
    "abi1|deadbeef1234|Release|MSVC-19.44|AMD64|0123456789abcdef",
    BUILD_ID.replace("24dc33abc507", "24dc33abc507-dirty"),
    "", "abi1|24dc33a|Release|MSVC|AMD64|0123456789abcdef",
])
def test_rejects_nonfrozen_or_dirty_build(installed_prefix, build_id):
    prefix, _, libraries = installed_prefix
    libraries.build_id = build_id
    with pytest.raises(RuntimeError, match="frozen|24dc33a"):
        load_installed_sdk(prefix)


def test_rejects_loader_returning_different_directory(installed_prefix):
    prefix, _, libraries = installed_prefix
    libraries.library_dir = prefix / "other/bin"
    with pytest.raises(RuntimeError, match="directory"):
        load_installed_sdk(prefix)


def test_import_is_lazy_and_needs_no_sdk():
    code = "import sys; import irworkbench.sdk, irworkbench.capture; assert 'irsdk' not in sys.modules"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_frozen_installed_pair_offline():
    requested = os.environ.get("IRWORKBENCH_TEST_SDK")
    prefix = Path(requested) if requested else DEFAULT_SDK_PREFIX
    if not requested and not prefix.is_dir():
        pytest.skip(f"offline SDK install unavailable: {prefix}")
    sdk = load_installed_sdk(prefix)
    assert sdk.build_id.split("|")[1] == "24dc33abc507"
    assert sdk.libraries.library_dir == (prefix / "bin").resolve()
    assert sdk.libraries.station.IR_StationBuildId().decode() == sdk.build_id
    assert sdk.libraries.analysis.IR_AnalysisBuildId().decode() == sdk.build_id
    assert Path(sdk.binding.__file__).resolve() == (
        prefix / "bindings/python/irsdk/__init__.py").resolve()
