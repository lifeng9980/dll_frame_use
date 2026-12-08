"""Zero-Qt presenter for the WS-1000 runner window.

All non-GUI operator state lives here so ``WsRunnerWindow`` (Qt/silx) and future
MCP / Web frontends share exactly one implementation of the runner semantics:

* flow queue dispatch with urgent safety preemption (power-off / capture-stop),
* status text hold windows (errors stay visible for at least 6 s),
* 4 Hz text/title throttle on top of a 60-frame sliding-window FPS estimate,
* live-stream watchdog (``waiting`` -> ``no_signal`` after 600 ms without frames),
* exact per-trace-step scalar extraction for bound ``plot1d`` sources.

The module must stay importable without Qt: no ``PySide6``, no ``silx`` and no
``ir_test_designer.gui`` imports are allowed (enforced by
``tests/test_runner_presenter.py``).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import time
from typing import Any, Mapping, Sequence

from ir_test_runner.direct_hardware import node_output_to_vars

# -- tuning constants (mirrors the values embedded in ``WsRunnerWindow``) ------
STREAM_STOPPED = "stopped"
STREAM_WAITING = "waiting"
STREAM_STREAMING = "streaming"
STREAM_NO_SIGNAL = "no_signal"
STREAM_STATES = frozenset({STREAM_STOPPED, STREAM_WAITING, STREAM_STREAMING, STREAM_NO_SIGNAL})

FPS_WINDOW_FRAMES = 60
"""Number of frame timestamps kept for the sliding-window FPS estimate."""

TEXT_REFRESH_INTERVAL_S = 0.25
"""Minimum delay between two title/status relayouts while streaming (4 Hz)."""

WATCHDOG_TIMEOUT_S = 0.6
"""Stream is reported as ``no_signal`` after this long without a frame."""

ERROR_HOLD_S = 6.0
"""Minimum visibility window for error status text."""

TITLE_STOPPED = "FX3 实时图像（已停止）"
TITLE_UNOPENED = "FX3 实时图像（未取流）"
TITLE_OPENED = "FX3 实时图像（已开启，等待出图…）"

SIGNAL_REASON_NO_POWER = "探测器未上电"
SIGNAL_REASON_GENERIC = "等待出图 / 无信号"

URGENT_CAPTURE_MODULE = "capture.stop"
URGENT_POWER_MODULE = "power.set_output"

_SOURCE_PREFIXES = ("vars.", "var.", "ctx.", "$")

ACTION_PREEMPT = "preempt"
ACTION_START = "start"
ACTION_QUEUE = "queue"


@dataclass(frozen=True, slots=True)
class StreamViewState:
    """Snapshot of everything a frontend needs to refresh live-view widgets.

    ``plot2d_title`` is the title that should currently be displayed (unchanged from
    the previous emission while the 4 Hz throttle suppresses a relayout).
    ``status_text`` is ``None`` when the status bar must not be overwritten: either
    the throttle suppressed this frame or a status hold is still active.
    """

    stream_state: str = STREAM_STOPPED
    fps: float = 0.0
    frame_count: int = 0
    width: int = 0
    height: int = 0
    plot2d_title: str = TITLE_UNOPENED
    status_text: str | None = None


def _now(now: float | None) -> float:
    return time.monotonic() if now is None else float(now)


def _iter_node_tree(nodes: Sequence[Any]) -> Any:
    for node in nodes:
        yield node
        yield from _iter_node_tree(getattr(node, "children", ()) or ())


def _is_off(value: Any) -> bool:
    """``True`` only for an explicit "off" reading (``False`` / numeric zero)."""
    if value is None or isinstance(value, str):
        return False
    if isinstance(value, bool):
        return not value
    try:
        return float(value) == 0.0
    except (TypeError, ValueError):
        return False


def scalar_sample(value: Any) -> float | None:
    """Reduce one runtime value to a single finite float sample.

    Plain numbers and 0-D arrays yield a sample; ``bool``, strings, mappings and
    sequences (1-D curves / arrays) yield ``None`` because a curve source is not a
    single plot point. Non-finite values are dropped.
    """
    if value is None or isinstance(value, (bool, str, bytes)):
        return None
    if isinstance(value, (list, tuple)):
        return None
    ndim = getattr(value, "ndim", None)
    if isinstance(ndim, int):
        if ndim != 0:
            return None
        item = getattr(value, "item", None)
        if callable(item):
            try:
                value = item()
            except Exception:  # pragma: no cover - defensive only
                return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def variable_candidates(source: str) -> tuple[str, ...]:
    """All lookup keys a bound ``source`` string may resolve to.

    Mirrors ``WsRunnerWindow._resolve_source`` so ``vars.x``, ``ctx.x``, ``$x``,
    ``flow.node.x`` and a bare variable name all resolve to ``x``.
    """
    text = str(source or "").strip()
    if not text:
        return ()
    candidates = [text]
    for prefix in _SOURCE_PREFIXES:
        if text.startswith(prefix):
            candidates.append(text[len(prefix):])
    if "." in text:
        candidates.append(text.split(".", 1)[1])
        candidates.append(text.rsplit(".", 1)[1])
    unique: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in unique:
            unique.append(candidate)
    return tuple(unique)


class RunnerPresenter:
    """Zero-Qt state machine behind the operator runner window."""

    def __init__(self) -> None:
        self._queue: list[str] = []
        self._running = False
        self._running_flow_name = ""
        self._status_text = ""
        self._status_is_error = False
        self._status_hold_until = 0.0
        self._frame_count = 0
        self._frame_times: deque[float] = deque(maxlen=FPS_WINDOW_FRAMES)
        self._last_frame_at = 0.0
        self._last_text_at = 0.0
        self._fps = 0.0
        self._stream_state = STREAM_STOPPED
        self._width = 0
        self._height = 0
        self._plot2d_title = TITLE_UNOPENED
        self._trace_cursor = 0

    # -- flow queue & urgent safety preemption -----------------------------
    @staticmethod
    def is_urgent_safety_flow(flow: Any) -> bool:
        """Power-off and capture-stop flows preempt any long-running sampling loop."""
        for node in _iter_node_tree(getattr(flow, "nodes", ()) or ()):
            if getattr(node, "module_id", "") == URGENT_CAPTURE_MODULE:
                return True
            if getattr(node, "module_id", "") == URGENT_POWER_MODULE:
                params = getattr(node, "params", None)
                if isinstance(params, Mapping) and params.get("enabled") is False:
                    return True
        return False

    def enqueue_flow(self, flow: Any, *, running: bool) -> tuple[str, list[str]]:
        """Queue ``flow`` and report what the caller must do next.

        Returns ``(action, queue)`` where ``action`` is:

        * ``"preempt"`` - an urgent safety flow interrupted the running flow; the
          queue now contains only this flow and the caller must cancel the active
          context (``RunContext.request_cancel``) before continuing.
        * ``"start"`` - nothing was running, so the caller should start the loop.
        * ``"queue"`` - a normal flow was appended behind the running one.
        """
        flow_id = str(getattr(flow, "id", "") or "")
        self._running = bool(running)
        if running and self.is_urgent_safety_flow(flow) and flow_id:
            self._queue = [flow_id]
            return ACTION_PREEMPT, self.queue_snapshot()
        if flow_id:
            self._queue.append(flow_id)
        if not running:
            return ACTION_START, self.queue_snapshot()
        return ACTION_QUEUE, self.queue_snapshot()

    def pop_next_flow(self) -> str | None:
        """Pop the flow to start next, or ``None`` when the queue is empty."""
        if not self._queue:
            return None
        return self._queue.pop(0)

    def clear_queue(self) -> None:
        self._queue.clear()

    def queue_snapshot(self) -> list[str]:
        return list(self._queue)

    # -- status hold & 4 Hz throttle ---------------------------------------
    def record_status(
        self,
        text: str,
        *,
        error: bool = False,
        hold_s: float = 0.0,
        now: float | None = None,
    ) -> None:
        """Record operator status text and extend the protected visibility window."""
        moment = _now(now)
        if error:
            span = max(float(hold_s), ERROR_HOLD_S)
            self._status_hold_until = max(self._status_hold_until, moment + span)
        elif hold_s > 0.0:
            self._status_hold_until = max(self._status_hold_until, moment + float(hold_s))
        self._status_text = str(text)
        self._status_is_error = bool(error)

    def can_override_status(self, now: float | None = None) -> bool:
        """``True`` when live updates may replace the current status text."""
        return _now(now) >= self._status_hold_until

    @property
    def status_hold_remaining(self) -> float:
        return max(0.0, self._status_hold_until - time.monotonic())

    @property
    def status_text(self) -> str:
        return self._status_text

    @property
    def status_is_error(self) -> bool:
        return self._status_is_error

    # -- live frame FPS & stream watchdog ----------------------------------
    def current_state(self, *, status_text: str | None = None) -> StreamViewState:
        """Snapshot without mutating any counter."""
        return StreamViewState(
            stream_state=self._stream_state,
            fps=self._fps,
            frame_count=self._frame_count,
            width=self._width,
            height=self._height,
            plot2d_title=self._plot2d_title,
            status_text=status_text,
        )

    def on_frame_received(
        self,
        width: int,
        height: int,
        *,
        running: bool,
        running_flow_name: str = "",
        now: float | None = None,
    ) -> StreamViewState:
        """Account for one decoded live frame and return the refreshed view state.

        FPS uses a 60-frame sliding window. Title/status text is refreshed at most
        every ``TEXT_REFRESH_INTERVAL_S`` (4 Hz) except for the first two frames and
        stream-state transitions, so 50 FPS streaming never relayouts labels 50x/s.
        """
        moment = _now(now)
        self._running = bool(running)
        self._running_flow_name = str(running_flow_name or "")
        self._frame_count += 1
        self._width = int(width)
        self._height = int(height)
        self._last_frame_at = moment
        self._frame_times.append(moment)
        self._fps = self._compute_fps()

        state_changed = self._stream_state != STREAM_STREAMING
        self._stream_state = STREAM_STREAMING
        emit = (
            state_changed
            or self._frame_count <= 2
            or (moment - self._last_text_at) >= TEXT_REFRESH_INTERVAL_S
        )
        if not emit:
            return self.current_state()

        self._last_text_at = moment
        fps_text = f"{self._fps:.1f} FPS" if self._fps > 0 else "-- FPS"
        self._plot2d_title = (
            f"FX3 实时图像 · 出图中 {self._width}×{self._height} · {fps_text}"
            f" · 第 {self._frame_count} 帧"
        )
        status = None
        if self.can_override_status(moment):
            prefix = "运行中"
            if self._running and self._running_flow_name:
                prefix = f"执行中：{self._running_flow_name}"
            status = (
                f"{prefix} · 实时图像 {self._width}×{self._height} · {fps_text}"
                f" · 第 {self._frame_count} 帧"
            )
        return self.current_state(status_text=status)

    def check_watchdog(
        self,
        *,
        live_view_on: bool,
        detector_on: Any = None,
        timeout_s: float = WATCHDOG_TIMEOUT_S,
        now: float | None = None,
    ) -> StreamViewState | None:
        """Report ``no_signal`` once live view is on but frames stopped arriving.

        Returns the refreshed state only on the ``-> no_signal`` transition, so the
        caller repaints titles once instead of on every poll.
        """
        if not live_view_on:
            return None
        moment = _now(now)
        if self._last_frame_at > 0.0 and (moment - self._last_frame_at) <= float(timeout_s):
            return None
        if self._stream_state == STREAM_NO_SIGNAL:
            return None
        self._stream_state = STREAM_NO_SIGNAL
        self._frame_times.clear()
        self._fps = 0.0
        reason = SIGNAL_REASON_NO_POWER if _is_off(detector_on) else SIGNAL_REASON_GENERIC
        self._plot2d_title = f"FX3 实时图像（{reason}）"
        status = None
        if self.can_override_status(moment):
            status = f"实时取流已开 · {reason}"
        return self.current_state(status_text=status)

    def on_stream_stopped(self, title: str = TITLE_STOPPED) -> StreamViewState:
        """``capture.stop`` / operator stop: forget all live-stream bookkeeping."""
        self._frame_count = 0
        self._frame_times.clear()
        self._last_frame_at = 0.0
        self._last_text_at = 0.0
        self._fps = 0.0
        self._stream_state = STREAM_STOPPED
        self._plot2d_title = str(title)
        return self.current_state()

    def on_stream_opened(self, *, now: float | None = None) -> StreamViewState:
        """``capture.open``: wait for the first frame and let the watchdog re-arm."""
        moment = _now(now)
        self._stream_state = STREAM_WAITING
        self._last_frame_at = 0.0
        self._last_text_at = moment
        self._fps = 0.0
        self._plot2d_title = TITLE_OPENED
        return self.current_state()

    def _compute_fps(self) -> float:
        if len(self._frame_times) < 2:
            return 0.0
        span = self._frame_times[-1] - self._frame_times[0]
        if span <= 1e-3:
            return 0.0
        return (len(self._frame_times) - 1) / span

    # -- exact trace scalar extraction for plot1d --------------------------
    def reset_trace_cursor(self) -> None:
        """Rewind extraction so the next poll re-reads ``trace`` from the start."""
        self._trace_cursor = 0

    def extract_new_scalars(
        self,
        trace: Sequence[Any],
        nodes_by_id: Mapping[str, Any],
        bound_sources: Mapping[str, str],
    ) -> dict[str, list[float]]:
        """Consume ``trace[cursor:]`` into ``widget_id -> [finite float samples]``.

        Each completed trace step contributes at most one sample per bound widget,
        and only for variables that step actually produced (via
        ``node_output_to_vars``). Bools, sequences and non-finite values are dropped,
        so incremental polling appends exact 1:1 points with no duplicates.
        """
        items = trace if isinstance(trace, (list, tuple)) else list(trace)
        total = len(items)
        if self._trace_cursor > total:
            # The trace was replaced by a shorter one (new run without a reset).
            self._trace_cursor = total
        if self._trace_cursor >= total:
            return {}
        new_items = items[self._trace_cursor:]
        self._trace_cursor = total

        samples: dict[str, list[float]] = {}
        for item in new_items:
            node = nodes_by_id.get(getattr(item, "node_id", ""))
            if node is None:
                continue
            outputs = getattr(item, "outputs", None)
            if not isinstance(outputs, Mapping) or not outputs:
                continue
            step_vars: dict[str, Any] = {}
            for key, variable in node_output_to_vars(node).items():
                if key in outputs:
                    step_vars[variable] = outputs[key]
            if not step_vars:
                continue
            for widget_id, source in bound_sources.items():
                for candidate in variable_candidates(source):
                    if candidate in step_vars:
                        sample = scalar_sample(step_vars[candidate])
                        if sample is not None:
                            samples.setdefault(str(widget_id), []).append(sample)
                        break
        return samples
