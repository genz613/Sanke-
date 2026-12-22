"""Cooperative pause/stop switch for a running campaign.

The engine only *reads* this at safe boundaries: before a worker takes its next
sender account and before a sender starts its next batch, i.e. before any
recipient batch is reserved. It never interrupts a compose, a send click, or a
database write, so no batch is left half-claimed and nothing is re-sent.

Idle (neither paused nor stopped) it has no effect, so the terminal flow
(``python main.py``) behaves exactly as before.
"""

import threading


class RunControl:
    def __init__(self):
        self._lock = threading.Lock()
        self._resumed = threading.Event()   # set  => running, clear => paused
        self._stop = threading.Event()
        self._waiting = 0
        self.reset()

    def reset(self):
        """Back to the idle state; call at the start of every run."""
        self._stop.clear()
        self._resumed.set()

    def pause(self):
        with self._lock:
            if not self._stop.is_set():
                self._resumed.clear()

    def resume(self):
        with self._lock:
            self._resumed.set()

    def stop(self):
        """Request a graceful stop. Wakes anything waiting in a pause."""
        with self._lock:
            self._stop.set()
            self._resumed.set()

    @property
    def paused(self):
        return not self._resumed.is_set()

    @property
    def stop_requested(self):
        return self._stop.is_set()

    @property
    def waiting(self):
        """How many workers are currently held at a checkpoint."""
        return self._waiting

    def checkpoint(self, poll=0.2):
        """Block while paused. Returns False when a stop was requested."""
        if not self._resumed.is_set():
            with self._lock:
                self._waiting += 1
            try:
                while not self._resumed.wait(poll):
                    pass
            finally:
                with self._lock:
                    self._waiting -= 1
        return not self._stop.is_set()


control = RunControl()
