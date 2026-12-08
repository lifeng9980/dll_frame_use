"""WS-1000 Creator `NaviBar` replica: the 36px mode rail on the left of `UcsDesignerClass`.

Blueprint evidence (``tmp/ws1000-ui-blueprint.md`` §1.5):

* ``NaviBar : QWidget`` with ``setMinimumSize(36, 0)``, background ``#404142`` (``UcsDesigner.qss``);
* ``NaviBtn : QPushButton`` with ``setFixedHeight(36)``, icon size ``28x28``,
  ``setCheckable(true)``, ``setAutoExclusive(true)`` and the page name only as tooltip;
* ``ItemClicked(int, int)`` drives ``UcsDesigner::OnNaviItemClicked`` -> ``QStackedWidget`` page switch.

Icons come from the shared ``ws_theme`` module when it is available.  A tiny vector
fallback keeps the rail usable (and testable) before/without those assets.
"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QButtonGroup, QPushButton, QVBoxLayout, QWidget


NAVI_BAR_WIDTH = 36
NAVI_BTN_HEIGHT = 36
NAVI_ICON_SIZE = 28

#: Fallback glyphs, one short character per WS-1000 icon name.
_FALLBACK_GLYPHS: dict[str, str] = {
    "config": "配",
    "designer": "设",
    "new": "新",
    "open": "开",
    "save": "存",
    "save_as": "另",
    "undo": "撤",
    "redo": "重",
    "run": "运",
    "preview": "预",
    "close": "关",
    "add": "＋",
    "delete": "－",
    "up": "↑",
    "down": "↓",
    "power": "电",
    "blackbody": "黑",
    "dmm": "表",
    "detector": "探",
    "camera": "采",
    "countdown": "时",
    "loop": "循",
    "script": "脚",
    "flow": "流",
    "station": "工",
    "comm": "通",
    "variable": "量",
    "resource": "资",
    "left": "左",
    "right": "右",
    "center_h": "中",
    "center_v": "垂",
    "top": "上",
    "bottom": "下",
    "distribute_h": "横",
    "distribute_v": "纵",
    "same_width": "宽",
    "same_height": "高",
    "same_size": "等",
    "help": "助",
    "tool": "具",
}

_ICON_CACHE: dict[tuple[str, int, bool], QIcon] = {}

#: Logical icon name -> bundled WS-1000 asset keys (first hit wins).
_ICON_ALIASES: dict[str, tuple[str, ...]] = {
    "config": ("config/config", "config"),
    "designer": ("designer/design", "design"),
    "new": ("new",),
    "open": ("open",),
    "save": ("save",),
    "save_as": ("save-as",),
    "close": ("close",),
    "undo": ("undo",),
    "redo": ("redo",),
    "run": ("run",),
    "preview": ("execute_cmd", "image"),
    "add": ("add", "plus"),
    "delete": ("delete", "delete1", "minus"),
    "up": ("config/move-up", "top"),
    "down": ("config/move-down", "bottom"),
    "power": ("power",),
    "blackbody": ("blackbody",),
    "dmm": ("valuestick",),
    "detector": ("sift", "register"),
    "camera": ("video",),
    "countdown": ("timeedit", "delayed"),
    "loop": ("processpool", "reconnect"),
    "script": ("strmanipulation", "plaintextedit"),
    "flow": ("gateway", "gateway_branch"),
    "station": ("thread-pool", "sub-thread"),
    "comm": ("reconnect",),
    "variable": ("core/tag", "tag"),
    "resource": ("register",),
    "help": ("help",),
    "tool": ("edit",),
    "left": ("left",),
    "right": ("right",),
    "top": ("top",),
    "bottom": ("bottom",),
    "center_v": ("v-center",),
    "center_h": ("h-center",),
    "distribute_v": ("v-same-spaced",),
    "distribute_h": ("h-same-spaced",),
    "same_width": ("same-width",),
    "same_height": ("same-height",),
    "same_size": ("same-rect",),
    # widget box kinds (designer 控件箱 24x24)
    "group_box": ("groupbox",),
    "label": ("label",),
    "button": ("pushbutton",),
    "number_input": ("spinbox",),
    "text_input": ("lineedit",),
    "combo": ("combobox",),
    "checkbox": ("checkbox",),
    "status_led": ("indicationlamp",),
    "kpi": ("outputchart", "table"),
    "log": ("plaintextedit",),
    "plot1d": ("lineChart",),
    "plot2d": ("histogram",),
}


def _fallback_icon(name: str, size: int, *, chip: bool) -> QIcon:
    """Draw a compact placeholder glyph so the rail never renders empty buttons."""
    key = (name, size, chip)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached

    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if chip:
        painter.setPen(QPen(QColor("#B9C0C9"), 1))
        painter.setBrush(QColor("#E3E7EC"))
        painter.drawRoundedRect(0.5, 0.5, size - 1, size - 1, 4, 4)
    glyph = _FALLBACK_GLYPHS.get(name, name[:1].upper() or "?")
    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(max(10, int(size * 0.52)))
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor("#2F3338"))
    painter.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, glyph)
    painter.end()

    icon = QIcon(pm)
    _ICON_CACHE[key] = icon
    return icon


def load_ws_icon(name: str, size: int = NAVI_ICON_SIZE, *, chip: bool = True) -> QIcon:
    """Return a WS-1000 icon by name, preferring the shared ``ws_theme`` asset bundle.

    The import stays lazy so this module keeps working while the theme/assets module is
    still being written by another worker, and when the bundled PNGs are missing.
    """
    try:  # pragma: no cover - exercised only when ws_theme is on disk
        from ir_test_designer.gui.ws_theme import ws_icon as _theme_icon
    except Exception:
        _theme_icon = None
    if _theme_icon is not None:
        for key in _ICON_ALIASES.get(name, ()) + (name,):
            try:
                icon = _theme_icon(key)
            except Exception:
                icon = None
            if isinstance(icon, QIcon) and not icon.isNull():
                return icon
    return _fallback_icon(name, size, chip=chip)


class NaviBtn(QPushButton):
    """`NaviBtn`: 36x36 checkable icon button, page name exposed as tooltip only."""

    def __init__(self, index: int, title: str, icon: QIcon, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.index = index
        self.setObjectName("NaviBtn")
        self.setToolTip(title)
        self.setText("")
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setFixedHeight(NAVI_BTN_HEIGHT)
        self.setFixedWidth(NAVI_BAR_WIDTH)
        self.setIconSize(QSize(NAVI_ICON_SIZE, NAVI_ICON_SIZE))
        self.setIcon(icon)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)


class NaviBar(QWidget):
    """`NaviBar`: fixed 36px vertical rail hosting mutually exclusive mode buttons."""

    item_clicked = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("NaviBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedWidth(NAVI_BAR_WIDTH)
        self.setMinimumWidth(NAVI_BAR_WIDTH)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._layout.addStretch(1)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: list[NaviBtn] = []

    # ------------------------------------------------------------------ API
    def add_item(self, title: str, icon: QIcon) -> int:
        """Append one rail item; mirrors ``NaviBar::AddItem`` insertion before the stretch."""
        index = len(self._buttons)
        btn = NaviBtn(index, title, icon, self)
        self._group.addButton(btn, index)
        self._layout.insertWidget(self._layout.count() - 1, btn)
        btn.clicked.connect(lambda _checked=False, i=index: self._on_btn_clicked(i))
        self._buttons.append(btn)
        return index

    def item(self, index: int) -> NaviBtn | None:
        if 0 <= index < len(self._buttons):
            return self._buttons[index]
        return None

    @property
    def buttons(self) -> list[NaviBtn]:
        return list(self._buttons)

    def count(self) -> int:
        return len(self._buttons)

    def current_index(self) -> int:
        for btn in self._buttons:
            if btn.isChecked():
                return btn.index
        return -1

    def set_current(self, index: int) -> None:
        """`NaviBar::SetCurItem`: check the button without re-emitting ``item_clicked``."""
        btn = self.item(index)
        if btn is None or btn.isChecked():
            return
        btn.setChecked(True)

    def _on_btn_clicked(self, index: int) -> None:
        self.item_clicked.emit(index)
