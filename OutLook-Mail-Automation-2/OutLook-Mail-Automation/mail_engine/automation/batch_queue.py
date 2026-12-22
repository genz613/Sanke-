from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
import threading
import time
import logging
from collections import deque
from mail_engine.browser.browser_manager import BrowserManager
from mail_engine.automation.campaign_manager import OutlookHandler
from mail_engine.config import config
from mail_engine.sender import SenderManager, SenderStatus
from mail_engine.failed_checker import capture_failure
from mail_engine.automation.run_control import control as run_control


class SenderRowQueue:
    """Thread-safe pool of sender rows shared by every worker in a pass.

    Workers pull ONE row at a time instead of owning a fixed slice of the
    folder. That keeps ``PARALLEL_INSTANCES`` browsers running continuously:
    the moment a slot closes its browser it takes the next queued sender,
    rather than idling until the whole batch has finished.

    ``refill`` closes the remaining gap at the *tail* of a pass. Without it the
    queue empties while the last few accounts are still sending, and every slot
    that finishes early stands idle until they do. With it, a drained queue asks
    for more retryable rows — the FAILED / NOT_LOGINED / PENDING pool — so a
    free browser starts a retry straight away instead of waiting for the pass
    to end.

    Two rules keep that safe:

    * a row handed to a worker is **in flight** and is never handed out again
      until that worker releases it, so two browsers cannot sign into the same
      account at once;
    * ``max_serves`` caps handoffs within this queue/pass instead of looping
      forever on a row that always fails. It is not a campaign-wide budget.
    """

    def __init__(self, rows=(), refill=None, max_serves=1):
        self._rows = deque(rows)
        self._lock = threading.Lock()
        self._work_changed = threading.Condition(self._lock)
        self._release_generation = 0
        self._refill = refill
        self._in_flight = set()
        self._served = {}
        self._max_serves = max(1, max_serves)

    def __len__(self):
        with self._lock:
            return len(self._rows)

    def _take(self):
        with self._lock:
            while self._rows:
                row = self._rows.popleft()
                if row in self._in_flight:
                    continue
                if self._served.get(row, 0) >= self._max_serves:
                    continue
                self._served[row] = self._served.get(row, 0) + 1
                self._in_flight.add(row)
                return row
            return None

    def next_row(self):
        """Pop the next sender row, topping up from ``refill`` when drained."""
        row = self._take()
        if row is not None or self._refill is None:
            return row

        # Queried outside the lock: it reads the database, and holding the lock
        # across that would serialise every worker behind one slot's top-up.
        try:
            fresh = list(self._refill())
        except Exception:
            logging.getLogger(__name__).exception("Sender queue refill failed")
            return None

        with self._lock:
            known = self._in_flight.union(self._rows)
            for candidate in fresh:
                if candidate in known:
                    continue
                if self._served.get(candidate, 0) >= self._max_serves:
                    continue
                self._rows.append(candidate)
        return self._take()

    def release(self, row):
        """Mark a row finished, so a later refill may offer it again."""
        with self._work_changed:
            self._in_flight.discard(row)
            self._release_generation += 1
            self._work_changed.notify_all()

    def wait_for_row(self, stop_event=None):
        """Keep a free slot available while in-flight accounts may refill work."""
        while stop_event is None or not stop_event.is_set():
            with self._work_changed:
                generation = self._release_generation
            row = self.next_row()
            if row is not None:
                return row
            with self._work_changed:
                if generation != self._release_generation:
                    continue  # a completion raced the database refill query
                if self._refill is None or not self._in_flight:
                    return None
                # A persistence stop need not release a row to wake this slot.
                self._work_changed.wait(0.2)
        return None

    def serve_count(self, row):
        """How many times this row has been handed out; >1 means a retry."""
        with self._lock:
            return self._served.get(row, 0)

    def in_flight(self):
        """Rows a worker currently holds. Never re-served while listed here."""
        with self._lock:
            return set(self._in_flight)

    def pending(self):
        """Snapshot of the rows still waiting for a free slot."""
        with self._lock:
            return list(self._rows)


class MultiBrowserWorker(threading.Thread):
    def __init__(self, browser_name, queue, worker_id, is_retry=False, proxy_instance_id=None,
                 initial_row=None):
        from mail_engine.automation.sender_scheduler import DurableSenderQueue
        super().__init__()
        self.finished = threading.Event()
        self.browser_name = browser_name
        # Shared SenderRowQueue across the pass's workers. A plain list is
        # wrapped so single-worker callers keep their own private queue.
        self.queue = queue if isinstance(queue, (SenderRowQueue, DurableSenderQueue)) else SenderRowQueue(queue)
        self.worker_id = worker_id
        self.is_retry = is_retry
        self.initial_row = initial_row
        self.proxy_instance_id = (worker_id - 1) if proxy_instance_id is None else proxy_instance_id

    def _mark_retry_failed(self, row, prefix, excel=None):
        excel = excel or SenderManager()
        _, _, curr_status, _ = excel.get_sender_by_row(row)

        if curr_status in (SenderStatus.BLOCKED, SenderStatus.NEED_VERIFICATION) or (
            curr_status and (
                curr_status.startswith("L(")
                or curr_status.startswith("R(")
                or curr_status.isdigit()
            )
        ):
            return

        excel.mark_sender_failed(row)
        print(f"{prefix} ❌ Retry failed for Row {row} → Marked FAILED.")

    def run(self):
        try:
            self._run_accounts()
        finally:
            # Independent of Thread.join's interruptible bookkeeping on Windows.
            self.finished.set()

    def _run_accounts(self):
        from mail_engine.stats.sender_session import active_claim_service
        service = active_claim_service(BatchLedger._active)
        if service is not None:
            return self._run_claimed_accounts(service)
        prefix = f"[Worker-{self.worker_id} ({self.browser_name})]"


        mgr = None
        driver = None

        # Helper to launch browser
        def launch():
            nonlocal mgr, driver
            try:
                if mgr: mgr.close_browser()
            except Exception:
                logging.getLogger(__name__).exception("Failed to close the previous browser")
            
            mgr = BrowserManager(
                browser_name=self.browser_name,
                headless=config.HEADLESS,
                incognito=config.INCOGNITO,
                instance_id=self.worker_id - 1,
                proxy_instance_id=self.proxy_instance_id
            )
            driver = mgr.launch_browser()
            return driver

        # 3. Drain the shared queue — one sender at a time, next row pulled
        # as soon as this slot is free so the pool never runs below strength.
        while True:
            ledger = BatchLedger._active
            if ledger is not None and ledger.failed.is_set():
                break
            if self.initial_row is not None:
                row, self.initial_row = self.initial_row, None
            else:
                row = self.queue.wait_for_row(ledger.failed if ledger is not None else None)
            if row is None:
                break
            # Pause/stop between accounts: nothing for this row has started yet.
            if not run_control.checkpoint():
                self.queue.release(row)
                break

            # A row the queue handed out before is a retry, whichever pass this
            # worker belongs to — that is exactly what a refilled queue makes.
            is_retry = self.is_retry or self.queue.serve_count(row) > 1
            try:
                # Always launch fresh browser to prevent session bleeding
                try:
                    launch()
                except Exception as e:
                    print(f"{prefix} ❌ Failed to launch browser for Row {row}. Skipping. Error: {e}")
                    # Failed Checker (diagnostic only): evidence before the existing handling continues.
                    capture_failure(getattr(mgr, 'driver', None), stage='browser_launch', operation='launch_browser',
                                    exception=e, worker_id=self.worker_id)
                    if is_retry:
                        self._mark_retry_failed(row, prefix)
                    continue

                if not driver:
                    print(f"{prefix} ❌ Driver unavailable for Row {row}. Skipping.")
                    capture_failure(None, stage='browser_launch', operation='launch_browser returned no driver',
                                    worker_id=self.worker_id, classification='DRIVER_UNAVAILABLE')
                    if is_retry:
                        self._mark_retry_failed(row, prefix)
                    continue

                try:
                    handler = OutlookHandler(driver, config.SENDER_EXCEL_PATH)
                    success = handler.process_account(row)

                    # Close the limited account before the inter-account delay.
                    _, _, current_status, _ = handler.excel.get_sender_by_row(row)
                    if current_status and current_status.startswith("L("):
                        mgr.close_browser()
                        mgr = None
                        driver = None

                    if not success and is_retry:
                        self._mark_retry_failed(row, prefix, handler.excel)

                    # Small delay between accounts
                    time.sleep(2)

                except LedgerError as e:
                    print(f"{prefix} Persistence stopped sending: {e}")
                    break
                except Exception as e:
                    print(f"{prefix} 💥 Crash on Row {row}: {e}")
                    capture_failure(driver, stage='process_account', operation='OutlookHandler.process_account',
                                    exception=e, worker_id=self.worker_id)
                    if is_retry:
                        self._mark_retry_failed(row, prefix)
                    # The next queued account starts a fresh browser.
            finally:
                # Released even on a crash: a row left in flight would never be
                # offered to another slot.
                self.queue.release(row)

        # Cleanup at end
        try:
            if mgr:
                mgr.close_browser()
        except Exception:
            logging.getLogger(__name__).exception("Browser cleanup failed")

        # Release this worker thread's DB connection (FD + WAL lock) now that
        # the queue is done; close_all() at folder reset is the safety net.
        try:
            from mail_engine.stats import DatabaseManager
            DatabaseManager().close()
        except Exception:
            logging.getLogger(__name__).exception("Worker database cleanup failed")

    def _run_claimed_accounts(self, service):
        """Activated campaigns require committed ACTIVE before BrowserManager exists."""
        from uuid import uuid4
        from mail_engine.stats.sender_session import SenderSession
        from mail_engine.stats.sender_day import SenderDayAccounting
        ledger = service.ledger
        try:
            while not ledger.failed.is_set():
                if self.initial_row is not None:
                    row, self.initial_row = self.initial_row, None
                else:
                    row = self.queue.wait_for_row(ledger.failed)
                if row is None:
                    break
                # Pause/stop between accounts: no claim has been made for this row yet.
                if not run_control.checkpoint():
                    self.queue.release(row)
                    break
                manager = None
                session = None
                try:
                    SenderDayAccounting(service).ensure_target(row)
                    claim = service.claim_sender(row,request_id=str(uuid4()))
                    if claim.handle is None:
                        continue
                    # This True result is the ONLY authorization to create Firefox.
                    if not service.begin_attempt(claim.handle):
                        continue
                    session = SenderSession(service,claim.handle)
                    ledger.check_ready()
                    try:
                        manager = BrowserManager(browser_name=self.browser_name,headless=config.HEADLESS,
                            incognito=config.INCOGNITO,instance_id=self.worker_id-1,
                            proxy_instance_id=self.proxy_instance_id)
                        driver = manager.launch_browser()
                        if not driver:
                            capture_failure(None, stage='browser_launch', operation='launch_browser returned no driver',
                                            worker_id=self.worker_id, classification='DRIVER_UNAVAILABLE')
                            session.stop('BROWSER_START_FAILED','DRIVER_UNAVAILABLE')
                            continue
                    except LedgerError:
                        raise
                    except Exception as exc:
                        capture_failure(getattr(manager, 'driver', None), stage='browser_launch', operation='launch_browser',
                                        exception=exc, worker_id=self.worker_id)
                        session.stop('BROWSER_START_FAILED',type(exc).__name__)
                        continue
                    try:
                        handler = OutlookHandler(driver,config.SENDER_EXCEL_PATH,sender_session=session)
                        handler.process_account(row)
                    except LedgerError:
                        raise
                    except Exception as exc:
                        capture_failure(driver, stage='process_account', operation='OutlookHandler.process_account',
                                        exception=exc, worker_id=self.worker_id)
                        session.interrupted(exc)
                except LedgerError:
                    ledger.failed.set()
                    logging.getLogger(__name__).exception('Sender persistence stopped the worker')
                    break
                except BaseException:
                    ledger.failed.set()
                    raise
                finally:
                    try:
                        if session is not None and not ledger.failed.is_set():
                            session.finish()
                            session.refresh_projection()
                    finally:
                        try:
                            if manager is not None:
                                manager.close_browser()
                        except Exception:
                            logging.getLogger(__name__).exception('Browser cleanup failed')
                        finally:
                            self.queue.release(row)
                if not ledger.failed.is_set():
                    time.sleep(2)
        except LedgerError:
            ledger.failed.set()
            logging.getLogger(__name__).exception('Sender completion failed; recovery required')
        finally:
            service.ledger.db.close()
