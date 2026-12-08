"""WS-1000 1:1 运行器对话框：调试指令（``CmdDebugDlg``）与关于（``AboutDlg``）。

两个对话框都按 ``tmp/ws1000-ui-blueprint.md`` §5.4 的 ``wsrunner_zh.qm`` 原文复刻：

* ``CmdDebugDlg``：``指令`` / ``指令名称`` / ``时间`` / ``（发送）`` / ``（接收）`` /
  ``发送`` / ``清除`` / ``导出`` / ``长度不合法。``；
* ``AboutDlg``：``上位机软件版本：`` / ``运行器版本：`` / ``软件开源声明``。

对话框只通过 ``session`` 的鸭子类型接口与硬件交互：没有真实传输通道（仿真模式，或
session 未提供 ``send_raw_command`` 一类的原始通道方法）时，发送指令仍会在日志中留下
一条明确的 ``[接收]`` 仿真/诊断回执，绝不因为没有硬件而抛异常。
"""
from __future__ import annotations

import csv
from pathlib import Path
import re
import time
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

__all__ = [
    "AboutDlg",
    "CmdDebugDlg",
    "DIRECTION_RECV",
    "DIRECTION_SEND",
    "LOG_HEADERS",
    "PROTOCOL_ITEMS",
]

#: 目标/协议下拉项（WS-1000 Runner 的 串口 / TCP / VISA 通道）。
PROTOCOL_ITEMS: tuple[str, ...] = ("串口", "TCP", "VISA")

#: 日志表 4 列（``Time`` / ``(send)/(recv)`` / ``Command Name`` / 内容）。
LOG_HEADERS: tuple[str, ...] = ("时间", "方向", "指令名称/目标", "内容")

DIRECTION_SEND = "[发送]"
DIRECTION_RECV = "[接收]"

#: 没有真实原始通道时使用的诊断文案（中文，且明确说明未下发硬件）。
SIMULATED_RECV_PREFIX = "仿真/诊断：未连接真实传输通道，指令未下发硬件"

#: session 上可能存在的原始通道方法名（鸭子类型，按优先级探测）。
_RAW_SEND_ATTRS: tuple[str, ...] = (
    "send_raw_command",
    "send_debug_command",
    "debug_send",
    "transact",
    "query",
)


class CmdDebugDlg(QDialog):
    """1:1 WS-1000 调试指令弹窗：发送指令并记录 ``[发送]`` / ``[接收]`` 日志。

    ``session`` 可以是 :class:`ir_test_runner.direct_hardware.DirectHardwareSession`，
    也可以是任何提供 ``send_raw_command(command)`` 的对象，或 ``None``（纯诊断）。
    """

    def __init__(self, session: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CmdDebugDlgClass")
        self.setWindowTitle("调试指令")
        self.resize(760, 460)
        self.session = session
        #: 已记录日志行 ``(时间, 方向, 指令名称/目标, 内容)``，与表格逐行镜像。
        self.log_rows: list[tuple[str, str, str, str]] = []
        self._build_ui()

    # -- construction ------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        target_row = QHBoxLayout()
        target_row.setSpacing(6)
        target_caption = QLabel("目标", self)
        target_caption.setObjectName("cmdTargetLabel")
        self.target_combo = QComboBox(self)
        self.target_combo.setObjectName("cmdTargetCombo")
        self.target_combo.addItems(list(PROTOCOL_ITEMS))
        self.target_combo.setMinimumWidth(110)
        self.name_edit = QLineEdit(self)
        self.name_edit.setObjectName("cmdNameEdit")
        self.name_edit.setPlaceholderText("指令名称（可选）")
        target_row.addWidget(target_caption)
        target_row.addWidget(self.target_combo)
        target_row.addWidget(self.name_edit, 1)
        root.addLayout(target_row)

        command_row = QHBoxLayout()
        command_row.setSpacing(6)
        self.command_edit = QLineEdit(self)
        self.command_edit.setObjectName("cmdCommandEdit")
        self.command_edit.setPlaceholderText("指令")
        self.command_edit.returnPressed.connect(self.send_command)
        self.hex_check = QCheckBox("HEX", self)
        self.hex_check.setObjectName("cmdHexCheck")
        self.hex_check.setToolTip("按十六进制发送（空格分隔的字节）")
        command_row.addWidget(QLabel("指令", self))
        command_row.addWidget(self.command_edit, 1)
        command_row.addWidget(self.hex_check)
        root.addLayout(command_row)

        button_row = QHBoxLayout()
        button_row.setSpacing(6)
        self.send_btn = QPushButton("发送", self)
        self.send_btn.setObjectName("cmdSendBtn")
        self.send_btn.clicked.connect(self.send_command)
        self.clear_btn = QPushButton("清除", self)
        self.clear_btn.setObjectName("cmdClearBtn")
        self.clear_btn.clicked.connect(self.clear_log)
        self.export_btn = QPushButton("导出", self)
        self.export_btn.setObjectName("cmdExportBtn")
        self.export_btn.clicked.connect(self._on_export_clicked)
        self.hint_label = QLabel("", self)
        self.hint_label.setObjectName("cmdHintLabel")
        button_row.addWidget(self.send_btn)
        button_row.addWidget(self.clear_btn)
        button_row.addWidget(self.export_btn)
        button_row.addWidget(self.hint_label, 1)
        root.addLayout(button_row)

        self.log_table = QTableWidget(0, len(LOG_HEADERS), self)
        self.log_table.setObjectName("cmdLogTable")
        self.log_table.setHorizontalHeaderLabels(list(LOG_HEADERS))
        self.log_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.log_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.log_table.setAlternatingRowColors(True)
        self.log_table.verticalHeader().setVisible(False)
        self.log_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.log_table, 1)

        self._sync_state()

    def _sync_state(self) -> None:
        """Reflect the session transport state in the hint line (never raises)."""
        session = self.session
        if session is None:
            self._set_hint("未绑定运行会话：发送仅记录诊断日志。")
            return
        if bool(getattr(session, "is_simulation", True)):
            self._set_hint("仿真模式：指令不会下发硬件，接收回执为诊断信息。")
            return
        if self._raw_sender() is None:
            self._set_hint("无原始传输通道：接收回执为诊断信息。")
            return
        self._set_hint("已连接真实传输通道。")

    def _set_hint(self, text: str) -> None:
        self.hint_label.setText(text)
        self.hint_label.setToolTip(text)

    # -- transport ---------------------------------------------------------
    def _raw_sender(self):
        """Return a callable raw-transport sender from ``session``, or ``None``."""
        session = self.session
        if session is None:
            return None
        for attr in _RAW_SEND_ATTRS:
            sender = getattr(session, attr, None)
            if callable(sender):
                return sender
        return None

    def _payload(self, text: str) -> str:
        """Normalise the command text; raise ``ValueError('长度不合法。')`` for bad HEX."""
        if not self.hex_check.isChecked():
            return text
        cleaned = re.sub(r"0[xX]|[\s,;:]", "", text)
        if not cleaned or len(cleaned) % 2 or not re.fullmatch(r"[0-9A-Fa-f]+", cleaned):
            raise ValueError("长度不合法。")
        return " ".join(cleaned[index : index + 2].upper() for index in range(0, len(cleaned), 2))

    def _transmit(self, payload: str, target: str) -> str:
        """Send ``payload`` and return the reply text (simulated diagnostic when absent)."""
        session = self.session
        sender = self._raw_sender()
        if session is None or bool(getattr(session, "is_simulation", True)) or sender is None:
            byte_len = len(payload.replace(" ", "").encode("utf-8"))
            return f"{SIMULATED_RECV_PREFIX}（{target}，{byte_len} 字节）。"
        try:
            result = sender(payload)
        except TypeError:
            try:
                result = sender(payload=payload)
            except Exception as exc:  # pragma: no cover - defensive only
                return f"错误：{exc}"
        except Exception as exc:  # a dead link must never crash the dialog
            return f"错误：{exc}"
        if result is None:
            return "（无返回数据）"
        return str(result)

    # -- logging -----------------------------------------------------------
    @staticmethod
    def _stamp() -> str:
        return time.strftime("%H:%M:%S")

    def _append_row(self, direction: str, label: str, content: str, *, stamp: str | None = None) -> None:
        row = (stamp or self._stamp(), direction, label, content)
        self.log_rows.append(row)
        index = self.log_table.rowCount()
        self.log_table.insertRow(index)
        for column, text in enumerate(row):
            item = QTableWidgetItem(str(text))
            if column == 0:
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.log_table.setItem(index, column, item)
        self.log_table.scrollToBottom()

    def _label_for(self, name: str, target: str) -> str:
        return f"{name} · {target}" if name else target

    def send_command(self) -> bool:
        """Send the command in the input box and record both log directions."""
        text = self.command_edit.text()
        if not text.strip():
            self._set_hint("请输入发送指令。")
            return False
        target = self.target_combo.currentText()
        try:
            payload = self._payload(text)
        except ValueError as exc:
            self._set_hint(str(exc))
            return False
        name = self.name_edit.text().strip() or payload[:32]
        label = self._label_for(name, target)
        self._append_row(DIRECTION_SEND, label, payload)
        reply = self._transmit(payload, target)
        self._append_row(DIRECTION_RECV, label, reply)
        self._set_hint("已记录发送/接收日志。")
        return True

    def clear_log(self) -> None:
        """Clear the log table (WS-1000 ``清除``)."""
        self.log_rows.clear()
        self.log_table.setRowCount(0)
        self._set_hint("日志已清除。")

    # -- export ------------------------------------------------------------
    def log_records(self) -> list[tuple[str, str, str, str]]:
        """Return the recorded log rows (used by export and tests)."""
        return list(self.log_rows)

    def export_log(self, path: Path | str) -> Path:
        """Write the log table to ``path`` (CSV when ``.csv``, otherwise TXT)."""
        target = Path(path)
        if target.parent and not target.parent.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
        rows = self.log_records()
        if target.suffix.lower() == ".csv":
            with target.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(list(LOG_HEADERS))
                writer.writerows(rows)
        else:
            lines = ["\t".join(LOG_HEADERS)]
            lines.extend("\t".join(cell for cell in row) for row in rows)
            target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._set_hint(f"导出成功。{target.name}")
        return target

    def _on_export_clicked(self) -> None:  # pragma: no cover - modal file dialog
        path, _selected = QFileDialog.getSaveFileName(
            self,
            "导出调试日志",
            str(Path.cwd() / "cmd_debug_log.csv"),
            "CSV (*.csv);;文本 (*.txt)",
        )
        if not path:
            return
        try:
            self.export_log(path)
        except Exception as exc:
            self._set_hint(f"保存文件失败。{exc}")


class AboutDlg(QDialog):
    """1:1 WS-1000 关于弹窗：上位机/运行器版本与开源声明。"""

    #: 开源声明正文（与 WS-1000 ``软件开源声明`` 位置一致）。
    OPEN_SOURCE_TEXT = (
        "本软件基于以下开源项目构建，遵循其各自的许可协议：\n"
        "  · Qt for Python (PySide6) — GNU LGPL v3\n"
        "  · silx — MIT License\n"
        "  · NumPy — BSD 3-Clause License\n"
        "  · matplotlib — PSF-based matplotlib License\n"
        "源代码与许可全文随安装包提供；如需要请向供应商索取。"
    )

    def __init__(self, project_name: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("AboutDlgClass")
        self.setWindowTitle("关于")
        self.resize(460, 320)
        self.project_name = project_name or ""
        self.host_version = _module_version("ir_test_designer")
        self.runner_version = _module_version("ir_test_runner")
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 12)
        root.setSpacing(8)

        self.title_label = QLabel(self.project_name or "IR 测试平台 · WS-1000 Runner", self)
        self.title_label.setObjectName("aboutTitleLabel")
        self.title_label.setStyleSheet("font-weight: 700; font-size: 12pt;")
        root.addWidget(self.title_label)

        self.host_version_label = QLabel(f"上位机软件版本：{self.host_version}", self)
        self.host_version_label.setObjectName("aboutHostVersionLabel")
        root.addWidget(self.host_version_label)

        self.runner_version_label = QLabel(f"运行器版本：{self.runner_version}", self)
        self.runner_version_label.setObjectName("aboutRunnerVersionLabel")
        root.addWidget(self.runner_version_label)

        statement_caption = QLabel("软件开源声明", self)
        statement_caption.setObjectName("aboutOpenSourceCaption")
        statement_caption.setStyleSheet("font-weight: 600;")
        root.addWidget(statement_caption)

        self.license_label = QPlainTextEdit(self)
        self.license_label.setObjectName("aboutOpenSourceText")
        self.license_label.setReadOnly(True)
        self.license_label.setPlainText(self.OPEN_SOURCE_TEXT)
        root.addWidget(self.license_label, 1)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.ok_btn = QPushButton("确定", self)
        self.ok_btn.setObjectName("aboutOkBtn")
        self.ok_btn.clicked.connect(self.accept)
        button_row.addWidget(self.ok_btn)
        root.addLayout(button_row)

    def license_text(self) -> str:
        """Return the open-source statement body (convenience for tests)."""
        return self.license_label.toPlainText()


def _module_version(module_name: str) -> str:
    """Read ``__version__`` from a package without importing its Qt GUI modules."""
    try:
        module = __import__(module_name)
    except Exception:  # pragma: no cover - defensive only
        return "0.0.0"
    return str(getattr(module, "__version__", "0.0.0"))
