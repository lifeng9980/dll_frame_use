# IR Test Platform (`ir_test_designer` / `ir_test_runner`)

Minimal WS-1000-style PySide6 Test Engineering Designer & Runner built from the clean-slate `feat/ir-test-platform` branch.

## Structure

- `src/ir_test_designer/core/`: Pure Python project model, module registry, and static validator (zero Qt imports).
- `src/ir_test_designer/gui/`: PySide6 Designer workbench (Project Tree, Page Canvas, Flow Editor, Script Editor, Config Editor, Property Inspector, Problems Panel).
- `src/ir_test_runner/`: Runner package (execution engine & published snapshot runner, to be expanded in P3-P6).
- `docs/current-phase.md`: Current phase goals, implemented scope (P0-P3), and explicit limitations.
- `tests/`: Core unit tests and PySide6 GUI tests.

## Quick Start

```powershell
<venv-python> -m pip install -e ".[dev]"
<venv-python> -m pytest -q
<venv-python> -m ir_test_designer --smoke
<venv-python> -m ir_test_designer
<venv-python> -m ir_test_runner --smoke
```
