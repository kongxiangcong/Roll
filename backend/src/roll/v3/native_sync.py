"""Completion notifications shared by the workbench's native acquisition runners."""
import threading


class NativeSyncRunner:
    def __init__(self):
        self._lock = threading.Lock()
        self._on_complete = []
        self._thread = None

    def status(self):
        with self._lock:
            return dict(self._state)

    def _start_worker(self, target, name):
        with self._lock:
            self._thread = threading.Thread(target=target, name=name, daemon=True)
            self._thread.start()

    def wait(self):
        with self._lock:
            thread = self._thread
        if thread:
            thread.join()

    def _finish(self, result):
        # A sync submitted during acquisition or its research check joins this job.
        while True:
            with self._lock:
                callbacks, self._on_complete = self._on_complete, []
                if not callbacks:
                    self._state.update(result)
                    return
            if not result.get("appended") and result["status"] != "error":
                continue
            for callback in callbacks:
                try:
                    callback()
                except Exception as error:
                    result.update(status="error", error=f"研究复查失败：{error}")
