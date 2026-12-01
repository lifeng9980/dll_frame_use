"""Keep Qt and plotting imports at the GUI/composition boundary."""

import ast
import importlib.util
import os
from pathlib import Path
import subprocess
import sys


PACKAGE = Path(__file__).resolve().parents[1] / "src" / "irworkbench"
# __main__ wires the GUI; every other top-level module belongs to the core.
CORE_FILES = tuple(path for path in sorted(PACKAGE.glob("*.py")) if path.name != "__main__.py")
FORBIDDEN = ("PySide6", "silx", "irworkbench.gui")


def forbidden(name):
    return any(name == prefix or name.startswith(prefix + ".") for prefix in FORBIDDEN)


def test_core_has_no_gui_imports():
    assert CORE_FILES, f"No core sources found at {PACKAGE}"
    violations = []
    for path in CORE_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        dynamic_importers = {"__import__", "importlib.import_module"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                dynamic_importers.update(
                    (alias.asname or alias.name) + ".import_module"
                    for alias in node.names if alias.name == "importlib"
                )
            elif isinstance(node, ast.ImportFrom) and node.module == "importlib" and not node.level:
                dynamic_importers.update(
                    alias.asname or alias.name
                    for alias in node.names if alias.name == "import_module"
                )
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level:
                    module = importlib.util.resolve_name("." * node.level + module, "irworkbench")
                names = [module, *(module + "." + alias.name for alias in node.names)]
            elif isinstance(node, ast.Call) and ast.unparse(node.func) in dynamic_importers:
                name = node.args[0] if node.args else next(
                    (keyword.value for keyword in node.keywords if keyword.arg == "name"), None
                )
                if isinstance(name, ast.Constant) and isinstance(name.value, str):
                    names = [name.value]
                    if name.value.startswith("."):
                        package = node.args[1] if len(node.args) > 1 else next(
                            (keyword.value for keyword in node.keywords if keyword.arg == "package"), None
                        )
                        if isinstance(package, ast.Constant) and isinstance(package.value, str):
                            names = [importlib.util.resolve_name(name.value, package.value)]
            violations.extend(f"{path.name}:{node.lineno}: {name}" for name in names if forbidden(name))
    assert not violations, "Core must not depend on GUI modules:\n" + "\n".join(violations)


def test_core_imports_without_loading_gui_or_sdk():
    assert CORE_FILES, f"No core sources found at {PACKAGE}"
    modules = ["irworkbench" if path.stem == "__init__" else "irworkbench." + path.stem
               for path in CORE_FILES]
    # Fresh process catches transitive and dynamic imports executed during module loading.
    # Blocking them before import also avoids starting Qt or loading native GUI code.
    code = """
import importlib
import importlib.abc
from pathlib import Path
import sys

source, modules = sys.argv[1], sys.argv[2:]
sys.path.insert(0, source)
forbidden = ('PySide6', 'silx', 'irworkbench.gui', 'irsdk')
def blocked(name):
    return any(name == prefix or name.startswith(prefix + '.') for prefix in forbidden)
class BlockGuiAndSdk(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if blocked(fullname):
            raise AssertionError('Core import attempted forbidden dependency: ' + fullname)
sys.meta_path.insert(0, BlockGuiAndSdk())
assert not [name for name in sys.modules if blocked(name)]
for name in modules:
    imported = importlib.import_module(name)
    assert Path(imported.__file__).resolve().is_relative_to(Path(source).resolve()), imported.__file__
assert not [name for name in sys.modules if blocked(name)]
print('Imported', len(modules), 'core modules without GUI or SDK loading')
"""
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "QT_QPA_PLATFORM": "offscreen"}
    result = subprocess.run([sys.executable, "-B", "-c", code, str(PACKAGE.parent), *modules],
                            cwd=PACKAGE.parent, env=environment, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
