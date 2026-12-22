"""EngineController with a fake runner: no engine, no browser, no mail."""

import threading
import time

import pytest

from desktop.engine_controller import EngineBusy, EngineController, EngineState, StartRefused
from mail_engine.automation.run_control import RunControl

_sleep = time.sleep


def until(predicate, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        _sleep(0.01)
    return predicate()


def make(runner, **kw):
    rc = RunControl()
    return EngineController(runner=runner, control=rc, **kw), rc


def stepping_runner(rc, steps, done):
    """A fake engine: one 'batch' per step, honouring the same checkpoint the real one does."""
    def run(retry_verified=False):
        for i in range(steps):
            if not rc.checkpoint(poll=0.01):
                return
            print(f"batch {i}")
            done.append(i)
            _sleep(0.02)
    return run


def test_runs_to_completion_and_relays_output():
    done, states, logs = [], [], []
    rc = RunControl()
    c = EngineController(runner=stepping_runner(rc, 3, done), control=rc)
    c.subscribe(lambda k, v: (states if k == "state" else logs).append(v))
    c.start()
    assert c.wait(3)
    assert c.state is EngineState.FINISHED and done == [0, 1, 2]
    assert logs == ["batch 0", "batch 1", "batch 2"]
    assert states == [EngineState.RUNNING, EngineState.FINISHED]


def test_pause_holds_progress_and_resume_continues_without_repeats():
    done = []
    rc = RunControl()
    c = EngineController(runner=stepping_runner(rc, 50, done), control=rc)
    c.start()
    assert until(lambda: len(done) >= 2)
    assert c.pause() and c.state is EngineState.PAUSED
    assert until(lambda: c.paused_workers == 1)
    held = len(done)
    _sleep(0.2)
    assert len(done) == held                      # nothing moves while paused
    assert c.resume() and c.state is EngineState.RUNNING
    assert until(lambda: len(done) > held)
    c.stop()
    assert c.wait(3) and c.state is EngineState.STOPPED
    assert done == list(range(len(done)))         # strictly sequential: no repeat, no skip


def test_stop_while_paused_ends_the_run():
    done = []
    rc = RunControl()
    c = EngineController(runner=stepping_runner(rc, 50, done), control=rc)
    c.start()
    assert until(lambda: len(done) >= 1)
    c.pause()
    assert until(lambda: c.paused_workers == 1)
    assert c.stop() and c.state is EngineState.STOPPING
    assert c.wait(3) and c.state is EngineState.STOPPED


def test_start_while_active_is_refused_and_invalid_transitions_are_noops():
    rc = RunControl()
    c = EngineController(runner=stepping_runner(rc, 50, []), control=rc)
    assert not c.pause() and not c.resume() and not c.stop()   # idle: nothing to do
    c.start()
    with pytest.raises(EngineBusy):
        c.start()
    assert not c.resume()                                       # not paused
    c.stop()
    assert c.wait(3)


def test_a_start_guard_can_refuse_and_leaves_the_engine_idle():
    ran = []

    def guard():
        raise StartRefused("no recorded consent basis")

    c, _ = make(lambda retry_verified=False: ran.append(1), start_guard=guard)
    with pytest.raises(StartRefused):
        c.start()
    assert c.state is EngineState.IDLE and ran == []


def test_a_crashing_engine_reports_error_without_killing_the_ui_thread():
    def boom(retry_verified=False):
        print("starting")
        raise ValueError("synthetic failure")

    c, _ = make(boom)
    logs = []
    c.subscribe(lambda k, v: logs.append(v) if k == "log" else None)
    c.start()
    assert c.wait(3)
    assert c.state is EngineState.ERROR and "synthetic failure" in c.error
    assert "starting" in logs


def test_a_broken_listener_does_not_stop_the_run():
    done = []
    rc = RunControl()
    c = EngineController(runner=stepping_runner(rc, 2, done), control=rc)

    def bad(kind, value):
        raise RuntimeError("ui bug")

    c.subscribe(bad)
    c.start()
    assert c.wait(3) and c.state is EngineState.FINISHED and done == [0, 1]


def test_can_run_again_after_finishing_and_flag_is_forwarded():
    seen = []
    rc = RunControl()
    c = EngineController(runner=lambda retry_verified=False: seen.append(retry_verified), control=rc)
    c.start(retry_verified=True)
    assert c.wait(3)
    c.start()
    assert c.wait(3)
    assert seen == [True, False] and c.state is EngineState.FINISHED


def test_partial_last_line_is_flushed():
    c, _ = make(lambda retry_verified=False: print("no newline", end=""))
    logs = []
    c.subscribe(lambda k, v: logs.append(v) if k == "log" else None)
    c.start()
    assert c.wait(3)
    assert logs == ["no newline"]
