"""Run timed hydraulic stages and associate complete acquisitions with stages."""

import threading
import time


class TimedChronogram:
    def __init__(self, plan, apply_stage, running, clock=time.monotonic):
        self.plan = plan
        self.apply_stage = apply_stage
        self.running = running
        self.clock = clock
        self.lock = threading.Lock()
        self.windows = []
        self.stop_event = threading.Event()
        self.finished = threading.Event()
        self.error = None
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            previous = None
            for index, stage in enumerate(self.plan):
                if self.stop_event.is_set() or not self.running():
                    return
                self.apply_stage(previous, stage)
                started = self.clock()
                deadline = started + stage["duration_s"]
                with self.lock:
                    self.windows.append([index, started, deadline])
                while self.running() and not self.stop_event.is_set():
                    remaining = deadline - self.clock()
                    if remaining <= 0:
                        break
                    self.stop_event.wait(min(remaining, 0.1))
                with self.lock:
                    self.windows[-1][2] = min(deadline, self.clock())
                if self.stop_event.is_set() or not self.running():
                    return
                previous = stage
        except Exception as exc:
            self.error = exc
        finally:
            self.finished.set()

    def classify(self, start, end):
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or start > end:
            raise ValueError("Spectrometer frame is missing its acquisition interval")
        with self.lock:
            for index, first, last in reversed(self.windows):
                if start >= first and (last is None or end <= last):
                    return index
        return None

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join()
