"""Python extension script editor for WS-Designer."""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QLabel, QPlainTextEdit, QVBoxLayout, QWidget

from ir_test_designer.core.project import ScriptSpec


class ScriptEditor(QWidget):
    """Simple monospace Python script editor bound to a ScriptSpec."""

    script_modified = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._script: ScriptSpec | None = None
        self._syncing = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        self.lbl_header = QLabel("未选择脚本", self)
        self.lbl_header.setStyleSheet("font-weight:700; color:#0f172a;")
        lay.addWidget(self.lbl_header)

        self.editor = QPlainTextEdit(self)
        font = QFont("Consolas", 10)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.editor.setFont(font)
        self.editor.setTabStopDistance(28)
        self.editor.textChanged.connect(self._on_text_changed)
        lay.addWidget(self.editor, 1)

    def set_script(self, script: ScriptSpec | None) -> None:
        self._script = script
        self._syncing = True
        if script is None:
            self.lbl_header.setText("未选择脚本")
            self.editor.setPlainText("")
            self.editor.setEnabled(False)
        else:
            self.lbl_header.setText(f"脚本: {script.name} ({script.path}) · 入口 {script.entry}()")
            self.editor.setPlainText(script.content)
            self.editor.setEnabled(True)
        self._syncing = False

    def _on_text_changed(self) -> None:
        if self._syncing or self._script is None:
            return
        self._script.content = self.editor.toPlainText()
        self.script_modified.emit()
