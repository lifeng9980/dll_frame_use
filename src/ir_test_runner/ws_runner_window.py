"""WS-1000 style pure-canvas runner window (1:1 ``UcsRunner`` layout, zero chrome).

The window renders every ``PageSpec`` of the published project as a page of a
``CustomTabWidget`` (mutually exclusive ``QPushButton`` tabs inside ``#tabBar``) and runs
the flow bound to any clicked canvas button immediately in a background thread through
``RunnerEngine`` + ``DirectHardwareSession``.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
from pathlib import Path
import time
from typing import Any

try:
    import matplotlib
    matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    matplotlib.rcParams["axes.unicode_minus"] = False
except Exception:
    pass

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QFontMetrics, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.preview_stats import preview_stats
from ir_test_designer.core.responsive_layout import (
    compute_page_base_size,
    compute_responsive_geometries,
)
from ir_test_designer.core.project import (
    ProjectSpec,
    WidgetSpec,
    canonical_bind_flow,
    canonical_bind_param,
)
from ir_test_designer.gui.flow_panel import FlowPanel
from ir_test_designer.gui.widget_factory import create_widget_instance
from ir_test_runner.context import RunContext
from ir_test_runner.debug_controller import DebugController
from ir_test_runner.station_paths import discover_station_config
from ir_test_runner.direct_hardware import (
    DirectHardwareSession,
    create_runner_registry,
    node_output_to_vars,
)
from ir_test_runner.engine import RunReport, RunnerEngine, RunnerState
from ir_test_runner.input_commit_guard import InputCommitGuard
from ir_test_runner.runner_presenter import ACTION_PREEMPT, ACTION_START, RunnerPresenter
from ir_test_runner.snapshot import snapshot_from_project
from ir_test_runner.tag_bus import TagBus, evaluate_linkage
from ir_test_runner.telemetry_monitor import StationTelemetryMonitor
from ir_test_runner.ws_runner_dialogs import AboutDlg, CmdDebugDlg, LoginDlg, ProcessDebugDlg, SelectProjDlg

try:  # ``np`` only formats live values; the window works without it.
    import numpy as np
except Exception:  # pragma: no cover - defensive only
    np = None  # type: ignore[assignment]


WINDOW_WIDTH = 1073
WINDOW_HEIGHT = 796
TITLE_BAR_HEIGHT = 40
CONNECT_BAR_HEIGHT = 38
RESIZE_BORDER_PX = 6
WINDOW_MIN_WIDTH = 640
WINDOW_MIN_HEIGHT = 480
TAB_MIN_WIDTH = 960
TAB_MIN_HEIGHT = 600
POLL_INTERVAL_MS = 100
FRAME_POLL_INTERVAL_MS = 60
PLOT_HISTORY_LIMIT = 1200
HISTOGRAM_BINS = 64
TABLE_ROW_LIMIT = 500

#: Runtime variables owned by the current live stream (never frozen by a finished flow snapshot).
LIVE_FRAME_METRIC_VARS: frozenset[str] = frozenset(
    {
        "live_mean_dn",
        "live_p05_dn",
        "live_p95_dn",
        "live_delta_dn",
        "live_saturation_ratio",
        "live_frame_no",
        "live_frame_age_ms",
        "live_stat_scope",
        "live_stream_status",
        "live_response_note",
    }
)
#: Detector configuration nodes whose confirmation starts a live-stabilization window.
LIVE_CONFIG_MODULES: frozenset[str] = frozenset(
    {
        "detector.set_gpol",
        "detector.set_integration_time",
        "detector.set_config_field",
        "detector.set_timing",
    }
)
#: A frame older than this (by metadata timestamp/latency) is stale and never updates KPIs.
LIVE_FRAME_MAX_AGE_S = 2.0

#: Bounded history of finished run reports (newest last; the oldest is dropped first).
MAX_LAST_REPORTS = 20

#: Widget kinds whose (expensive) repaint is deferred while their page tab is not visible.
DEFERRED_RENDER_KINDS: tuple[str, ...] = ("plot2d", "plot1d", "histogram", "table")

#: Title-bar detector-port combo width (compact: ``COM12`` plus the drop-down arrow).
DETECTOR_PORT_COMBO_MIN_WIDTH = 92

#: Upper bound for ``#titleLabel`` so a long project name can never widen the frameless
#: WS-1000 window past its 1073 px blueprint while showing the full title cleanly.
TITLE_LABEL_MAX_WIDTH = 860
STATION_LABEL_MAX_WIDTH = 280

#: Canvas widget kinds the operator can edit directly (values flow back into runtime vars).
INPUT_KINDS: tuple[str, ...] = (
    "text_input",
    "number_input",
    "combo",
    "checkbox",
    "radio",
    "slider",
)

#: Edited input kinds whose value may drive declarative ``props.linkage`` targets.
LINKAGE_KINDS: tuple[str, ...] = ("checkbox", "radio", "combo", "slider", "number_input")

#: Declarative ``props.telemetry_action`` background-monitoring actions (no flow queue).
TELEMETRY_ACTIONS: tuple[str, ...] = (
    "toggle_all",
    "toggle_power",
    "toggle_dmm",
    "start_all",
    "stop_all",
)

#: Declarative ``props.run_control`` (legacy alias: ``props.drift_action``) controls.
#: These act on the *active* ``RunContext``/orchestration service instead of queueing a flow,
#: because a queued pause flow could only run after the long-run flow had already finished.
RUN_CONTROL_ACTIONS: tuple[str, ...] = ("pause", "resume", "stop", "note")
DRIFT_ACTIONS: tuple[str, ...] = RUN_CONTROL_ACTIONS

#: Recipe polarity tokens accepted from ``recipe_polarity`` (recipe-locked, no mid-run flip).
RECIPE_POLARITY_INVERTED: tuple[str, ...] = (
    "inverted",
    "invert",
    "reverse",
    "reversed",
    "反转",
    "反相",
    "1",
    "true",
    "yes",
    "on",
)
RECIPE_POLARITY_NORMAL: tuple[str, ...] = (
    "normal",
    "raw",
    "original",
    "正相",
    "正常",
    "不反转",
    "0",
    "false",
    "no",
    "off",
)

#: Power resource roles that resolve to a runtime variable prefix.
TELEMETRY_POWER_ROLES: dict[str, str] = {
    "cooler_power": "cooler",
    "detector_power": "det",
}

#: Fallback resource ids when an example project omits the declarative role.
TELEMETRY_POWER_IDS: dict[str, str] = {"cooler": "res_cooler_pwr", "det": "res_det_pwr"}

#: Background telemetry period: ``monitor_interval_ms`` parameter, never below 100 ms.
TELEMETRY_DEFAULT_INTERVAL_MS = 500
TELEMETRY_MIN_INTERVAL_MS = 100

#: Title-bar ``moreBtn`` menu texts, in WS-1000 order (§5.4).
MORE_MENU_SELECT_PROJ = "工程选择…"
MORE_MENU_DEBUG = "调试指令…"
MORE_MENU_PROCESS_DEBUG = "流程调试…"
MORE_MENU_THEME = "切换深色/浅色主题"
MORE_MENU_VERSION = "版本信息"
MORE_MENU_ABOUT = "关于…"

#: WS-1000 §5.1 title-bar metrics.
TITLE_BUTTON_SIZE = 30
TITLE_BUTTON_ICON_SIZE = 16

#: ``#statusLabel`` elision budget: never wider than ``STATUS_MAX_WIDTH`` so the
#: 30×30 title-bar buttons can never be pushed off-screen by a long VISA/hardware text.
STATUS_MIN_WIDTH = 90
STATUS_MAX_WIDTH = 420
STATUS_RESERVED_WIDTH = 560

#: WS-1000 §5.2 title-bar button icons (def / hover) with a text fallback when the
#: extracted ``ws_assets`` icon is unavailable.
TITLE_BUTTON_ICONS: dict[str, tuple[str, str, str]] = {
    "moreBtn": ("runner/topmenu_icon_more_def.png", "runner/topmenu_icon_more_sel.png", "⋯"),
    "minBtn": ("runner/topmenu_icon_zoom-out_def.png", "runner/topmenu_icon_zoom-out_sel.png", "—"),
    "maxBtn": ("runner/topmenu_icon_zoom-in_def.png", "runner/topmenu_icon_zoom-in_sel.png", "□"),
    "closeBtn": ("runner/topmenu_icon_close_def.png", "runner/topmenu_icon_close_sel.png", "✕"),
}

#: Icon shown by ``maxBtn`` while the window is maximized (§5.2 windowed icon).
MAX_RESTORE_ICONS: tuple[str, str] = (
    "runner/topmenu_icon_windowed_def.png",
    "runner/topmenu_icon_windowed_sel.png",
)

#: Theme-independent shell rules shared by the light and the dark palette.
RUNNER_SHELL_QSS = """
#titleBar QLabel { font-family: "Microsoft YaHei"; }
#titleLabel { font-weight: 600; font-size: 11pt; }
#tabBar > QPushButton {
    border: none;
    border-radius: 0;
    background: transparent;
    padding: 8px 22px;
    border-bottom: 2px solid transparent;
}
#tabBar > QPushButton:hover {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 rgba(104, 119, 212, 0.1), stop:1 rgba(104, 119, 212, 0));
    border-bottom: 2px solid #6877D4;
}
#tabBar > QPushButton:unchecked { border-bottom: 1px solid black; }
/* The extracted WS-1000 QSS paints the title-bar buttons with ``background: url(...)``;
   the icons are applied through ``ws_icon`` instead, so the image layer is dropped. */
#minBtn, #maxBtn, #closeBtn, #moreBtn {
    background: transparent;
    border: none;
    font-size: 10pt;
}
#minBtn:hover, #maxBtn:hover, #closeBtn:hover, #moreBtn:hover {
    background: transparent;
    border: none;
}
/* A button carrying a real WS-1000 icon shows the ``*_sel`` image on hover instead
   of a painted background; text-fallback buttons keep the tinted hover of the palette. */
#minBtn[wsIcon="true"]:hover, #maxBtn[wsIcon="true"]:hover,
#closeBtn[wsIcon="true"]:hover, #moreBtn[wsIcon="true"]:hover {
    background: transparent;
}
"""

#: WS-1000 §5.2–§5.3 dark palette (``UcsRunner.qss`` + ``UcsRunnerDark.qss``).
RUNNER_DARK_QSS = """
#UcsRunnerClass, #centralWidget, #contentWidget, #tabWidget, #tabBar, #pageScroll {
    background-color: #252630;
}
#titleBar { background-color: #1B1C22; border-bottom: 1px solid #15161C; }
#titleBar QLabel { color: #D0D0D1; }
#statusLabel, #stationLabel { color: #ABACAE; }
#icoLabel { color: #6877D4; font-weight: 700; }
#tabBar > QPushButton { color: #ABACAE; }
#tabBar > QPushButton:hover { color: #D0D0D1; border-bottom: 2px solid #6877D4; }
#tabBar > QPushButton:checked {
    color: #D0D0D1;
    background: #3F404B;
    border-bottom: 2px solid #6877D4;
}
#contentFrame { background-color: #212228; border: 1px solid #15161C; }
#pageScroll { border: none; }
#stopBtn {
    color: #D0D0D1;
    background: #3F404B;
    border: 1px solid #6877D4;
    border-radius: 3px;
    padding: 4px 16px;
}
#stopBtn:hover { background: #4A4B58; }
#stopBtn:disabled { color: #6E6F76; border-color: #3F404B; background: #2B2C35; }
#switchStationBtn {
    color: #D0D0D1;
    background: transparent;
    border: 1px solid #55565F;
    border-radius: 3px;
    padding: 4px 10px;
}
#switchStationBtn:hover { border-color: #6877D4; color: #FFFFFF; }
#minBtn, #maxBtn, #closeBtn, #moreBtn { color: #ABACAE; }
#minBtn:hover, #maxBtn:hover, #moreBtn:hover { color: #D0D0D1; background: #3F404B; }
#closeBtn:hover { color: #FFFFFF; background: #C4123B; }
"""

#: WS-1000 §5.3 light palette: crisp ``#F3F4F6`` tab bar, ``#FFFFFF`` checked tab
#: and the same ``#6877D4`` 2 px bottom bar as the dark theme.
RUNNER_LIGHT_QSS = """
#UcsRunnerClass, #centralWidget, #contentWidget { background-color: #F3F4F6; }
#titleBar { background-color: #FFFFFF; border-bottom: 1px solid #E1E2E8; }
#titleBar QLabel { color: #333333; }
#statusLabel, #stationLabel { color: #6B6C74; }
#icoLabel { color: #6877D4; font-weight: 700; }
#tabWidget, #tabBar, #pageScroll { background-color: #F3F4F6; }
#tabBar > QPushButton { color: #6B6C74; }
#tabBar > QPushButton:hover { color: #3F404B; border-bottom: 2px solid #6877D4; }
#tabBar > QPushButton:checked {
    color: #3F404B;
    background: #FFFFFF;
    border-bottom: 2px solid #6877D4;
}
#tabBar > QPushButton:unchecked { border-bottom: 1px solid #D9DAE1; }
#contentFrame { background-color: #FFFFFF; border: 1px solid #D9DAE1; }
#pageScroll { border: none; }
#stopBtn {
    color: #3F404B;
    background: #FFFFFF;
    border: 1px solid #6877D4;
    border-radius: 3px;
    padding: 4px 16px;
}
#stopBtn:hover { background: #EDEEF6; }
#stopBtn:disabled { color: #B4B5BD; border-color: #D9DAE1; background: #F7F7F9; }
#switchStationBtn {
    color: #3F404B;
    background: transparent;
    border: 1px solid #C7C8D0;
    border-radius: 3px;
    padding: 4px 10px;
}
#switchStationBtn:hover { border-color: #6877D4; color: #6877D4; }
#minBtn, #maxBtn, #closeBtn, #moreBtn { color: #6B6C74; }
#minBtn:hover, #maxBtn:hover, #moreBtn:hover { color: #3F404B; background: #EDEEF6; }
#closeBtn:hover { color: #FFFFFF; background: #E81123; }
"""

#: Backwards-compatible alias: the dark overlay used as the self-contained fallback.
RUNNER_FALLBACK_QSS = RUNNER_SHELL_QSS + RUNNER_DARK_QSS

_MISSING = object()


def load_runner_theme(dark: bool = False) -> str:
    """Return the canonical WS-1000 runner stylesheet for ``dark`` or light parity.

    :mod:`ir_test_designer.gui.ws_theme` is the single source of truth: its
    ``load_runner_qss(dark)`` already layers the extracted ``UcsRunner`` sheets and the
    light/dark shell palette.  :data:`RUNNER_FALLBACK_QSS` is only used when that module
    cannot be imported, so no second conflicting override is stacked on top.
    """
    try:
        from ir_test_designer.gui.ws_theme import load_runner_qss

        qss = load_runner_qss(dark)
    except Exception:
        return RUNNER_FALLBACK_QSS
    return qss if isinstance(qss, str) and qss.strip() else RUNNER_FALLBACK_QSS


def load_runner_icon(name: str) -> QIcon | None:
    """Load a themed icon when ``ws_theme`` provides one; otherwise return ``None``."""
    try:
        from ir_test_designer.gui.ws_theme import ws_icon

        icon = ws_icon(name)
        if isinstance(icon, QIcon) and not icon.isNull():
            return icon
    except Exception:
        pass
    return None


def format_value(value: Any) -> str:
    """Format a runtime value for compact KPI / label / LED display."""
    if value is None:
        return "--"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return f"{float(value):g}"
    if hasattr(value, "tolist") and not isinstance(value, (str, bytes)):
        return format_value(value.tolist())
    if isinstance(value, (list, tuple)):
        items = list(value)
        if not items:
            return "--"
        if isinstance(items[0], (list, tuple)):
            return f"{len(items)} 行"
        if len(items) <= 6:
            return ", ".join(format_value(item) for item in items)
        return f"{len(items)} 点"
    return str(value)


def scalar_value(value: Any) -> Any:
    """Reduce sequences to their first numeric element for a scalar KPI."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if hasattr(value, "tolist") and not isinstance(value, str):
        return scalar_value(value.tolist())
    if isinstance(value, (list, tuple)) and value:
        return scalar_value(value[0])
    return _MISSING


def bool_value(value: Any) -> Any:
    """Reduce a runtime value to ``True``/``False`` (``_MISSING`` when unknown)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return _MISSING
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return _MISSING
        return bool(value)
    if hasattr(value, "tolist") and not isinstance(value, (str, bytes)):
        return bool_value(value.tolist())
    if isinstance(value, (list, tuple)):
        return bool_value(value[0]) if value else _MISSING
    token = str(value).strip().lower()
    if token in ("true", "yes", "on", "ok", "是", "正常", "开", "1", "1.0", "run", "running"):
        return True
    if token in ("false", "no", "off", "否", "关", "0", "0.0", "idle", "stop", "stopped", "none", "null"):
        return False
    if token in ("error", "fault", "fail", "failed", "异常", "故障"):
        return True
    return bool(token)


def led_preset(value: Any) -> str:
    """Map a bound value onto a ``ModernStatusLed`` preset name."""
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("error", "fault", "fail", "failed", "异常", "故障"):
            return "error"
        if token in ("warn", "warning", "alarm", "警告"):
            return "warn"
    on = bool_value(value)
    if on is _MISSING:
        return "idle"
    return "ok" if on else "off"


def recipe_polarity(value: Any) -> bool | None:
    """Decode a recipe polarity token into ``True`` (inverted) / ``False`` (raw) / ``None``.

    ``None`` means the token is missing or unrecognised: the UI must keep the polarity switch
    locked (fail-safe) instead of guessing a polarity that would silently mix frames.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    token = str(value or "").strip().lower()
    if token in RECIPE_POLARITY_INVERTED:
        return True
    if token in RECIPE_POLARITY_NORMAL:
        return False
    return None


def numeric_sequence(value: Any) -> list[float] | None:
    """Return a flat list of finite floats for a 1-D sequence, else ``None``."""
    if value is None or isinstance(value, (str, bytes)):
        return None
    if np is not None and isinstance(value, np.ndarray):
        if value.ndim != 1:
            return None
        items: list[Any] = value.tolist()
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return None
    if not items:
        return None
    first = items[0]
    if isinstance(first, (list, tuple)):
        return None
    if np is not None and isinstance(first, np.ndarray) and first.ndim > 0:
        return None
    numbers: list[float] = []
    for item in items:
        if item is None or isinstance(item, bool):
            continue
        try:
            number = float(item)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            numbers.append(number)
    return numbers


def display_frame(frame: Any) -> Any:
    """Apply the display-only ``65535 - x`` inversion for ``uint16`` frames."""
    if np is None:
        return frame
    array = np.asarray(frame)
    if array.dtype == np.uint16:
        # A new array: the raw frame handed over by the session is never mutated.
        return np.subtract(np.uint16(65535), array, dtype=np.uint16)
    return array


class DetectorPortCombo(QComboBox):
    """Editable COM-port selector that re-enumerates the serial ports when opened.

    Hot-plugged USB-CDC adapters appear only after a fresh enumeration, so the operator must
    never need to restart the runner (or the station) to see the new port in the list.
    """

    about_to_show = Signal()

    def set_active_port(self, text: str) -> None:
        self._active_port = text
        self.setCurrentIndex(self.findText(text))
        self.setEditText(text)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if event.modifiers() == Qt.KeyboardModifier.NoModifier:
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                delta = 1 if key == Qt.Key.Key_Down else -1
                index = self.currentIndex() + delta
                if self.count():
                    self.setCurrentIndex(max(0, min(self.count() - 1, index)))
                event.accept()
                return
            if key == Qt.Key.Key_Escape:
                self.set_active_port(self._active_port)
                event.accept()
                return
            if key in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
                self.activated.emit(self.currentIndex())
                event.accept()
                return
        super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:
        event.ignore()

    def focusOutEvent(self, event) -> None:
        if event.reason() != Qt.FocusReason.PopupFocusReason:
            self.set_active_port(self._active_port)
        super().focusOutEvent(event)

    def showPopup(self) -> None:  # noqa: N802 - Qt API
        self.about_to_show.emit()
        super().showPopup()


class CustomTabWidget(QWidget):
    """``UcsRunner`` page tabs: a ``#tabBar`` of mutually exclusive ``QPushButton`` tabs."""

    current_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("tabWidget")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.tab_bar = QWidget(self)
        self.tab_bar.setObjectName("tabBar")
        self.tab_bar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.pages = QStackedWidget(self)
        self.pages.setObjectName("contentStack")

        self._bar_layout = QHBoxLayout(self.tab_bar)
        self._bar_layout.setContentsMargins(0, 0, 0, 0)
        self._bar_layout.setSpacing(0)
        self._bar_layout.addStretch(1)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._group.idClicked.connect(self.set_current_index)

        outer.addWidget(self.tab_bar)
        outer.addWidget(self.pages, 1)

    def add_page(self, title: str, page_widget: QWidget) -> QPushButton:
        index = self.pages.addWidget(page_widget)
        button = QPushButton(title, self.tab_bar)
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setChecked(index == 0)
        self._group.addButton(button, index)
        self._bar_layout.insertWidget(self._bar_layout.count() - 1, button)
        return button

    def set_current_index(self, index: int) -> None:
        if 0 <= index < self.pages.count():
            self.pages.setCurrentIndex(index)
            button = self._group.button(index)
            if button is not None and not button.isChecked():
                button.setChecked(True)
            self.current_changed.emit(index)

    def current_index(self) -> int:
        return self.pages.currentIndex()

    def tab_buttons(self) -> list[QPushButton]:
        return [button for button in self._group.buttons()]

    def tab_titles(self) -> list[str]:
        ordered = sorted(self._group.buttons(), key=lambda b: self._group.id(b))
        return [button.text() for button in ordered]


class TitleBarButton(QPushButton):
    """WS-1000 §5.2 title-bar window button: fixed 30×30, real icon or text fallback.

    The WS-1000 originals are icon-only (``topmenu_icon_*_def.png`` with a ``*_sel.png``
    hover image); when the extracted asset is missing the button falls back to a clean
    text glyph so the title bar never shows an empty 30×30 hole.
    """

    def __init__(
        self,
        object_name: str,
        fallback_text: str,
        parent: QWidget | None = None,
        *,
        icon_names: tuple[str, str] | None = None,
    ) -> None:
        super().__init__(fallback_text, parent)
        self.setObjectName(object_name)
        self.setFixedSize(TITLE_BUTTON_SIZE, TITLE_BUTTON_SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.def_icon: QIcon | None = None
        self.sel_icon: QIcon | None = None
        if icon_names is not None:
            self.set_icons(*icon_names)

    def set_icons(self, def_name: str, sel_name: str | None = None) -> bool:
        """Load ``def_name`` (+ optional hover ``sel_name``); fall back to the text glyph."""
        icon = load_runner_icon(def_name)
        if icon is None:
            self.setProperty("wsIcon", False)
            return False
        self.def_icon = icon
        self.sel_icon = load_runner_icon(sel_name) if sel_name else None
        self.setIcon(icon)
        self.setIconSize(QSize(TITLE_BUTTON_ICON_SIZE, TITLE_BUTTON_ICON_SIZE))
        self.setText("")
        self.setProperty("wsIcon", True)
        style = self.style()
        if style is not None:  # re-evaluate the ``[wsIcon="true"]`` property selector
            style.unpolish(self)
            style.polish(self)
        return True

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self.sel_icon is not None:
            self.setIcon(self.sel_icon)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self.def_icon is not None:
            self.setIcon(self.def_icon)
        super().leaveEvent(event)


@dataclass
class BoundWidget:
    """One rendered canvas widget plus its live-update bookkeeping."""

    page_index: int
    spec: WidgetSpec
    widget: QWidget
    value_label: QLabel | None = None
    history: deque[float] = field(default_factory=lambda: deque(maxlen=PLOT_HISTORY_LIMIT))
    last_render: Any = ""
    image_ready: bool = False
    log_count: int = 0
    #: Newest value skipped because its page tab was hidden (rendered on tab switch).
    pending_render: bool = False
    pending_value: Any = None


class FlowWorker(QObject):
    """Runs one flow on a background ``QThread`` (the GUI thread never blocks)."""

    finished = Signal(object)

    def __init__(
        self,
        engine: RunnerEngine,
        project: ProjectSpec,
        flow_id: str,
        ctx: RunContext,
    ) -> None:
        super().__init__()
        self._engine = engine
        self._project = project
        self._flow_id = flow_id
        self._ctx = ctx

    def run(self) -> None:
        try:
            report = self._engine.run(
                snapshot_from_project(self._project), flow_id=self._flow_id, ctx=self._ctx
            )
        except Exception as exc:  # never let a worker exception escape the thread
            report = RunReport(
                run_id=self._ctx.run_id,
                flow_id=self._flow_id,
                state=RunnerState.FAILED,
                trace=[],
                vars=dict(self._ctx.vars),
                error=str(exc),
            )
        self.finished.emit(report)


class ResponsivePageSurface(QWidget):
    """Runner page container that keeps 1:1 blueprint geometry at 1073×796 and scales cleanly."""

    def __init__(
        self,
        specs: list[WidgetSpec],
        *,
        base_width: int,
        base_height: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("contentFrame")
        self._specs = list(specs)
        self.base_width = int(base_width)
        self.base_height = int(base_height)
        self._widgets_by_id: dict[str, QWidget] = {}
        self.setMinimumSize(self.base_width, self.base_height)

    def register_widget(self, widget_id: str, widget: QWidget) -> None:
        self._widgets_by_id[widget_id] = widget

    def apply_responsive_layout(self, target_w: int | None = None, target_h: int | None = None) -> None:
        if not self._widgets_by_id:
            return
        geoms = compute_responsive_geometries(
            self._specs,
            base_width=self.base_width,
            base_height=self.base_height,
            target_width=self.width() if target_w is None else target_w,
            target_height=self.height() if target_h is None else target_h,
        )
        for wid, (nx, ny, nw, nh) in geoms.items():
            widget = self._widgets_by_id.get(wid)
            if widget is not None:
                widget.setGeometry(nx, ny, nw, nh)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.apply_responsive_layout()


class WsRunnerWindow(QWidget):
    """Pure-canvas operator runner: title bar + ``#tabBar`` pages + live KPIs/plots."""

    flow_finished = Signal(object)
    #: Carries the project generation captured when the frame callback was bound.
    _live_frame_ready = Signal(int)
    #: Carries (project_generation, session, payload) onto the Qt main thread so a
    #: background telemetry thread can never interleave with ``set_project()``.
    _telemetry_snapshot_ready = Signal(int, object, object)

    def __init__(
        self,
        project: ProjectSpec,
        station_path: Path | str | None = None,
        parent: QWidget | None = None,
        *,
        simulation: bool | None = None,
        project_dir: Path | str | None = None,
    ) -> None:
        """Build the runner window for ``project``.

        ``project_dir`` is the on-disk project directory for an already-loaded
        ``project`` (e.g. ``python -m ir_test_runner --gui <dir>``). It is forwarded to every
        ``RunnerEngine`` this window creates so project scripts receive a real ``__file__``
        (exports land in ``<project_dir>/output/`` instead of the launch ``cwd``). Passing
        ``None`` keeps the in-memory behaviour (no anchor) for tests and previews.
        """
        super().__init__(parent)
        if parent is None:
            self.setWindowFlags(
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowMinMaxButtonsHint
            )
        self.setObjectName("UcsRunnerClass")
        self.setMinimumSize(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT)
        self.setMouseTracking(True)
        self.resize(WINDOW_WIDTH, WINDOW_HEIGHT)
        self.setWindowTitle(f"{project.name} - IR 测试运行器")
        self.project = project
        if station_path is None and simulation is not True:
            station_path = discover_station_config(project_dir)
        self.session = DirectHardwareSession(station_path, simulation=simulation)
        self.session.map_project_resources(project)
        self.registry = create_runner_registry()

        self.bound_widgets: list[BoundWidget] = []
        self._param_names = {param.id: param.name for param in project.parameters}
        #: Inverse map so a snapshot keyed by parameter id also reaches name-bound widgets.
        self._param_ids_by_name = {param.name: param.id for param in project.parameters}
        self._nodes_by_id = {
            node.id: node
            for flow in (*project.flows, *project.subflows)
            for node in _iter_nodes(flow.nodes)
        }
        self.presenter = RunnerPresenter()
        #: Project-scoped runtime tag cache, decoupled from the single-flow RunContext.
        self.tag_bus = TagBus()
        #: Breakpoint / single-step flow debugger controller (WS-1000 ProcessDebugDlg).
        self.debug_controller = DebugController()
        self.process_debug_dialog: ProcessDebugDlg | None = None
        #: Legacy single-monitor handle (kept for the hardware LED bootstrap + tests).
        self.telemetry: StationTelemetryMonitor | None = None
        #: Background monitors per channel key: ``power`` (multi-channel), ``power:<prefix>``
        #: (older single-channel fallback) and ``dmm``.
        self._telemetry_monitors: dict[str, StationTelemetryMonitor] = {}
        self._live_currents: dict[str, Any] = {}
        self._current_timeout = QTimer(self)
        self._current_timeout.setSingleShot(True)
        self._current_timeout.timeout.connect(self._expire_currents)
        self._running = False
        self._thread: QThread | None = None
        self._worker: FlowWorker | None = None
        self._ctx: RunContext | None = None
        self.last_report: RunReport | None = None
        self.last_reports: list[RunReport] = []
        #: Authoritative end-of-run values: a late/stray poll must not replace the finished
        #: elapsed/coverage with the last per-slot mirror still sitting in runtime_vars.
        self._finished_values: dict[str, Any] = {}
        self._running_flow_name = ""
        self._live_frame_count = 0
        #: Current live-stream feedback state.  Stream generation / frame sequence / command
        #: confirmation time together decide whether a frame may update the operator KPIs.
        self._live_stream_generation = 0
        self._live_last_frame_seq: int | None = None
        self._live_last_frame_at: float | None = None
        self._live_reference_dn: float | None = None
        self._live_command_seq = 0
        self._live_command_confirmed_seq = 0
        self._live_command_confirmed_at: float | None = None
        self._live_command_frame_seq_at_confirm: int | None = None
        self._live_command_stabilizing = False
        self._live_command_drained = True
        self._live_nak = False
        self._live_stream_stopped = False
        self._live_confirmed_values: dict[str, Any] = {}
        self._live_response_note = (
            "仿真无响应模型：画面与 DN 仅验证界面链路，不代表探测器对 GPOL/积分时间的响应"
            if getattr(self.session, "is_simulation", True)
            else ""
        )
        self._live_metrics: dict[str, Any] = self._live_metric_defaults("未取流")
        #: Bumped on every project/station switch so late telemetry callbacks and queued
        #: live-frame signals from the previous project are dropped instead of leaking.
        self._project_generation = 0
        #: Zero-Qt state machine owning the canvas epoch, teardown/apply nesting and the
        #: per-widget commit dirty keys (see :mod:`ir_test_runner.input_commit_guard`).
        self._commit_guard = InputCommitGuard()
        self._dark_theme = False
        #: Recipe-driven polarity lock (``recipe_polarity_locked`` + ``recipe_polarity``).
        #: Independent of the run lock: it survives run end until the recipe is cleared.
        self._recipe_polarity_locked = False
        self._recipe_polarity_inverted: bool | None = None
        #: Deferred close: a close requested while a worker thread still runs is ignored and
        #: finalized from ``_on_run_finished`` after the thread is joined.  Closing the
        #: hardware session under a live SDK/serial call (or destroying a running QThread)
        #: crashes the process with 0xC0000409, so the window deliberately stays open.
        self._close_requested = False
        self._session_closed = False
        #: WS-1000 title-bar drag & 8-edge frameless resize bookkeeping.
        self._drag_offset: QPoint | None = None
        self._resize_edges: Qt.Edge = Qt.Edge(0)
        self._resize_press_global = QPoint()
        self._resize_orig_geom = QRect()
        self._cursor_overridden = False
        self._status_text = "就绪"
        #: Directory the current project was loaded from (``None`` for in-memory projects).
        self.project_dir: Path | None = Path(project_dir).resolve() if project_dir else None

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._poll_live_values)

        self._frame_timer = QTimer(self)
        self._frame_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._frame_timer.setInterval(FRAME_POLL_INTERVAL_MS)
        self._frame_timer.timeout.connect(self._poll_live_frame)
        self._live_frame_ready.connect(
            self._on_live_frame_ready, Qt.ConnectionType.QueuedConnection
        )
        self._telemetry_snapshot_ready.connect(
            self._on_telemetry_snapshot_ready, Qt.ConnectionType.QueuedConnection
        )
        self._bind_session_frame_callback()

        self.setStyleSheet(load_runner_theme(dark=False))
        self._build_ui()
        # Eagerly materialise the ``moreBtn`` actions so ``debug_action`` / ``theme_action`` /
        # ``about_action`` exist from construction (public API kept stable).
        self.more_menu = self._build_more_menu()
        self.debug_shortcut = QShortcut(QKeySequence("Ctrl+L"), self)
        self.debug_shortcut.activated.connect(self.open_debug_dialog)
        self.process_debug_shortcut = QShortcut(QKeySequence("F9"), self)
        self.process_debug_shortcut.activated.connect(self.open_process_debug_dialog)
        self.process_debug_ctrl_p_shortcut = QShortcut(QKeySequence("Ctrl+P"), self)
        self.process_debug_ctrl_p_shortcut.activated.connect(self.open_process_debug_dialog)
        self._apply_values(self._initial_values())
        self._apply_all_linkages()
        # Event-driven timers: nothing runs while the window is idle (0% CPU).  ``_poll_timer``
        # starts with a foreground flow, ``_frame_timer`` with an open FX3 stream, and live
        # frames are primarily driven by the session callback through ``_live_frame_ready``.
        self._sync_initial_hardware_state()

    # -- construction ------------------------------------------------------
    def _build_ui(self) -> None:
        """Build ``#centralWidget`` (2,2,2,2 / spacing 0) + title bar + content widget."""
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        central = QWidget(self)
        central.setObjectName("centralWidget")
        central.setMouseTracking(True)
        self.central_widget = central
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(2, 2, 2, 2)
        central_layout.setSpacing(0)
        central_layout.addWidget(self._build_title_bar())
        central_layout.addWidget(self._build_connect_bar())

        self._content = self._build_content()
        central_layout.addWidget(self._content, 1)
        root.addWidget(central)
        self._sync_fit_page_button()

    def _build_content(self, project: ProjectSpec | None = None) -> QWidget:
        """Build the ``#contentWidget`` holding ``#tabBar`` pages for ``project``.

        The page widgets, the :class:`CustomTabWidget` and the fresh
        :class:`BoundWidget` list are all built locally and only published on ``self``
        once the whole build succeeded.  A failing widget (e.g. an invalid ``min_val``)
        therefore never leaves the window half-switched.
        """
        target = self.project if project is None else project
        content = QWidget(self.central_widget)
        content.setObjectName("contentWidget")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(12, 9, 12, 9)
        content_layout.setSpacing(3)

        tab_widget = CustomTabWidget(content)
        content_layout.addWidget(tab_widget, 1)

        records: list[BoundWidget] = []
        try:
            for index, page in enumerate(target.pages):
                surface = self._build_page_surface(page, index, tab_widget, records)
                tab_widget.add_page(page.title, surface)
            if tab_widget.pages.count() == 0:
                hint = QLabel("工程没有页面，请在 Designer 中组态页面后重新发布。", content)
                hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
                tab_widget.add_page("工程页面", hint)
        except Exception:
            content.setParent(None)
            content.deleteLater()
            raise

        power_strip = None
        if any((r.spec.props or {}).get("auto_power_monitor") is True for r in records):
            power_strip = QLabel(tab_widget.tab_bar)
            power_strip.setStyleSheet("color:#16869c; font-weight:600; padding:0 12px;")
            tab_widget._bar_layout.addWidget(power_strip)
        panel = None
        if any((r.spec.props or {}).get("test_entry") is True for r in records):
            panel = FlowPanel(target, tab_widget)
            panel.hide()
        panel_button = None
        if panel and panel.entries:
            panel_button = QPushButton("测试流程", tab_widget.tab_bar)
            panel_button.setCheckable(True)
            panel_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            tab_widget._bar_layout.addWidget(panel_button)
            tab_widget.layout().addWidget(panel, 1)
            panel_button.toggled.connect(self._show_flow_panel)
            panel.navigate.connect(self._locate_test_entry)

        # Commit only after every page widget built successfully.
        self.power_strip = power_strip
        self.flow_panel = panel if panel_button is not None else None
        self.flow_panel_button = panel_button
        self.tab_widget = tab_widget
        self.bound_widgets = records
        # A hidden page tab defers its heavy repaints; switching back flushes them once.
        tab_widget.current_changed.connect(self._on_page_changed)
        return content

    def _show_flow_panel(self, visible: bool) -> None:
        with self._commit_guard.tearing_down_scope():
            self.tab_widget.pages.setVisible(not visible)
            self.flow_panel.setVisible(visible)

    def _locate_test_entry(self, widget_id: str) -> None:
        if self._running or self._thread is not None:
            return
        record = next((r for r in self.bound_widgets if r.spec.id == widget_id), None)
        if record is None:
            return
        with self._commit_guard.tearing_down_scope():
            self.tab_widget.set_current_index(record.page_index)
            scroll = self.tab_widget.pages.currentWidget()
            if isinstance(scroll, QScrollArea):
                scroll.ensureWidgetVisible(record.widget)
            record.widget.setFocus(Qt.FocusReason.OtherFocusReason)
        self._set_status(f"已定位到「{record.spec.title}」，请核对参数后启动。")

    def _on_page_changed(self, index: int) -> None:
        """Repaint the deferred controls of the tab that just became visible."""
        if self.flow_panel_button is not None:
            self.flow_panel_button.setChecked(False)
        self._flush_pending_renders(index)
        self._sync_fit_page_button()

    def _flush_pending_renders(self, page_index: int | None = None) -> int:
        """Render at most one deferred value per dirty widget on the now-visible page."""
        flushed = 0
        for record in self.bound_widgets:
            if not record.pending_render:
                continue
            if page_index is not None and record.page_index != page_index:
                continue
            if self._page_is_hidden(record):
                continue
            value = record.pending_value
            record.pending_render = False
            record.pending_value = None
            record.last_render = self._render_fingerprint(value)
            self._render_value(record, value)
            flushed += 1
        return flushed

    def _page_is_hidden(self, record: BoundWidget) -> bool:
        """True only when a multi-page project is showing another tab.

        Windows built without a committed tab widget (tests, previews) always render, so
        the deferral can never silently swallow a single-page update.
        """
        tab_widget = getattr(self, "tab_widget", None)
        if tab_widget is None:
            return False
        try:
            if tab_widget.pages.count() <= 1:
                return False
            return record.page_index != tab_widget.current_index()
        except Exception:  # pragma: no cover - defensive: unknown container shape
            return False

    def _build_title_bar(self) -> QWidget:
        bar = QWidget(self)
        bar.setObjectName("titleBar")
        bar.setFixedHeight(TITLE_BAR_HEIGHT)
        bar.setMouseTracking(True)
        bar.installEventFilter(self)
        self.title_bar = bar
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(9, 0, 5, 0)
        layout.setSpacing(6)

        self.ico_label = QLabel(bar)
        self.ico_label.setObjectName("icoLabel")
        icon = load_runner_icon("runner/favicon.ico") or load_runner_icon("designer/run.png")
        if icon is not None:
            self.ico_label.setPixmap(icon.pixmap(22, 22))
        else:
            self.ico_label.setText("IR")

        self.title_label = QLabel(self.project.name, bar)
        self.title_label.setObjectName("titleLabel")
        # Bounded width: the title bar already carries the station, polarity, detector port and
        # run controls, so an arbitrarily long project name must not push them out of the
        # 1073 px WS-1000 window (the label keeps the full text, the tooltip shows it too).
        self.title_label.setMaximumWidth(TITLE_LABEL_MAX_WIDTH)
        self.title_label.setToolTip(self.project.name)
        layout.addWidget(self.ico_label)
        layout.addWidget(self.title_label)
        layout.addStretch(1)

        # WS-1000 UcsRunner.exe (0x140034230): #titleBar holds ONLY icon, title, spacer and
        # the four 30x30 window buttons; instrument/station controls sit in #connectWidget below.
        self.more_btn = self._build_title_button("moreBtn", bar)
        self.more_btn.setToolTip("更多")
        self.more_btn.clicked.connect(self._show_more_menu)
        layout.addWidget(self.more_btn)

        self.min_btn = self._build_title_button("minBtn", bar)
        self.min_btn.setToolTip("最小化")
        self.min_btn.clicked.connect(self.showMinimized)
        self.max_btn = self._build_title_button("maxBtn", bar)
        self.max_btn.setToolTip("最大化")
        self.max_btn.clicked.connect(self._toggle_maximized)
        self.close_btn = self._build_title_button("closeBtn", bar)
        self.close_btn.setToolTip("关闭")
        self.close_btn.clicked.connect(self.close)
        for button in (self.min_btn, self.max_btn, self.close_btn):
            layout.addWidget(button)
        return bar

    def _build_connect_bar(self) -> QWidget:
        """Build WS-1000 ``#connectWidget`` instrument & execution strip below ``#titleBar``."""
        bar = QWidget(self)
        bar.setObjectName("connectWidget")
        bar.setFixedHeight(CONNECT_BAR_HEIGHT)
        self.connect_widget = bar
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(12, 4, 12, 4)
        layout.setSpacing(8)

        self.station_label = QLabel(self.session.describe(), bar)
        self.station_label.setObjectName("stationLabel")
        self.station_label.setMaximumWidth(STATION_LABEL_MAX_WIDTH)
        self.station_label.setToolTip(self.session.describe())
        self.switch_station_btn = QPushButton("切换工位", bar)
        self.switch_station_btn.setObjectName("switchStationBtn")
        self.switch_station_btn.setToolTip("自动查找本机 station.local.json，或手动选择工位配置")
        self.switch_station_btn.clicked.connect(self.switch_station)
        self.station_config_btn = QPushButton("工位配置…", bar)
        self.station_config_btn.setObjectName("stationConfigBtn")
        self.station_config_btn.setToolTip("枚举本机 COM / VISA / FX3 资源并配置当前工位")
        self.station_config_btn.clicked.connect(self.open_station_config)

        divider = QFrame(bar)
        divider.setObjectName("connectDivider")
        divider.setFrameShape(QFrame.Shape.VLine)
        divider.setFixedSize(1, 18)

        self.serial_caption_label = QLabel("串口", bar)
        self.serial_caption_label.setObjectName("serialCaptionLabel")

        self.detector_port_combo = DetectorPortCombo(bar)
        self.detector_port_combo.setObjectName("detectorPortCombo")
        self.detector_port_combo.setEditable(True)
        self.detector_port_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.detector_port_combo.setCompleter(None)
        self.detector_port_combo.setMinimumWidth(DETECTOR_PORT_COMBO_MIN_WIDTH)
        line_edit = self.detector_port_combo.lineEdit()
        if line_edit is not None:
            line_edit.setPlaceholderText("未选串口")
        self._populate_detector_ports()
        self.detector_port_combo.about_to_show.connect(self._populate_detector_ports)
        self.detector_port_combo.activated.connect(
            lambda _index=0: self.set_detector_port(self.detector_port_combo.currentText())
        )
        self.close_serial_btn = QPushButton("关串口", bar)
        self.close_serial_btn.setObjectName("closeSerialBtn")
        self.close_serial_btn.setToolTip("释放探测器串口长连接，便于其他工具使用或重新插拔")
        self.close_serial_btn.setFixedHeight(26)
        self.close_serial_btn.clicked.connect(self.close_detector_serial)

        self.pixel_invert_check = QCheckBox("像素反转", bar)
        self.pixel_invert_check.setObjectName("pixelInvertCheck")
        self.pixel_invert_check.setToolTip(
            "开启后按 65535-x 统一反转实时图、批采统计与导出，运行期间锁定"
        )
        previous_signals = self.pixel_invert_check.blockSignals(True)
        self.pixel_invert_check.setChecked(bool(getattr(self.session, "pixels_inverted", True)))
        self.pixel_invert_check.blockSignals(previous_signals)
        self.pixel_invert_check.toggled.connect(self._on_pixel_invert_toggled)

        self.fit_page_btn = QPushButton("展开全宽", bar)
        self.fit_page_btn.setObjectName("fitPageBtn")
        self.fit_page_btn.setToolTip("展开窗口以完整显示双栏宽页，免横向滚动")
        self.fit_page_btn.setVisible(False)
        self.fit_page_btn.clicked.connect(self.toggle_fit_page_width)

        self.stop_btn = QPushButton("停止", bar)
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_run)
        self.status_label = QLabel("就绪", bar)
        self.status_label.setObjectName("statusLabel")
        self.status_label.setMinimumWidth(STATUS_MIN_WIDTH)
        self.status_label.setMaximumWidth(STATUS_MAX_WIDTH)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.status_label.setToolTip("就绪")

        layout.addWidget(self.station_label)
        layout.addWidget(self.switch_station_btn)
        layout.addWidget(self.station_config_btn)
        layout.addWidget(divider)
        layout.addWidget(self.serial_caption_label)
        layout.addWidget(self.detector_port_combo)
        layout.addWidget(self.close_serial_btn)
        layout.addWidget(self.pixel_invert_check)
        layout.addStretch(1)
        layout.addWidget(self.fit_page_btn)
        layout.addWidget(self.status_label)
        layout.addWidget(self.stop_btn)
        return bar

    def _active_page_needed_width(self) -> int:
        tab_widget = getattr(self, "tab_widget", None)
        if tab_widget is None:
            return WINDOW_WIDTH
        scroll = tab_widget.pages.currentWidget()
        surface = scroll.widget() if hasattr(scroll, "widget") else None
        if surface is None:
            return WINDOW_WIDTH
        return int(surface.minimumWidth()) + 32

    def _sync_fit_page_button(self) -> None:
        btn = getattr(self, "fit_page_btn", None)
        if btn is None:
            return
        needed = self._active_page_needed_width()
        wide_page = needed > WINDOW_WIDTH + 32
        expanded = self.width() > WINDOW_WIDTH + 32
        btn.setVisible(bool(wide_page or expanded))
        if expanded:
            btn.setText("标准宽度")
            btn.setToolTip("收回到 WS-1000 标准窗口宽度 (1073 px)")
        else:
            btn.setText("展开全宽")
            btn.setToolTip(f"展开窗口至 {needed} px，完整显示当前宽页免横向滚动")

    def toggle_fit_page_width(self) -> int:
        """Toggle between the 1073 px WS-1000 standard width and the active wide page's width."""
        if self.isMaximized():
            return self.width()
        needed = self._active_page_needed_width()
        if self.width() > WINDOW_WIDTH + 32:
            target = WINDOW_WIDTH
        else:
            screen = self.screen() or QApplication.primaryScreen()
            raw_cap = screen.availableGeometry().width() if screen is not None else 1920
            cap = raw_cap if raw_cap > WINDOW_WIDTH else 1920
            target = min(max(WINDOW_WIDTH, needed), cap)
        self.resize(target, self.height())
        self._sync_fit_page_button()
        return self.width()

    @staticmethod
    def _build_title_button(object_name: str, parent: QWidget) -> TitleBarButton:
        """Create one 30×30 title-bar button with the real WS-1000 icon (§5.2)."""
        def_name, sel_name, fallback = TITLE_BUTTON_ICONS[object_name]
        return TitleBarButton(
            object_name, fallback, parent, icon_names=(def_name, sel_name)
        )

    # -- moreBtn menu (WS-1000 §5.4) --------------------------------------
    def _build_more_menu(self) -> QMenu:
        """Build the ``moreBtn`` menu in WS-1000 order (§5.4)."""
        menu = QMenu(self)
        menu.setObjectName("moreMenu")
        self.select_proj_action = menu.addAction(MORE_MENU_SELECT_PROJ)
        self.select_proj_action.setToolTip("选择另一个 project.json 工程目录或示例工程并重新载入")
        self.select_proj_action.triggered.connect(self.open_select_project_dialog)
        self.debug_action = menu.addAction(MORE_MENU_DEBUG)
        self.debug_action.setToolTip("打开通信/指令调试器（快捷键 Ctrl+L）")
        self.debug_action.triggered.connect(self.open_debug_dialog)
        self.process_debug_action = menu.addAction(MORE_MENU_PROCESS_DEBUG)
        self.process_debug_action.setToolTip("打开流程单步/断点调试器（快捷键 F9 / Ctrl+P）")
        self.process_debug_action.triggered.connect(self.open_process_debug_dialog)
        self.theme_action = menu.addAction(MORE_MENU_THEME)
        self.theme_action.setToolTip("当前：深色主题" if self._dark_theme else "当前：浅色主题")
        self.theme_action.triggered.connect(self.toggle_theme)
        self.version_action = menu.addAction(MORE_MENU_VERSION)
        self.version_action.triggered.connect(self.open_about_dialog)
        self.about_action = menu.addAction(MORE_MENU_ABOUT)
        self.about_action.triggered.connect(self.open_about_dialog)
        return menu

    def _show_more_menu(self) -> QMenu:
        """Pop the ``moreBtn`` menu under the title-bar button."""
        self.more_menu = self._build_more_menu()
        self.more_menu.popup(self.more_btn.mapToGlobal(QPoint(0, self.more_btn.height())))
        return self.more_menu

    def toggle_theme(self) -> bool:
        """Flip between the WS-1000 light and dark runner stylesheets; return dark state."""
        self._dark_theme = not self._dark_theme
        self.setStyleSheet(load_runner_theme(dark=self._dark_theme))
        theme_action = getattr(self, "theme_action", None)
        if theme_action is not None:
            theme_action.setToolTip("当前：深色主题" if self._dark_theme else "当前：浅色主题")
        # Modern canvas widgets that paint their own chrome re-tint themselves.
        for record in self.bound_widgets:
            setter = getattr(record.widget, "set_dark_theme", None)
            if not callable(setter):
                continue
            try:
                setter(bool(self._dark_theme))
            except Exception:
                pass
        self._refresh_status_label()
        return self._dark_theme

    def open_debug_dialog(self) -> CmdDebugDlg:
        """Open the WS-1000 调试指令 dialog bound to the live session (non-modal)."""
        dialog = CmdDebugDlg(self.session, self)
        self.debug_dialog = dialog
        dialog.show()
        dialog.raise_()
        return dialog

    def open_process_debug_dialog(self) -> ProcessDebugDlg:
        """Open the WS-1000 流程调试 dialog (breakpoints, single-step, live var watch)."""
        dialog = ProcessDebugDlg(self.project, self.debug_controller, self)
        self.process_debug_dialog = dialog
        dialog.show()
        dialog.raise_()
        return dialog

    def open_about_dialog(self) -> AboutDlg:
        """Open the WS-1000 关于 / 版本信息 dialog (non-modal)."""
        dialog = AboutDlg(self.project.name, self)
        self.about_dialog = dialog
        dialog.show()
        dialog.raise_()
        return dialog

    def open_select_project_dialog(self) -> SelectProjDlg:
        """Open the WS-1000 工程选择 dialog (non-modal); 确定 reloads the chosen project."""
        recent = [self.project_dir] if self.project_dir is not None else []
        dialog = SelectProjDlg(current_dir=self.project_dir, recent=recent, parent=self)
        dialog.accepted.connect(lambda d=dialog: self._on_project_selected(d))
        self.select_proj_dialog = dialog
        dialog.show()
        dialog.raise_()
        return dialog

    def open_login_dialog(self, expected_password: str | None = None) -> LoginDlg:
        """Open the WS-1000 登录 dialog as a clean modal dialog."""
        dialog = LoginDlg(expected_password, self)
        self.login_dialog = dialog
        dialog.exec()
        return dialog

    def _on_project_selected(self, dialog: SelectProjDlg) -> None:
        """Load the project picked in :class:`SelectProjDlg` into this runner window."""
        selected = dialog.selected_project()
        if selected is None:
            self._set_status("工程不存在。", error=True)
            return
        self.load_project_dir(selected)

    # -- project reload ----------------------------------------------------
    def load_project_dir(self, project_dir: Path | str) -> bool:
        """Load ``project.json`` from ``project_dir`` and rebuild this window (never crashes)."""
        self._set_status("正在加载工程，请稍后")
        try:
            from ir_test_designer.core.project import load_project

            project = load_project(project_dir)
        except Exception as exc:
            self._set_status(f"工程不存在。{exc}", error=True)
            return False
        return self.set_project(project, project_dir=Path(project_dir))

    def set_project(self, project: ProjectSpec, *, project_dir: Path | None = None) -> bool:
        """Swap the loaded project and rebuild the tab pages, keeping the live session.

        The candidate content is built *before* anything is committed.  A malformed
        project (e.g. an invalid ``min_val``) therefore leaves the previous project,
        title, resource mappings, runtime values and widgets completely untouched and
        reports an error instead of showing a half-built window.
        """
        if self._running:
            self._set_status("正在执行，停止后再切换工程", error=True)
            return False
        # Tear-down guard: the old canvas loses focus while the new one is built/committed,
        # and that focus loss must never dispatch the *previous* project's commit flow.
        with self._commit_guard.tearing_down_scope():
            # Keep the outgoing records: ``_build_content`` publishes the new list, but the
            # old widgets are the ones that must be silenced before deletion.
            previous_records = list(self.bound_widgets)
            # Start switching: every telemetry/frame epoch captured for Project A becomes
            # stale now, so a blocked read that wakes up after commit can never pollute B.
            self._project_generation += 1
            self._stop_telemetry()
            # Idle timers belong to the old project's canvas: never keep ticking during a swap.
            self._poll_timer.stop()
            self._stop_frame_timer()
            # Re-tag the session callback with the new generation immediately, so even a
            # failed build keeps receiving frames tagged for the *current* project.
            self._bind_session_frame_callback()
            # New canvas epoch: widgets built below capture this generation when wired.
            previous_ui_generation = self._commit_guard.begin_canvas_rebuild()
            try:
                candidate = self._build_content(project)
            except Exception as exc:
                # Roll the epoch back so the still-live widgets keep their on_commit.
                self._commit_guard.rollback_canvas_rebuild(previous_ui_generation)
                self._sync_initial_hardware_state()
                self._set_status(f"工程加载失败：{exc}", error=True)
                return False

            # Commit the new project only after the whole content built successfully.
            self.project = project
            self.project_dir = project_dir
            self._param_names = {param.id: param.name for param in project.parameters}
            #: Inverse map so a snapshot keyed by parameter id reaches name-bound widgets.
            self._param_ids_by_name = {param.name: param.id for param in project.parameters}
            self._nodes_by_id = {
                node.id: node
                for flow in (*project.flows, *project.subflows)
                for node in _iter_nodes(flow.nodes)
            }
            self.session.map_project_resources(project)
            self._reset_project_runtime_state()
            self.title_label.setText(project.name)
            self.setWindowTitle(f"{project.name} - IR 测试运行器")
            # ``_build_content`` already published the *new* records, so the old canvas is
            # detached explicitly before its widgets are destroyed.
            self._detach_input_widgets(previous_records)
            self._replace_content(candidate)
            self._apply_values(self._initial_values())
            self._apply_all_linkages()
            self._sync_initial_hardware_state()
            self._sync_fit_page_button()
            self._set_status(f"工程已加载，正在初始化数据（{project.name}）", hold_s=2.5)
            return True

    def _reset_project_runtime_state(self) -> None:
        """Forget all measurements cached for the previous project (no A -> B leakage).

        Project A's ``mean_dn``, thresholds, curves, queued flows and last report must
        never appear as Project B's values: the live session stays open, but every
        project-scoped runtime cache is dropped before the new pages render.
        """
        reset_session = getattr(self.session, "reset_runtime_state", None)
        if callable(reset_session):
            try:
                reset_session()
            except Exception:  # pragma: no cover - defensive only
                self.session.runtime_vars.clear()
        self.presenter = RunnerPresenter()
        self.tag_bus.clear()
        self._ctx = None
        self.last_report = None
        self.last_reports = []
        self._finished_values = {}
        self._running_flow_name = ""
        self._live_frame_count = 0
        self._reset_live_feedback_state("未取流")
        self._live_stream_stopped = False
        self._recipe_polarity_locked = False
        self._recipe_polarity_inverted = None
        for record in self.bound_widgets:
            record.history.clear()
            record.last_render = ""
            record.image_ready = False
            record.log_count = 0

    def _replace_content(self, new: QWidget) -> None:
        """Swap ``#contentWidget`` for ``new`` and dispose of the previous one."""
        old = self._content
        layout = self.central_widget.layout()
        if layout is not None:
            layout.replaceWidget(old, new)
        new.setParent(self.central_widget)
        old.setParent(None)
        old.deleteLater()
        self._content = new
        new.show()

    def _detach_input_widgets(self, records: list[BoundWidget] | None = None) -> None:
        """Clear dirty state / focus and block signals on the widgets being torn down.

        ``editingFinished`` fires on *focus loss*, so destroying a focused spin box would
        otherwise look like an operator commit.  The commit guard already rejects such a
        dispatch (teardown scope); this makes the old widgets inert as well.  ``records``
        defaults to the live canvas; ``set_project`` passes the outgoing list because the
        incoming one is already published by ``_build_content``.
        """
        for record in self.bound_widgets if records is None else records:
            if record.spec.kind not in INPUT_KINDS:
                continue
            widget = record.widget
            self._mark_widget_clean(widget)
            try:
                widget.blockSignals(True)
            except Exception:
                pass
            try:
                if widget.hasFocus():
                    widget.clearFocus()
            except Exception:
                pass

    # -- title-bar drag / double-click / 8-edge frameless resize -----------
    def _hit_resize_edges(self, win_pos: QPoint) -> Qt.Edge:
        """Return active resize edge mask within ``RESIZE_BORDER_PX`` of outer frame."""
        if self.isMaximized() or self.isFullScreen():
            return Qt.Edge(0)
        edges = Qt.Edge(0)
        w, h = self.width(), self.height()
        x, y = win_pos.x(), win_pos.y()
        if 0 <= x < RESIZE_BORDER_PX:
            edges |= Qt.Edge.LeftEdge
        elif w - RESIZE_BORDER_PX <= x <= w:
            edges |= Qt.Edge.RightEdge
        if 0 <= y < RESIZE_BORDER_PX:
            edges |= Qt.Edge.TopEdge
        elif h - RESIZE_BORDER_PX <= y <= h:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _sync_resize_cursor(self, edges: Qt.Edge) -> None:
        if edges in (
            Qt.Edge.TopEdge | Qt.Edge.LeftEdge,
            Qt.Edge.BottomEdge | Qt.Edge.RightEdge,
        ):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
            self._cursor_overridden = True
        elif edges in (
            Qt.Edge.TopEdge | Qt.Edge.RightEdge,
            Qt.Edge.BottomEdge | Qt.Edge.LeftEdge,
        ):
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
            self._cursor_overridden = True
        elif edges in (Qt.Edge.LeftEdge, Qt.Edge.RightEdge):
            self.setCursor(Qt.CursorShape.SizeHorCursor)
            self._cursor_overridden = True
        elif edges in (Qt.Edge.TopEdge, Qt.Edge.BottomEdge):
            self.setCursor(Qt.CursorShape.SizeVerCursor)
            self._cursor_overridden = True
        elif self._cursor_overridden:
            self.unsetCursor()
            self._cursor_overridden = False

    def _begin_edge_resize(self, edges: Qt.Edge, global_pos: QPoint) -> bool:
        if not edges:
            return False
        handle = self.windowHandle()
        if handle is not None:
            try:
                if handle.startSystemResize(edges):
                    return True
            except Exception:
                pass
        self._resize_edges = edges
        self._resize_press_global = global_pos
        self._resize_orig_geom = QRect(self.geometry())
        return True

    def _apply_fallback_resize(self, global_pos: QPoint) -> None:
        if not self._resize_edges:
            return
        delta = global_pos - self._resize_press_global
        orig = self._resize_orig_geom
        left, top, right, bottom = orig.left(), orig.top(), orig.right(), orig.bottom()
        min_w, min_h = self.minimumWidth(), self.minimumHeight()
        if self._resize_edges & Qt.Edge.LeftEdge:
            left = min(right - min_w + 1, left + delta.x())
        elif self._resize_edges & Qt.Edge.RightEdge:
            right = max(left + min_w - 1, right + delta.x())
        if self._resize_edges & Qt.Edge.TopEdge:
            top = min(bottom - min_h + 1, top + delta.y())
        elif self._resize_edges & Qt.Edge.BottomEdge:
            bottom = max(top + min_h - 1, bottom + delta.y())
        self.setGeometry(QRect(QPoint(left, top), QPoint(right, bottom)))

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            edges = self._hit_resize_edges(event.position().toPoint())
            if self._begin_edge_resize(edges, event.globalPosition().toPoint()):
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._resize_edges and (event.buttons() & Qt.MouseButton.LeftButton):
            self._apply_fallback_resize(event.globalPosition().toPoint())
            event.accept()
            return
        if not event.buttons():
            self._sync_resize_cursor(self._hit_resize_edges(event.position().toPoint()))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton and self._resize_edges:
            self._resize_edges = Qt.Edge(0)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._resize_edges and self._cursor_overridden:
            self.unsetCursor()
            self._cursor_overridden = False
        super().leaveEvent(event)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt API
        """Move the window when ``#titleBar`` is dragged; double-click toggles maximize."""
        if watched is getattr(self, "title_bar", None):
            event_type = event.type()
            if event_type == QEvent.Type.MouseMove and not event.buttons() and not self._resize_edges:
                win_pos = watched.mapTo(self, event.position().toPoint())
                self._sync_resize_cursor(self._hit_resize_edges(win_pos))
            if (
                event_type == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton
            ):
                win_pos = watched.mapTo(self, event.position().toPoint())
                edges = self._hit_resize_edges(win_pos)
                if edges and self._begin_edge_resize(edges, event.globalPosition().toPoint()):
                    return True
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                return False
            if event_type == QEvent.Type.MouseMove and self._resize_edges:
                if event.buttons() & Qt.MouseButton.LeftButton:
                    self._apply_fallback_resize(event.globalPosition().toPoint())
                    return True
            if event_type == QEvent.Type.MouseMove and self._drag_offset is not None:
                if event.buttons() & Qt.MouseButton.LeftButton and not self.isMaximized():
                    self.move(event.globalPosition().toPoint() - self._drag_offset)
                return False
            if event_type == QEvent.Type.MouseButtonRelease:
                self._drag_offset = None
                self._resize_edges = Qt.Edge(0)
                return False
            if (
                event_type == QEvent.Type.MouseButtonDblClick
                and event.button() == Qt.MouseButton.LeftButton
            ):
                self._toggle_maximized()
                return True
        return super().eventFilter(watched, event)

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt API
        """Keep ``maxBtn`` on the maximize / restore icon while the window state changes."""
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._sync_max_button_icon()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._refresh_status_label()
        self._sync_fit_page_button()

    def _toggle_maximized(self) -> None:
        self.showNormal() if self.isMaximized() else self.showMaximized()
        self._sync_max_button_icon()

    def _sync_max_button_icon(self) -> None:
        """Swap ``maxBtn`` between the maximize and the windowed (restore) icons."""
        button = getattr(self, "max_btn", None)
        if button is None:
            return
        restore = self.isMaximized() or self.isFullScreen()
        def_name, sel_name = MAX_RESTORE_ICONS if restore else TITLE_BUTTON_ICONS["maxBtn"][:2]
        button.set_icons(def_name, sel_name)
        button.setToolTip("还原" if restore else "最大化")

    def _build_page_surface(
        self,
        page,
        page_index: int,
        tab_widget: CustomTabWidget,
        records: list[BoundWidget],
    ) -> QWidget:
        width, height = compute_page_base_size(
            page.widgets,
            min_width=TAB_MIN_WIDTH,
            min_height=TAB_MIN_HEIGHT,
            pad_x=12,
            pad_y=12,
        )
        surface = ResponsivePageSurface(
            list(page.widgets),
            base_width=width,
            base_height=height,
        )

        containers: dict[str, QWidget] = {}
        for spec in sorted(page.widgets, key=lambda w: 0 if w.kind == "group_box" else 1):
            host = containers.get(spec.parent_id, surface) if spec.parent_id else surface
            widget = create_widget_instance(spec, host, design_mode=False)
            widget.setGeometry(spec.x, spec.y, spec.w, spec.h)
            surface.register_widget(spec.id, widget)
            if spec.kind == "group_box":
                containers[spec.id] = widget
                widget.lower()
            widget.show()

            if spec.kind == "plot2d":
                self._configure_live_canvas(widget)
            record = BoundWidget(page_index=page_index, spec=spec, widget=widget)
            if spec.kind == "kpi":
                labels = widget.findChildren(QLabel)
                record.value_label = labels[-1] if labels else None
            if spec.kind == "switch":
                widget.clicked.connect(lambda checked=False, s=spec: self._on_canvas_switch(s, checked))
            elif isinstance(widget, QPushButton):
                widget.clicked.connect(lambda _checked=False, s=spec: self._on_canvas_button(s))
            if spec.kind in INPUT_KINDS:
                self._connect_input_signals(record)
            records.append(record)

        scroll = QScrollArea(tab_widget.pages)
        scroll.setObjectName("pageScroll")
        scroll.setWidgetResizable(True)
        scroll.setWidget(surface)
        return scroll

    # -- editable canvas widgets ------------------------------------------
    def _connect_input_signals(self, record: BoundWidget) -> None:
        """Route each input widget's user-edit signal into the shared runtime vars.

        Declarative ``props.on_commit`` adds a *second* opt-in connection that dispatches
        ``bind.flow`` only on a real operator commit (Enter / focus loss, item activation,
        click, slider release).  The default ``False`` keeps pure-local edits local: a
        wheel tick or arrow key must never spam a serial command.
        """
        widget = record.widget
        kind = record.spec.kind
        handler = lambda *_args, r=record: self._on_input_edited(r)  # noqa: E731 - Qt slot
        try:
            if kind == "text_input":
                widget.textChanged.connect(handler)
            elif kind == "number_input":
                widget.valueChanged.connect(handler)
            elif kind == "combo":
                widget.currentTextChanged.connect(handler)
            elif kind in ("checkbox", "radio"):
                widget.toggled.connect(handler)
            elif kind == "slider":
                widget.valueChanged.connect(handler)
        except Exception:  # pragma: no cover - defensive: a widget without the signal
            return

        if not self._commit_flow_id(record.spec):
            return
        # Capture the canvas UI epoch: a late focus-loss of a disposed project can never
        # dispatch into the project that replaced it, while station switches keep live widgets active.
        generation = self._commit_guard.ui_generation
        commit = lambda *_args, g=generation, w=widget, s=record.spec: self._dispatch_input_commit(  # noqa: E731
            g, w, s
        )
        try:
            if kind == "number_input":
                # ``valueChanged`` fires on every wheel/arrow tick; only Enter or focus
                # loss is an operator commit for a spin box (and only when dirty).
                widget.editingFinished.connect(commit)
            elif kind == "combo":
                # ``activated`` is user-only; ``setCurrentIndex`` never emits it.
                widget.activated.connect(commit)
            elif kind in ("checkbox", "radio"):
                # ``clicked`` is user-only; programmatic ``setChecked`` never emits it.
                widget.clicked.connect(commit)
            elif kind == "slider":
                # ``ValueSlider`` wraps a real ``QSlider``; its mouse release is the commit.
                slider = getattr(widget, "slider", None)
                owner = slider if slider is not None and hasattr(slider, "sliderReleased") else widget
                owner.sliderReleased.connect(commit)
        except Exception:  # pragma: no cover - defensive: a widget without the signal
            return

    def _commit_flow_id(self, spec: WidgetSpec) -> str:
        """Flow dispatched on operator commit: ``props.on_commit`` (default false) + bind."""
        props = spec.props or {}
        if not bool(props.get("on_commit", False)):
            return ""
        # ``bind.flow`` and the legacy ``bind.flow_id`` both resolve through the contract.
        return canonical_bind_flow(spec.bind)

    def _dispatch_input_commit(self, generation: int, widget: QWidget, spec: WidgetSpec) -> None:
        """Dispatch ``bind.flow`` once for a *real* operator commit (never on teardown).

        All commit policy lives in :meth:`InputCommitGuard.consume_commit`: teardown in
        progress, stale canvas epoch, widget no longer bound to the live canvas, an
        invisible page (tab switch / window close), and a spin box that was only
        re-rendered programmatically (no pending edit).  The pending edit is consumed
        *before* the dispatch, so the focus loss that follows Enter never fires again.
        """
        flow_id = self._commit_flow_id(spec)
        if not flow_id:
            return
        record = next((item for item in self.bound_widgets if item.widget is widget), None)
        is_bound = record is not None and record.spec is spec
        try:
            is_visible = bool(widget.isVisible())
        except Exception:  # pragma: no cover - deleted widget
            is_visible = False
        if not self._commit_guard.consume_commit(
            generation=generation,
            key=id(widget),
            requires_dirty=spec.kind == "number_input",
            is_visible=is_visible,
            is_bound=is_bound,
        ):
            return
        if record is None:  # pragma: no cover - ``is_bound`` already guaranteed a record
            return
        self._mark_widget_clean(widget)  # keep the legacy widget mirror in sync
        # Runtime vars / tag bus first so the dispatch sees the exact committed value.
        self._publish_input_value(record)
        self._dispatch_flow(flow_id, spec.title or spec.id)

    def _binding_var(self, spec: WidgetSpec) -> str:
        """Canonical runtime variable name for a widget's ``source`` / ``param`` binding."""
        bind = spec.bind or {}
        source = str(bind.get("source") or "").strip()
        for prefix in ("vars.", "var.", "ctx.", "$"):
            if source.startswith(prefix):
                source = source[len(prefix) :].strip()
        if source:
            return source
        # ``bind.param`` / ``bind.param_id`` resolve to the parameter *name* the flow sees.
        param = canonical_bind_param(bind)
        return self._param_names.get(param, param) if param else ""

    def _bound_scalar_source(self, spec: WidgetSpec) -> str:
        """Runtime variable a scalar widget reflects (``bind.source`` or ``bind.param``)."""
        bind = spec.bind or {}
        source = str(bind.get("source") or "").strip()
        if source:
            return source
        # Resolve either the parameter id or its name to the canonical variable name.
        param = canonical_bind_param(bind)
        return self._param_names.get(param, param) if param else ""

    def _widget_value(self, widget: QWidget, kind: str) -> Any:
        """Read the operator-editable value out of a canvas input widget."""
        if kind == "text_input":
            return widget.text()
        if kind == "number_input":
            return int(widget.value())
        if kind == "combo":
            return widget.currentText()
        if kind in ("checkbox", "radio"):
            return bool(widget.isChecked())
        if kind == "slider":
            return int(widget.value())
        return _MISSING

    def _publish_input_value(self, record: BoundWidget) -> Any:
        """Mirror one widget value into runtime vars / tag bus + linkage (no commit policy)."""
        value = self._widget_value(record.widget, record.spec.kind)
        if value is _MISSING:
            return _MISSING
        var_name = self._binding_var(record.spec)
        if var_name:
            # A new edit supersedes only this field in the display cache. Keep the
            # completed report and detector acknowledgements unchanged.
            self._finished_values.pop(var_name, None)
            self.session.runtime_vars[var_name] = value
            self.tag_bus.set(var_name, value)
            record.last_render = self._render_fingerprint(value)
        # Linkage is pure UI enable/disable: never dispatch a flow from here.
        self._apply_linkage(record, value)
        return value

    def _on_input_edited(self, record: BoundWidget) -> None:
        """Publish a live operator edit and mark the widget dirty (never during apply/teardown)."""
        if self._publish_input_value(record) is _MISSING:
            return
        # Only a genuine operator edit (never ``_apply_values``) marks the widget dirty;
        # a spin box commit (focus loss) is ignored while it is clean.
        self._mark_widget_edited(record.widget)

    def _linkage_config(self, record: BoundWidget) -> dict[str, Any]:
        """Return the widget's non-empty ``props.linkage`` mapping (or ``{}``)."""
        if record.spec.kind not in LINKAGE_KINDS:
            return {}
        linkage = (record.spec.props or {}).get("linkage")
        return dict(linkage) if isinstance(linkage, dict) and linkage else {}

    def _apply_linkage(self, record: BoundWidget, source_value: Any) -> None:
        """Enable/disable bound target widgets from one source widget's linkage rules."""
        linkage = self._linkage_config(record)
        if not linkage:
            return
        targets = evaluate_linkage(source_value, linkage)
        if not targets:
            return
        by_id = {bound.spec.id: bound for bound in self.bound_widgets}
        for target_id, enabled in targets.items():
            # Never allow a source widget to permanently lock itself out.
            if str(target_id) == record.spec.id:
                continue
            target = by_id.get(str(target_id))
            if target is not None:
                target.widget.setEnabled(bool(enabled))

    def _apply_all_linkages(self) -> None:
        """Apply every linkage rule from the widgets' current (initial) values."""
        for record in self.bound_widgets:
            if not self._linkage_config(record):
                continue
            value = self._widget_value(record.widget, record.spec.kind)
            if value is not _MISSING:
                self._apply_linkage(record, value)

    # -- station -----------------------------------------------------------
    def switch_station(self) -> None:
        """Auto-discover local ``station.local.json`` when unloaded, or pick another station file."""
        if self._running:
            self._set_status("正在执行，停止后再切换工位")
            return
        if self.session.station_path is None:
            discovered = discover_station_config(self.project_dir)
            if discovered is not None:
                self.set_station_path(discovered)
                return
        start_dir = str(self.session.station_path.parent) if self.session.station_path is not None else str(Path.cwd())
        path, _selected = QFileDialog.getOpenFileName(
            self,
            "选择工位配置",
            start_dir,
            "工位配置 (*.json *.jsonc);;所有文件 (*.*)",
        )
        if path:
            self.set_station_path(Path(path))

    def set_station_path(self, station_path: Path | str | None) -> bool:
        """Reload device bindings from a station profile (or return to simulation).

        The new session is constructed **before** the old one is touched: the strict real-mode
        contract rejects a missing/broken station profile, and a rejected load must keep the
        currently working session (and its live stream) alive instead of leaving the window
        with a dead session.
        """
        if self._running:
            self._set_status("正在执行，停止后再切换工位")
            return False
        try:
            new_session = DirectHardwareSession(station_path)
        except Exception as exc:  # strict real mode: no silent simulation fallback
            self._set_status(f"工位配置加载失败，已保留当前会话：{exc}", error=True, hold_s=6.0)
            return False
        old_session = self.session
        try:
            new_session.map_project_resources(self.project)
            with old_session.station_change_guard() as previous:
                old_session.check_power_mapping_change(previous, new_session.station)
                self._project_generation += 1
                self._stop_telemetry()
                self._clear_live_plots("FX3 实时图像（未取流）")
                self.session = new_session
                old_session.close()
        except Exception as exc:
            if self.session is old_session:
                new_session.close()
                self._set_status(f"工位未切换，保留当前会话：{exc}", error=True, hold_s=6.0)
                return False
            self._set_status(f"旧工位释放异常：{exc}", error=True, hold_s=6.0)
        self.session.runtime_vars["live_view_on"] = False
        self._live_response_note = (
            "仿真无响应模型：画面与 DN 仅验证界面链路，不代表探测器对 GPOL/积分时间的响应"
            if getattr(self.session, "is_simulation", True)
            else ""
        )
        self._reset_live_feedback_state("未取流")
        self._sync_live_canvas_modes()
        self._bind_session_frame_callback()
        # The new station may own a different polarity default / detector port: mirror both.
        self._sync_pixel_invert_check()
        self._populate_detector_ports()
        if hasattr(self, "station_label"):
            self.station_label.setText(self.session.describe())
        notice = self.session.load_error or "工位配置已加载"
        if self.flow_panel is not None:
            self.flow_panel.reset()
        self._set_status(notice, hold_s=2.5)
        self._apply_values(self._initial_values())
        self._apply_all_linkages()
        self._sync_initial_hardware_state()
        return True

    def _stop_telemetry(self, *, blocking: bool = False) -> None:
        """Stop every background telemetry monitor (project switch / close / stop action).

        Default is *non-blocking*: ``close_async`` clears callbacks and stop events
        immediately and reaps the threads off the GUI thread, so a hardware read stuck
        inside a driver can never freeze the window. ``blocking=True`` keeps the proven
        synchronous bounded join for ``closeEvent`` where the process must not leave a
        poll thread behind.
        """
        self._current_timeout.stop()
        self._live_currents.clear()
        monitors = list(self._telemetry_monitors.values())
        self._telemetry_monitors.clear()
        legacy = self.telemetry
        self.telemetry = None
        if legacy is not None and not any(legacy is monitor for monitor in monitors):
            monitors.append(legacy)
        for monitor in monitors:
            self._close_monitor(monitor, blocking=blocking)

    def _close_telemetry_channel(self, key: str) -> None:
        """Stop one channel monitor (``power:cooler`` / ``power:det`` / ``dmm``)."""
        monitor = self._telemetry_monitors.pop(key, None)
        if monitor is None:
            return
        if self.telemetry is monitor:
            self.telemetry = next(iter(self._telemetry_monitors.values()), None)
        self._close_monitor(monitor)

    @staticmethod
    def _close_monitor(monitor: Any, *, blocking: bool = False) -> None:
        """Prefer ``close_async`` (non-blocking) and fall back to the synchronous ``close``."""
        try:
            if not blocking:
                close_async = getattr(monitor, "close_async", None)
                if callable(close_async):
                    close_async()
                    return
            monitor.close()
        except Exception:
            pass

    # -- title-bar 像素反转 ------------------------------------------------
    def _on_pixel_invert_toggled(self, checked: bool) -> None:
        """Propagate the title-bar switch to the single session polarity owner."""
        inverted = bool(checked)
        setter = getattr(self.session, "set_pixels_inverted", None)
        try:
            if callable(setter):
                setter(inverted)
            else:
                self.session.runtime_vars["pixel_inverted"] = inverted
        except Exception:  # pragma: no cover - a session without polarity support
            pass
        # Polarity changed: the 2%–98% contrast seed must be rebuilt from the next frame.
        self._reset_plot2d_levels()

    def _sync_pixel_invert_check(self) -> None:
        """Mirror ``session.pixels_inverted`` into the title-bar switch (no re-dispatch)."""
        check = getattr(self, "pixel_invert_check", None)
        if check is None:
            return
        # A recipe lock owns the polarity: re-apply it after a station switch so the
        # session can never drift away from the recipe while the switch stays disabled.
        if self._recipe_polarity_locked and self._recipe_polarity_inverted is not None:
            self._apply_session_polarity(self._recipe_polarity_inverted)
        desired = bool(getattr(self.session, "pixels_inverted", True))
        if bool(check.isChecked()) == desired:
            return
        previous = check.blockSignals(True)
        try:
            check.setChecked(desired)
        finally:
            check.blockSignals(previous)
        self._reset_plot2d_levels()

    def _apply_session_polarity(self, inverted: bool) -> None:
        """Write the single session polarity owner without re-entering the checkbox."""
        setter = getattr(self.session, "set_pixels_inverted", None)
        try:
            if callable(setter):
                setter(bool(inverted))
            else:
                self.session.runtime_vars["pixel_inverted"] = bool(inverted)
        except Exception:  # pragma: no cover - a session without polarity support
            self.session.runtime_vars["pixel_inverted"] = bool(inverted)

    def _sync_recipe_polarity(self, values: dict[str, Any]) -> None:
        """Lock the polarity switch to the imported recipe (never guess on bad tokens).

        ``recipe_polarity_locked`` false/absent releases a previous recipe lock; a true lock
        with a recognised token pins the session polarity.  An unrecognised token keeps the
        switch **locked** and surfaces the reason instead of silently using a different
        polarity.  While a flow runs the lock is already held by :meth:`_set_pixel_invert_locked`,
        so a mid-run recipe import may never flip polarity underneath the acquisition.
        """
        check = getattr(self, "pixel_invert_check", None)
        if check is None:
            return
        locked = bool_value(values.get("recipe_polarity_locked")) is True
        if not locked:
            if self._recipe_polarity_locked:
                self._recipe_polarity_locked = False
                self._recipe_polarity_inverted = None
                check.setToolTip(
                    "开启后按 65535-x 统一反转实时图、批采统计与导出，运行期间锁定"
                )
                self._set_pixel_invert_locked(self._running)
            return
        raw = values.get("recipe_polarity")
        inverted = recipe_polarity(raw)
        self._recipe_polarity_locked = True
        self._set_pixel_invert_locked(True)
        if inverted is None:
            self._recipe_polarity_inverted = None
            check.setToolTip(f"配方极性值无法解析（{raw!r}）：开关已锁定，请修正配方后重新导入")
            return
        self._recipe_polarity_inverted = inverted
        # Apply when idle *or* when the finishing run is already finalized.  During an
        # active acquisition the polarity must never flip, but ``_on_run_finished`` mirrors
        # the report before clearing ``_running``; that point is safe because the engine
        # has finalized the context.
        ctx = self._ctx
        active_run = bool(
            self._running and ctx is not None and not ctx.is_finalized and not ctx.is_stopped()
        )
        if not active_run:
            # Idle/finished: follow the recipe exactly (normal -> raw, inverted -> 65535-x).
            self._apply_session_polarity(inverted)
            self._sync_pixel_invert_check()
        label = "反转 65535-x" if inverted else "原始极性别反转"
        check.setToolTip(f"配方已锁定极性：{label}；运行内外均不可手动切换，导入新配方才可变更")

    def _set_pixel_invert_locked(self, locked: bool) -> None:
        """Lock the polarity switch while a flow runs (no mid-acquisition flip)."""
        check = getattr(self, "pixel_invert_check", None)
        if check is None:
            return
        check.setEnabled(not (locked or self._recipe_polarity_locked))

    # -- title-bar 探测器串口 ----------------------------------------------
    @staticmethod
    def _available_serial_ports() -> list[str]:
        """Local COM ports reported by ``pyserial`` (empty when it is not installed)."""
        try:  # pragma: no cover - depends on the host packages
            from serial.tools import list_ports  # type: ignore
        except Exception:
            return []
        try:
            ports = {str(info.device).strip() for info in list_ports.comports() if info.device}
        except Exception:  # pragma: no cover - a broken enumeration never crashes the UI
            return []
        return sorted(port for port in ports if port)

    def _populate_detector_ports(self, *, current: str | None = None) -> list[str]:
        """Fill ``detectorPortCombo`` with the local COM ports plus the station port.

        Without ``pyserial`` (or when enumeration fails) the combo still shows the station's
        configured port, so the operator always sees — and can restore — the live value.
        """
        combo = getattr(self, "detector_port_combo", None)
        if combo is None:
            return []
        station_port = self.detector_port()
        ports = self._available_serial_ports()
        active = str(current if current is not None else station_port or "").strip()
        if not active:
            hint = "未指定探测器串口"
        elif active in ports:
            hint = f"{active} 已枚举，尚需通过设备应答确认通信"
        else:
            hint = f"{active} 仅来自配置，本次未枚举到。上电后请刷新。"
        combo.setToolTip(hint + "\n↑↓ 浏览串口，Enter 确认，Esc 还原。点击列表项直接确认。")
        if active and active not in ports:
            ports.insert(0, active)
        previous = combo.blockSignals(True)
        try:
            combo.clear()
            if ports:
                combo.addItems(ports)
            combo.set_active_port(active)
        finally:
            combo.blockSignals(previous)
        return ports

    def detector_port(self) -> str:
        """Current detector COM port reported by the live session (``""`` when unknown)."""
        reader = getattr(self.session, "detector_port", None)
        if not callable(reader):
            return ""
        try:
            return str(reader() or "").strip()
        except Exception:  # pragma: no cover - defensive: a session without a station
            return ""

    def set_detector_port(self, port: str) -> str:
        """Switch the live session detector port and mirror it into the title-bar combo."""
        requested = str(port or "").strip()
        if requested == self.detector_port() or not requested or self._running:
            self.detector_port_combo.set_active_port(self.detector_port())
            return self.detector_port()
        setter = getattr(self.session, "set_detector_port", None)
        applied = requested
        if callable(setter):
            try:
                applied = str(setter(requested) or requested)
            except Exception as exc:  # pragma: no cover - defensive: driver refused
                self._set_status(f"探测器串口切换失败：{exc}", error=True)
                self._populate_detector_ports()
                return self.detector_port()
        self._populate_detector_ports(current=applied)
        self._set_status(f"探测器串口已切换为 {applied}", hold_s=2.5)
        return applied

    def close_detector_serial(self) -> bool:
        """Release the detector serial long-lived handle (title-bar 关串口)."""
        closer = getattr(self.session, "close_detector_serial", None)
        closed = False
        if callable(closer):
            try:
                closed = bool(closer())
            except Exception as exc:  # pragma: no cover - defensive: driver refused
                self._set_status(f"关闭探测器串口失败：{exc}", error=True)
                return False
        # Idempotent by design: a second click is a clean no-op, never an error.
        self._set_status("已关闭探测器串口", hold_s=2.5)
        return closed

    def _set_serial_controls_locked(self, locked: bool) -> None:
        """Lock the COM selector / 关串口 / 工位配置… controls while a flow runs."""
        for control in (
            getattr(self, "detector_port_combo", None),
            getattr(self, "close_serial_btn", None),
            getattr(self, "station_config_btn", None),
        ):
            if control is not None:
                control.setEnabled(not locked)

    # -- 工位配置… dialog --------------------------------------------------
    def open_station_config(self) -> Any:
        """Open the modal 工位配置… dialog and apply its result (blocking).

        Returns the dialog so tests/tooling can inspect it; ``None`` while a flow runs (the
        detector serial port and the station itself are owned by the running acquisition).
        """
        if self._running:
            self._set_status("正在执行，停止后再修改工位配置", error=True)
            return None
        from ir_test_runner.station_config_dialog import StationConfigDialog

        reader = getattr(self.session, "station_config_snapshot", None)
        snapshot = reader() if callable(reader) else {}
        dialog = StationConfigDialog(
            snapshot,
            station_document=getattr(self.session, "station", None),
            station_path=getattr(self.session, "station_path", None),
            parent=self,
        )
        self.station_config_dialog = dialog
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.apply_station_config_dialog(dialog)
        return dialog

    def apply_station_config_dialog(self, dialog: Any) -> bool:
        """Apply one dialog result: session-only overrides, or a freshly saved local file."""
        if bool(getattr(dialog, "apply_only", False)):
            applier = getattr(self.session, "apply_station_overrides", None)
            if callable(applier):
                try:
                    applier(dialog.overrides())
                except Exception as exc:  # pragma: no cover - defensive: driver refused
                    self._set_status(f"应用工位配置失败：{exc}", error=True)
                    return False
            self._refresh_station_widgets()
            self._set_status("工位配置仅应用到当前会话", hold_s=2.5)
            return True
        saved = getattr(dialog, "saved_path", None)
        if saved is None:
            return False
        target = Path(saved)
        try:
            if not self.set_station_path(target):
                return False
        except Exception as exc:
            self._set_status(f"工位配置加载失败：{exc}", error=True)
            return False
        problem = str(getattr(self.session, "load_error", "") or "")
        if problem:
            # The file was written, but the new session could not adopt it: say so loudly.
            self._set_status(f"工位配置已保存，但加载提示：{problem}", error=True)
            return False
        self._set_status(f"工位配置已保存并应用：{target.name}", hold_s=2.5)
        return True

    def _refresh_station_widgets(self) -> None:
        """Mirror a session-only station change into the title bar (port + station label)."""
        self._populate_detector_ports()
        self._sync_pixel_invert_check()
        if hasattr(self, "station_label"):
            self.station_label.setText(self.session.describe())

    def _reset_plot2d_levels(self) -> None:
        """Force the next frame to re-seed the 2%–98% auto contrast on every ``plot2d``."""
        for record in self.bound_widgets:
            if record.spec.kind != "plot2d":
                continue
            record.image_ready = False
            reset_levels = getattr(record.widget, "_reset_auto_levels", None)
            if callable(reset_levels):
                try:
                    reset_levels()
                except Exception:
                    pass

    def _start_frame_timer(self) -> None:
        """60 ms fallback frame pump: only while an FX3 stream is actually open."""
        if not self._frame_timer.isActive():
            self._frame_timer.start(FRAME_POLL_INTERVAL_MS)

    def _stop_frame_timer(self) -> None:
        """Stop the fallback frame pump (capture stopped / project switched / closing)."""
        if self._frame_timer.isActive():
            self._frame_timer.stop()

    def _on_live_frame_ready(self, generation: int | None = None) -> None:
        """Queued live-frame slot: ignore signals queued before the current project."""
        if generation is not None and generation != self._project_generation:
            return
        self._poll_live_frame()

    def _sync_initial_hardware_state(self) -> None:
        """Start background 1 Hz power telemetry so the LED tracks physical DP100 continuously."""
        import os

        self._stop_telemetry()
        if self.session.mode != "hardware" or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
            return
        for record in self.bound_widgets:
            props = record.spec.props or {}
            if props.get("auto_power_monitor") is True:
                self._current_timeout.setInterval(4 * self._telemetry_interval_ms(props))
                self._live_currents = {"cooler_current_a": "--", "det_current_a": "--"}
                self._expire_currents()
                self._start_background_telemetry(("cooler", "det"), with_dmm=False, props=props)
                return
        det_res = next(
            (r for r in self.project.resources if r.role == "detector_power" or r.id == "res_detector_power"),
            None,
        )
        dmm_res = next(
            (r for r in self.project.resources if r.kind == "dmm" or r.id == "res_dmm"),
            None,
        )
        if det_res is None:
            return
        session = self.session
        generation = self._project_generation
        monitor = StationTelemetryMonitor(
            session,
            power_resource_id=det_res.id,
            dmm_resource_id=dmm_res.id if dmm_res is not None else "res_dmm",
            stale_ms=3000,
        )

        def _on_power_update(snap: dict[str, Any]) -> None:
            # Never write to ``session.runtime_vars`` from the background polling thread:
            # marshal through Qt's queued signal so generation check + write execute
            # atomically on the GUI main thread where ``set_project()`` runs.
            if generation != self._project_generation or session is not self.session:
                return
            payload: dict[str, Any] = {}
            if snap.get("detector_on") is not None:
                payload["detector_on"] = bool(snap["detector_on"])
            if snap.get("detector_voltage") is not None:
                payload["detector_voltage"] = snap["detector_voltage"]
            if payload:
                self._telemetry_snapshot_ready.emit(generation, session, payload)

        monitor.start_power_poll(interval_s=1.0, on_update=_on_power_update)
        self.telemetry = monitor
        self._telemetry_monitors["power:det"] = monitor

    def _expire_currents(self) -> None:
        if self._live_currents:
            self._live_currents = dict.fromkeys(self._live_currents, "--")
            self._apply_values(self._live_currents, skip_live_plot1d=True)

    def _on_telemetry_snapshot_ready(
        self, generation: int, session: object, payload: object
    ) -> None:
        """Apply a telemetry snapshot on the Qt main thread if generation matches.

        The background monitor threads only ever emit a queued signal, so the generation
        check, the ``runtime_vars`` write and the canvas render happen atomically relative
        to :meth:`set_project` (which bumps the generation on the GUI thread).
        """
        if generation != self._project_generation or session is not self.session:
            return
        if not isinstance(payload, dict) or not payload:
            return
        if self._live_currents and self._live_currents.keys() & payload.keys():
            for key in self._live_currents:
                if key in payload:
                    self._live_currents[key] = payload[key]
            self._current_timeout.start()
        self.session.runtime_vars.update(payload)
        # KPI / label / LED widgets mirror the snapshot; ``plot1d`` history is appended below.
        self._apply_values(payload, skip_live_plot1d=True)
        self._append_telemetry_scalars(payload)

    def _append_telemetry_scalars(self, payload: dict[str, Any]) -> None:
        """Append one scalar sample per bound ``plot1d`` driven by a background monitor."""
        for record in self.bound_widgets:
            if record.spec.kind != "plot1d":
                continue
            if not callable(getattr(record.widget, "addCurve", None)):
                continue
            source = self._bound_scalar_source(record.spec)
            if not source:
                continue
            value = self._resolve_source(source, payload)
            if value is _MISSING:
                continue
            sample = scalar_value(value)
            if sample is _MISSING or isinstance(sample, bool):
                continue
            try:
                number = float(sample)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(number):
                continue
            record.history.append(number)
            self._render_plot(record, list(record.history), append_scalar=False)

    # -- declarative background telemetry (props.telemetry_action) ---------
    def _telemetry_interval_ms(self, props: dict[str, Any] | None = None) -> int:
        """Polling period from ``monitor_interval_ms`` (prop, runtime var or parameter)."""
        candidates: list[Any] = [
            (props or {}).get("monitor_interval_ms"),
            self.session.runtime_vars.get("monitor_interval_ms"),
        ]
        for param in self.project.parameters:
            if param.name == "monitor_interval_ms":
                candidates.append(param.default)
        for candidate in candidates:
            if candidate is None:
                continue
            try:
                number = float(candidate)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(number):
                continue
            return max(TELEMETRY_MIN_INTERVAL_MS, int(round(number)))
        return TELEMETRY_DEFAULT_INTERVAL_MS

    def _telemetry_power_resources(self) -> dict[str, Any]:
        """Map ``cooler`` / ``det`` prefixes to the declared power resources."""
        resolved: dict[str, Any] = {}
        for resource in self.project.resources:
            prefix = TELEMETRY_POWER_ROLES.get(str(getattr(resource, "role", "") or ""))
            if prefix and prefix not in resolved:
                resolved[prefix] = resource
        for prefix, resource_id in TELEMETRY_POWER_IDS.items():
            if prefix in resolved:
                continue
            match = next((r for r in self.project.resources if r.id == resource_id), None)
            if match is not None:
                resolved[prefix] = match
        return resolved

    def _telemetry_dmm_resource(self) -> Any:
        """The station DMM declared by the project (``kind == "dmm"``)."""
        return next(
            (r for r in self.project.resources if str(getattr(r, "kind", "")) == "dmm"),
            None,
        )

    def _handle_telemetry_action(
        self, action: str, title: str, props: dict[str, Any] | None = None
    ) -> None:
        """Route ``props.telemetry_action`` into non-blocking background monitoring.

        The foreground flow queue is never touched: clicking ``detector.init`` or
        ``capture.open`` executes immediately while these daemon polls keep streaming.
        """
        if action not in TELEMETRY_ACTIONS:
            self._set_status(f"未知后台监测动作：{action}（{title}）", error=True)
            return
        power_keys = self._power_telemetry_keys()
        dmm_active = "dmm" in self._telemetry_monitors

        if action == "stop_all":
            self._stop_telemetry()
            self._set_status(f"已停止后台监测：{title}")
            return
        if action == "start_all":
            self._start_background_telemetry(("cooler", "det"), with_dmm=True, props=props)
            self._set_status(f"后台监测已启动：{title}")
            return
        if action == "toggle_all":
            if power_keys or dmm_active:
                self._stop_telemetry()
                self._set_status(f"已停止后台监测：{title}")
                return
            self._start_background_telemetry(("cooler", "det"), with_dmm=True, props=props)
            self._set_status(f"后台监测已启动：{title}")
            return
        if action == "toggle_power":
            if power_keys:
                self._stop_telemetry_channels(power_keys)
                self._set_status(f"已停止后台功耗监测：{title}")
            else:
                self._start_background_telemetry(("cooler", "det"), with_dmm=False, props=props)
                self._set_status(f"后台功耗监测已启动：{title}")
            return
        # action == "toggle_dmm"
        if dmm_active:
            self._close_telemetry_channel("dmm")
            self._set_status(f"已停止后台 DMM 监测：{title}")
        else:
            self._start_background_telemetry((), with_dmm=True, props=props)
            self._set_status(f"后台 DMM 监测已启动：{title}")

    def _power_telemetry_keys(self) -> list[str]:
        """Channel keys of every live power monitor (multi ``power`` or per-prefix)."""
        return [
            key
            for key in self._telemetry_monitors
            if key == "power" or key.startswith("power:")
        ]

    def _stop_telemetry_channels(self, keys: list[str]) -> None:
        """Close exactly the given channel monitors, leaving the others streaming."""
        for key in keys:
            self._close_telemetry_channel(key)

    def _start_background_telemetry(
        self,
        power_prefixes: tuple[str, ...],
        *,
        with_dmm: bool,
        props: dict[str, Any] | None = None,
    ) -> None:
        """Start daemon polls for the requested channels (replacing those channels)."""
        interval_ms = self._telemetry_interval_ms(props)
        interval_s = interval_ms / 1000.0
        session = self.session
        generation = self._project_generation
        power_resources = self._telemetry_power_resources()
        dmm_resource = self._telemetry_dmm_resource()
        dmm_id = dmm_resource.id if dmm_resource is not None else "res_dmm"
        power_id = next(iter(power_resources.values()), None)
        default_power_id = power_id.id if power_id is not None else "res_detector_power"

        channels = [
            (prefix, power_resources[prefix].id)
            for prefix in power_prefixes
            if prefix in power_resources
        ]
        if channels:
            self._stop_telemetry_channels(self._power_telemetry_keys())
            prefixes = tuple(prefix for prefix, _resource_id in channels)
            monitor = StationTelemetryMonitor(
                session,
                power_resource_id=channels[0][1],
                dmm_resource_id=dmm_id,
                stale_ms=max(1000, interval_ms * 4),
            )
            on_update = self._telemetry_multi_power_callback(generation, session, prefixes)
            if self._start_multi_power_poll(monitor, channels, interval_s, on_update):
                self._telemetry_monitors["power"] = monitor
                if self.telemetry is None:
                    self.telemetry = monitor
            else:
                # Older monitor without multi-channel support: one poll thread per prefix.
                for prefix, resource_id in channels:
                    single = StationTelemetryMonitor(
                        session,
                        power_resource_id=resource_id,
                        dmm_resource_id=dmm_id,
                        stale_ms=max(1000, interval_ms * 4),
                    )
                    single.start_power_poll(
                        interval_s=interval_s,
                        on_update=self._telemetry_power_callback(generation, session, prefix),
                    )
                    self._telemetry_monitors[f"power:{prefix}"] = single
                    if self.telemetry is None:
                        self.telemetry = single

        if with_dmm:
            self._close_telemetry_channel("dmm")
            monitor = StationTelemetryMonitor(
                session,
                power_resource_id=default_power_id,
                dmm_resource_id=dmm_id,
                stale_ms=max(1000, interval_ms * 4),
            )
            mode = str((props or {}).get("dmm_mode") or "diode").strip() or "diode"
            self._start_dmm_poll(
                monitor,
                mode,
                interval_s,
                self._telemetry_dmm_callback(generation, session),
            )
            self._telemetry_monitors["dmm"] = monitor
            if self.telemetry is None:
                self.telemetry = monitor

    @staticmethod
    def _start_multi_power_poll(
        monitor: Any,
        channels: list[tuple[str, str]],
        interval_s: float,
        on_update: Any,
    ) -> bool:
        """Start the multi-channel power poll when supported; report success."""
        starter = getattr(monitor, "start_multi_power_poll", None)
        if not callable(starter):
            return False
        try:
            starter(list(channels), interval_s=interval_s, on_update=on_update)
            return True
        except TypeError:
            pass
        except Exception:
            return False
        try:
            starter(list(channels), interval_s, on_update)
            return True
        except Exception:
            return False

    @staticmethod
    def _start_dmm_poll(monitor: Any, mode: str, interval_s: float, on_sample: Any) -> None:
        """Use ``start_dmm_poll`` when available, else the ``start_dmm_trend`` channel."""
        starter = getattr(monitor, "start_dmm_poll", None)
        if callable(starter):
            try:
                starter(interval_s=interval_s, mode=mode, on_sample=on_sample)
                return
            except TypeError:
                pass
            except Exception:
                pass
        monitor.start_dmm_trend(mode=mode, interval_s=interval_s, on_sample=on_sample)

    def _telemetry_multi_power_callback(
        self, generation: int, session: object, prefixes: tuple[str, ...]
    ) -> Any:
        """Build a callback forwarding only the requested channel keys to the GUI thread."""
        allowed = set(prefixes)

        def _on_update(payload: Any) -> None:
            if generation != self._project_generation or session is not self.session:
                return
            if not isinstance(payload, dict):
                return
            filtered: dict[str, Any] = {}
            for key, value in payload.items():
                if not isinstance(key, str) or key in ("power_stale", "power_error"):
                    continue
                if key.startswith("detector_"):
                    if "det" not in allowed:
                        continue
                elif key.split("_", 1)[0] not in allowed:
                    continue
                filtered[key] = value
            for prefix in prefixes:
                if payload.get(f"{prefix}_error") or payload.get("power_stale"):
                    filtered[f"{prefix}_current_a"] = "--"
                    filtered.pop(f"{prefix}_power_w", None)
            if filtered:
                self._telemetry_snapshot_ready.emit(generation, session, filtered)

        return _on_update

    def _telemetry_power_callback(
        self, generation: int, session: object, prefix: str
    ) -> Any:
        """Build a thread-safe power callback that marshals samples onto the GUI thread."""

        def _on_update(snap: Any) -> None:
            if generation != self._project_generation or session is not self.session:
                return
            if not isinstance(snap, dict):
                return
            payload = self._telemetry_power_payload(prefix, snap)
            if payload:
                self._telemetry_snapshot_ready.emit(generation, session, payload)

        return _on_update

    def _telemetry_dmm_callback(self, generation: int, session: object) -> Any:
        """Build a thread-safe DMM callback that marshals one sample onto the GUI thread."""

        def _on_sample(sample: Any) -> None:
            if generation != self._project_generation or session is not self.session:
                return
            if not isinstance(sample, dict):
                return
            value = scalar_value(sample.get("value", sample.get("voltage")))
            if value is _MISSING or isinstance(value, bool):
                return
            try:
                number = float(value)
            except (TypeError, ValueError):
                return
            if not math.isfinite(number):
                return
            payload: dict[str, Any] = {"dmm_voltage": number}
            unit = str(sample.get("unit") or "").strip()
            if unit:
                payload["dmm_unit"] = unit
            mode = str(sample.get("mode") or "").strip()
            if mode:
                payload["dmm_mode"] = mode
            self._telemetry_snapshot_ready.emit(generation, session, payload)

        return _on_sample

    @staticmethod
    def _telemetry_power_payload(prefix: str, snap: dict[str, Any]) -> dict[str, Any]:
        """Map one power snapshot onto ``<prefix>_power_w`` / ``_voltage_v`` / ``_current_a``."""

        def _finite(value: Any) -> float | None:
            if isinstance(value, bool) or value is None:
                return None
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            return number if math.isfinite(number) else None

        voltage = _finite(snap.get("detector_voltage"))
        current = _finite(snap.get("detector_current"))
        power = _finite(snap.get("power_w"))
        if power is None and voltage is not None and current is not None:
            power = voltage * current
        payload: dict[str, Any] = {}
        enabled = snap.get("detector_on")
        if enabled is not None:
            payload[f"{prefix}_output_enabled"] = bool(enabled)
        if voltage is not None:
            payload[f"{prefix}_voltage_v"] = voltage
        if current is not None:
            payload[f"{prefix}_current_a"] = current
        if power is not None:
            payload[f"{prefix}_power_w"] = round(power, 6)
        if prefix == "det":
            # Keep the historical detector aliases the LED/KPI manifest already uses.
            if enabled is not None:
                payload["detector_on"] = bool(enabled)
            if voltage is not None:
                payload["detector_voltage"] = voltage
        return payload

    # -- flow dispatch -----------------------------------------------------
    def _on_canvas_button(self, spec: WidgetSpec) -> None:
        title = spec.title or spec.id
        props = spec.props or {}
        gate_action = str(props.get("gate_action") or "").strip().lower()
        if gate_action:
            self._handle_manual_gate_action(gate_action, title)
            return
        telemetry_action = str(props.get("telemetry_action") or "").strip().lower()
        if telemetry_action:
            self._handle_telemetry_action(telemetry_action, title, props)
            return
        run_control = str(props.get("run_control") or props.get("drift_action") or "").strip().lower()
        if run_control:
            self._handle_run_control_action(run_control, title, props)
            return
        flow_id = canonical_bind_flow(spec.bind)
        if not flow_id:
            self._set_status(f"按钮「{title}」未绑定流程", error=True)
            return
        self._dispatch_flow(flow_id, title)

    def _handle_manual_gate_action(self, action: str, title: str) -> None:
        """Route canvas ``props.gate_action`` buttons into the active ``flow.manual_gate``."""
        if action == "cancel":
            self.stop_run()
            return
        ctx = self._ctx
        if ctx is None or not ctx.manual_gate.state().active:
            self._set_status(f"当前没有等待中的人工判定步骤（{title}）")
            return
        if action == "toggle_pause":
            paused = ctx.manual_gate.toggle_pause()
            self._set_status("人工判定倒计时已暂停" if paused else "人工判定倒计时已恢复")
            return
        try:
            accepted = ctx.manual_gate.submit(action)
        except ValueError as exc:
            self._set_status(f"无效人工判定动作：{exc}", error=True)
            return
        if accepted:
            labels = {"pass": "通过并继续", "retry": "重新采集", "skip": "跳过步骤", "fail": "判定失败"}
            self._set_status(f"人工判定：{labels.get(action, action)}")

    def _sync_session_locks(self, values: dict[str, Any]) -> None:
        """Apply declarative session-level locks (generic keys with ``recipe_*`` fallback)."""
        if "session_polarity_locked" in values or "session_polarity" in values:
            merged = dict(values)
            if "recipe_polarity_locked" not in merged and "session_polarity_locked" in merged:
                merged["recipe_polarity_locked"] = merged["session_polarity_locked"]
            if "recipe_polarity" not in merged and "session_polarity" in merged:
                merged["recipe_polarity"] = merged["session_polarity"]
            self._sync_recipe_polarity(merged)
            return
        self._sync_recipe_polarity(values)

    def _handle_drift_action(
        self, action: str, title: str, props: dict[str, Any] | None = None
    ) -> None:
        """Legacy wrapper delegating ``props.drift_action`` to :meth:`_handle_run_control_action`."""
        self._handle_run_control_action(action, title, props)

    def _handle_run_control_action(
        self, action: str, title: str, props: dict[str, Any] | None = None
    ) -> None:
        """Route ``props.run_control`` / ``props.drift_action`` buttons to the live ``RunContext``.

        ``pause`` / ``resume`` / ``stop`` act on the live :class:`RunContext` (the same
        cooperative pause honoured with ``ctx.wait_while_paused()``) instead of queueing a
        flow.  ``note`` queues an operator note into ``run_note_requests`` /
        ``drift_note_requests`` so services drain it at the next safe boundary.
        """
        if action not in RUN_CONTROL_ACTIONS:
            self._set_status(f"未知运行控制动作：{action}（{title}）", error=True)
            return
        ctx = self._ctx
        if action == "stop":
            if ctx is None or not self._running:
                self._set_status(f"当前没有运行中的流程（{title}）")
                return
            self.stop_run()
            self._set_status(f"已请求停止，将在当前安全边界收尾：{title}")
            return
        if ctx is None or not self._running:
            self._set_status(f"当前未在运行，无法执行「{title}」")
            return
        if action == "pause":
            if ctx.pause_state().requested:
                self._set_status("已处于暂停请求状态，将在下一安全边界停住")
                return
            ctx.request_pause("操作员暂停")
            ctx.log("[运行控制] 操作员请求暂停（下一安全边界生效）")
            self._set_status("已请求暂停：当前采集批次完成后停住，已提交行不丢")
            return
        if action == "resume":
            was_paused = ctx.resume()
            if was_paused:
                ctx.log("[运行控制] 操作员继续运行")
                self._set_status("已继续运行")
            else:
                self._set_status("当前未暂停，无需继续")
            return
        # action == "note"
        text = self._drift_note_text(props)
        if not text:
            self._set_status("备注为空：请先在备注框输入内容再提交", error=True)
            return
        elapsed = ctx.get_var("run_elapsed_s")
        if elapsed is None:
            elapsed = ctx.get_var("drift_elapsed_s")
        if elapsed is None:
            elapsed = ctx.get_var("$elapsed_s")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        note = {
            "elapsed_s": None if elapsed is None else float(elapsed),
            "at": stamp,
            "text": text,
        }
        queue_key = str((props or {}).get("note_queue_var") or "drift_note_requests").strip() or "drift_note_requests"
        with ctx.lock:
            requests = list(ctx.vars.get(queue_key) or [])
            requests.append(note)
            ctx.vars[queue_key] = requests
        ctx.log(f"[操作员备注] {text}")
        self._set_status(f"备注已排队（{stamp}），将于下一安全边界落盘：{text}")

    def _drift_note_text(self, props: dict[str, Any] | None) -> str:
        """Read the operator note from a declared text box (never from a fabricated value)."""
        props = props or {}
        source = str(
            props.get("note_source")
            or props.get("drift_note_source")
            or props.get("note_widget")
            or ""
        ).strip()
        candidates = self.bound_widgets
        if source:
            candidates = [record for record in candidates if record.spec.id == source]
        else:
            candidates = [
                record
                for record in candidates
                if bool(
                    (record.spec.props or {}).get("run_note_input")
                    or (record.spec.props or {}).get("drift_note_input")
                )
            ]
        for record in candidates:
            widget = record.widget
            if isinstance(widget, QLineEdit):
                return widget.text().strip()
            if isinstance(widget, QPlainTextEdit):
                return widget.toPlainText().strip()
        return ""

    def _on_canvas_switch(self, spec: WidgetSpec, checked: bool) -> None:
        """Run the ON/OFF flow bound to a canvas ``ModernToggleSwitch`` click."""
        props = spec.props or {}
        on_flow_id = str(props.get("on_flow_id") or "").strip()
        off_flow_id = str(props.get("off_flow_id") or "").strip()
        default_flow_id = canonical_bind_flow(spec.bind)
        title = spec.title or spec.id
        if on_flow_id or off_flow_id:
            flow_id = on_flow_id if checked else off_flow_id
            if not flow_id:
                self._set_status(f"开关「{title}」未绑定{'打开' if checked else '关闭'}流程", error=True)
                return
        else:
            flow_id = default_flow_id
            if not flow_id:
                return  # a pure UI toggle needs no flow
        self._dispatch_flow(flow_id, title)

    @staticmethod
    def _is_urgent_safety_flow(flow: Any) -> bool:
        """Power-off and capture-stop flows preempt long-running sampling loops immediately."""
        return RunnerPresenter.is_urgent_safety_flow(flow)

    def _dispatch_flow(self, flow_id: str, title: str) -> None:
        flow = next((f for f in self.project.flows if f.id == flow_id), None)
        if flow is None:
            self._set_status(f"「{title}」绑定的流程不存在：{flow_id}", error=True)
            return
        action, _queued = self.presenter.enqueue_flow(flow, running=self._running)
        if action == ACTION_PREEMPT:
            self.debug_controller.cancel()
            if self._ctx is not None:
                self._ctx.request_cancel()
            self._set_status(f"正在中断当前流程并立即执行：{flow.name}…")
            return
        if action == ACTION_START:
            self._start_next_run()
        else:
            self._set_status(f"排队中：{flow.name}…")

    def run_flow(self, flow_id: str) -> None:
        """Public entry point used by canvas buttons and tests."""
        for flow in self.project.flows:
            if flow.id == flow_id:
                self._on_canvas_button(WidgetSpec(id="direct", kind="button", title=flow.name, bind={"flow_id": flow_id}))
                return
        self._set_status(f"未找到流程：{flow_id}", error=True)

    def _start_next_run(self) -> None:
        if self._running:
            return
        flow_id = self.presenter.pop_next_flow()
        if flow_id is None:
            # Nothing queued: the 100 ms scalar/status pump must not keep ticking.
            self._poll_timer.stop()
            self._set_status("就绪")
            self.stop_btn.setEnabled(False)
            return
        flow = next((f for f in self.project.flows if f.id == flow_id), None)
        if flow is None:
            self._set_status(f"未找到流程：{flow_id}", error=True)
            self._start_next_run()
            return

        self._ctx = RunContext(initial_vars=self._initial_values())
        self._finished_values = {}
        if self.project_dir is not None:
            # Zero-Qt node handlers (drift/analysis/file modules) resolve relative recipe and
            # export paths through the engine's project anchor.  The engine only exposes it to
            # ``script.python`` today, so publish the same system var into the run context.
            self._ctx.set_var("$project_dir", str(self.project_dir))
        self.presenter.reset_trace_cursor()
        self.debug_controller.reset()
        engine = RunnerEngine(
            registry=self.registry,
            handlers=self.session.handlers(),
            debug_controller=self.debug_controller,
            project_dir=self.project_dir,
        )
        self._running = True
        if self.flow_panel is not None:
            self.flow_panel.begin(flow)
        self._set_analysis_busy(True)
        self._running_flow_name = flow.name
        self.stop_btn.setEnabled(True)
        # Polarity is locked for the whole run: flipping it mid-acquisition would mix
        # inverted and raw frames inside one measurement. The detector COM port is owned by
        # the running flow for the same reason (switching it reopens the serial handle).
        self._set_pixel_invert_locked(True)
        self._set_serial_controls_locked(True)
        self._set_status(f"执行中：{flow.name}…")
        self._poll_timer.start(POLL_INTERVAL_MS)

        self._thread = QThread(self)
        self._worker = FlowWorker(engine, self.project, flow_id, self._ctx)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.finished.connect(self._on_run_finished)
        self._thread.finished.connect(self._thread.deleteLater)
        self._thread.start()

    def _on_run_finished(self, report: RunReport) -> None:
        if self.flow_panel is not None:
            self.flow_panel.finish(report)
        self.last_report = report
        self.last_reports.append(report)
        # Bounded history: an unattended station running all day must not grow forever.
        if len(self.last_reports) > MAX_LAST_REPORTS:
            del self.last_reports[: len(self.last_reports) - MAX_LAST_REPORTS]
        flow = next((f for f in self.project.flows if f.id == report.flow_id), None)
        flow_name = flow.name if flow is not None else report.flow_id
        if report.state == RunnerState.COMPLETED:
            self._set_status(f"完成：{flow_name}（{len(report.trace)} 步）", hold_s=2.5)
        elif report.state == RunnerState.CANCELLED:
            self._set_status(f"已停止：{flow_name}", hold_s=2.5)
        else:
            self._set_status(f"失败：{report.error or report.state.value}", error=True, hold_s=6.0)

        self._consume_trace_scalars(report.trace)
        self._handle_live_command_report(report)
        finished = {
            key: value for key, value in report.vars.items() if key not in LIVE_FRAME_METRIC_VARS
        }
        if self._live_nak:
            # NAK keeps the last successful config confirmation, never the rejected request.
            finished.update(self._live_confirmed_values)
        else:
            for key, value in self._live_confirmed_values.items():
                if key in report.vars or key in self.session.runtime_vars:
                    finished[key] = value
        self._finished_values = finished
        values = self._values_from_report(report)
        if self._live_nak:
            values.update(self._live_confirmed_values)
            self.session.runtime_vars.update(self._live_confirmed_values)
        values.update(self._live_visible_metrics())
        self._apply_values(values, skip_live_plot1d=True)
        self._log_flow_result(report, flow_name)

        # Keep live image display visibly in sync with capture / detector lifecycle flows.
        if report.state == RunnerState.COMPLETED:
            executed_modules = {item.module_id for item in report.trace}
            if "capture.stop" in executed_modules:
                self._end_live_stream("FX3 实时图像（已停止）")
            elif "capture.open" in executed_modules:
                self._begin_live_stream()
                state = self.presenter.on_stream_opened()
                self._set_plot2d_titles(state.plot2d_title)
                # The stream is open: enable the 60 ms fallback pump for missed callbacks.
                self._start_frame_timer()
            elif "detector.init" in executed_modules or (
                "power.set_output" in executed_modules
                and any(
                    item.module_id == "power.set_output" and item.outputs.get("output_enabled") is True
                    for item in report.trace
                )
            ):
                # Re-seed 2%–98% contrast on the next incoming frame after power-on or detector init.
                self._reset_plot2d_levels()
                # If live view was active before a power-cycle, automatically reopen FX3 fresh
                # after detector.init completes so frames immediately resume without manual toggle.
                if "detector.init" in executed_modules and self.session.runtime_vars.get("live_view_on"):
                    open_flow = next(
                        (
                            f
                            for f in self.project.flows
                            if any(n.module_id == "capture.open" for n in _iter_nodes(f.nodes))
                        ),
                        None,
                    )
                    if open_flow is not None and not self.presenter.queue_snapshot():
                        self.presenter.enqueue_flow(open_flow, running=True)
            elif "power.set_output" in executed_modules and any(
                item.module_id == "power.set_output" and item.outputs.get("output_enabled") is False
                for item in report.trace
            ):
                if self.session.runtime_vars.get("live_view_on"):
                    self._set_plot2d_titles("FX3 实时图像（探测器已断电 / 无信号）")
                for record in self.bound_widgets:
                    if record.spec.kind == "plot2d":
                        record.image_ready = False

        thread = self._thread
        joined = True
        if thread is not None:
            thread.quit()
            joined = bool(thread.wait(3000))
        if not joined:
            # Never orphan/destroy a QThread while it still runs: keep the reference (and the
            # window) alive instead of tripping the Qt fatal "Destroyed while thread is still
            # running" path.  The operator can inspect the stuck node via the debug dialog.
            self._running = False
            self._running_flow_name = ""
            self.stop_btn.setEnabled(False)
            self._close_requested = False
            self._set_status(
                "后台线程未在 3s 内收尾，窗口保持打开以避免进程崩溃（请检查卡住的设备调用）",
                error=True,
                hold_s=0.0,
            )
            return
        self._thread = None
        self._worker = None
        self._ctx = None
        self._running = False
        self._running_flow_name = ""
        self.stop_btn.setEnabled(False)
        # Idle again: the operator may flip the polarity or move the detector port.
        self._set_pixel_invert_locked(False)
        self._set_serial_controls_locked(False)
        if self.flow_panel is not None:
            self.flow_panel.open_page.setEnabled(True)
        self._set_analysis_busy(False)
        self.flow_finished.emit(report)
        if self._close_requested:
            # The close was deferred until the worker really exited; now it is safe to
            # close the session and accept the pending window close.
            self.presenter.clear_queue()
            self._poll_timer.stop()
            self._teardown_session()
            self._close_requested = False
            self.close()
            return
        if self.presenter.queue_snapshot():
            self._start_next_run()
        else:
            # Idle: stop the 100 ms pump so the runner window costs 0% CPU while unattended.
            self._poll_timer.stop()

    def stop_run(self) -> None:
        """Request cooperative cancellation of the active flow."""
        self.debug_controller.cancel()
        if self._ctx is not None:
            self._ctx.request_cancel()
            self._set_status("正在停止…")

    def wait_for_idle(self, timeout_ms: int = 15000) -> bool:
        """Process GUI events until no flow is queued/running (test + shutdown helper)."""
        deadline = time.monotonic() + timeout_ms / 1000.0
        app = QApplication.instance()
        while time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            if not self._running and self._thread is None and not self.presenter.queue_snapshot():
                if app is not None:
                    app.processEvents()
                return True
            time.sleep(0.004)
        return False

    @property
    def is_running(self) -> bool:
        return self._running

    #: Read-only compatibility shims for the pre-guard attributes.  The authoritative state
    #: now lives in :attr:`_commit_guard`; these keep older probes/inspections working.
    @property
    def _ui_generation(self) -> int:
        """Canvas widget epoch (read-only shim backed by :attr:`_commit_guard`)."""
        return self._commit_guard.ui_generation

    @property
    def _tearing_down_ui(self) -> bool:
        """True while old canvas widgets are torn down (read-only shim, see guard)."""
        return self._commit_guard.tearing_down

    def _mark_widget_edited(self, widget: QWidget) -> None:
        """Record an operator edit in the guard (and mirror it for legacy widget probes)."""
        key = id(widget)
        self._commit_guard.mark_user_edited(key)
        dirty = self._commit_guard.is_dirty(key)
        try:
            widget._commit_dirty = dirty  # type: ignore[attr-defined]
        except Exception:
            pass

    def _mark_widget_clean(self, widget: QWidget) -> None:
        """Forget a pending edit in the guard (snapshot re-render / teardown)."""
        self._commit_guard.mark_clean(id(widget))
        try:
            widget._commit_dirty = False  # type: ignore[attr-defined]
        except Exception:
            pass

    # -- live values -------------------------------------------------------
    def _initial_values(self) -> dict[str, Any]:
        values: dict[str, Any] = {param.name: param.default for param in self.project.parameters}
        values.update(self.session.runtime_vars)
        return values

    def _values_from_report(self, report: RunReport) -> dict[str, Any]:
        values: dict[str, Any] = {param.name: param.default for param in self.project.parameters}
        report_vars = {
            key: value for key, value in report.vars.items() if key not in LIVE_FRAME_METRIC_VARS
        }
        values.update(report_vars)
        nodes = {
            node.id: node
            for flow in (*self.project.flows, *self.project.subflows)
            for node in _iter_nodes(flow.nodes)
        }
        for item in report.trace:
            node = nodes.get(item.node_id)
            if node is None:
                continue
            if item.module_id in LIVE_CONFIG_MODULES and (
                item.status == "FAILED" or item.outputs.get("ack_ok") is False
            ):
                continue  # rejected configuration must not publish its requested setpoint
            for key, variable in node_output_to_vars(node).items():
                if variable in LIVE_FRAME_METRIC_VARS:
                    continue
                if key in item.outputs:
                    values[variable] = item.outputs[key]
                    # Keep the per-session runtime vars in sync for attribute-style bindings.
                    self.session.runtime_vars[variable] = item.outputs[key]
        # The run context is the authoritative end-of-run snapshot.  ``session.runtime_vars``
        # still holds the *last per-node* mirror (e.g. drift_elapsed_s from the final slot),
        # so it must not overwrite the finished report's elapsed/coverage values.
        values.update(self.session.runtime_vars)
        values.update(report_vars)
        values.update(self._live_visible_metrics())
        return values

    def _set_analysis_busy(self, busy: bool) -> None:
        for record in self.bound_widgets:
            setter = getattr(record.widget, "set_analysis_busy", None)
            if callable(setter):
                setter(busy)

    def _poll_live_values(self) -> None:
        if self.flow_panel is not None and self._running and self._ctx is not None:
            self.flow_panel.poll(self._ctx)
        values: dict[str, Any] = {param.name: param.default for param in self.project.parameters}
        values.update(self.session.runtime_vars)
        if self._ctx is not None:
            values.update(self._ctx.vars)
        if not self._running and self._finished_values:
            values.update(
                {
                    key: value
                    for key, value in self._finished_values.items()
                    if key not in LIVE_FRAME_METRIC_VARS
                }
            )
        # Live fields always mirror the current stream, even right after a flow finished.
        values.update(self._live_visible_metrics())
        if self._running and self._ctx is not None:
            # A run-wide ctx snapshot still carries the parameter's *start* value; it must
            # never overwrite what the operator just typed (e.g. the long-run note box is
            # wiped within 100 ms and "记录备注" then sees an empty string).  While a flow
            # runs, the on-canvas input is authoritative for its own bound variable.
            self._preserve_operator_inputs(values)
        self._apply_values(values, skip_live_plot1d=self._running)
        self._stream_live_scalars(values)
        self._poll_live_frame()
        self._check_live_stream_watchdog()
        self._poll_drift_status()
        self._poll_manual_gate_status()

    def _preserve_operator_inputs(self, values: dict[str, Any]) -> None:
        """Let live canvas inputs win over a stale run-context parameter snapshot."""
        for record in self.bound_widgets:
            if record.spec.kind not in INPUT_KINDS:
                continue
            value = self._widget_value(record.widget, record.spec.kind)
            if value is _MISSING:
                continue
            var_name = self._binding_var(record.spec)
            if var_name:
                values[var_name] = value

    def _poll_drift_status(self) -> None:
        """Surface long-run tri-state progress (point/slot/budget/paused) in the title bar."""
        ctx = self._ctx
        if ctx is None:
            return
        state = str(ctx.get_var("run_state") or ctx.get_var("drift_state") or "").strip().lower()
        pause = ctx.pause_state()
        if state not in ("running", "paused", "stopping") and not (
            pause.requested or pause.active
        ):
            return
        parts: list[str] = []
        index = ctx.get_var("run_point_index")
        if index is None:
            index = ctx.get_var("drift_point_index")
        total = ctx.get_var("run_point_total")
        if total is None:
            total = ctx.get_var("drift_point_total")
        if index is not None and total is not None:
            parts.append(f"工作点 {index}/{total}")
        point_id = str(ctx.get_var("run_point_id") or ctx.get_var("drift_point_id") or "").strip()
        if point_id:
            parts.append(point_id)
        elapsed = ctx.get_var("run_elapsed_s")
        if elapsed is None:
            elapsed = ctx.get_var("drift_elapsed_s")
        budget = ctx.get_var("run_budget_s")
        if budget is None:
            budget = ctx.get_var("drift_budget_s")
        if isinstance(elapsed, (int, float)):
            if isinstance(budget, (int, float)) and budget > 0:
                parts.append(f"{float(elapsed):.0f}/{float(budget):.0f}s")
            else:
                parts.append(f"{float(elapsed):.0f}s")
        progress = "（" + " · ".join(parts) + "）" if parts else ""
        missed = ctx.get_var("drift_missed_slots")
        if isinstance(missed, (int, float)) and missed > 0:
            progress += f" 漏槽 {int(missed)}"
        message = str(ctx.get_var("drift_message") or "").strip()
        if pause.active or pause.requested:
            detail = message or "将在下一安全边界继续"
            self._set_status(f"长测已暂停{progress}：{detail}")
        elif state == "stopping":
            self._set_status(f"长测正在停止{progress}…")
        else:
            self._set_status(f"长测运行中{progress}：{message or '采样中'}")

    def _poll_manual_gate_status(self) -> None:
        """Surface active ``flow.manual_gate`` countdown in the title bar status."""
        ctx = self._ctx
        if ctx is None:
            return
        gate = ctx.manual_gate.state()
        if not gate.active:
            return
        if gate.paused:
            self._set_status(f"人工判定（第 {gate.attempt} 次 · 已暂停倒计时）：{gate.prompt}")
        else:
            self._set_status(
                f"人工判定（第 {gate.attempt} 次 · {gate.remaining_s:.1f}s）：{gate.prompt}"
            )

    @staticmethod
    def _is_live_plot2d(record: BoundWidget) -> bool:
        """True only for unbound or explicitly ``live``-bound ``plot2d`` widgets.

        Derived 2D analysis plots (e.g. ``mean_image`` / ``rms_image``) must never be
        overwritten by the background FX3 live stream.
        """
        if record.spec.kind != "plot2d":
            return False
        source = str((record.spec.bind or {}).get("source") or "").strip().lower()
        return source in ("", "live", "live_frame")

    def _set_plot2d_titles(self, title: str) -> None:
        for record in self.bound_widgets:
            if not self._is_live_plot2d(record):
                continue
            setter = getattr(record.widget, "setGraphTitle", None)
            if callable(setter):
                try:
                    setter(title)
                except Exception:
                    pass

    def _clear_live_plots(self, title: str = "FX3 实时图像（已停止）") -> None:
        # No stream can deliver frames any more: stop the fallback pump before repainting.
        self._stop_frame_timer()
        state = self.presenter.on_stream_stopped(title)
        self._live_frame_count = state.frame_count
        for record in self.bound_widgets:
            if not self._is_live_plot2d(record):
                continue
            record.image_ready = False
            clear_fn = getattr(record.widget, "clear", None)
            if callable(clear_fn):
                try:
                    clear_fn()
                except Exception:
                    pass
        self._set_plot2d_titles(state.plot2d_title)

    def _begin_live_stream(self) -> None:
        """Capture opened (or replay material switched): reset preview/metrics for the new stream."""
        self._live_stream_generation += 1
        self._live_stream_stopped = False
        self._live_last_frame_seq = None
        self._live_last_frame_at = None
        self._live_reference_dn = None
        self._live_command_stabilizing = False
        self._live_command_drained = True
        self._live_nak = False
        self._live_metrics = self._live_metric_defaults("等待首帧")
        self._live_metrics["live_response_note"] = self._live_response_note
        for record in self.bound_widgets:
            if not self._is_live_plot2d(record):
                continue
            record.image_ready = False
            set_gen = getattr(record.widget, "set_stream_generation", None)
            if callable(set_gen):
                try:
                    set_gen(self._live_stream_generation)
                except Exception:
                    pass
            clear_fn = getattr(record.widget, "clear", None)
            if callable(clear_fn):
                try:
                    clear_fn()
                except Exception:
                    pass
        self._sync_live_canvas_modes()
        self._publish_live_metrics(self._live_metrics, apply=True)

    def _end_live_stream(self, title: str = "FX3 实时图像（已停止）") -> None:
        """Capture stopped: clear image and live fields so stale values cannot look current."""
        self._live_stream_generation += 1
        self._live_stream_stopped = True
        self._live_last_frame_seq = None
        self._live_last_frame_at = None
        self._live_command_stabilizing = False
        self._live_nak = False
        self._clear_live_plots(title)
        for record in self.bound_widgets:
            if not self._is_live_plot2d(record):
                continue
            set_gen = getattr(record.widget, "set_stream_generation", None)
            if callable(set_gen):
                try:
                    set_gen(self._live_stream_generation)
                except Exception:
                    pass
            set_status = getattr(record.widget, "set_status_text", None)
            if callable(set_status):
                try:
                    set_status("流已停止")
                except Exception:
                    pass
        self._reset_live_feedback_state("流已停止")
        self._publish_live_metrics(self._live_metrics, apply=True)

    def _check_live_stream_watchdog(self) -> None:
        """Surface clearly when FX3 is open but no frames arrive (e.g. detector off / uninitialized)."""
        state = self.presenter.check_watchdog(
            live_view_on=bool(self.session.runtime_vars.get("live_view_on")),
            detector_on=self.session.runtime_vars.get("detector_on"),
        )
        if state is None:
            return
        for record in self.bound_widgets:
            if self._is_live_plot2d(record):
                record.image_ready = False
        self._set_plot2d_titles(state.plot2d_title)
        self._set_live_metrics_status("断流（无新帧）")
        self._sync_live_canvas_status()
        base = state.status_text or "实时取流已开"
        self._set_status(f"{base} · 断流（无新帧）")

    def _consume_trace_scalars(self, trace: list[Any]) -> None:
        """Append one exact point per completed trace step into bound scalar ``plot1d`` widgets."""
        bound_sources: dict[str, str] = {}
        records_by_id: dict[str, BoundWidget] = {}
        for record in self.bound_widgets:
            if record.spec.kind != "plot1d":
                continue
            if not callable(getattr(record.widget, "addCurve", None)):
                continue
            source = self._bound_scalar_source(record.spec)
            if source:
                bound_sources[record.spec.id] = source
                records_by_id[record.spec.id] = record
        if not bound_sources:
            return
        extracted = self.presenter.extract_new_scalars(trace, self._nodes_by_id, bound_sources)
        for widget_id, samples in extracted.items():
            record = records_by_id.get(widget_id)
            if record is None or not samples:
                continue
            record.history.extend(samples)
            self._render_plot(record, list(record.history), append_scalar=False)

    def _stream_live_scalars(self, values: dict[str, Any]) -> None:
        """Stream new scalar readings from ``ctx.trace`` into bound ``plot1d`` curves."""
        if not self._running or self._ctx is None:
            return
        trace = getattr(self._ctx, "trace", None)
        if isinstance(trace, list):
            self._consume_trace_scalars(trace)
            return
        # Fallback for custom/mock contexts without a trace list.
        for record in self.bound_widgets:
            if record.spec.kind != "plot1d":
                continue
            if not callable(getattr(record.widget, "addCurve", None)):
                continue
            value = self._value_for(record.spec, values)
            if value is _MISSING or numeric_sequence(value) is not None:
                continue
            scalar = scalar_value(value)
            if scalar is _MISSING or isinstance(scalar, bool):
                continue
            try:
                sample = float(scalar)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(sample):
                continue
            record.history.append(sample)
            self._render_plot(record, list(record.history), append_scalar=False)

    def _poll_live_frame(self) -> None:
        """Drain the newest FX3 frame (preferring the zero-alloc triple buffer) into live ``plot2d``s."""
        if np is None or not any(self._is_live_plot2d(r) for r in self.bound_widgets):
            return
        if self._live_stream_stopped:
            return
        pre_inverted = False
        pop_display = getattr(self.session, "pop_latest_display_frame", None)
        try:
            if callable(pop_display) and "pop_latest_frame" not in getattr(self.session, "__dict__", {}):
                result = pop_display()
                pre_inverted = True
            else:
                pop_frame = getattr(self.session, "pop_latest_frame", None)
                if not callable(pop_frame):
                    return
                result = pop_frame()
        except Exception:
            self._set_live_metrics_status("取流失败")
            self._sync_live_canvas_status()
            return
        if result is None:
            return
        frame, meta = self._extract_live_frame_result(result)
        if frame is None:
            return
        try:
            array = np.asarray(frame)
            if array.ndim != 2 or array.size == 0:
                return
        except Exception:
            return

        # Stream generation: a frame tagged for another station/capture stream is stale.
        meta_generation = meta.get("stream_generation", meta.get("generation"))
        if meta_generation is not None:
            try:
                if int(meta_generation) != int(self._live_stream_generation):
                    return
            except (TypeError, ValueError):
                pass

        # Frame number: duplicate/older frames never overwrite newer feedback.
        frame_seq = self._meta_int(
            meta, ("frame_seq", "frame_no", "seq", "frame_index", "index")
        )
        if frame_seq is not None and self._live_last_frame_seq is not None:
            if frame_seq <= self._live_last_frame_seq:
                return

        now_mono = time.monotonic()
        frame_ts = self._meta_float(meta, ("timestamp", "captured_at", "ts", "time"))
        age_ms = self._meta_float(meta, ("latency_ms", "age_ms"))
        age_s: float | None = None
        if age_ms is not None:
            age_s = max(0.0, age_ms / 1000.0)
        elif frame_ts is not None:
            now_ref = time.time() if frame_ts > 1e9 else now_mono
            age_s = max(0.0, now_ref - frame_ts)
        if age_s is not None and age_s > LIVE_FRAME_MAX_AGE_S:
            if self._live_command_stabilizing:
                self._set_live_metrics_status("待稳定")
            return

        if self._live_command_stabilizing:
            confirmed_at = self._live_command_confirmed_at
            confirmed_seq = self._live_command_frame_seq_at_confirm
            # Either signal can veto a frame: a pre-confirmation timestamp or a frame number that
            # was already seen when the command was confirmed is a buffered/late frame.
            if frame_ts is not None and confirmed_at is not None and frame_ts < confirmed_at:
                self._set_live_metrics_status("待稳定")
                self._sync_live_canvas_status()
                return
            if frame_seq is not None and confirmed_seq is not None and frame_seq <= confirmed_seq:
                self._set_live_metrics_status("待稳定")
                self._sync_live_canvas_status()
                return
            proven_fresh = False
            if frame_ts is not None and confirmed_at is not None and frame_ts >= confirmed_at:
                proven_fresh = True
            if frame_seq is not None and confirmed_seq is not None and frame_seq > confirmed_seq:
                proven_fresh = True
            if frame_seq is None and frame_ts is None and self._live_command_drained:
                # The confirmation path emptied the capture buffer; the next plain frame is new.
                proven_fresh = True
            if not proven_fresh:
                self._set_live_metrics_status("待稳定")
                self._sync_live_canvas_status()
                return
            self._live_command_stabilizing = False
            if not self._live_nak:
                self._set_live_metrics_status("稳定", apply=False)

        if frame_seq is not None:
            self._live_last_frame_seq = frame_seq
        self._live_last_frame_at = now_mono
        if not self._live_nak and str(self._live_metrics.get("live_stream_status") or "") != "稳定":
            self._set_live_metrics_status("稳定", apply=False)

        height, width = int(array.shape[0]), int(array.shape[1])
        # One display-ready array per frame: ``pop_latest_display_frame`` already applied the
        # session polarity (zero copy); a raw fallback frame is normalised exactly once here.
        if pre_inverted:
            display_ready: Any = array
        else:
            try:
                display_ready = self._session_display_frame(array)
            except Exception:
                return
        frame_no = int(self._live_frame_count) + 1
        metrics = self._publish_live_frame_metrics(
            display_ready,
            frame_no=frame_no,
            frame_age_ms=None if age_s is None else age_s * 1000.0,
            frame_seq=frame_seq,
        )
        if metrics:
            metrics.update(self._live_visible_metrics())
        status_for_canvas = str(self._live_metrics.get("live_stream_status") or "稳定")
        rendered = False
        for record in self.bound_widgets:
            if not self._is_live_plot2d(record):
                continue
            submit_raw = getattr(record.widget, "submit_raw_frame", None)
            if callable(submit_raw):
                # ``display_ready`` is already in display polarity: never invert twice.
                submit_kwargs: dict[str, Any] = {
                    "invert_uint16": False,
                    "legend": "live",
                    "stream_generation": self._live_stream_generation,
                }
                if frame_seq is not None:
                    submit_kwargs["frame_seq"] = frame_seq
                if frame_ts is not None:
                    submit_kwargs["timestamp"] = frame_ts
                try:
                    submit_raw(display_ready, **submit_kwargs)
                except TypeError:  # older canvas shim without metadata kwargs
                    submit_raw(display_ready, invert_uint16=False, legend="live")
                set_status = getattr(record.widget, "set_status_text", None)
                if callable(set_status):
                    set_status(status_for_canvas)
                record.image_ready = True
                rendered = True
                continue
            if not callable(getattr(record.widget, "addImage", None)):
                continue
            self._add_live_image(record, display_ready)
            rendered = True
        if rendered:
            state = self.presenter.on_frame_received(
                width,
                height,
                running=self._running,
                running_flow_name=self._running_flow_name,
            )
            self._live_frame_count = state.frame_count
            if self._live_metrics.get("live_frame_no") != state.frame_count:
                self._publish_live_metrics({"live_frame_no": int(state.frame_count)}, apply=False)
            if state.plot2d_title:
                self._set_plot2d_titles(state.plot2d_title)
            if state.status_text is not None:
                live_status = str(self._live_metrics.get("live_stream_status") or "稳定")
                if live_status not in ("稳定", "未取流"):
                    self._set_status(f"{state.status_text} · {live_status}")
                else:
                    self._set_status(state.status_text)

    @staticmethod
    def _extract_live_frame_result(result: Any) -> tuple[Any, dict[str, Any]]:
        """Split an optional metadata envelope from the frame array (plain arrays still work)."""
        if isinstance(result, dict):
            if "frame" in result or "data" in result:
                frame = result.get("frame", result.get("data"))
                meta = {key: value for key, value in result.items() if key not in ("frame", "data")}
                return frame, meta
            return None, {}
        if (
            isinstance(result, (tuple, list))
            and len(result) == 2
            and isinstance(result[1], dict)
        ):
            return result[0], dict(result[1])
        return result, {}

    @staticmethod
    def _meta_int(meta: dict[str, Any], keys: tuple[str, ...]) -> int | None:
        for key in keys:
            if key not in meta or meta[key] is None:
                continue
            try:
                return int(meta[key])
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _meta_float(meta: dict[str, Any], keys: tuple[str, ...]) -> float | None:
        for key in keys:
            if key not in meta or meta[key] is None:
                continue
            try:
                value = float(meta[key])
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                return value
        return None

    def _publish_live_frame_metrics(
        self,
        frame: Any,
        *,
        frame_no: int | None = None,
        frame_age_ms: float | None = None,
        frame_seq: int | None = None,
    ) -> dict[str, Any]:
        """Publish bounded preview DN statistics for operator tuning feedback."""
        if np is None:
            return {}
        try:
            sample = preview_stats(frame)
            if not sample:
                return {}
            mean_dn = sample["mean_dn"]
            delta = None if self._live_reference_dn is None else mean_dn - self._live_reference_dn
            status = str(self._live_metrics.get("live_stream_status") or "稳定")
            if self._live_nak:
                status = str(self._live_metrics.get("live_stream_status") or "命令未确认（NAK）")
            metrics: dict[str, Any] = {
                "live_mean_dn": mean_dn,
                "live_p05_dn": sample["p05_dn"],
                "live_p95_dn": sample["p95_dn"],
                "live_delta_dn": delta,
                "live_saturation_ratio": sample["saturation_ratio"],
                "live_frame_no": int(frame_no if frame_no is not None else self._live_frame_count + 1),
                "live_frame_age_ms": frame_age_ms,
                "live_stat_scope": sample["sample_scope"],
                "live_stream_status": status,
                "live_response_note": self._live_response_note,
            }
            self._publish_live_metrics(metrics, apply=True)
            return metrics
        except Exception:
            return {}

    # -- live feedback state helpers ---------------------------------------
    def _live_metric_defaults(self, status: str = "未取流") -> dict[str, Any]:
        return {
            "live_mean_dn": None,
            "live_p05_dn": None,
            "live_p95_dn": None,
            "live_delta_dn": None,
            "live_saturation_ratio": None,
            "live_frame_no": 0,
            "live_frame_age_ms": None,
            "live_stat_scope": "抽样",
            "live_stream_status": status,
            "live_response_note": self._live_response_note if hasattr(self, "_live_response_note") else "",
        }

    def _live_visible_metrics(self) -> dict[str, Any]:
        return {key: self._live_metrics.get(key) for key in LIVE_FRAME_METRIC_VARS}

    def _reset_live_feedback_state(self, status: str = "未取流") -> None:
        self._live_stream_generation += 1
        self._live_last_frame_seq = None
        self._live_last_frame_at = None
        self._live_reference_dn = None
        self._live_command_stabilizing = False
        self._live_command_drained = True
        self._live_nak = False
        self._live_confirmed_values = {}
        self._live_metrics = self._live_metric_defaults(status)
        for key in LIVE_FRAME_METRIC_VARS:
            self.session.runtime_vars.pop(key, None)
        self.session.runtime_vars.update(self._live_visible_metrics())
        for record in self.bound_widgets:
            if not self._is_live_plot2d(record):
                continue
            set_gen = getattr(record.widget, "set_stream_generation", None)
            if callable(set_gen):
                try:
                    set_gen(self._live_stream_generation)
                except Exception:
                    pass

    def _publish_live_metrics(self, updates: dict[str, Any], *, apply: bool = True) -> None:
        if not isinstance(updates, dict):
            return
        merged = dict(self._live_metrics)
        for key, value in updates.items():
            if key in LIVE_FRAME_METRIC_VARS:
                merged[key] = value
        self._live_metrics = merged
        self.session.runtime_vars.update(self._live_visible_metrics())
        if apply:
            self._apply_values(self._live_visible_metrics(), skip_live_plot1d=True)
            self._sync_live_canvas_status()

    def _set_live_metrics_status(self, status: str, *, apply: bool = True) -> None:
        self._publish_live_metrics({"live_stream_status": str(status)}, apply=apply)

    def _sync_live_canvas_status(self) -> None:
        if not hasattr(self, "bound_widgets"):
            return
        status = str(self._live_metrics.get("live_stream_status") or "")
        for record in self.bound_widgets:
            if not self._is_live_plot2d(record):
                continue
            set_status = getattr(record.widget, "set_status_text", None)
            if callable(set_status):
                try:
                    set_status(status)
                except Exception:
                    pass

    def _configure_live_canvas(self, widget: Any) -> None:
        sim = getattr(self.session, "is_simulation", True)
        note = getattr(self, "_live_response_note", "")
        set_sim = getattr(widget, "set_simulation_mode", None)
        if callable(set_sim):
            try:
                set_sim(bool(sim), note or None)
            except Exception:
                pass
        set_gen = getattr(widget, "set_stream_generation", None)
        if callable(set_gen):
            try:
                set_gen(int(getattr(self, "_live_stream_generation", 0)))
            except Exception:
                pass

    def _sync_live_canvas_modes(self) -> None:
        if not hasattr(self, "bound_widgets"):
            return
        for record in self.bound_widgets:
            if self._is_live_plot2d(record):
                self._configure_live_canvas(record.widget)

    def _drain_live_frame_buffer(self) -> bool:
        """Try to empty buffered frames at command confirmation; False means unproven."""
        capture = getattr(self.session, "_fx3", None)
        if capture is None:
            # No capture backend owns a frame buffer (pure simulation / monkeypatched source).
            return True
        drain = getattr(self.session, "pop_latest_display_frame", None)
        if callable(drain):
            try:
                drain()
                return True
            except Exception:
                return False
        for name in ("pop_latest_display_frame", "pop_latest_frame"):
            fn = getattr(capture, name, None)
            if callable(fn):
                try:
                    fn()
                    return True
                except Exception:
                    return False
        return False

    def _handle_live_command_report(self, report: RunReport) -> None:
        """Update command confirmation / NAK state from a finished detector config flow."""
        items = [item for item in report.trace if item.module_id in LIVE_CONFIG_MODULES]
        if not items:
            return
        nak = any(
            item.status == "FAILED" or item.outputs.get("ack_ok") is False for item in items
        )
        error_text = str(report.error or "").lower()
        if not nak and report.state != RunnerState.COMPLETED and any(
            token in error_text for token in ("ack", "nak", "未收到")
        ):
            nak = True
        if nak:
            self._live_nak = True
            for variable, value in self._live_confirmed_values.items():
                self.session.runtime_vars[variable] = value
            self._set_live_metrics_status("命令未确认（NAK），保留上次成功值")
            self._set_status("探测器配置未确认（NAK），已保留上次成功值", error=True, hold_s=6.0)
            return
        # Successful confirmation: remember the acknowledged setpoints for NAK rollback.
        for item in items:
            if item.status == "FAILED" or item.outputs.get("ack_ok") is False:
                continue
            node = self._nodes_by_id.get(item.node_id)
            if node is None:
                continue
            for key, variable in node_output_to_vars(node).items():
                if key == "ack_ok" or variable in LIVE_FRAME_METRIC_VARS:
                    continue
                if key in item.outputs:
                    self._live_confirmed_values[variable] = item.outputs[key]
        for record in self.bound_widgets:
            source = record.spec.props.get("confirmed_source")
            if source in self._live_confirmed_values and hasattr(record.widget, "set_confirmed_value"):
                record.widget.set_confirmed_value(self._live_confirmed_values[source])
        self._live_command_seq += 1
        self._live_command_confirmed_seq = self._live_command_seq
        self._live_command_confirmed_at = time.monotonic()
        self._live_command_frame_seq_at_confirm = self._live_last_frame_seq
        self._live_command_drained = self._drain_live_frame_buffer()
        self._live_command_stabilizing = True
        self._live_nak = False
        self._live_reference_dn = self._live_metrics.get("live_mean_dn")
        self._set_live_metrics_status("待稳定")

    def _session_display_frame(self, frame: Any) -> Any:
        """Apply the session polarity to a raw frame exactly once (``65535 - x``).

        ``pop_latest_display_frame`` returns display-ready pixels already; this helper is
        the single place for the raw fallback so no caller hard-codes the inversion and no
        frame is ever flipped twice.
        """
        if bool(getattr(self.session, "pixels_inverted", True)):
            return display_frame(frame)
        return frame

    def _add_live_image(self, record: BoundWidget, image: Any) -> None:
        """Update the live silx Plot2D image in-place (GPU OpenGL fast path when available).

        First frame seeds a 2%–98% strided percentile colormap and inverted Y axis;
        subsequent frames call ``item.setData(image, copy=False)`` so the silx toolbar
        (zoom, pan, colormap dialog, profile, mask, save) stays intact at 50+ FPS.
        """
        widget = record.widget
        first = not record.image_ready
        try:
            if not first:
                get_image = getattr(widget, "getImage", None)
                item = get_image("live") if callable(get_image) else None
                set_data = getattr(item, "setData", None) if item is not None else None
                if callable(set_data):
                    set_data(image, copy=False)
                    return

            add_image = getattr(widget, "addImage", None)
            if not callable(add_image):
                return
            colormap = None
            if np is not None and image.size > 0:
                try:
                    sub = image[::4, ::4] if image.shape[0] >= 16 and image.shape[1] >= 16 else image
                    p2, p98 = np.percentile(sub, (2.0, 98.0))
                    if math.isfinite(float(p2)) and math.isfinite(float(p98)) and p98 > p2:
                        from silx.gui.colors import Colormap

                        colormap = Colormap(name="gray", vmin=float(p2), vmax=float(p98))
                except Exception:
                    colormap = None
            try:
                if colormap is not None:
                    add_image(image, legend="live", colormap=colormap, replace=True, resetzoom=first, copy=False)
                else:
                    add_image(image, legend="live", replace=True, resetzoom=first, copy=False)
            except TypeError:  # pragma: no cover - older silx without ``resetzoom``/``copy``
                add_image(image, legend="live", replace=True)
            if first:
                get_y_axis = getattr(widget, "getYAxis", None)
                if callable(get_y_axis):
                    y_axis = get_y_axis()
                    if hasattr(y_axis, "setInverted"):
                        y_axis.setInverted(True)
                reset_zoom = getattr(widget, "resetZoom", None)
                if callable(reset_zoom):
                    reset_zoom()
        except Exception:
            return
        record.image_ready = True

    @staticmethod
    def _render_fingerprint(value: Any) -> Any:
        """Allocation-light change token used to skip redundant canvas repaints.

        ``repr(ndarray)`` was both slow (seconds for a 512×640 float32 frame, freezing the
        GUI thread) and lossy: NumPy abbreviates the middle of a large array with ``...``,
        so a single changed centre pixel kept the identical text and the frame was never
        repainted. Arrays therefore get a numeric fingerprint (identity, shape, dtype,
        first / middle / last sample and the total sum), while scalars and short
        containers keep the cheap ``repr`` comparison.
        """
        if np is not None and isinstance(value, np.ndarray):
            shape = tuple(int(size) for size in value.shape)
            dtype = str(value.dtype)
            if value.size == 0:
                return (id(value), shape, dtype, 0)
            try:
                import zlib

                contiguous = np.ascontiguousarray(value)
                checksum = zlib.crc32(contiguous.view(np.uint8)) & 0xFFFFFFFF
                return (id(value), shape, dtype, checksum)
            except (TypeError, ValueError):  # non-numeric / object dtype: identity is enough
                return (id(value), shape, dtype, 0)
        return repr(value)

    def _apply_values(self, values: dict[str, Any], *, skip_live_plot1d: bool = False) -> None:
        if self.power_strip is not None:
            values = {**values, "cooler_current_a": "--", "det_current_a": "--", **self._live_currents}

            def current(key: str) -> str:
                value = values[key]
                return f"{value:.3f} A" if isinstance(value, (float, int)) else "--"

            stream = self._live_metrics.get("live_stream_status", "未取流")
            self.power_strip.setText(
                f"制冷机 {current('cooler_current_a')}    探测器 {current('det_current_a')}    预览 {stream}"
            )
        # A snapshot is never an operator commit: the guard's apply scope suppresses dirty
        # marking for the whole (possibly nested) mirror pass.
        with self._commit_guard.applying_values_scope():
            # Publish the runtime snapshot first so tag subscribers see the same values the
            # canvas is about to render (ShareParam / RefreshTag parity).
            self.tag_bus.update(values)
            for record in self.bound_widgets:
                value = self._value_for(record.spec, values)
                if value is _MISSING:
                    continue
                if (
                    skip_live_plot1d
                    and record.spec.kind == "plot1d"
                    and not all(self._xy_spec(record))
                    and numeric_sequence(value) is None
                ):
                    continue
                rendered = self._render_fingerprint(value)
                if rendered == record.last_render:
                    # Value matches what is already drawn on screen: drop any stale
                    # deferred update queued while the tab was hidden (A -> B -> A).
                    record.pending_render = False
                    record.pending_value = None
                    continue
                if record.spec.kind in DEFERRED_RENDER_KINDS and self._page_is_hidden(record):
                    # Keep only the newest value: the frame/curve is repainted on tab switch.
                    record.pending_value = value
                    record.pending_render = True
                    continue
                record.last_render = rendered
                self._render_value(record, value)
                if record.spec.kind in INPUT_KINDS:
                    # A re-render marks the widget clean so a later focus loss cannot
                    # dispatch a stale value.
                    self._mark_widget_clean(record.widget)
                if record.spec.kind in LINKAGE_KINDS and self._linkage_config(record):
                    self._apply_linkage(record, value)
            # Recipe/session polarity is a project-level lock, applied after every widget mirror so a
            # station switch/import can never leave the switch and the session disagreeing.
            self._sync_session_locks(values)

    def _value_for(self, spec: WidgetSpec, values: dict[str, Any]) -> Any:
        bind = spec.bind or {}
        source = str(bind.get("source") or "").strip()
        if source:
            value = self._resolve_source(source, values)
            if value is not _MISSING:
                return value
        # ``bind.param`` / ``bind.param_id`` may carry the parameter id *or* its name; the
        # snapshot is normally keyed by name, but accept the id key as well (and vice
        # versa), so tools/MCP snapshots can use either spelling.
        param = canonical_bind_param(bind)
        if param:
            name = self._param_names.get(param, param)
            candidates = [name, param, self._param_ids_by_name.get(param, "")]
            for candidate in candidates:
                if not candidate:
                    continue
                value = self._resolve_source(candidate, values)
                if value is not _MISSING:
                    return value
        return _MISSING

    def _resolve_source(self, source: str, values: dict[str, Any]) -> Any:
        candidates = [source]
        for prefix in ("vars.", "var.", "ctx.", "$"):
            if source.startswith(prefix):
                candidates.append(source[len(prefix):])
        if "." in source:
            candidates.append(source.split(".", 1)[1])
            candidates.append(source.rsplit(".", 1)[1])
        for candidate in candidates:
            if not candidate:
                continue
            if candidate in values:
                return values[candidate]
            if "." in candidate:
                node: Any = values
                found = True
                for part in candidate.split("."):
                    if isinstance(node, dict) and part in node:
                        node = node[part]
                    elif hasattr(node, part):
                        node = getattr(node, part)
                    else:
                        found = False
                        break
                if found:
                    return node
        return _MISSING

    # -- generic widget rendering -----------------------------------------
    def _render_input(self, record: BoundWidget, value: Any) -> None:
        """Mirror a bound runtime value into an editable canvas widget (no re-entrancy)."""
        kind = record.spec.kind
        widget = record.widget
        try:
            if kind == "text_input":
                text = "" if value is None else str(value)
                if widget.text() == text:
                    return
                previous = widget.blockSignals(True)
                try:
                    widget.setText(text)
                finally:
                    widget.blockSignals(previous)
                return
            if kind == "combo":
                text = format_value(value) if not isinstance(value, str) else value
                if widget.currentText() == text:
                    return
                previous = widget.blockSignals(True)
                try:
                    index = widget.findText(text)
                    if index < 0:
                        widget.addItem(text)
                        index = widget.findText(text)
                    if index >= 0:
                        widget.setCurrentIndex(index)
                finally:
                    widget.blockSignals(previous)
                return
            if kind in ("number_input", "slider"):
                number = scalar_value(value)
                if number is _MISSING:
                    try:
                        number = float(str(value).strip())
                    except (TypeError, ValueError):
                        return
                if isinstance(number, bool) or not math.isfinite(float(number)):
                    return
                target = int(round(float(number)))
                if int(widget.value()) == target:
                    return
                previous = widget.blockSignals(True)
                try:
                    widget.setValue(target)
                finally:
                    widget.blockSignals(previous)
                return
            if kind in ("checkbox", "radio"):
                on = bool_value(value)
                if on is _MISSING or bool(widget.isChecked()) is bool(on):
                    return
                previous = widget.blockSignals(True)
                try:
                    widget.setChecked(bool(on))
                finally:
                    widget.blockSignals(previous)
        except Exception:  # pragma: no cover - defensive: never break the live canvas
            return

    def _render_table(self, record: BoundWidget, value: Any) -> None:
        """Render ``list[dict]`` (columns + rows) or ``dict`` (参数 | 数值) into a table."""
        widget = record.widget
        headers: list[str] = []
        rows: list[list[str]] = []
        payload = value.tolist() if hasattr(value, "tolist") and not isinstance(value, (str, bytes)) else value
        if isinstance(payload, dict):
            headers = ["参数", "数值"]
            rows = [[str(key), format_value(item)] for key, item in payload.items()]
        elif isinstance(payload, (list, tuple)) and payload:
            if all(isinstance(item, dict) for item in payload):
                raw_fields = (record.spec.props or {}).get("fields")
                wanted_fields: list[str] = []
                if isinstance(raw_fields, str) and raw_fields.strip():
                    wanted_fields = [f.strip() for f in raw_fields.split(",") if f.strip()]
                elif isinstance(raw_fields, (list, tuple)):
                    wanted_fields = [str(f).strip() for f in raw_fields if str(f).strip()]
                available: set[str] = {str(key) for item in payload for key in item}
                if wanted_fields and any(f in available for f in wanted_fields):
                    headers = [f for f in wanted_fields if f in available]
                else:
                    for item in payload:
                        for key in item:
                            if str(key) not in headers:
                                headers.append(str(key))
                if not headers:
                    return
                rows = [[format_value(item.get(key, "")) for key in headers] for item in payload]
            elif all(isinstance(item, (list, tuple)) for item in payload):
                width = max((len(item) for item in payload), default=0)
                if width <= 0:
                    return
                headers = [f"列{index + 1}" for index in range(width)]
                rows = [[format_value(cell) for cell in list(item) + [""] * (width - len(item))] for item in payload]
            else:
                headers = ["序号", "数值"]
                rows = [[str(index + 1), format_value(item)] for index, item in enumerate(payload)]
        elif payload is not None and not isinstance(payload, (list, tuple, dict)):
            headers = ["参数", "数值"]
            rows = [[record.spec.title or record.spec.id, format_value(payload)]]
        if not headers:
            if isinstance(payload, (list, tuple)) and not payload and isinstance(widget, QTableWidget):
                widget.setRowCount(0)
            return
        rows = rows[:TABLE_ROW_LIMIT]
        if not isinstance(widget, QTableWidget):  # pragma: no cover - defensive fallback
            if isinstance(widget, QLabel):
                widget.setText("\n".join(" | ".join(row) for row in rows))
            return
        _HEADER_LABELS = {
            "point_id": "工作点",
            "group": "分组",
            "label": "名称",
            "status": "状态",
            "verdict": "判定",
            "temperature_c": "温度 (°C)",
            "temp_c": "温度 (°C)",
            "gpol_v": "GPOL (V)",
            "integration_us": "积分时间 (μs)",
            "tint_us": "积分时间 (μs)",
            "frame_hz": "帧频 (Hz)",
            "frame_rate_hz": "帧频 (Hz)",
            "readout_mode": "模式",
            "source_label": "来源",
            "confirm_status": "状态",
            "frames": "帧数",
            "samples": "样本数",
            "mean_dn": "均值 (DN)",
            "rms_dn": "RMS (DN)",
            "rms_mean_dn": "RMS (DN)",
            "rms2_dn2": "RMS² (DN²)",
            "p05_dn": "P05 (DN)",
            "median_dn": "中位 (DN)",
            "p95_dn": "P95 (DN)",
            "bn_dn": "Bn (DN)",
            "bn_reference_dn": "Bn 参考 (DN)",
            "bn_residual_dn": "Bn 残差 (DN)",
            "bn_passed": "Bn 通过",
            "drift_dn_per_min": "漂移 (DN/min)",
            "flicker_index": "闪变指数 (慢漂比)",
            "well_fill_ratio": "阱填充率",
            "saturation_gap": "饱和缺口",
            "gap": "缺口",
            "note": "备注",
        }
        display_headers = [_HEADER_LABELS.get(str(h), str(h)) for h in headers]
        previous = widget.blockSignals(True)
        try:
            widget.clear()
            widget.setColumnCount(len(headers))
            widget.setRowCount(len(rows))
            widget.setHorizontalHeaderLabels(display_headers)
            widget.verticalHeader().setVisible(False)
            widget.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
            for row_index, row in enumerate(rows):
                for column, text in enumerate(row):
                    item = QTableWidgetItem(text)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    widget.setItem(row_index, column, item)
        finally:
            widget.blockSignals(previous)

    def _render_log(self, record: BoundWidget, value: Any) -> None:
        """Append formatted timestamped lines (never duplicates already shown lines)."""
        widget = record.widget
        if not isinstance(widget, QPlainTextEdit):  # pragma: no cover - defensive fallback
            if isinstance(widget, QLabel):
                widget.setText(format_value(value))
            return
        payload = value.tolist() if hasattr(value, "tolist") and not isinstance(value, (str, bytes)) else value
        if isinstance(payload, (list, tuple)):
            lines = [format_value(item) for item in payload]
            for line in lines[record.log_count :]:
                self._append_log_line(record, line)
            record.log_count = len(lines)
            return
        self._append_log_line(record, format_value(payload))

    def _append_log_line(self, record: BoundWidget, text: str) -> None:
        """Append one ``[HH:MM:SS] text`` line to a canvas ``log`` widget."""
        widget = record.widget
        if not isinstance(widget, QPlainTextEdit):  # pragma: no cover - defensive fallback
            return
        stamp = time.strftime("%H:%M:%S")
        line = text if text.startswith(f"[{stamp}]") else f"[{stamp}] {text}"
        widget.appendPlainText(line)

    def _render_histogram(self, record: BoundWidget, value: Any) -> None:
        """Plot ``np.histogram(values, bins=64)`` via ``addHistogram`` / ``addCurve``."""
        widget = record.widget
        title = record.spec.title or "分布"
        data = self._histogram_samples(value)
        if len(data) == 0:
            return
        if np is not None:
            counts, edges = np.histogram(np.asarray(data, dtype=float), bins=HISTOGRAM_BINS)
            centers = (edges[:-1] + edges[1:]) / 2.0
        else:  # pragma: no cover - numpy is a hard dependency in practice
            return
        add_histogram = getattr(widget, "addHistogram", None)
        if callable(add_histogram):
            try:
                add_histogram(
                    counts,
                    edges,
                    legend=title,
                    color="#6877D4",
                    replace=True,
                    resetzoom=True,
                )
                self._label_histogram_axes(widget, title)
                return
            except TypeError:  # pragma: no cover - older silx signature
                try:
                    widget.addHistogram(counts, edges, legend=title, color="#6877D4")
                    self._label_histogram_axes(widget, title)
                    return
                except Exception:
                    pass
            except Exception:  # pragma: no cover - defensive
                pass
        add_curve = getattr(widget, "addCurve", None)
        if callable(add_curve):
            try:
                add_curve(
                    centers.tolist(),
                    counts.tolist(),
                    legend=title,
                    color="#6877D4",
                    replace=True,
                    resetzoom=True,
                )
                self._label_histogram_axes(widget, title)
                return
            except TypeError:  # pragma: no cover - older silx
                widget.clear()
                widget.addCurve(centers.tolist(), counts.tolist(), legend=title, color="#6877D4")
                return
            except Exception:  # pragma: no cover - defensive
                pass
        self._histogram_fallback_label(widget, record, len(data), counts)

    @staticmethod
    def _label_histogram_axes(widget: QWidget, title: str) -> None:
        try:
            set_x_label = getattr(widget, "setGraphXLabel", None)
            if callable(set_x_label):
                set_x_label("数值")
            set_y_label = getattr(widget, "setGraphYLabel", None)
            if callable(set_y_label):
                set_y_label("计数")
            set_title = getattr(widget, "setGraphTitle", None)
            if callable(set_title):
                set_title(f"{title} 直方图")
        except Exception:  # pragma: no cover - defensive
            pass

    @staticmethod
    def _histogram_fallback_label(widget: QWidget, record: BoundWidget, samples: int, counts: Any) -> None:
        """Degrade to a clean ``QLabel`` summary when no plot backend exists."""
        total = int(getattr(counts, "sum", lambda: 0)()) if counts is not None else 0
        text = f"{record.spec.title or '直方图'}：{samples} 个样本 / {HISTOGRAM_BINS} 桶 / 合计 {total}"
        target = getattr(widget, "source_label", None)
        if isinstance(target, QLabel):
            target.setText(text)
            return
        if isinstance(widget, QLabel):
            widget.setText(text)
            return
        labels = widget.findChildren(QLabel) if isinstance(widget, QWidget) else []
        if labels:
            labels[-1].setText(text)  # pragma: no cover - preview card only

    @staticmethod
    def _histogram_samples(value: Any) -> Any:
        """Flatten a 1-D/2-D numeric payload into finite samples for ``np.histogram``.

        A ``np.ndarray`` (the hot path: every live frame is one) is flattened and masked
        with pure NumPy — no ``tolist()`` and no ``pop(0)`` loop — so a 512×640 float32
        frame costs a few milliseconds instead of ~75 ms on the GUI thread. Plain Python
        sequences keep the tolerant element-by-element fallback (``None`` / bools /
        non-numeric rows are skipped) and return a ``list[float]``.
        """
        if value is None or isinstance(value, (str, bytes)):
            return np.zeros(0, dtype=np.float64) if np is not None else []
        if np is not None:
            try:
                array = np.asarray(value, dtype=np.float64)
            except (TypeError, ValueError):
                array = None
            # Fast path for real numeric blocks (every live frame is one). Small or mixed
            # Python sequences keep the tolerant element-by-element fallback below.
            if array is not None and array.dtype == np.float64:
                if isinstance(value, np.ndarray) or array.size >= 64:
                    bool_like = isinstance(value, np.ndarray) and value.dtype == np.bool_
                    if not bool_like:
                        flat = array.ravel()
                        return flat[np.isfinite(flat)]
        payload = value
        if hasattr(payload, "tolist") and not isinstance(payload, (str, bytes)):
            payload = payload.tolist()
        if not isinstance(payload, (list, tuple)):
            try:
                payload = [float(payload)]
            except (TypeError, ValueError):
                return []
        flat: list[Any] = []
        stack = list(payload)
        while stack:
            item = stack.pop(0)
            if isinstance(item, (list, tuple)):
                stack = list(item) + stack
                continue
            if hasattr(item, "tolist") and not isinstance(item, (str, bytes)):
                nested = item.tolist()
                if isinstance(nested, list):
                    stack = list(nested) + stack
                    continue
                item = nested
            flat.append(item)
        samples: list[float] = []
        for item in flat:
            if item is None or isinstance(item, bool):
                continue
            try:
                number = float(item)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number):
                samples.append(number)
        return samples

    def _render_value(self, record: BoundWidget, value: Any) -> None:
        kind = record.spec.kind
        title = record.spec.title or ""
        widget = record.widget
        if kind == "kpi":
            if record.value_label is not None:
                seq = numeric_sequence(value)
                scalar = seq[-1] if seq else value
                text = format_value(scalar)
                unit = str((record.spec.props or {}).get("unit") or "").strip()
                if unit and text not in ("", "--"):
                    text = f"{text} {unit}"
                record.value_label.setText(text)
            return
        if kind == "label":
            if isinstance(widget, QLabel):
                text = format_value(value)
                widget.setText(f"{title}：{text}" if title else text)
            return
        if kind in INPUT_KINDS:
            self._render_input(record, value)
            return
        if kind == "table":
            self._render_table(record, value)
            return
        if kind == "log":
            self._render_log(record, value)
            return
        if kind == "histogram":
            self._render_histogram(record, value)
            return
        if kind == "switch":
            on = bool_value(value)
            if on is not _MISSING:
                previous = widget.blockSignals(True)
                try:
                    widget.setChecked(bool(on))
                finally:
                    widget.blockSignals(previous)
            return
        if kind == "status_led":
            if isinstance(widget, QLabel):
                text = format_value(value)
                widget.setText(f"● {title} {text}".strip())
                preset = led_preset(value)
                set_state = getattr(widget, "set_state", None)
                if callable(set_state):
                    try:
                        set_state(preset)
                        if preset == "error":
                            state = getattr(widget, "state", None)
                            color = state() if callable(state) else None
                            if getattr(color, "name", lambda: "")() == "#94a3b8":
                                # ``error`` is not in the LED palette yet: keep it visibly red.
                                set_state("red")
                        widget.setStyleSheet("background: transparent; border: none;")
                    except Exception:
                        pass
                    return
                if preset == "ok":
                    widget.setStyleSheet(
                        "background:#ecfdf5; color:#047857; border:1px solid #6ee7b7;"
                        " border-radius:4px; font-weight:600;"
                    )
                elif preset == "warn":
                    widget.setStyleSheet(
                        "background:#fffbeb; color:#b45309; border:1px solid #fcd34d;"
                        " border-radius:4px; font-weight:600;"
                    )
                else:
                    widget.setStyleSheet(
                        "background:#fef2f2; color:#b91c1c; border:1px solid #fca5a5;"
                        " border-radius:4px; font-weight:600;"
                    )
            return
        if kind == "plot2d":
            self._render_plot(record, value)
            return
        if kind == "plot1d":
            self._render_plot1d(record, value)
            return

    # -- plot1d: scalar history vs. XY / PTC curves -------------------------
    @staticmethod
    def _xy_field(record: BoundWidget, key: str) -> str:
        """Read one XY prop from ``props`` (preferred) or ``bind`` (legacy alias)."""
        props = record.spec.props or {}
        bind = record.spec.bind or {}
        return str(props.get(key) or bind.get(key) or "").strip()

    @classmethod
    def _xy_spec(cls, record: BoundWidget) -> tuple[str, str]:
        """``(x_field, y_field)`` of an XY / PTC ``plot1d`` (``("", "")`` when unset)."""
        return cls._xy_field(record, "x_field"), cls._xy_field(record, "y_field")

    @staticmethod
    def _finite_number(value: Any) -> float | None:
        """Finite float of one payload cell (``None`` for blanks, bools, junk, NaN/inf)."""
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    @classmethod
    def _series_from_rows(
        cls, rows: list[dict[str, Any]], x_field: str, y_fields: tuple[str, ...]
    ) -> list[list[float]] | None:
        """``[xs, ys_1, ... ys_n]`` for the rows where *every* field is finite.

        Each series is filtered on its own required fields (X included), so a missing band
        statistic can never shift the main curve, and a plot that has no usable row stays
        empty instead of drawing ``None`` as ``0``.
        """
        if not y_fields:
            return None
        xs: list[float] = []
        columns: list[list[float]] = [[] for _ in y_fields]
        for row in rows:
            x_number = cls._finite_number(row.get(x_field))
            numbers = [cls._finite_number(row.get(field)) for field in y_fields]
            if x_number is None or any(number is None for number in numbers):
                continue
            xs.append(x_number)
            for column, number in zip(columns, numbers):
                column.append(float(number))
        if not xs:
            return None
        return [xs, *columns]

    @staticmethod
    def _xy_rows(value: Any) -> list[dict[str, Any]] | None:
        """``list[dict]`` rows of an XY payload, or ``None`` when it is not a row list."""
        rows = value.tolist() if hasattr(value, "tolist") and not isinstance(value, (str, bytes)) else value
        if not isinstance(rows, (list, tuple)) or not rows:
            return None
        if not all(isinstance(row, dict) for row in rows):
            return None
        return [row for row in rows]

    @classmethod
    def _xy_pairs(
        cls, value: Any, x_field: str, y_field: str
    ) -> tuple[list[float], list[float]] | None:
        """Extract finite ``(xs, ys)`` pairs from a ``list[dict]`` payload.

        ``None`` means "the payload is not a row list at all", so the caller falls back to
        the scalar-history render. A list of rows always returns two parallel lists, which
        may be empty when no row carries both fields as finite numbers.
        """
        rows = cls._xy_rows(value)
        if rows is None:
            return None
        series = cls._series_from_rows(rows, x_field, (y_field,))
        if series is None:
            return [], []
        return series[0], series[1]

    def _render_plot1d(self, record: BoundWidget, value: Any) -> None:
        """Render a ``plot1d``: an XY/PTC curve when fields are declared, else history."""
        x_field, y_field = self._xy_spec(record)
        if x_field and y_field:
            if isinstance(value, (list, tuple)) and not value:
                record.widget.clear()
                record.history.clear()
                return
            rows = self._xy_rows(value)
            if rows is not None:
                self._render_xy_curve(record, rows)
                return
        self._render_plot(record, value)

    def _render_xy_curve(self, record: BoundWidget, value: Any) -> None:
        """Redraw one XY/PTC canvas: 5 %–95 % band, main curve, then extra Y curves.

        Optional props (``spec.props`` wins over the legacy ``spec.bind`` alias):

        * ``band_low_field`` / ``band_high_field`` — quantile envelope drawn behind the
          curves (e.g. ``p05_dn`` / ``p95_dn``);
        * ``extra_y_fields`` — comma separated ``field`` or ``field:图例`` companions drawn
          on the same X (e.g. ``median_dn:中位数``).

        The whole canvas is cleared first so a shorter retry never leaves a stale trace.
        Non-monotonic X sweeps keep their measured order (PTC hysteresis).
        """
        widget = record.widget
        add_curve = getattr(widget, "addCurve", None)
        if not callable(add_curve):
            return
        x_field, y_field = self._xy_spec(record)
        if not (x_field and y_field):
            return
        rows = self._xy_rows(value)
        if rows is None:
            return
        main_series = self._series_from_rows(rows, x_field, (y_field,))
        if main_series is None:
            return
        xs, ys = main_series
        clear_canvas = getattr(widget, "clear", None)
        if callable(clear_canvas):
            clear_canvas()

        low_field = self._xy_field(record, "band_low_field")
        high_field = self._xy_field(record, "band_high_field")
        add_band = getattr(widget, "addBand", None)
        if callable(add_band) and low_field and high_field:
            band = self._series_from_rows(rows, x_field, (low_field, high_field))
            if band is not None:
                try:
                    add_band(band[0], band[1], band[2], legend="5%–95%")
                except TypeError:  # pragma: no cover - canvas without band support
                    pass

        self._draw_xy_series(record, xs, ys, record.spec.title or "曲线", color="#6877D4")
        for field, legend in self._extra_y_fields(record):
            extra = self._series_from_rows(rows, x_field, (field,))
            if extra is None:
                continue
            # No explicit colour: the canvas' multi-curve palette gives each companion its
            # own high-contrast colour (red, green, ...) instead of a wall of identical blue.
            self._draw_xy_series(record, extra[0], extra[1], legend)

        self._apply_xy_axis_labels(record)

    @staticmethod
    def _extra_y_fields(record: BoundWidget) -> list[tuple[str, str]]:
        """Parse ``extra_y_fields`` (``field:legend,field``) into ordered pairs."""
        props = record.spec.props or {}
        bind = record.spec.bind or {}
        raw = props.get("extra_y_fields") or bind.get("extra_y_fields") or ""
        if isinstance(raw, (list, tuple)):
            items = [str(item) for item in raw]
        else:
            items = str(raw).split(",")
        pairs: list[tuple[str, str]] = []
        for item in items:
            text = item.strip()
            if not text:
                continue
            field, _separator, legend = text.partition(":")
            field = field.strip()
            if not field:
                continue
            pairs.append((field, legend.strip() or field))
        return pairs

    def _draw_xy_series(
        self,
        record: BoundWidget,
        xs: list[float],
        ys: list[float],
        legend: str,
        *,
        color: str | None = None,
    ) -> None:
        """Draw one ``(xs, ys)`` trace 1:1 (never sorted, never re-indexed)."""
        widget = record.widget
        add_curve = getattr(widget, "addCurve", None)
        if not callable(add_curve) or not xs:
            return
        kwargs: dict[str, Any] = {
            "legend": legend,
            "symbol": ".",
            "replace": True,
            "resetzoom": True,
        }
        if color:
            kwargs["color"] = color
        try:
            add_curve(xs, ys, **kwargs)
        except TypeError:  # pragma: no cover - older silx signature
            widget.addCurve(xs, ys, legend=legend)

    def _apply_xy_axis_labels(self, record: BoundWidget) -> None:
        """Label both axes from ``x_label`` / ``y_label`` (field names as fallback)."""
        widget = record.widget
        x_label = self._xy_field(record, "x_label") or self._xy_field(record, "x_field")
        y_label = self._xy_field(record, "y_label") or self._xy_field(record, "y_field")
        try:
            set_x_label = getattr(widget, "setGraphXLabel", None)
            if callable(set_x_label) and x_label:
                set_x_label(x_label)
            set_y_label = getattr(widget, "setGraphYLabel", None)
            if callable(set_y_label) and y_label:
                set_y_label(y_label)
        except Exception:  # pragma: no cover - defensive
            pass

    def _render_plot(self, record: BoundWidget, value: Any, *, append_scalar: bool = True) -> None:
        widget = record.widget
        title = record.spec.title or "数值"
        if hasattr(widget, "addCurve"):
            y = numeric_sequence(value)
            if y is None:
                if append_scalar:
                    scalar = scalar_value(value)
                    if scalar is _MISSING or isinstance(scalar, bool):
                        return
                    try:
                        sample = float(scalar)
                    except (TypeError, ValueError):
                        return
                    if not math.isfinite(sample):
                        return
                    if not record.history or record.history[-1] != sample:
                        record.history.append(sample)
                if not record.history:
                    return
                y = list(record.history)
            if not y:
                return
            x = list(range(len(y)))
            try:
                # Same legend + replace keeps one smoothly updated curve (no flicker).
                widget.addCurve(
                    x,
                    y,
                    legend=title,
                    color="#6877D4",
                    symbol=".",
                    replace=True,
                    resetzoom=True,
                )
            except TypeError:  # pragma: no cover - older silx
                widget.clear()
                widget.addCurve(x, y, legend=title, color="#6877D4")
            try:
                y_min, y_max = min(y), max(y)
                span = y_max - y_min
                pad = max(span * 0.15, 0.01)
                get_y_axis = getattr(widget, "getYAxis", None)
                if callable(get_y_axis):
                    get_y_axis().setLimits(y_min - pad, y_max + pad)
                get_x_axis = getattr(widget, "getXAxis", None)
                if callable(get_x_axis):
                    get_x_axis().setLimits(0, max(len(y), 10))
                widget.setGraphXLabel("采样点")
                widget.setGraphYLabel(title)
            except Exception:
                pass
            return
        if hasattr(widget, "addImage") and np is not None:
            try:
                array = display_frame(value)
            except Exception:
                return
            if getattr(array, "ndim", 0) == 2:
                self._add_live_image(record, array)
            return
        if isinstance(widget, QLabel):
            source = str((record.spec.bind or {}).get("source") or "")
            widget.setText(f"[{record.spec.kind}] {title}\n数据源: {source}\n当前: {format_value(value)}")

    # -- status ------------------------------------------------------------
    def _status_elide_width(self) -> int:
        """Width budget for ``#statusLabel``: never enough to push the 30×30 buttons away."""
        available = self.width() - STATUS_RESERVED_WIDTH
        return max(STATUS_MIN_WIDTH, min(STATUS_MAX_WIDTH, available))

    def _refresh_status_label(self) -> None:
        """Re-elide the status text (long VISA/hardware strings never clip awkwardly)."""
        label = getattr(self, "status_label", None)
        if label is None:
            return
        text = self._status_text
        metrics = QFontMetrics(label.font())
        elided = metrics.elidedText(text, Qt.TextElideMode.ElideRight, self._status_elide_width())
        label.setText(elided)
        label.setToolTip(text)

    def _set_status(self, text: str, *, error: bool = False, hold_s: float = 0.0) -> None:
        label = getattr(self, "status_label", None)
        if label is None:
            return
        self.presenter.record_status(text, error=error, hold_s=hold_s)
        self._status_text = text
        self._refresh_status_label()
        if error:
            label.setStyleSheet("color:#F87171;")
        else:
            label.setStyleSheet("")

    def _log_flow_result(self, report: RunReport, flow_name: str) -> None:
        """Append a concise ``[HH:MM:SS] 完成/失败：<flow>`` line to unbound ``log`` widgets."""
        if report.state == RunnerState.COMPLETED:
            text = f"完成：{flow_name}（{len(report.trace)} 步）"
        elif report.state == RunnerState.CANCELLED:
            text = f"已停止：{flow_name}"
        else:
            text = f"失败：{flow_name}（{report.error or report.state.value}）"
        for record in self.bound_widgets:
            if record.spec.kind != "log":
                continue
            bind = record.spec.bind or {}
            if str(bind.get("source") or "").strip() or canonical_bind_param(bind):
                continue  # a bound log mirrors its data source instead
            self._append_log_line(record, text)

    # -- lifecycle ---------------------------------------------------------
    def _bind_session_frame_callback(self) -> None:
        """Tag the session frame callback with the current project generation."""
        setter = getattr(self.session, "set_frame_callback", None)
        if not callable(setter):
            return
        generation = self._project_generation

        def _on_frame() -> None:
            # Emitted from the capture thread; the queued slot re-checks the generation.
            self._live_frame_ready.emit(generation)

        setter(_on_frame)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        """Close safely: never close the hardware session under a live worker thread.

        A close requested while a flow is still running (or its QThread is finishing) is
        *deferred*: the run is cancelled, the event is ignored and the window stays open.
        ``_on_run_finished`` joins the thread, closes the session and re-issues the close.
        This avoids both concurrent ``session.close()`` during an SDK/serial call and the Qt
        fatal "QThread: Destroyed while thread is still running" (0xC0000409) on app exit.
        """
        if self._running or self._thread is not None:
            self._close_requested = True
            if hasattr(self, "close_btn"):
                self.close_btn.setEnabled(False)
            self.stop_run()
            self._set_status("正在停止并收尾，完成后自动关闭；已提交结果不丢", hold_s=0.0)
            event.ignore()
            return
        self._finish_teardown()
        super().closeEvent(event)

    def _finish_teardown(self) -> None:
        """Idle-only teardown: detach widgets, stop telemetry, close the session once."""
        # Window close tears the canvas down: a focused spin box losing focus here must not
        # look like an operator commit.  ``set_closing()`` keeps teardown active forever.
        self._commit_guard.set_closing()
        self._detach_input_widgets()
        # Invalidate any already-queued telemetry or live-frame signals before closing.
        self._project_generation += 1
        self.debug_controller.cancel()
        # Accepted close: the process must not leave a telemetry poll thread behind.
        self._stop_telemetry(blocking=True)
        setter = getattr(self.session, "set_frame_callback", None)
        if callable(setter):
            setter(None)
        self._frame_timer.stop()
        self._poll_timer.stop()
        self.presenter.clear_queue()
        self._teardown_session()

    def _teardown_session(self) -> None:
        """Close the hardware session exactly once, only when no worker thread runs."""
        if self._session_closed:
            return
        self._session_closed = True
        close_session = getattr(self.session, "close", None)
        if callable(close_session):
            try:
                close_session()
            except Exception:
                pass


def _iter_nodes(nodes):
    for node in nodes:
        yield node
        yield from _iter_nodes(node.children)
