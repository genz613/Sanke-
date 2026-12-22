"""A drained queue pulls retryable rows instead of letting slots idle."""

import threading

from mail_engine.automation.batch_queue import SenderRowQueue


def test_a_drained_queue_tops_up_from_the_refill_pool():
    """The point: no waiting for the pass to end before retries start."""
    queue = SenderRowQueue([1], refill=lambda: [7, 8], max_serves=2)

    assert queue.next_row() == 1
    queue.release(1)
    assert {queue.next_row(), queue.next_row()} == {7, 8}


def test_a_row_in_flight_is_never_handed_to_a_second_worker():
    """Two browsers signing into one account is the hazard refill introduces."""
    queue = SenderRowQueue([5], refill=lambda: [5], max_serves=5)

    assert queue.next_row() == 5          # worker A holds it
    assert queue.next_row() is None       # worker B must not get the same row

    queue.release(5)
    assert queue.next_row() == 5          # free again once A is done


def test_max_serves_bounds_the_total_attempts_per_row():
    """Refill must not become an endless loop on a row that always fails."""
    queue = SenderRowQueue([3], refill=lambda: [3], max_serves=3)

    for _ in range(3):
        assert queue.next_row() == 3
        queue.release(3)

    assert queue.next_row() is None


def test_serve_count_marks_repeats_as_retries():
    queue = SenderRowQueue([4], refill=lambda: [4], max_serves=3)

    queue.next_row()
    assert queue.serve_count(4) == 1      # first attempt, not a retry
    queue.release(4)
    queue.next_row()
    assert queue.serve_count(4) == 2      # worker treats >1 as a retry


def test_a_failing_refill_ends_the_queue_instead_of_crashing_the_worker():
    def broken():
        raise RuntimeError("database gone")

    queue = SenderRowQueue([], refill=broken)

    assert queue.next_row() is None


def test_refill_never_duplicates_rows_already_queued_or_held():
    queue = SenderRowQueue([1, 2], refill=lambda: [1, 2, 3], max_serves=1)

    first = queue.next_row()
    handed = [first]
    while (row := queue.next_row()) is not None:
        handed.append(row)

    assert sorted(handed) == [1, 2, 3]     # 1 and 2 not served twice


def test_concurrent_workers_never_share_a_row():
    rows = list(range(40))
    queue = SenderRowQueue(rows, refill=lambda: rows, max_serves=1)
    taken, lock = [], threading.Lock()

    def worker():
        while True:
            row = queue.next_row()
            if row is None:
                return
            with lock:
                taken.append(row)
            queue.release(row)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(taken) == rows           # each row exactly once


def test_free_slot_waits_for_in_flight_account_to_become_retryable():
    looked_up = threading.Event()
    def refill():
        looked_up.set()
        return [5]
    queue = SenderRowQueue([5], refill=refill, max_serves=2)
    assert queue.next_row() == 5
    acquired = []
    worker = threading.Thread(target=lambda: acquired.append(queue.wait_for_row()))
    worker.start()
    try:
        assert looked_up.wait(5)
        assert worker.is_alive() and acquired == []
        queue.release(5)
        worker.join(5)
        assert not worker.is_alive() and acquired == [5]
        queue.release(5)
        assert queue.wait_for_row() is None  # existing per-pass cap is unchanged
    finally:
        queue.release(5)
        worker.join(5)


def test_waiting_slot_observes_stop_without_waiting_for_busy_account_to_exit():
    looked_up, stop = threading.Event(), threading.Event()
    def refill():
        looked_up.set()
        return [1]
    queue = SenderRowQueue([1], refill=refill, max_serves=2)
    assert queue.next_row() == 1
    acquired = []
    worker = threading.Thread(target=lambda: acquired.append(queue.wait_for_row(stop)))
    worker.start()
    try:
        assert looked_up.wait(5)
        stop.set()
        worker.join(5)
        assert not worker.is_alive() and acquired == [None]
        assert queue.in_flight() == {1}
    finally:
        stop.set()
        worker.join(5)


def test_completion_during_refill_query_does_not_lose_wakeup():
    calls = []
    def refill():
        calls.append(1)
        if len(calls) == 1:
            queue.release(1)  # first query saw stale state just before completion
            return []
        return [1]
    queue = SenderRowQueue([1], refill=refill, max_serves=2)
    assert queue.next_row() == 1
    assert queue.wait_for_row() == 1
    assert len(calls) == 2
