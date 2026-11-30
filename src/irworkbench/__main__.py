"""Start the workbench from a source checkout or an installed wheel."""

import argparse
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IR Research Workbench")
    parser.add_argument("--smoke", action="store_true", help="Show the window and exit after startup")
    args = parser.parse_args(argv)

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from .gui.window import create_window

    application = QApplication(["ir-workbench"])
    application.setApplicationName("IR Research Workbench")
    window = create_window()
    window.show()
    if args.smoke:
        QTimer.singleShot(0, application.quit)
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
