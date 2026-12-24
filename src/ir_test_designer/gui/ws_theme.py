"""WS-1000 theme loader: original extracted QSS + real icon files.

The WS-1000 Designer/Runner applications ship their look inside Qt resource
bundles (``:/qss/*.qss`` and ``:/res/images/*.png``).  Those bundles were
extracted into :data:`ASSETS_DIR` so the PySide6 rewrite can reuse the very
same stylesheets instead of re-inventing them.

Only the stylesheet text and the referenced icons live here; no Qt resource
system is needed.  Every ``url(:/...)`` reference is rewritten to a real
forward-slash file path, and declarations whose asset is missing (the original
binaries referenced images that were never in the extracted bundles) are
dropped so Qt never logs missing-resource warnings.

Typical use::

    from ir_test_designer.gui.ws_theme import load_designer_qss, ws_icon

    window.setStyleSheet(load_designer_qss())
    action.setIcon(ws_icon("new.png"))
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from PySide6.QtGui import QIcon

__all__ = [
    "ASSETS_DIR",
    "ICONS_DIR",
    "QSS_DIR",
    "load_designer_qss",
    "load_runner_qss",
    "ws_icon",
    "list_available_icons",
]

#: Root of the bundled WS-1000 assets (``qss/`` + ``icons/``).
ASSETS_DIR: Path = Path(__file__).resolve().parent / "ws_assets"
QSS_DIR: Path = ASSETS_DIR / "qss"
ICONS_DIR: Path = ASSETS_DIR / "icons"

#: Icon roots searched, in priority order.
_ICON_ROOTS: tuple[str, ...] = ("designer", "runner", "shared")

#: ``url(:/res/images/x.png)`` / ``url(":/images/a/1.png")`` / ``url(:/x.png)``
_URL_RE = re.compile(
    r"""url\(\s*(?P<quote>['"]?)(?P<path>[^'")]+)(?P=quote)\s*\)""",
    re.IGNORECASE,
)

#: A single ``property: value;`` declaration that mentions ``url(...)``.
_URL_DECL_RE = re.compile(
    r"[^;{}]*url\([^)]*\)[^;{}]*;",
    re.IGNORECASE,
)

#: A rule whose body became empty after dropping broken declarations.
_EMPTY_RULE_RE = re.compile(r"[^{}]*\{\s*\}")

#: Resource prefixes used by the original WS-1000 QSS files.
_RESOURCE_PREFIXES: tuple[str, ...] = (
    ":/res/images/",
    ":/res/",
    ":/images/",
    ":/",
    "qrc:/res/images/",
    "qrc:/images/",
    "qrc:/",
)


# --------------------------------------------------------------------------- #
# Icon index
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=1)
def _icon_index() -> dict[str, Path]:
    """Map lower-case relative paths/basenames -> real file inside ASSETS_DIR."""
    index: dict[str, Path] = {}
    if not ICONS_DIR.is_dir():
        return index
    for path in sorted(ICONS_DIR.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(ICONS_DIR).as_posix()
        index.setdefault(rel.lower(), path)
        # First (priority-ordered) hit wins for bare basenames.
        index.setdefault(path.name.lower(), path)
    return index


def _resource_rel(path: str) -> str:
    """Strip any Qt resource prefix, keeping the in-bundle relative path."""
    cleaned = path.strip()
    lowered = cleaned.lower()
    for prefix in _RESOURCE_PREFIXES:
        if lowered.startswith(prefix.lower()):
            return cleaned[len(prefix) :].lstrip("/")
    return cleaned.lstrip("/")


def _find_asset(resource_path: str) -> Path | None:
    """Resolve a QSS resource path to a real file, or ``None`` when missing."""
    rel = _resource_rel(resource_path)
    if not rel:
        return None
    rel = rel.replace("\\", "/")
    index = _icon_index()
    lower = rel.lower()

    roots = ("",) + _ICON_ROOTS
    for root in roots:
        candidate = f"{root}/{lower}" if root else lower
        hit = index.get(candidate)
        if hit is not None:
            return hit
    # Fall back to a bare filename match (``:/res/images/popup/x.png`` -> x.png).
    return index.get(lower.rsplit("/", 1)[-1])


def _qss_url(path: Path) -> str:
    return 'url("{}")'.format(path.as_posix())


# --------------------------------------------------------------------------- #
# QSS post-processing
# --------------------------------------------------------------------------- #
def _resolve_qss_urls(qss: str) -> str:
    """Rewrite every ``url(:/...)`` in ``qss`` to a real local file path.

    Declarations whose referenced image is not present in :data:`ASSETS_DIR`
    are removed entirely (leaving ``border-image: url(:/missing.png);`` behind
    would make Qt complain about a missing resource on every repaint).
    """

    def _fix_declaration(match: re.Match[str]) -> str:
        declaration = match.group(0)
        broken = False

        def _fix_url(url_match: re.Match[str]) -> str:
            nonlocal broken
            asset = _find_asset(url_match.group("path"))
            if asset is None:
                broken = True
                return ""
            return _qss_url(asset)

        rewritten = _URL_RE.sub(_fix_url, declaration)
        return "" if broken else rewritten

    resolved_qss = _URL_DECL_RE.sub(_fix_declaration, qss)
    # Drop rules that only held a broken image declaration.
    return _EMPTY_RULE_RE.sub("", resolved_qss).strip() + "\n"


def _read_qss(*names: str) -> str:
    parts: list[str] = []
    for name in names:
        path = QSS_DIR / name
        if path.is_file():
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return _resolve_qss_urls("\n".join(parts))


# --------------------------------------------------------------------------- #
# Base (light) WS-1000 Designer look
# --------------------------------------------------------------------------- #
_DESIGNER_BASE_QSS = """
/* WS-1000 Designer light base palette (Qt Creator-like) */
QWidget {
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", sans-serif;
    font-size: 9pt;
    color: #333333;
    background-color: #f0f0f0;
}

QMainWindow, QDialog {
    background-color: #f0f0f0;
}

QMainWindow::separator {
    background-color: #dcdcdc;
    width: 3px;
    height: 3px;
}

QMenuBar {
    background-color: #f0f0f0;
    border-bottom: 1px solid #d6d6d6;
}

QMenuBar::item {
    padding: 4px 10px;
    background: transparent;
}

QMenuBar::item:selected {
    background-color: #ffffff;
}

QMenu {
    background-color: #ffffff;
    border: 1px solid #c8c8c8;
    padding: 3px;
}

QMenu::item {
    padding: 5px 26px 5px 24px;
}

QMenu::item:selected {
    background-color: #dbe6f6;
    color: #1f1f1f;
}

QMenu::item:disabled {
    color: #a0a0a0;
}

QToolBar {
    background-color: #f0f0f0;
    border: none;
    border-bottom: 1px solid #d6d6d6;
    spacing: 4px;
    padding: 3px 4px;
}

QToolBar::separator {
    background-color: #d6d6d6;
    width: 1px;
    margin: 4px 6px;
}

QToolButton {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 2px;
    padding: 3px;
}

QToolButton:hover {
    background-color: #ffffff;
    border: 1px solid #c8c8c8;
}

QToolButton:pressed, QToolButton:checked {
    background-color: #e2e2e2;
    border: 1px solid #b4b4b4;
}

QDockWidget {
    titlebar-close-icon: none;
    titlebar-normal-icon: none;
    color: #333333;
}

QDockWidget::title {
    background-color: #e8e8e8;
    border-bottom: 1px solid #d6d6d6;
    padding: 5px 8px;
    font-weight: 600;
}

QTabWidget::pane {
    border: 1px solid #c8c8c8;
    background-color: #ffffff;
    top: -1px;
}

QTabBar::tab {
    background-color: #ececec;
    border: 1px solid #c8c8c8;
    border-bottom: none;
    padding: 5px 12px;
    margin-right: 1px;
}

QTabBar::tab:selected {
    background-color: #ffffff;
    color: #1f1f1f;
}

QTabBar::tab:hover:!selected {
    background-color: #f5f5f5;
}

QTreeWidget, QTreeView, QListWidget, QListView, QTableWidget, QTableView {
    background-color: #ffffff;
    border: 1px solid #c8c8c8;
    alternate-background-color: #f7f7f7;
    selection-background-color: #dbe6f6;
    selection-color: #1f1f1f;
}

QTreeView::item, QListView::item {
    min-height: 22px;
}

QHeaderView::section {
    background-color: #ececec;
    border: 1px solid #d6d6d6;
    border-left: none;
    padding: 4px 6px;
    font-weight: 600;
}

QPlainTextEdit, QTextEdit, QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background-color: #ffffff;
    border: 1px solid #b4b4b4;
    border-radius: 2px;
    padding: 2px 4px;
    selection-background-color: #cfe0f7;
    selection-color: #1f1f1f;
}

QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus,
QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
    border: 1px solid #6877d4;
}

QPushButton {
    background-color: #ffffff;
    border: 1px solid #b4b4b4;
    border-radius: 3px;
    padding: 4px 12px;
    min-height: 18px;
}

QPushButton:hover {
    background-color: #f5f7fb;
    border-color: #6877d4;
}

QPushButton:pressed {
    background-color: #e6ebf8;
}

QPushButton:disabled {
    color: #a0a0a0;
    background-color: #f2f2f2;
    border-color: #d6d6d6;
}

QGroupBox {
    border: 1px solid #d6d6d6;
    border-radius: 3px;
    margin-top: 8px;
    padding-top: 6px;
}

QGroupBox::title {
    subcontrol-origin: margin;
    left: 8px;
    padding: 0 3px;
}

QScrollBar:vertical {
    background: #f0f0f0;
    width: 12px;
    margin: 0px;
}

QScrollBar::handle:vertical {
    background: #c4c4c4;
    border-radius: 4px;
    min-height: 24px;
    margin: 2px;
}

QScrollBar::handle:vertical:hover {
    background: #a8a8a8;
}

QScrollBar:horizontal {
    background: #f0f0f0;
    height: 12px;
    margin: 0px;
}

QScrollBar::handle:horizontal {
    background: #c4c4c4;
    border-radius: 4px;
    min-width: 24px;
    margin: 2px;
}

QScrollBar::handle:horizontal:hover {
    background: #a8a8a8;
}

QScrollBar::add-line, QScrollBar::sub-line {
    width: 0px;
    height: 0px;
    background: transparent;
}

QScrollBar::add-page, QScrollBar::sub-page {
    background: transparent;
}

QStatusBar {
    background-color: #f0f0f0;
    border-top: 1px solid #d6d6d6;
}

QStatusBar::item {
    border: none;
}

QSplitter::handle {
    background-color: #dcdcdc;
}

QSplitter::handle:hover {
    background-color: #b4b4b4;
}

QToolTip {
    background-color: #ffffdc;
    color: #1f1f1f;
    border: 1px solid #c8c8c8;
    padding: 4px;
}
"""


# --------------------------------------------------------------------------- #
# designer.dll chrome polish (§2.2–§2.6)
# --------------------------------------------------------------------------- #
#: Applied *after* the original ``UcsDesigner.qss`` so the pane chrome built by the
#: PySide6 rewrite (``StyledBar`` / ``QActionToolBar`` / 控件箱 / 属性编辑器) renders
#: exactly like the designer.dll panes.  No ``url(:/...)`` here on purpose: every
#: rule below is a pure colour/metric rule, so applying it can never log a
#: missing-resource warning.
_DESIGNER_CHROME_QSS = """
/* WS-1000 StyledBar: 24px pane header (控件箱 / 属性编辑器 / 对齐工具条) */
#StyledBar {
    background-color: #ffffff;
    border: none;
    border-bottom: 1px solid #d6d6d6;
}

QLabel#StyledBar {
    background: transparent;
    border: none;
    color: #1f1f1f;
    font-weight: 700;
    padding: 0px;
}

/* WS-1000 QActionToolBar: flat 24x24 icon strip (撤销/重做 + 11 对齐) */
#QActionToolBar {
    background: transparent;
    border: none;
}

#QActionToolBar QToolButton {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 2px;
    padding: 1px;
}

#QActionToolBar QToolButton:hover {
    background-color: #ffffff;
    border: 1px solid #c8c8c8;
}

#QActionToolBar QToolButton:pressed, #QActionToolBar QToolButton:checked {
    background-color: #e2e2e2;
    border: 1px solid #b4b4b4;
}

#QActionToolBar QToolButton:disabled {
    background: transparent;
    border: 1px solid transparent;
}

/* 控件箱 WidgetBoxTreeWidget: 扁平 24x24 条目 + 交替行底色（§2.2） */
#WidgetBoxTreeWidget {
    background-color: #ffffff;
    border: none;
    alternate-background-color: #f7f7f7;
    selection-background-color: #dbe6f6;
    selection-color: #1f1f1f;
}

#WidgetBoxTreeWidget::item {
    min-height: 22px;
    padding: 1px 2px;
}

#WidgetBoxTreeWidget::item:hover {
    background-color: #f0f4fb;
}

/* 属性编辑器 QPropertyView（§2.6） */
#QPropertyView {
    background-color: #f0f0f0;
    border: none;
}

#QPropertyView QTreeWidget {
    background-color: #ffffff;
    alternate-background-color: #f7f7f7;
}

/* 画布页签 TabBarEx（§2.3） */
#TabBarEx::pane {
    border: 1px solid #c8c8c8;
    background-color: #ffffff;
    top: -1px;
}

#TabBarEx QTabBar::tab {
    background-color: #ececec;
    border: 1px solid #c8c8c8;
    border-bottom: none;
    padding: 5px 12px;
    margin-right: 1px;
}

#TabBarEx QTabBar::tab:selected {
    background-color: #ffffff;
    color: #1f1f1f;
}

/* MiniSplitter / 分割条（§2.1） */
QSplitter::handle {
    background-color: #dcdcdc;
}

QSplitter::handle:hover {
    background-color: #b4b4b4;
}

QSplitter::handle:horizontal {
    width: 3px;
}

QSplitter::handle:vertical {
    height: 3px;
}

#MiniSplitter::handle {
    background-color: #dcdcdc;
}

/* NaviBar（§1.5）: 36px 深灰导航栏，片段与 UcsDesigner.qss 一致 */
NaviBar {
    background-color: #404142;
}
"""


# --------------------------------------------------------------------------- #
# Runner shell polish (light & dark)
# --------------------------------------------------------------------------- #
#: Theme-independent runner base metrics: a padded button content box (WS-1000
#: controls never collapse to their bare glyph width) while the 30×30 title-bar
#: buttons keep a zero padding so their 16 px icons stay centred.
_RUNNER_BUTTON_BASE_QSS = """
QPushButton {
    padding: 4px 10px;
}

#minBtn, #maxBtn, #closeBtn, #moreBtn {
    padding: 0px;
}
"""

#: Crisp ``#titleBar`` / ``#tabBar`` / ``#contentFrame`` rules appended after the
#: extracted runner sheets so the shell renders deterministically (Qt's own
#: defaults leak through otherwise).  Again no ``url(:/...)`` references.
_RUNNER_SHELL_LIGHT_QSS = """
/* WS-1000 Runner shell (light request): crisp light chrome + #FFFFFF content frame */
#UcsRunnerClass, #contentWidget {
    background-color: #F3F4F6;
}

#centralWidget {
    background-color: #F3F4F6;
    border: 1px solid #C7C8D0;
}

#titleBar {
    background-color: #FFFFFF;
    border: none;
    border-bottom: 1px solid #E1E2E8;
}

#titleBar QLabel {
    color: #333333;
}

#titleLabel {
    font-weight: 600;
}

#statusLabel, #stationLabel, #serialCaptionLabel {
    color: #4B5563;
}

#connectWidget {
    background-color: #EEF0F5;
    border-bottom: 1px solid #D9DAE1;
}

#connectDivider {
    background-color: #CBD5E1;
    border: none;
}

#pixelInvertCheck {
    color: #334155;
    spacing: 5px;
}

#icoLabel {
    color: #6877D4;
    font-weight: 700;
}

#tabWidget, #tabBar {
    background-color: #F3F4F6;
    border: none;
}

#tabBar > QPushButton {
    color: #6B6C74;
    border: none;
    border-radius: 0px;
    background: transparent;
    padding: 6px 18px;
    border-bottom: 2px solid transparent;
}

#tabBar > QPushButton:hover {
    color: #3F404B;
    background-color: qlineargradient(x1:0, y1:1, x2:0, y2:0, stop:0 rgba(104, 119, 212, 0.12), stop:1 rgba(104, 119, 212, 0));
    border-bottom: 2px solid #6877D4;
}

#tabBar > QPushButton:checked {
    color: #3F404B;
    background: #FFFFFF;
    border-bottom: 2px solid #6877D4;
}

#tabBar > QPushButton:unchecked {
    border-bottom: 1px solid #D9DAE1;
}

#contentFrame {
    background-color: #FFFFFF;
    border: 1px solid #D9DAE1;
}

#pageScroll {
    background-color: #F3F4F6;
    border: none;
}

#stopBtn {
    color: #3F404B;
    background: #FFFFFF;
    border: 1px solid #6877D4;
    border-radius: 3px;
    padding: 4px 16px;
}

#stopBtn:hover {
    background: #EDEEF6;
}

#stopBtn:disabled {
    color: #B4B5BD;
    border-color: #D9DAE1;
    background: #F7F7F9;
}

#switchStationBtn, #stationConfigBtn, #closeSerialBtn, #fitPageBtn {
    color: #3F404B;
    background: #FFFFFF;
    border: 1px solid #C7C8D0;
    border-radius: 4px;
    padding: 3px 10px;
}

#switchStationBtn:hover, #stationConfigBtn:hover, #closeSerialBtn:hover, #fitPageBtn:hover {
    border-color: #6877D4;
    color: #4F46E5;
    background: #F5F7FF;
}

#stationConfigBtn:disabled, #closeSerialBtn:disabled, #fitPageBtn:disabled {
    color: #9CA3AF;
    border-color: #E5E7EB;
    background: #F9FAFB;
}

#detectorPortCombo {
    color: #0F172A;
    background: #FFFFFF;
    border: 1px solid #C7C8D0;
    border-radius: 4px;
    padding: 2px 6px;
}

#detectorPortCombo:focus {
    border-color: #6877D4;
}

#detectorPortCombo QAbstractItemView {
    color: #0F172A;
    background: #FFFFFF;
    selection-background-color: #DBEAFE;
    selection-color: #0F172A;
}

#contentFrame QLineEdit,
#contentFrame QSpinBox,
#contentFrame QDoubleSpinBox,
#contentFrame QComboBox,
#contentFrame QPlainTextEdit {
    color: #0F172A;
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 4px;
    padding: 2px 6px;
    selection-background-color: #DBEAFE;
    selection-color: #0F172A;
}

#contentFrame QLineEdit:focus,
#contentFrame QSpinBox:focus,
#contentFrame QDoubleSpinBox:focus,
#contentFrame QComboBox:focus,
#contentFrame QPlainTextEdit:focus {
    border-color: #6877D4;
}

#contentFrame QLineEdit:disabled,
#contentFrame QSpinBox:disabled,
#contentFrame QDoubleSpinBox:disabled,
#contentFrame QComboBox:disabled {
    color: #94A3B8;
    background-color: #F1F5F9;
    border-color: #E2E8F0;
}

#contentFrame QComboBox QAbstractItemView {
    color: #0F172A;
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    selection-background-color: #DBEAFE;
    selection-color: #0F172A;
}

#contentFrame QTreeWidget::branch:closed:has-children,
#contentFrame QTreeWidget::branch:open:has-children { image: none; }

#contentFrame QTreeWidget,
#contentFrame QTableWidget {
    color: #0F172A;
    background-color: #FFFFFF;
    alternate-background-color: #F8FAFC;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    gridline-color: #E2E8F0;
    selection-background-color: #DBEAFE;
    selection-color: #0F172A;
}

#contentFrame QTreeWidget::item,
#contentFrame QTableWidget::item { color: #0F172A; }
#contentFrame QTableWidget QHeaderView { background: #F1F5F9; }
#contentFrame QTreeWidget::item:hover,
#contentFrame QTreeWidget::branch:hover { background: #EFF6FF; }
#contentFrame QTableWidget::item:selected,
#contentFrame QTreeWidget::item:selected,
#contentFrame QTreeWidget::branch:selected { background: #DBEAFE; color: #0F172A; }

#contentFrame QHeaderView::section,
#contentFrame QTableCornerButton::section {
    color: #475569;
    background-color: #F1F5F9;
    border: none;
    border-right: 1px solid #E2E8F0;
    border-bottom: 1px solid #CBD5E1;
    padding: 4px 6px;
    font-weight: 600;
}

#contentFrame QCheckBox,
#contentFrame QRadioButton {
    color: #1E293B;
    spacing: 6px;
}

#contentFrame QSpinBox,
#contentFrame QDoubleSpinBox {
    font-weight: 600;
}

#contentFrame QLabel {
    color: #334155;
}

#contentFrame QGroupBox {
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    margin-top: 8px;
    padding-top: 8px;
    font-weight: 600;
    background-color: #F8FAFC;
    color: #334155;
}

#contentFrame QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: #334155;
}

#contentFrame QPushButton[wsVariant="default"] {
    background-color: #F1F5F9;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    padding: 4px 14px;
    font-weight: 600;
}

#contentFrame QPushButton[wsVariant="default"]:hover {
    background-color: #E2E8F0;
}

#contentFrame QPushButton[wsVariant="default"]:pressed {
    background-color: #CBD5E1;
}

#contentFrame QPushButton[wsVariant="default"]:disabled {
    background-color: #E2E8F0;
    color: #94A3B8;
    border-color: #CBD5E1;
}

#kpiCard {
    background-color: #F8FAFC;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
}

#kpiTitle {
    color: #64748B;
    font-size: 9pt;
    border: none;
    background: transparent;
}

#kpiValue {
    color: #0F172A;
    font-size: 12pt;
    font-weight: 700;
    border: none;
    background: transparent;
}

#stepGuideBanner {
    background-color: #EFF6FF;
    color: #1E3A8A;
    border: 1px solid #BFDBFE;
    border-radius: 4px;
    padding: 2px 10px;
    font-weight: 600;
}

#minBtn, #maxBtn, #closeBtn, #moreBtn {
    color: #6B6C74;
}

#minBtn:hover, #maxBtn:hover, #moreBtn:hover {
    color: #3F404B;
    background: #EDEEF6;
}

#closeBtn:hover {
    color: #FFFFFF;
    background: #E81123;
}
"""

_RUNNER_SHELL_DARK_QSS = """
/* WS-1000 Runner shell (dark request): fully dark chrome + #212228 content frame */
#UcsRunnerClass, #contentWidget, #tabWidget, #tabBar, #pageScroll {
    background-color: #252630;
}

#centralWidget {
    background-color: #252630;
    border: 1px solid #3F404B;
}

#titleBar {
    background-color: #1B1C22;
    border: none;
    border-bottom: 1px solid #15161C;
}

#titleBar QLabel {
    color: #D0D0D1;
}

#titleLabel {
    font-weight: 600;
}

#statusLabel, #stationLabel, #serialCaptionLabel {
    color: #ABACAE;
}

#connectWidget {
    background-color: #21222A;
    border-bottom: 1px solid #15161C;
}

#connectDivider {
    background-color: #3F404B;
    border: none;
}

#pixelInvertCheck {
    color: #D0D0D1;
    spacing: 5px;
}

#icoLabel {
    color: #6877D4;
    font-weight: 700;
}

#tabWidget, #tabBar {
    border: none;
}

#tabBar > QPushButton {
    color: #ABACAE;
    border: none;
    border-radius: 0px;
    background: transparent;
    padding: 6px 18px;
    border-bottom: 2px solid transparent;
}

#tabBar > QPushButton:hover {
    color: #FFFFFF;
    background-color: qlineargradient(x1:0, y1:1, x2:0, y2:0, stop:0 rgba(104, 119, 212, 0.2), stop:1 rgba(104, 119, 212, 0));
    border-bottom: 2px solid #6877D4;
}

#tabBar > QPushButton:checked {
    color: #FFFFFF;
    background: #3F404B;
    border-bottom: 2px solid #6877D4;
}

#tabBar > QPushButton:unchecked {
    border-bottom: 1px solid #101116;
}

#contentFrame {
    background-color: #212228;
    border: 1px solid #15161C;
}

#pageScroll {
    border: none;
}

#stopBtn {
    color: #D0D0D1;
    background: #3F404B;
    border: 1px solid #6877D4;
    border-radius: 3px;
    padding: 4px 16px;
}

#stopBtn:hover {
    background: #4A4B58;
}

#stopBtn:disabled {
    color: #6E6F76;
    border-color: #3F404B;
    background: #2B2C35;
}

#switchStationBtn, #stationConfigBtn, #closeSerialBtn, #fitPageBtn {
    color: #D0D0D1;
    background: #2B2C35;
    border: 1px solid #55565F;
    border-radius: 4px;
    padding: 3px 10px;
}

#switchStationBtn:hover, #stationConfigBtn:hover, #closeSerialBtn:hover, #fitPageBtn:hover {
    border-color: #6877D4;
    color: #FFFFFF;
    background: #3F404B;
}

#stationConfigBtn:disabled, #closeSerialBtn:disabled, #fitPageBtn:disabled {
    color: #6E6F76;
    border-color: #3F404B;
    background: #252630;
}

#detectorPortCombo {
    color: #E5E7EB;
    background: #2B2C35;
    border: 1px solid #55565F;
    border-radius: 4px;
    padding: 2px 6px;
}

#detectorPortCombo:focus {
    border-color: #6877D4;
}

#detectorPortCombo QAbstractItemView {
    color: #E5E7EB;
    background: #2B2C35;
    selection-background-color: #3B4CCA;
    selection-color: #FFFFFF;
}

#contentFrame QLineEdit,
#contentFrame QSpinBox,
#contentFrame QDoubleSpinBox,
#contentFrame QComboBox,
#contentFrame QPlainTextEdit {
    color: #E5E7EB;
    background-color: #2B2C35;
    border: 1px solid #4B5563;
    border-radius: 4px;
    padding: 2px 6px;
    selection-background-color: #3B4CCA;
    selection-color: #FFFFFF;
}

#contentFrame QLineEdit:focus,
#contentFrame QSpinBox:focus,
#contentFrame QDoubleSpinBox:focus,
#contentFrame QComboBox:focus,
#contentFrame QPlainTextEdit:focus {
    border-color: #6877D4;
}

#contentFrame QLineEdit:disabled,
#contentFrame QSpinBox:disabled,
#contentFrame QDoubleSpinBox:disabled,
#contentFrame QComboBox:disabled {
    color: #6E6F76;
    background-color: #1F2028;
    border-color: #374151;
}

#contentFrame QComboBox QAbstractItemView {
    color: #E5E7EB;
    background-color: #2B2C35;
    border: 1px solid #4B5563;
    selection-background-color: #3B4CCA;
    selection-color: #FFFFFF;
}

#contentFrame QTreeWidget::branch:closed:has-children,
#contentFrame QTreeWidget::branch:open:has-children { image: none; }

#contentFrame QTreeWidget,
#contentFrame QTableWidget {
    color: #E5E7EB;
    background-color: #252630;
    alternate-background-color: #2B2C35;
    border: 1px solid #4B5563;
    border-radius: 6px;
    gridline-color: #374151;
    selection-background-color: #3B4CCA;
    selection-color: #FFFFFF;
}

#contentFrame QTreeWidget::item,
#contentFrame QTableWidget::item { color: #E5E7EB; }
#contentFrame QTableWidget QHeaderView { background: #1F2028; }
#contentFrame QTreeWidget::item:hover,
#contentFrame QTreeWidget::branch:hover { background: #374151; }
#contentFrame QTableWidget::item:selected,
#contentFrame QTreeWidget::item:selected,
#contentFrame QTreeWidget::branch:selected { background: #3B4CCA; color: #FFFFFF; }

#contentFrame QHeaderView::section,
#contentFrame QTableCornerButton::section {
    color: #CBD5E1;
    background-color: #1F2028;
    border: none;
    border-right: 1px solid #374151;
    border-bottom: 1px solid #4B5563;
    padding: 4px 6px;
    font-weight: 600;
}

#contentFrame QCheckBox,
#contentFrame QRadioButton {
    color: #E5E7EB;
    spacing: 6px;
}

#contentFrame QSpinBox,
#contentFrame QDoubleSpinBox {
    font-weight: 600;
}

#contentFrame QLabel {
    color: #CBD5E1;
}

#contentFrame QGroupBox {
    border: 1px solid #4B5563;
    border-radius: 6px;
    margin-top: 8px;
    padding-top: 8px;
    font-weight: 600;
    background-color: #252630;
    color: #E5E7EB;
}

#contentFrame QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: #E5E7EB;
}

#contentFrame QPushButton[wsVariant="default"] {
    background-color: #323442;
    color: #E5E7EB;
    border: 1px solid #55565F;
    border-radius: 6px;
    padding: 4px 14px;
    font-weight: 600;
}

#contentFrame QPushButton[wsVariant="default"]:hover {
    background-color: #3F4254;
    border-color: #6877D4;
}

#contentFrame QPushButton[wsVariant="default"]:pressed {
    background-color: #2A2C38;
}

#contentFrame QPushButton[wsVariant="default"]:disabled {
    background-color: #252630;
    color: #6E6F76;
    border-color: #3F404B;
}

#kpiCard {
    background-color: #2B2C35;
    border: 1px solid #4B5563;
    border-radius: 6px;
}

#kpiTitle {
    color: #9CA3AF;
    font-size: 9pt;
    border: none;
    background: transparent;
}

#kpiValue {
    color: #F3F4F6;
    font-size: 12pt;
    font-weight: 700;
    border: none;
    background: transparent;
}

#stepGuideBanner {
    background-color: #1E293B;
    color: #93C5FD;
    border: 1px solid #334155;
    border-radius: 4px;
    padding: 2px 10px;
    font-weight: 600;
}

#minBtn, #maxBtn, #closeBtn, #moreBtn {
    color: #ABACAE;
}

#minBtn:hover, #maxBtn:hover, #moreBtn:hover {
    color: #D0D0D1;
    background: #3F404B;
}

#closeBtn:hover {
    color: #FFFFFF;
    background: #C4123B;
}
"""


# --------------------------------------------------------------------------- #
# Public loaders
# --------------------------------------------------------------------------- #
def load_designer_qss() -> str:
    """Return the WS-1000 Designer stylesheet (light base + original QSS + chrome)."""
    return "\n".join(
        part
        for part in (
            _DESIGNER_BASE_QSS,
            _read_qss("UcsDesigner.qss"),
            _read_qss("OpenSolutionDlg.qss"),
            _DESIGNER_CHROME_QSS,
        )
        if part.strip()
    )


def load_runner_qss(dark: bool = False) -> str:
    """Return the WS-1000 Runner stylesheet (``Common`` + ``UcsRunner``[+Dark])."""
    names = ("Common.qss", "UcsRunner.qss")
    if dark:
        names = names + ("UcsRunnerDark.qss",)
    shell = _RUNNER_SHELL_DARK_QSS if dark else _RUNNER_SHELL_LIGHT_QSS
    return "\n".join(
        part for part in (_read_qss(*names), _RUNNER_BUTTON_BASE_QSS, shell) if part.strip()
    )


def ws_icon(name: str) -> QIcon:
    """Return the bundled WS-1000 icon called ``name`` (empty ``QIcon`` if absent).

    ``name`` may be a bare filename (``"new.png"``), a bare stem
    (``"new"`` with the search appended), or a path relative to an icon root
    such as ``"runner/popup/select_icon_down_def.png"``.
    """
    if not name:
        return QIcon()
    if isinstance(name, Path):  # defensive: accept Path-like callers
        name = str(name)
    cleaned = str(name).strip().replace("\\", "/").lstrip("/")
    if not cleaned:
        return QIcon()

    candidates = [cleaned]
    if not Path(cleaned).suffix:
        candidates += [f"{cleaned}.png", f"{cleaned}.ico"]

    for candidate in candidates:
        for root in _ICON_ROOTS:
            path = ICONS_DIR / root / candidate
            if path.is_file():
                icon = QIcon(str(path))
                if not icon.isNull():
                    return icon
        direct = ICONS_DIR / candidate
        if direct.is_file():
            icon = QIcon(str(direct))
            if not icon.isNull():
                return icon

    # Last resort: basename / suffix search across all icon roots.
    index = _icon_index()
    base = cleaned.rsplit("/", 1)[-1]
    for key in (cleaned.lower(), base.lower()):
        hit = index.get(key)
        if hit is not None:
            icon = QIcon(str(hit))
            if not icon.isNull():
                return icon
    return QIcon()


def list_available_icons() -> list[str]:
    """Return every bundled icon as a sorted ``root/relative`` posix path."""
    if not ICONS_DIR.is_dir():
        return []
    names = [
        path.relative_to(ICONS_DIR).as_posix()
        for path in ICONS_DIR.rglob("*")
        if path.is_file()
    ]
    return sorted(names)
