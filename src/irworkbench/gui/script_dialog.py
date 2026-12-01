"""Standalone Python script editor dialog with live test-run support."""

from __future__ import annotations

from typing import Callable

from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from ..steps import PythonScriptStep, StepContext

TEMPLATE_CURVE = (
    "# 曲线输出示例：生成 10 点并推入 silx Plot1D\n"
    "x = np.linspace(1, 10, 10)\n"
    "for i, val in enumerate(x, start=1):\n"
    "    emit_metric('CustomCurve', float(np.sin(val / 2.0) * 100 + 200), ordinal=i)\n"
    "print('已推送 10 个点到 Plot1D')\n"
)

TEMPLATE_VARS = (
    "# 接力变量示例：读取/写入共享上下文 vars\n"
    "vars['Gpol0'] = 2.62\n"
    "vars['Gpol1'] = 2.88\n"
    "vars['Tint1'] = 37.0\n"
    "print('已更新接力变量:', vars)\n"
)

TEMPLATE_HIST = (
    "# 历史统计示例：对已采 history 做 NumPy 统计\n"
    "if history:\n"
    "    means = np.array([r.get('mean_dn', 0.0) for r in history], dtype=float)\n"
    "    print(f'共 {len(means)} 组, 平均={means.mean():.2f}, 标准差={means.std():.2f}')\n"
    "else:\n"
    "    print('当前 history 为空，可先运行一次回放/采集')\n"
)


class ScriptEditorDialog(QDialog):
    """Resizable Python script editor with quick templates and instant run."""

    def __init__(
        self,
        initial_code: str = "",
        *,
        shared_vars: dict | None = None,
        shared_history: list | None = None,
        on_point: Callable[[dict], None] | None = None,
        on_log: Callable[[str], None] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Python 测试脚本编辑器")
        self.resize(780, 560)
        self._vars = shared_vars if shared_vars is not None else {}
        self._history = shared_history if shared_history is not None else []
        self._on_point = on_point or (lambda _r: None)
        self._on_log = on_log or (lambda _m: None)

        lay = QVBoxLayout(self)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("快捷模板:"))
        for label, tpl in (
            ("插入曲线模板", TEMPLATE_CURVE),
            ("插入接力变量模板", TEMPLATE_VARS),
            ("插入历史统计模板", TEMPLATE_HIST),
        ):
            btn = QPushButton(label)
            btn.clicked.connect(lambda _=False, t=tpl: self.editor.setPlainText(t))
            bar.addWidget(btn)
        bar.addStretch(1)
        self.btn_run = QPushButton("▶ 立即试跑")
        self.btn_run.setStyleSheet("background:#16a34a; color:#fff; font-weight:700; padding:5px 12px;")
        self.btn_run.clicked.connect(self.run_script)
        bar.addWidget(self.btn_run)
        lay.addLayout(bar)

        self.editor = QPlainTextEdit(initial_code or TEMPLATE_CURVE)
        font = QFont("Consolas", 10)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.editor.setFont(font)
        lay.addWidget(self.editor, 3)

        lay.addWidget(QLabel("试跑输出:"))
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setFont(font)
        self.output.setMaximumHeight(140)
        lay.addWidget(self.output, 1)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_save = QPushButton("保存脚本")
        btn_save.setStyleSheet("background:#0369a1; color:#fff; font-weight:700; padding:5px 14px;")
        btn_cancel.clicked.connect(self.reject)
        btn_save.clicked.connect(self.accept)
        bottom.addWidget(btn_cancel)
        bottom.addWidget(btn_save)
        lay.addLayout(bottom)

    def code(self) -> str:
        return self.editor.toPlainText()

    def run_script(self) -> bool:
        self.output.clear()
        logs: list[str] = []

        def _log(msg: str) -> None:
            logs.append(msg)
            self._on_log(msg)

        ctx = StepContext(
            vars=self._vars,
            history=self._history,
            on_point=self._on_point,
            on_log=_log,
        )
        try:
            res = PythonScriptStep().run(ctx, {"code": self.code()})
            stdout = res.get("stdout") or "(无控制台输出)"
            self.output.setPlainText(f"[OK]\n{stdout}")
            return True
        except Exception as exc:
            self.output.setPlainText(f"[ERROR] {exc}")
            return False
