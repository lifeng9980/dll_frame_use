"""Run a scan across the existing station and capture sessions."""

from dataclasses import asdict
from math import ceil
from pathlib import Path
from time import monotonic

from PySide6 import QtCore

from irworkbench.storage import RunArchive


def _validate_commands(plan, profile):
    if max(plan.settle_ms, plan.ready_timeout_ms) > 2**31 - 1:
        raise ValueError("Scan waits exceed the timer range")
    commands = (plan.point(index) for index in range(len(plan)))
    if timing := plan.initial_timing:
        profile.commands("timing", dict(zip(("integration_us", "frame_hz", "empty_us"), timing.args)))
    for operation, args in commands:
        if operation == "detector_set_tint":
            profile.commands("timing", dict(zip(("integration_us", "frame_hz", "empty_us"), args)))
        elif operation == "detector_set_phase":
            profile.commands("phase", {"phase_ns": args[0]})
        else:
            profile.gpol(args[0])


class ScanRunner(QtCore.QObject):
    """One scan. The window owns the station, configuration fence and formal batch lock."""

    progress = QtCore.Signal(str, int, int)
    point_completed = QtCore.Signal(float, float)
    finished = QtCore.Signal(str, object, str)

    def __init__(self, plan, destination, *, profile, submit, acquire, cancel, metadata, parent=None,
                 power_evidence=None):
        super().__init__(parent)
        self.plan = plan
        self._destination = destination
        self._profile = profile
        self._submit, self._acquire, self._cancel = submit, acquire, cancel
        self._metadata = metadata
        self._power = power_evidence
        self._power_fault = None
        self._archive = None
        self._phase = "idle"
        self._operation = None
        self._initial = False
        self._index = 0
        self._ready = False
        self._ready_deadline = 0.0
        self._stop_requested = False
        self._stop_error = None
        self._source_error = None
        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._wait_elapsed)

    @property
    def stopping(self):
        return self._stop_requested or self._source_error is not None

    def start(self):
        if self._phase != "idle":
            raise RuntimeError("This scan has already started")
        _validate_commands(self.plan, self._profile)
        self._archive = RunArchive(self._destination, "scan", {**self._metadata, "scan": asdict(self.plan)})
        timing = self.plan.initial_timing
        self._initial = timing is not None
        self._configure(timing if timing is not None else self.plan.point(0))

    def _progress(self):
        self.progress.emit(self._phase, self._index + 1, len(self.plan))

    def _configure(self, command):
        self._phase, self._operation = "configuring", None
        self._ready = False
        self._progress()
        if self._phase != "configuring":
            return
        self._operation = command.operation
        try:
            if not self._submit(command.operation, *command.args):
                raise RuntimeError(f"Station rejected {command.operation}")
        except Exception as error:
            self._finish("failed", str(error))

    def configuration_completed(self, operation):
        if self._phase != "configuring" or self._operation != operation:
            return
        if self._source_error is not None:
            self._finish("failed", self._source_error)
        elif self._stop_requested:
            self._finish("cancelled", "Scan stopped while waiting for detector settings")
        elif self._initial:
            self._initial = False
            self._configure(self.plan.point(self._index))
        else:
            self._phase = "settling"
            self._timer.start(self.plan.settle_ms)
            self._progress()

    def configuration_failed(self, operation, reason):
        if self._phase == "configuring" and self._operation == operation:
            self._finish("failed", reason)

    def source_ready(self, ready):
        self._ready = ready
        self._try_capture()

    def station_power_lost(self, reason):
        if self._power_fault is None and self._power is not None:
            self._power_fault = {**self._power.peek(), "stage": self._phase, "reason": reason}
        if self._phase in ("configuring", "capturing"):
            # Wait for the accepted owner operation before releasing its guards.
            self._source_error = reason
        elif self._phase in ("settling", "waiting"):
            self._finish("failed", reason)

    def _wait_elapsed(self):
        if self._phase == "settling":
            self._phase = "waiting"
            self._ready_deadline = monotonic() + self.plan.ready_timeout_ms / 1000
            self._timer.start(self.plan.ready_timeout_ms)
            self._progress()
            self._try_capture()
        elif self._phase == "waiting":
            self._finish("failed", "Capture source did not become ready within the scan timeout")

    def _try_capture(self):
        if self._phase != "waiting" or not self._ready:
            return
        if monotonic() >= self._ready_deadline:
            self._wait_elapsed()
            return
        self._timer.stop()
        self._phase = "capturing"
        index = self._index
        point = {"index": self._index + 1, "variable": self.plan.variable,
                 "value": self.plan.values[self._index]}
        settings = {"frame_hz": self.plan.frame_hz, "empty_us": self.plan.empty_us,
                    "integration_us": point["value"] if self.plan.variable == "tint" else self.plan.integration_us}
        if self.plan.variable != "tint":
            settings[{"gpol": "gpol_v", "phase": "phase_ns"}[self.plan.variable]] = point["value"]
        try:
            accepted = self._acquire(self._archive.directory, {"scan_point": point, "requested_settings": settings})
        except Exception as error:
            self._finish("failed", str(error))
            return
        if self._phase != "capturing" or self._index != index:
            return
        if accepted:
            self._progress()
        elif self._ready:
            self._finish("failed", "Capture request was rejected")
        else:
            # The controller can expire readiness while checking the request.
            self._phase = "waiting"
            self._timer.start(max(0, ceil((self._ready_deadline - monotonic()) * 1000)))

    def capture_completed(self, directory, batch):
        if self._phase != "capturing":
            return
        try:
            value = self.plan.values[self._index]
            mean = float(batch.pixels.mean(dtype="float64"))
            self._archive.append_curve({
                "point": self._index + 1, "value": value, "mean_dn": mean,
                "capture": Path(directory).relative_to(self._archive.directory).as_posix(),
            })
        except Exception as error:
            self._finish("failed", str(error))
            return
        self._phase = "between_points"
        self.point_completed.emit(value, mean)
        if self._phase == "finished":
            return
        self._index += 1
        if self._source_error is not None:
            self._finish("failed", self._source_error)
        elif self._stop_error:
            self._finish("failed", self._stop_error)
        elif self._stop_requested:
            self._finish("cancelled", "Scan stopped after the current capture completed")
        elif self._index == len(self.plan):
            self._finish("completed")
        else:
            self._configure(self.plan.point(self._index))

    def capture_failed(self, operation, reason):
        if self._phase == "capturing" and operation in ("record", "cancel"):
            if self._source_error is not None:
                self._finish("failed", f"{self._source_error}. {reason}")
            elif self._stop_error:
                self._finish("failed", f"{self._stop_error}. {reason}")
            else:
                self._finish("cancelled" if operation == "cancel" else "failed", reason)

    def source_stopped(self, reason):
        if self._phase == "configuring" and self._operation is not None:
            self._source_error = reason
        else:
            self._finish("failed", reason)

    def stop(self):
        if self._phase in ("idle", "finished") or self._stop_requested:
            return
        self._stop_requested = True
        if self._phase == "capturing":
            try:
                self._cancel()
            except Exception as error:
                self._stop_error = str(error)
        elif self._phase != "configuring" or self._operation is None:
            self._finish("cancelled", "Scan stopped before the next capture")

    def _finish(self, status, reason=""):
        if self._phase == "finished":
            return
        self._phase = "finished"
        self._timer.stop()
        try:
            details = {} if self._power is None else {
                "power_evidence": {**self._power.peek(), "fault": self._power_fault}}
            self._archive.finish(status, diagnostic=reason or None, details=details)
        except Exception as error:
            status = "failed"
            reason = f"{reason}. " if reason else ""
            reason += f"Writing scan record failed: {error}"
        self.finished.emit(status, self._archive.directory, reason)
