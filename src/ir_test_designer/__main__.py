"""CLI entry point for ir_test_designer."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from ir_test_designer.gui.main_window import IrTestDesignerWindow


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ir_test_designer")
    parser.add_argument("--project", type=Path, default=None, help="Project directory containing project.json")
    parser.add_argument("--smoke", action="store_true", help="Create main window, validate default project, and exit")
    args = parser.parse_args(argv)

    app = QApplication.instance() or QApplication(sys.argv)
    if app.font().pointSize() <= 0:
        app.setFont(QFont("Microsoft YaHei UI", 9))
    win = IrTestDesignerWindow()
    if args.project is not None:
        win.open_project(args.project)
    if args.smoke:
        win.run_validation()
        win.close()
        return 0
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
