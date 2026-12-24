"""Shared PySide6/silx widget rendering factory for Designer and Runner.

The rendered widgets are used twice:

* Designer canvas (``design_mode=True``) — light, clean chrome, no live data;
* Runner / preview window (``design_mode=False``) — real silx plots where available.

``switch`` / ``status_led`` are custom-painted (``ModernToggleSwitch`` /
``ModernStatusLed``) so the canvas looks like the WS-1000 控件箱 previews instead of
stock Qt chrome.  Both keep a plain widget API (``isChecked``/``toggled``,
``set_state``) so the existing Runner keeps working unchanged.
"""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import (
    QAbstractButton,
    QCheckBox,
    QComboBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ir_test_designer.core.project import WidgetSpec
from ir_test_designer.core.widgets import normalize_kind

#: Button variant -> (base, hover, pressed, text color) — WS-1000 canvas palette.
BUTTON_VARIANTS: dict[str, tuple[str, str, str, str]] = {
    "primary": ("#2563eb", "#1d4ed8", "#1e40af", "#ffffff"),
    "success": ("#10b981", "#059669", "#047857", "#ffffff"),
    "warning": ("#d97706", "#b45309", "#92400e", "#ffffff"),
    "info": ("#0284c7", "#0369a1", "#075985", "#ffffff"),
    "danger": ("#ef4444", "#dc2626", "#b91c1c", "#ffffff"),
    "default": ("#f1f5f9", "#e2e8f0", "#cbd5e1", "#0f172a"),
}

#: Status LED presets (both English state names and Chinese-friendly hex passthrough).
LED_COLORS: dict[str, str] = {
    "on": "#10b981",
    "off": "#ef4444",
    "warn": "#f59e0b",
    "idle": "#94a3b8",
    "green": "#10b981",
    "red": "#ef4444",
    "amber": "#f59e0b",
    "yellow": "#f59e0b",
    "gray": "#94a3b8",
    "grey": "#94a3b8",
    "blue": "#2563eb",
}

_SLIDER_QSS = """
QSlider::groove:horizontal { height: 6px; background: #e2e8f0; border-radius: 3px; }
QSlider::sub-page:horizontal { background: #2563eb; border-radius: 3px; }
QSlider::add-page:horizontal { background: #e2e8f0; border-radius: 3px; }
QSlider::handle:horizontal {
    width: 16px; height: 16px; margin: -6px 0; border-radius: 8px;
    background: #ffffff; border: 2px solid #2563eb;
}
QSlider::handle:horizontal:hover { border-color: #1d4ed8; background: #eff6ff; }
QSlider::handle:horizontal:pressed { background: #dbeafe; }
"""

_READOUT_QSS = """
QLabel#SliderReadout {
    background: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe;
    border-radius: 4px; padding: 0 2px; font-family: Consolas, monospace; font-weight: 600;
}
"""

UI_FONT_CSS = (
    'font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", sans-serif;'
    " font-size: 9pt;"
)


_TABLE_QSS = """
QTableWidget {
    color: #0f172a; background: #ffffff; alternate-background-color: #f8fafc;
    border: 1px solid #cbd5e1; border-radius: 6px; gridline-color: #e2e8f0;
    selection-background-color: #dbeafe; selection-color: #0f172a;
}
QHeaderView::section, QTableCornerButton::section {
    background: #f1f5f9; color: #475569; border: none;
    border-right: 1px solid #e2e8f0; border-bottom: 1px solid #cbd5e1;
    padding: 4px 6px; font-weight: 600;
}
QTableWidget::item { padding: 2px 6px; }
"""


class ModernToggleSwitch(QAbstractButton):
    """iOS-style pill toggle used for the ``switch`` widget kind.

    The track paints green (``#10b981``) when ON — or blue (``#2563eb``) when the
    ``on_color`` prop asks for it — and neutral slate (``#cbd5e1``) when OFF, with a crisp
    white thumb that slides to the far end.  ``setChecked`` / ``isChecked`` / ``toggled``
    come from ``QAbstractButton``; the optional label text renders to the right of the
    track.
    """

    TRACK_WIDTH = 44
    TRACK_HEIGHT = 22
    THUMB_PADDING = 3

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        checked: bool = False,
        on_color: str = "green",
    ) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setText(text)
        self.setChecked(bool(checked))
        self._on_palette = "blue" if str(on_color).lower() == "blue" else "green"
        self._dark_theme = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setMinimumSize(64, 24)

    # ------------------------------------------------------------------ 几何
    def _text_width(self) -> int:
        if not self.text():
            return 0
        return self.fontMetrics().horizontalAdvance(self.text()) + 8

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(self.TRACK_WIDTH + self._text_width() + 6, max(self.TRACK_HEIGHT + 8, 28))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(self.TRACK_WIDTH + 12, self.TRACK_HEIGHT + 6)

    # ------------------------------------------------------------------ 状态
    def on_color(self) -> str:
        """Return the ON track color (``green`` or ``blue``)."""
        return self._on_palette

    def set_on_color(self, on_color: str) -> None:
        self._on_palette = "blue" if str(on_color).lower() == "blue" else "green"
        self.update()

    def set_dark_theme(self, dark: bool) -> None:
        self._dark_theme = bool(dark)
        self.update()

    def _track_color(self) -> QColor:
        if not self.isEnabled():
            return QColor("#374151" if self._dark_theme else "#e2e8f0")
        if not self.isChecked():
            return QColor("#4B5563" if self._dark_theme else "#cbd5e1")
        base = QColor("#2563eb" if self._on_palette == "blue" else "#10b981")
        # 按下时深化一档，保留稳定的 ON 主色（绿=使能 / 蓝=可选风格）
        return base.darker(118) if self.isDown() else base

    # ------------------------------------------------------------------ 绘制
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        track_h = min(float(self.TRACK_HEIGHT), max(12.0, self.height() - 6.0))
        track_w = min(float(self.TRACK_WIDTH), max(track_h * 1.6, self.width() - self._text_width()))
        top = (self.height() - track_h) / 2.0
        track = QRectF(0.5, top, track_w - 1.0, track_h - 1.0)
        radius = track.height() / 2.0

        color = self._track_color()
        # 光晕：ON 状态外圈一层淡色 halo，让开关在画布上更醒目
        if self.isChecked() and self.isEnabled():
            halo = QColor(color)
            halo.setAlpha(46)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            painter.drawRoundedRect(track.adjusted(-1.5, -1.5, 1.5, 1.5), radius + 1.5, radius + 1.5)

        gradient = QLinearGradient(track.topLeft(), track.bottomLeft())
        gradient.setColorAt(0.0, color.lighter(108))
        gradient.setColorAt(1.0, color)
        painter.setPen(QPen(color.darker(115), 1.0))
        painter.setBrush(gradient)
        painter.drawRoundedRect(track, radius, radius)

        # 白色圆形滑块 + 细微描边
        padding = self.THUMB_PADDING
        thumb_d = track.height() - padding * 2
        thumb_y = track.center().y() - thumb_d / 2.0
        travel = track.width() - thumb_d - padding * 2
        thumb_x = track.left() + padding + (travel if self.isChecked() else 0.0)
        thumb = QRectF(thumb_x, thumb_y, thumb_d, thumb_d)

        shadow = QColor(15, 23, 42, 40)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(shadow)
        painter.drawEllipse(thumb.adjusted(0.0, 0.8, 0.0, 0.8))
        painter.setPen(QPen(QColor("#e2e8f0"), 1.0))
        painter.setBrush(QColor("#ffffff" if self.isEnabled() else "#f8fafc"))
        painter.drawEllipse(thumb)

        if self.text():
            fg = ("#E5E7EB" if self._dark_theme else "#334155") if self.isEnabled() else (
                "#6B7280" if self._dark_theme else "#94a3b8"
            )
            painter.setPen(QColor(fg))
            text_rect = QRectF(track.right() + 8.0, 0.0, max(0.0, self.width() - track.right() - 10.0), self.height())
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, int(text_rect.width())),
            )
        painter.end()


class ModernStatusLed(QLabel):
    """Circular LED lamp used for the ``status_led`` widget kind.

    Subclasses ``QLabel`` on purpose: the Runner still treats any ``status_led``
    ``QLabel`` as its render target (``setText`` + ``setStyleSheet``), so keeping the
    label contract means the polished lamp upgrades the runtime canvas for free.
    ``text()``/``setText()`` are routed to the custom painter (no stock label text is
    drawn), and a trailing bool-ish token (``是/否/True/False/1/0``) nudges the lamp
    color the same way the Runner's good/bad decision does.

    ``set_state()`` accepts a bool (Runner style), a preset name
    (``on``/``off``/``warn``/``idle``, ``green``/``red``…) or any hex color.
    """

    #: Tokens that pin the lamp on/off when no explicit ``set_state`` call arrives.
    _ON_HINTS = frozenset({"是", "true", "on", "ok", "1", "1.0"})
    _OFF_HINTS = frozenset({"否", "false", "off", "0", "0.0"})

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        state: Any = "on",
    ) -> None:
        super().__init__(parent)
        self._text = ""
        #: 初始颜色不锁定状态，Runner 仍可通过文案（是/否）自动着色
        self._state = _resolve_led_color(state)
        self._explicit_state = False
        self._dark_theme = False
        self.setMinimumSize(72, 26)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._text = self._clean_text(text)
        self.update()

    # ------------------------------------------------------------------ API
    def state(self) -> QColor:
        """Return the current lamp color."""
        return QColor(self._state)

    def is_on(self) -> bool:
        """Return ``True`` when the lamp is in the green/blue "good" band."""
        return self._state.name() in ("#10b981", "#2563eb")

    def set_state(self, on_or_color: Any) -> None:
        """Set the lamp from a bool, a preset name, or an explicit color."""
        color = _resolve_led_color(on_or_color)
        self._explicit_state = True
        if color.name() != self._state.name():
            self._state = color
            self.update()

    def set_on(self, on: bool) -> None:
        """Bool shim mirroring the Runner's "value is good" convention."""
        self.set_state(bool(on))

    def set_dark_theme(self, dark: bool) -> None:
        self._dark_theme = bool(dark)
        self.update()

    def text(self) -> str:
        """Return the lamp caption (no stock ``QLabel`` text is painted)."""
        return self._text

    def setText(self, text: str) -> None:  # noqa: N802 - QLabel API used by the Runner
        """Update the caption; trailing 是/否/True/False tokens also drive the lamp."""
        self._text = self._clean_text(text)
        color = self._hint_color(self._text)
        if color is not None and color.name() != self._state.name():
            self._state = color
        self.update()

    @staticmethod
    def _clean_text(text: Any) -> str:
        """Drop the Runner's legacy ``●`` bullet and trim whitespace."""
        cleaned = str(text or "").strip()
        while cleaned.startswith("●"):
            cleaned = cleaned[1:].strip()
        return cleaned

    def _hint_color(self, text: str) -> QColor | None:
        """Map a trailing bool-ish value token to a lamp color (Runner compatibility)."""
        if self._explicit_state or not text:
            return None
        token = text.rsplit(None, 1)[-1].strip().lower()
        if token in self._ON_HINTS:
            return QColor(LED_COLORS["on"])
        if token in self._OFF_HINTS:
            return QColor(LED_COLORS["off"])
        return None

    # ------------------------------------------------------------------ 几何
    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        text_w = self.fontMetrics().horizontalAdvance(self._text) if self._text else 0
        return QSize(28 + text_w + 12, 30)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(28, 24)

    # ------------------------------------------------------------------ 绘制
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)

        lamp_d = float(min(max(10, self.height() - 10), 20))
        lamp = QRectF(6.0, (self.height() - lamp_d) / 2.0, lamp_d, lamp_d)
        base = self._state

        # 外层光晕环：让状态灯在深色/浅色画布上都有柔和发光感
        halo = QColor(base)
        halo.setAlpha(50)
        painter.setBrush(halo)
        painter.drawEllipse(lamp.adjusted(-2.5, -2.5, 2.5, 2.5))
        ring = QColor(base)
        ring.setAlpha(110)
        painter.setPen(QPen(ring, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(lamp.adjusted(-1.0, -1.0, 1.0, 1.0))

        # 灯体：径向渐变（左上高光 -> 底部本色）
        painter.setPen(QPen(base.darker(118), 1.0))
        gradient = QRadialGradient(
            lamp.center().x() - lamp_d * 0.22,
            lamp.center().y() - lamp_d * 0.28,
            lamp_d * 0.95,
        )
        gradient.setColorAt(0.0, base.lighter(158))
        gradient.setColorAt(0.55, base.lighter(108))
        gradient.setColorAt(1.0, base.darker(112))
        painter.setBrush(gradient)
        painter.drawEllipse(lamp)

        # 高光点
        painter.setPen(Qt.PenStyle.NoPen)
        highlight = QColor(255, 255, 255, 165)
        painter.setBrush(highlight)
        painter.drawEllipse(
            QRectF(lamp.left() + lamp_d * 0.24, lamp.top() + lamp_d * 0.18, lamp_d * 0.32, lamp_d * 0.24)
        )

        if self._text:
            fg = ("#E5E7EB" if self._dark_theme else "#1e293b") if self.isEnabled() else (
                "#6B7280" if self._dark_theme else "#94a3b8"
            )
            painter.setPen(QColor(fg))
            font = QFont(self.font())
            font.setWeight(QFont.Weight.DemiBold)
            painter.setFont(font)
            text_rect = QRectF(lamp.right() + 8.0, 0.0, max(0.0, self.width() - lamp.right() - 10.0), self.height())
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                painter.fontMetrics().elidedText(self._text, Qt.TextElideMode.ElideRight, int(text_rect.width())),
            )
        painter.end()


def _resolve_led_color(on_or_color: Any) -> QColor:
    """Map Runner-ish values onto a lamp color (bool/number/name/hex)."""
    if isinstance(on_or_color, bool):
        return QColor(LED_COLORS["on" if on_or_color else "off"])
    if isinstance(on_or_color, (int, float)):
        return QColor(LED_COLORS["on" if float(on_or_color) else "off"])
    if isinstance(on_or_color, QColor):
        return QColor(on_or_color)
    if on_or_color is None:
        return QColor(LED_COLORS["idle"])
    key = str(on_or_color).strip().lower()
    if key in LED_COLORS:
        return QColor(LED_COLORS[key])
    if key in ("true", "yes", "ok", "1", "正常", "开"):
        return QColor(LED_COLORS["on"])
    if key in ("false", "no", "0", "异常", "关"):
        return QColor(LED_COLORS["off"])
    if key.startswith("#") and len(key) in (4, 7, 9):
        color = QColor(key)
        if color.isValid():
            return color
    return QColor(LED_COLORS["idle"])


class ValueSlider(QWidget):
    """Styled horizontal ``QSlider`` with a live numeric readout."""

    valueChanged = Signal(int)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        title: str = "",
        minimum: int = 0,
        maximum: int = 100,
        value: int = 0,
        step: int = 1,
        show_value: bool = True,
    ) -> None:
        super().__init__(parent)
        if maximum <= minimum:
            maximum = minimum + 1
        value = max(minimum, min(maximum, value))
        self.setToolTip(title or "")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(6)

        self._slider = QSlider(Qt.Orientation.Horizontal, self)
        self._slider.setRange(int(minimum), int(maximum))
        self._slider.setSingleStep(max(1, int(step)))
        self._slider.setPageStep(max(1, int(step) * 10))
        self._slider.setValue(int(value))
        self._slider.setStyleSheet(_SLIDER_QSS)
        self._slider.setCursor(Qt.CursorShape.PointingHandCursor)
        layout.addWidget(self._slider, 1)

        self._readout: QLabel | None = None
        if show_value:
            self._readout = QLabel(str(int(value)), self)
            self._readout.setObjectName("SliderReadout")
            self._readout.setStyleSheet(_READOUT_QSS)
            self._readout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._readout.setFixedWidth(46)
            layout.addWidget(self._readout, 0)

        self.setMinimumHeight(26)
        self._slider.valueChanged.connect(self._on_value_changed)

    # ------------------------------------------------------------------ API
    @property
    def slider(self) -> QSlider:
        """The underlying ``QSlider`` (kept public for tests/tools)."""
        return self._slider

    @property
    def readout(self) -> QLabel | None:
        return self._readout

    def value(self) -> int:
        return int(self._slider.value())

    def setValue(self, value: int) -> None:  # noqa: N802 - QSlider-ish API
        self._slider.setValue(int(value))

    def _on_value_changed(self, value: int) -> None:
        if self._readout is not None:
            self._readout.setText(str(int(value)))
        self.valueChanged.emit(int(value))


class _MiniHistogram(QWidget):
    """Decorative dark-slate histogram glyph for ``histogram`` design previews."""

    BARS: tuple[float, ...] = (0.22, 0.48, 0.78, 1.0, 0.72, 0.42, 0.24)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(28)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(160, 64)

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        area = QRectF(self.rect()).adjusted(8.0, 6.0, -8.0, -6.0)
        if area.width() <= 4 or area.height() <= 4:
            painter.end()
            return

        # 基线
        painter.setPen(QPen(QColor("#334155"), 1.0))
        painter.drawLine(area.bottomLeft(), area.bottomRight())

        gradient = QLinearGradient(0.0, area.top(), 0.0, area.bottom())
        gradient.setColorAt(0.0, QColor("#60a5fa"))
        gradient.setColorAt(1.0, QColor("#2563eb"))
        painter.setPen(QPen(QColor("#1d4ed8"), 1.0))
        painter.setBrush(gradient)

        count = len(self.BARS)
        gap = max(2.0, area.width() * 0.02)
        bar_w = max(2.0, (area.width() - gap * (count - 1)) / count)
        for index, ratio in enumerate(self.BARS):
            h = max(2.0, (area.height() - 4.0) * ratio)
            bar = QRectF(area.left() + index * (bar_w + gap), area.bottom() - h, bar_w, h)
            painter.drawRoundedRect(bar, 1.5, 1.5)
        painter.end()


class _ChartPreview(QFrame):
    """Dark slate "chart placeholder" card shared by plot/histogram design previews."""

    def __init__(
        self,
        tag: str,
        title: str,
        source: str,
        parent: QWidget | None = None,
        *,
        show_bars: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ChartPreview")
        self.setStyleSheet(
            "QFrame#ChartPreview { background: #0f172a; border: 1px solid #334155; border-radius: 6px; }"
            "QLabel { border: none; background: transparent; }"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)

        self.tag_label = QLabel(tag, self)
        self.tag_label.setStyleSheet("color: #60a5fa; font-size: 8pt; font-weight: 700;")
        layout.addWidget(self.tag_label)

        self.title_label = QLabel(title, self)
        self.title_label.setStyleSheet("color: #e2e8f0; font-size: 10pt; font-weight: 600;")
        self.title_label.setWordWrap(True)
        layout.addWidget(self.title_label)

        if show_bars:
            self.bars = _MiniHistogram(self)
            layout.addWidget(self.bars, 1)
        else:
            self.bars = None
            grid = QLabel("· · · · · · ·", self)
            grid.setStyleSheet("color: #334155; font-size: 12pt; letter-spacing: 4px;")
            grid.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(grid, 1)

        self.source_label = QLabel(f"数据源: {source}", self)
        self.source_label.setStyleSheet("color: #94a3b8; font-size: 8pt;")
        self.source_label.setWordWrap(True)
        layout.addWidget(self.source_label)


# ---------------------------------------------------------------------- 工厂
class TuningSpinBox(QSpinBox):
    """Larger repeat targets, with the native editor and step/range semantics."""

    def __init__(self, title: str, parent: QWidget):
        super().__init__(parent)
        self.setAccessibleName(title)
        self.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._confirmed = None
        self.caption = QLabel(title, self)
        self.caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.caption.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.buttons = []
        for name, symbol, direction in (("decrease", "−", -1), ("increase", "+", 1)):
            button = QToolButton(self)
            button.setObjectName(name)
            button.setText(symbol)
            button.setAccessibleName(("减少" if direction < 0 else "增加") + title)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAutoRepeat(True)
            button.setAutoRepeatDelay(400)
            button.setAutoRepeatInterval(90)
            button.setStyleSheet(
                "QToolButton {background:#edf3fb; color:#234b94; border:0; border-radius:3px; font: bold 16px;}"
                "QToolButton:hover {background:#dae8ff;} QToolButton:pressed {background:#235ce3;color:white;}"
                "QToolButton:disabled {color:#9baac2;}"
            )
            button.pressed.connect(lambda step=direction: self._step(step))
            self.buttons.append(button)
        self.valueChanged.connect(self._sync_buttons)

    def _step(self, direction: int) -> None:
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self.stepBy(direction)

    def set_confirmed_value(self, value: int | None) -> None:
        if self._confirmed != value:
            self._confirmed = value
            self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.buttons[0].setEnabled(self.value() > self.minimum())
        self.buttons[1].setEnabled(self.value() < self.maximum())
        pending = self._confirmed is not None and self.value() != self._confirmed
        title = self.accessibleName()
        if pending:
            self.caption.setText(f"{title} · 待应用")
            self.caption.setStyleSheet("color:#a44306;background:#fff0d9;font-size:11px;border:0;padding:0")
        else:
            self.caption.setText(title)
            self.caption.setStyleSheet("color:#516581;background:transparent;font-size:11px;border:0;padding:0")

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        width, height = self.width(), self.height()
        edge = max(24, min(32, (width - 52) // 2))
        self.caption.setGeometry(1, 1, width - 2, 16)
        self.buttons[0].setGeometry(2, 17, edge, height - 19)
        self.buttons[1].setGeometry(width - edge - 2, 17, edge, height - 19)
        self.lineEdit().setGeometry(edge + 2, 16, width - 2 * edge - 4, height - 17)
        self._sync_buttons()

    def wheelEvent(self, event) -> None:
        event.ignore()


class ModeSelector(QComboBox):
    """Expose a short list of exclusive modes without changing the bound values."""

    def __init__(self, labels: list[str], parent: QWidget):
        super().__init__(parent)
        self.labels = labels

    def paintEvent(self, event) -> None:
        if self.count() != len(self.labels):
            return super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor("#2563eb" if self.hasFocus() else "#becde2"))
        painter.setBrush(QColor("#eef3fa"))
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 5, 5)
        for index, label in enumerate(self.labels):
            width = self.width() / len(self.labels)
            area = QRectF(index * width + 4, 4, width - 8, self.height() - 8)
            active = index == self.currentIndex()
            if active:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#245adc" if self.isEnabled() else "#718096"))
                painter.drawRoundedRect(area, 4, 4)
            painter.setPen(QColor("#ffffff" if active else "#314465"))
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter, label)

    def mousePressEvent(self, event) -> None:
        if self.count() != len(self.labels):
            return super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            index = int(event.position().x() * self.count() / self.width())
            if 0 <= index < self.count():
                self.setCurrentIndex(index)
                self.activated.emit(index)
                event.accept()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            delta = 1 if event.key() in (Qt.Key.Key_Right, Qt.Key.Key_Down) else -1
            index = self.currentIndex() + delta
            if 0 <= index < self.count():
                self.setCurrentIndex(index)
                self.activated.emit(index)
            event.accept()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:
        event.ignore()


def create_widget_instance(spec: WidgetSpec, parent: QWidget, *, design_mode: bool = True) -> QWidget:
    """Instantiate a PySide6 (or lazy silx) widget for a WidgetSpec."""
    kind = normalize_kind(spec.kind)
    title = spec.title or kind
    props = spec.props or {}
    bind = spec.bind or {}

    if kind == "group_box":
        gb = QGroupBox(title, parent)
        gb.setObjectName("wsGroupBox")
        if design_mode:
            gb.setStyleSheet(
                "QGroupBox { border: 1px solid #94a3b8; border-radius: 6px; margin-top: 8px;"
                " padding-top: 8px; font-weight: 600; background: #f8fafc; }"
                "QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #334155; }"
            )
        return gb
    if kind == "button":
        variant = str(props.get("variant", "primary"))
        w = QPushButton(title, parent)
        w.setProperty("wsVariant", variant)
        w.setCursor(Qt.CursorShape.PointingHandCursor)
        w.setMinimumHeight(24)
        if design_mode or variant != "default":
            w.setStyleSheet(button_style(variant))
        return w
    if kind == "switch":
        w = ModernToggleSwitch(
            title,
            parent,
            checked=bool(props.get("checked", False)),
            on_color=str(props.get("on_color", "green")),
        )
        if bind.get("flow_id"):
            w.setToolTip(f"绑定流程: {bind.get('flow_id')}")
        return w
    if kind == "radio":
        w = QRadioButton(title, parent)
        w.setChecked(bool(props.get("checked", False)))
        if design_mode:
            w.setStyleSheet("QRadioButton { color: #1e293b; spacing: 6px; }")
        w.setCursor(Qt.CursorShape.PointingHandCursor)
        return w
    if kind == "number_input":
        stepper = props.get("stepper") and spec.w >= 100 and spec.h >= 44
        w = TuningSpinBox(title, parent) if stepper else QSpinBox(parent)
        w.setRange(int(props.get("min_val", -1_000_000)), int(props.get("max_val", 1_000_000)))
        w.setSingleStep(max(1, int(props.get("step", 1))))
        w.setValue(int(props.get("value", 0)))
        if title:
            if not stepper:
                w.setPrefix(f"{title}: ")
            w.setToolTip(title)
        if design_mode:
            w.setStyleSheet(
                "QSpinBox { background: #ffffff; color: #0f172a; border: 1px solid #cbd5e1;"
                " border-radius: 4px; padding: 2px 6px; font-weight: 600; }"
            )
        return w
    if kind == "slider":
        return ValueSlider(
            parent,
            title=title,
            minimum=int(props.get("min_val", 0)),
            maximum=int(props.get("max_val", 100)),
            value=int(props.get("value", 0)),
            step=int(props.get("step", 1)),
            show_value=bool(props.get("show_value", True)),
        )
    if kind == "text_input":
        return _create_text_input(spec, parent, title, design_mode=design_mode)
    if kind == "combo":
        raw_items = props.get("items") or ["选项 1", "选项 2"]
        if isinstance(raw_items, str):
            items = [s.strip() for s in raw_items.split(",") if s.strip()]
        else:
            items = [str(x) for x in raw_items]
        segments = props.get("segments")
        if isinstance(segments, list) and 2 <= len(segments) == len(items) <= 3:
            w = ModeSelector([str(label) for label in segments], parent)
            w.setAccessibleName(title)
        else:
            w = QComboBox(parent)
        w.addItems(items or ["选项 1", "选项 2"])
        return w
    if kind == "checkbox":
        w = QCheckBox(title, parent)
        w.setChecked(bool(props.get("checked", False)))
        if design_mode:
            w.setStyleSheet("QCheckBox { color: #1e293b; spacing: 6px; }")
        return w
    if kind == "table":
        return _create_table(spec, parent, title, design_mode=design_mode)
    if kind == "status_led":
        led = ModernStatusLed(title, parent, state=props.get("state", "on"))
        if bind.get("source"):
            led.setToolTip(f"数据源: {bind.get('source')}")
        return led
    if kind == "kpi":
        box = QFrame(parent)
        box.setObjectName("kpiCard")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(8, 6, 8, 6)
        t = QLabel(title, box)
        t.setObjectName("kpiTitle")
        v = QLabel("--", box)
        v.setObjectName("kpiValue")
        if design_mode:
            box.setStyleSheet("background:#f8fafc; border:1px solid #cbd5e1; border-radius:6px;")
            t.setStyleSheet("color:#64748b; font-size:9pt; border:none;")
            v.setStyleSheet("color:#0f172a; font-size:12pt; font-weight:700; border:none;")
        lay.addWidget(t)
        lay.addWidget(v)
        return box
    if kind == "log":
        te = QPlainTextEdit(parent)
        te.setReadOnly(True)
        te.setPlaceholderText(title)
        if design_mode:
            te.setStyleSheet(
                "QPlainTextEdit { background: #ffffff; color: #0f172a; border: 1px solid #cbd5e1; "
                "border-radius: 4px; }"
            )
        return te
    if kind == "histogram":
        if not design_mode:
            from ir_test_designer.gui.live_curve_canvas import LiveCurveCanvas

            return LiveCurveCanvas(parent, title=title, mode="histogram")
        return _ChartPreview(
            "直方图 Histogram",
            title,
            str(bind.get("source") or "未绑定数据源"),
            parent,
            show_bars=True,
        )
    if kind == "plot2d":
        if not design_mode:
            from ir_test_designer.gui.live_image_canvas import LiveImageCanvas

            return LiveImageCanvas(parent, title=title)
        return _ChartPreview("二维图像 Plot2D", title, str(bind.get("source") or "未绑定数据源"), parent)
    if kind == "plot1d":
        if not design_mode:
            from ir_test_designer.gui.live_curve_canvas import LiveCurveCanvas

            return LiveCurveCanvas(parent, title=title, unit=str(props.get("unit") or ""), mode="curve")
        return _ChartPreview("一维曲线 Plot1D", title, str(bind.get("source") or "未绑定数据源"), parent)
    return _create_label(spec, parent, title, design_mode=design_mode)


def _create_label(spec: WidgetSpec, parent: QWidget, title: str, *, design_mode: bool) -> QLabel:
    props = spec.props or {}
    body = str(props.get("text") or "").strip()
    if body and body != title:
        if title and len(title) <= 12 and not body.startswith(title):
            display = f"{title}：{body}"
        else:
            display = body
    else:
        display = title
    lbl = QLabel(display, parent)
    lbl.setToolTip(display)
    if props.get("role") == "step-guide":
        lbl.setObjectName("stepGuideBanner")
        if design_mode:
            lbl.setStyleSheet(
                "background:#eff6ff; color:#1e3a8a; border:1px solid #bfdbfe;"
                " border-radius:4px; padding:2px 8px; font-weight:600;"
            )
    elif int(spec.h or 0) >= 36 or "\n" in display:
        lbl.setWordWrap(True)
        lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    return lbl


class LabeledLineEdit(QLineEdit):
    """``QLineEdit`` that paints either a left-hand field prefix or a top caption for tall narrow boxes.

    Stays a genuine ``QLineEdit`` subclass so every existing ``isinstance(..., QLineEdit)``
    binding, validator, focus guard and test continues to work unchanged while eliminating
    unlabeled mystery input boxes on dense instrument forms.
    """

    def __init__(self, prefix_label: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._prefix_label = str(prefix_label or "").strip()
        self._dark_theme = False
        self._update_prefix_margin()

    def set_dark_theme(self, dark: bool) -> None:
        self._dark_theme = bool(dark)
        self.update()

    def _use_top_caption(self) -> bool:
        return bool(self._prefix_label) and 0 < self.width() < 120 and self.height() >= 46

    def _prefix_width(self) -> int:
        if not self._prefix_label or self._use_top_caption():
            return 0
        metrics = self.fontMetrics()
        ideal = metrics.horizontalAdvance(self._prefix_label + ":") + 14
        if self.width() <= 0:
            return min(ideal, 120)
        # Allow up to 58 % for short numeric boxes (e.g. "GPOL 起(V): 1.5" in 158 px).
        return min(ideal, max(54, int(self.width() * 0.58)))

    def _update_prefix_margin(self) -> None:
        if not self._prefix_label:
            return
        if self._use_top_caption():
            self.setTextMargins(4, 16, 4, 2)
        else:
            self.setTextMargins(self._prefix_width(), 0, 2, 0)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._update_prefix_margin()

    def paintEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        if not self._prefix_label:
            return
        painter = QPainter(self)
        try:
            painter.setPen(QColor("#94a3b8" if self._dark_theme else "#64748b"))
            if self._use_top_caption():
                small = QFont(self.font())
                small.setPointSize(max(7, small.pointSize() - 1))
                painter.setFont(small)
                avail = max(0, self.width() - 8)
                short_label = self._prefix_label
                if short_label.startswith("Cmax ") and avail < 68:
                    short_label = short_label[5:]
                elided = painter.fontMetrics().elidedText(
                    short_label, Qt.TextElideMode.ElideRight, avail
                )
                painter.drawText(
                    QRectF(4.0, 2.0, float(avail), 15.0),
                    int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                    elided,
                )
            else:
                painter.setFont(self.font())
                pad = self._prefix_width()
                avail = max(0, pad - 10)
                elided = self.fontMetrics().elidedText(
                    f"{self._prefix_label}:", Qt.TextElideMode.ElideRight, avail
                )
                rect = QRectF(8.0, 0.0, float(avail), float(self.height()))
                painter.drawText(
                    rect,
                    int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                    elided,
                )
        finally:
            painter.end()


def _create_text_input(spec: WidgetSpec, parent: QWidget, title: str, *, design_mode: bool) -> QLineEdit:
    props = spec.props or {}
    width = int(spec.w or 0)
    height = int(spec.h or 0)
    show_prefix = (
        bool(props.get("inline_label", True))
        and 0 < len(title) <= 14
        and (width == 0 or width >= 130 or height >= 46)
    )
    w: QLineEdit = LabeledLineEdit(title if show_prefix else "", parent) if show_prefix else QLineEdit(parent)
    w.setPlaceholderText("" if show_prefix else title)
    w.setToolTip(title)
    if design_mode:
        w.setStyleSheet(
            "QLineEdit { background: #ffffff; color: #0f172a; border: 1px solid #cbd5e1; "
            "border-radius: 4px; padding: 2px 6px; }"
        )
    return w


def _create_table(spec: WidgetSpec, parent: QWidget, title: str, *, design_mode: bool) -> QTableWidget:
    """Design mode shows a 3×3 visual stub; runtime mode starts empty (never fake rows)."""
    props = spec.props or {}
    raw_cols = props.get("columns") or (spec.bind or {}).get("columns")
    if design_mode:
        rows, cols = 3, 3
        table = QTableWidget(rows, cols, parent)
        table.setStyleSheet(_TABLE_QSS)
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setHorizontalHeaderLabels(["参数", "数值", "单位"])
        table.setVerticalHeaderLabels([str(i + 1) for i in range(rows)])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.verticalHeader().setDefaultSectionSize(24)
        table.verticalHeader().setVisible(True)
        table.setShowGrid(True)
        table.setToolTip(title or "")
        preview = (("功率", "--", "W"), ("温度", "--", "℃"), ("电压", "--", "V"))
        for row, values in enumerate(preview):
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                table.setItem(row, col, item)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.clearSelection()
        return table

    headers = [str(c) for c in raw_cols] if isinstance(raw_cols, (list, tuple)) and raw_cols else ["状态"]
    table = QTableWidget(0, len(headers), parent)
    table.setAlternatingRowColors(True)
    table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    table.setHorizontalHeaderLabels(headers)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.verticalHeader().setDefaultSectionSize(24)
    table.verticalHeader().setVisible(False)
    table.setShowGrid(True)
    table.setToolTip(title or "")
    return table


def button_style(variant: str = "primary") -> str:
    """Modern rounded QSS for a button variant (primary/success/danger/default)."""
    base, hover, pressed, text = BUTTON_VARIANTS.get(variant, BUTTON_VARIANTS["primary"])
    border = "#cbd5e1" if variant == "default" else base
    return (
        f"QPushButton {{ {UI_FONT_CSS} background: {base}; color: {text}; border: 1px solid {border};"
        " border-radius: 6px; padding: 4px 14px; font-weight: 600; }"
        f"QPushButton:hover {{ background: {hover}; }}"
        f"QPushButton:pressed {{ background: {pressed}; }}"
        "QPushButton:focus { border: 2px solid #f59e0b; }"
        "QPushButton:disabled { background: #e2e8f0; color: #94a3b8; border: 1px solid #cbd5e1; }"
    )
