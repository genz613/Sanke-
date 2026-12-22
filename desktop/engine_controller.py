"""Runs the existing engine (``mail_engine.cli.run_cli``) on a background thread.

Qt-free on purpose: the GUI wraps this in a QObject and turns ``subscribe``
callbacks into signals. The engine itself is untouched; this only starts it,
asks it to pause/resume/stop at its own safe boundaries, and relays its output.
"""

import contextlib
import enum
import io
import threading

from mail_engine.automation.run_control import control as _engine_control


class EngineState(str, enum.Enum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"        # pause requested; see paused_workers for how many have arrived
    STOPPING = "stopping"
    FINISHED = "finished"
    STOPPED = "stopped"
    ERROR = "error"


_ACTIVE = (EngineState.RUNNING, EngineState.PAUSED, EngineState.STOPPING)


class EngineBusy(RuntimeError):
    pass


class StartRefused(RuntimeError):
    """Raised by a start guard (for example the consent gate)."""


class _LogSink(io.TextIOBase):
    """Line-buffered stdout/stderr replacement that forwards whole lines."""

    def __init__(self, emit):
        self._emit = emit
        self._buf = ""

    def writable(self):
        return True

    def write(self, text):
        self._buf += text
        *lines, self._buf = self._buf.split("\n")
        for line in lines:
            self._emit(line.rstrip("\r"))
        return len(text)

    def flush(self):
        pass

    def reconfigure(self, **_):  # configure_console() calls this on sys.stdout
        pass

    def close_partial(self):
        if self._buf:
            self._emit(self._buf)
            self._buf = ""


class EngineController:
    def __init__(self, runner=None, control=_engine_control, start_guard=None):
        self._runner = runner
        self._control = control
        self._guard = start_guard
        self._lock = threading.RLock()
        self._state = EngineState.IDLE
        self._thread = None
        self._error = None
        self._listeners = []

    # ----------------------------------------------------------- observation
    @property
    def state(self):
        return self._state

    @property
    def error(self):
        return self._error

    @property
    def paused_workers(self):
        return self._control.waiting

    def subscribe(self, callback):
        """callback(kind, value): kind is 'state' (EngineState) or 'log' (str)."""
        self._listeners.append(callback)

    def _emit(self, kind, value):
        for cb in list(self._listeners):
            try:
                cb(kind, value)
            except Exception:  # a broken UI listener must never kill the engine
                pass

    def _set_state(self, state):
        with self._lock:
            self._state = state
        self._emit("state", state)

    # --------------------------------------------------------------- control
    def start(self, retry_verified=False):
        with self._lock:
            if self._state in _ACTIVE:
                raise EngineBusy(f"engine is {self._state.value}")
            if self._guard is not None:
                self._guard()  # raises StartRefused with the reason
            self._control.reset()
            self._error = None
            self._state = EngineState.RUNNING
            self._thread = threading.Thread(
                target=self._run, args=(retry_verified,), name="engine", daemon=True)
        self._emit("state", EngineState.RUNNING)
        self._thread.start()

    def pause(self):
        with self._lock:
            if self._state is not EngineState.RUNNING:
                return False
            self._control.pause()
            self._set_state(EngineState.PAUSED)
        return True

    def resume(self):
        with self._lock:
            if self._state is not EngineState.PAUSED:
                return False
            self._control.resume()
            self._set_state(EngineState.RUNNING)
        return True

    def stop(self):
        with self._lock:
            if self._state not in (EngineState.RUNNING, EngineState.PAUSED):
                return False
            self._control.stop()
            self._set_state(EngineState.STOPPING)
        return True

    def wait(self, timeout=None):
        t = self._thread
        if t is not None:
            t.join(timeout)
        return self._state not in _ACTIVE

    # ---------------------------------------------------------------- worker
    def _run(self, retry_verified):
        sink = _LogSink(lambda line: self._emit("log", line))
        try:
            runner = self._runner
            if runner is None:
                from mail_engine.cli import run_cli as runner
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                runner(retry_verified=retry_verified)
        except BaseException as exc:  # includes KeyboardInterrupt raised by the engine's own stop path
            self._error = f"{type(exc).__name__}: {exc}"
            sink.close_partial()
            self._set_state(
                EngineState.STOPPED if self._control.stop_requested and isinstance(exc, KeyboardInterrupt)
                else EngineState.ERROR)
            return
        sink.close_partial()
        self._set_state(EngineState.STOPPED if self._control.stop_requested else EngineState.FINISHED)
