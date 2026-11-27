"""Backwards-compatible station entry point (thin re-export shim).

``app`` no longer owns any logic:

* :mod:`station_core` (L3) keeps the Qt-free hardware session / safety state machine / archive.
* :mod:`gui` (L3.5) keeps the thin PySide6 shell.

Importing ``app`` therefore re-exports both, so legacy call-sites (``from app import Station``,
``from app import W, Window``, ``python/station/app.py --smoke``) keep working unchanged.  Code that
must stay GUI-free (CLI helpers, production-test purposes, tests) should import
:mod:`station_core` directly.
"""
from station_core import *  # noqa: F401,F403 - legacy names live in station_core.__all__
from station_core import __all__ as _CORE_EXPORTS
from gui import C, G, W, Window, main  # noqa: F401

__all__ = (*_CORE_EXPORTS, "C", "G", "W", "Window", "main")


if __name__ == "__main__":
    raise SystemExit(main())
