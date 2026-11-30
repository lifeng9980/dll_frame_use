import subprocess
import sys


def test_help_identifies_the_workbench():
    result = subprocess.run(
        [sys.executable, "-m", "irworkbench", "--help"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )

    assert "IR Research Workbench" in result.stdout
    assert "--smoke" in result.stdout
