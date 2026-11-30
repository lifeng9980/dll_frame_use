"""One offline analysis job; cancellation never interrupts a native SDK call."""
from threading import Event

from PySide6 import QtCore


class AnalysisWorker(QtCore.QThread):
    completed = QtCore.Signal(object)
    failed = QtCore.Signal(str)

    def __init__(self, sdk_prefix, request, destination, parent=None, *, runner=None):
        super().__init__(parent)
        self.sdk_prefix, self.request, self.destination = sdk_prefix, request, destination
        self._cancelled = Event()
        self._runner = runner

    def cancel(self):
        self._cancelled.set()

    def run(self):
        try:
            runner = self._runner
            if runner is None:
                from irworkbench.analysis_run import run_analysis
                runner = run_analysis
            result = runner(self.sdk_prefix, self.request, self.destination, cancelled=self._cancelled.is_set)
            self.completed.emit(result)
        except Exception as error:
            self.failed.emit(str(error))
