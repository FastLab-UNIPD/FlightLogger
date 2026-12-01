"""Run a function on the GUI thread from any other thread (the MCP server's worker threads)."""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot


class _Job:
    def __init__(self, fn, args, kw):
        self.fn, self.args, self.kw = fn, args, kw
        self.done = threading.Event()
        self.result = None
        self.error: BaseException | None = None


class GuiBridge(QObject):
    """Create on the GUI thread. ``call`` may be used from any thread."""

    _run = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._run.connect(self._execute, Qt.QueuedConnection)

    @Slot(object)
    def _execute(self, job: _Job):
        try:
            job.result = job.fn(*job.args, **job.kw)
        except BaseException as e:   # handed back to the caller
            job.error = e
        finally:
            job.done.set()

    def call(self, fn, *args, timeout: float = 10.0, **kw):
        """Run ``fn(*args, **kw)`` on the GUI thread; return its result or re-raise its exception."""
        if QThread.currentThread() is self.thread():
            return fn(*args, **kw)
        job = _Job(fn, args, kw)
        self._run.emit(job)
        if not job.done.wait(timeout):
            raise TimeoutError("FlightLogger did not answer in time (is it busy loading or exporting?)")
        if job.error is not None:
            raise job.error
        return job.result

