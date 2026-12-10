"""Offscreen regression: closing the runner window during a blocking device call.

A close requested while the flow worker is still inside a device operation used to
``session.close()`` concurrently (releasing SDK/serial handles under the live call) and
then destroy the still-running ``QThread`` — Windows aborts the process with
``0xC0000409`` (``QThread: Destroyed while thread is still running``).

The contract now: the close is **deferred** (event ignored, window stays open, close button
disabled), and the session is closed exactly once *after* the worker has exited and the
thread has been joined.  Ordering asserted below: device enter → device exit → session close.
"""
from __future__ import annotations

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from ir_test_designer.core.project import (
    FlowNodeSpec,
    FlowSpec,
    PageSpec,
    ProjectSpec,
    ResourceSpec,
    WidgetSpec,
)
from ir_test_runner.engine import RunnerState
from ir_test_runner.ws_runner_window import WsRunnerWindow


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _wait_until(predicate, *, timeout_s: float = 10.0, message: str) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(message)


def _blocking_device_project() -> ProjectSpec:
    return ProjectSpec(
        project_id="proj_close_during_cancel",
        name="关窗/取消并发回归",
        pages=[PageSpec(id="page_close", title="关窗", widgets=[])],
        resources=[ResourceSpec(id="res_fx3", name="FX3", kind="camera", role="capture_source")],
        flows=[
            FlowSpec(
                id="flow_block",
                name="阻塞设备调用",
                nodes=[
                    FlowNodeSpec(
                        id="n_block_acquire",
                        module_id="capture.acquire_batch",
                        name="阻塞采集（模拟卡住的 SDK 调用）",
                        params={"resource_id": "res_fx3", "frames": 10},
                    )
                ],
            )
        ],
    )


def test_close_during_blocking_device_call_is_deferred_until_worker_exits() -> None:
    app = _app()
    window = WsRunnerWindow(_blocking_device_project(), simulation=True)
    entered = threading.Event()
    release = threading.Event()
    order: list[str] = []
    original_handlers = window.session.handlers

    def blocking_handler(ctx, params):  # noqa: ANN001 - engine handler signature
        order.append("device_enter")
        entered.set()
        # Deliberately ignores ctx.is_stopped(): a real SDK/serial call can block past the
        # cancel request, which is exactly the window in which closing was unsafe.
        release.wait(15.0)
        order.append("device_exit")
        return {"batch_ref": "fake_batch", "frames": 10, "mean_dn": 1.0}

    def handlers():
        table = original_handlers()
        table["capture.acquire_batch"] = blocking_handler
        return table

    real_close = window.session.close

    def tracking_close():
        order.append("session_close")
        real_close()

    window.session.handlers = handlers
    window.session.close = tracking_close
    try:
        window.show()
        app.processEvents()
        window.run_flow("flow_block")
        _wait_until(entered.is_set, message="设备调用未进入阻塞")

        started = time.monotonic()
        window.close()  # must return at once: no 5 s synchronous wait_for_idle freeze
        elapsed = time.monotonic() - started
        assert elapsed < 1.0, f"closeEvent 同步阻塞了 {elapsed:.1f}s"
        assert order == ["device_enter"], "worker 仍在设备调用内就关闭了会话"
        assert window._close_requested is True
        assert window._thread is not None and window._thread.isRunning()
        assert window.isVisible(), "未收尾时窗口必须保持打开（event.ignore）"
        assert window.close_btn.isEnabled() is False
        assert "正在停止" in window.status_label.toolTip()

        # Releasing the device call lets the engine finish; teardown must happen only now.
        release.set()
        _wait_until(
            lambda: window._session_closed and not window.isVisible(),
            message="worker 退出后未完成延迟关窗",
        )
        assert order == ["device_enter", "device_exit", "session_close"], order
        assert window._thread is None
        report = window.last_report
        assert report is not None and report.state == RunnerState.CANCELLED
    finally:
        release.set()
        window.close()
        app.processEvents()


def test_idle_close_closes_the_session_exactly_once() -> None:
    app = _app()
    window = WsRunnerWindow(_blocking_device_project(), simulation=True)
    calls: list[int] = []
    real_close = window.session.close

    def tracking_close():
        calls.append(1)
        real_close()

    window.session.close = tracking_close
    try:
        window.show()
        app.processEvents()
        window.close()
        assert window._session_closed is True
        assert len(calls) == 1
        window.close()  # a second close must not close the session twice
        assert len(calls) == 1
    finally:
        window.close()
        app.processEvents()
