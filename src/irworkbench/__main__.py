"""Start the workbench from a source checkout or an installed wheel."""

import argparse
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IR Research Workbench")
    parser.add_argument("--smoke", action="store_true", help="Show the window and exit after startup")
    parser.add_argument("--design", action="store_true", help="Start directly in engineering design mode")
    parser.add_argument("--legacy-window", action="store_true", help="Open the previous monolithic window")
    args = parser.parse_args(argv)

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    application = QApplication(["ir-workbench"])
    application.setApplicationName("IR Research Workbench")
    if args.legacy_window:
        from .gui.window import create_window
        window = create_window()
    else:
        from .gui.clean_window import create_clean_window
        window = create_clean_window(design_mode=args.design)
    window.show()
    if args.smoke:
        QTimer.singleShot(0, application.quit)
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
