"""
Outlook Mail Automation — CLI Entry Point
Runs the terminal automation with the configured Firefox browser options.
"""

from contextlib import contextmanager
import sys
import os
import time
import random
import logging
import signal
import threading


@contextmanager
def _defer_worker_interrupts(ledger):
    """Set stop immediately, but defer default Ctrl+C until ownership is safe.

    Protect both the OS-creation/Thread.ident publication gap and shutdown
    bookkeeping between waits. Repeated Ctrl+C must not unwind past live workers.
    """
    interrupted = False
    defer = (threading.current_thread() is threading.main_thread()
             and signal.getsignal(signal.SIGINT) is signal.default_int_handler)

    def request_stop(signum, frame):
        nonlocal interrupted
        interrupted = True
        ledger.failed.set()

    if defer:
        signal.signal(signal.SIGINT, request_stop)
    try:
        yield
    finally:
        if defer:
            signal.signal(signal.SIGINT, signal.default_int_handler)
    if interrupted:
        raise KeyboardInterrupt


def _start_campaign_worker(worker, ledger):
    # The caller owns this object before start(), even if start never returns.
    with _defer_worker_interrupts(ledger):
        worker.start()


def _join_campaign_workers(threads, ledger):
    """Do not release the campaign lock while an interrupted worker still runs."""
    interrupted = False
    with _defer_worker_interrupts(ledger):
        for worker in threads:
            finished = getattr(worker, 'finished', None)
            while True:
                try:
                    if isinstance(worker, threading.Thread) and worker.ident is None:
                        # Python 3.13 also publishes the OS handle before bootstrap
                        # sets Thread.ident. This covers injected startup exceptions
                        # in that interval without skipping a genuinely live thread.
                        handle = getattr(worker, '_handle', None)
                        if not getattr(handle, 'ident', 0):
                            break  # OS creation never happened: no wait or invalid join
                        time.sleep(0.02)
                        continue
                    if finished is not None and not finished.wait(0.2):
                        continue
                    worker.join()
                    break
                except KeyboardInterrupt:
                    ledger.failed.set()
                    interrupted = True
    if interrupted:
        raise KeyboardInterrupt


def get_base_path():
    """PyInstaller-compatible base path resolution."""
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        return sys._MEIPASS
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _process_discovered_folders(discovered_folders, process_folder):
    """Isolate duplicate source lists without masking other campaign failures."""
    from mail_engine.stats.stats_manager import DuplicateAddressesError

    skipped = []
    for folder_name in discovered_folders:
        try:
            process_folder(folder_name)
        except DuplicateAddressesError as exc:
            skipped.append(folder_name)
            print(f"\n❌ Skipped {folder_name}: {exc}")
            if exc.table == "recipients":
                print("   Keep one row per email, preserving any sent or hold status, then retry this folder.")
            else:
                print("   Review the duplicate sender rows and keep the correct account details before retrying.")
    if skipped:
        print(f"\n⚠️ {len(skipped)} folder(s) skipped for duplicate source addresses: "
              + ", ".join(skipped))
    return skipped


# Ensure project root is on sys.path
project_root = get_base_path()
if project_root not in sys.path:
    sys.path.insert(0, project_root)


def run_cli(retry_verified=False, *, campaign=None):
    """Run the CLI automation.

    When ``retry_verified`` is true, accounts explicitly marked
    ``NEED_VERIFICATION`` are restored to ``PENDING`` once the operator has
    completed Microsoft's challenge manually.  The regular login and mailing
    flow then verifies that the account can proceed; this never attempts to
    solve the challenge automatically.
    """
    from mail_engine.utils.console import configure_console
    configure_console()
    from mail_engine.browser.browser_manager import BrowserManager
    from mail_engine.automation.batch_queue import MultiBrowserWorker, SenderRowQueue
    from mail_engine.config import config
    from mail_engine.sender import SenderManager
    from mail_engine.sender.sender_manager import SENDER_REPORT_PATH
    from mail_engine.recipient import RecipientManager
    from mail_engine.stats import DatabaseManager, SyncManager
    from mail_engine.templates import ContentManager
    from mail_engine.stats.batch_ledger import BatchLedger

    from mail_engine.config import ConfigManager
    ConfigManager().sync_to_app_config()

    def process_folder(folder_name):
        folder_start_time = time.time()
        if campaign is None:
            config.set_active_folder(folder_name)
        else:
            # The desktop campaign is a display/schedule name, never a path component.
            config.set_active_folder(folder_name, flat=True)

        if not os.path.exists(config.DATA_DIR):
            print(f"❌ Folder not found: {config.DATA_DIR}. Skipping.")
            return

        if config.DAILY_RECIPIENT_CAP is None:
            message = (f"No sending schedule is set for {folder_name!r} on {time.strftime('%A')}, "
                       "so there is no daily recipient cap.")
            if campaign is not None:
                raise ValueError(message)
            print(f"❌ {message} Skipping.")
            return

        # Announced once the folder is confirmed to exist, so a skipped folder
        # never claims to have started. Pairs with the summary banner printed
        # when the folder finishes.
        print(f"\n📂 {folder_name} folder work started")
        print(f"   {config.EMAILS_PER_ACCOUNT_MIN}-{config.EMAILS_PER_ACCOUNT_MAX} emails/account, "
              f"{config.BCC_PER_EMAIL_MIN}-{config.BCC_PER_EMAIL_MAX} BCC/email, "
              f"up to {config.PARALLEL_INSTANCES} browsers")

        DatabaseManager.reset_instance()
        ContentManager.reset_instance()

        db = DatabaseManager()
        try:
            with BatchLedger(db) as ledger:
                process_folder_work(folder_name, folder_start_time, ledger)
        finally:
            db.close_all()
            ContentManager.reset_instance()

    def process_folder_work(folder_name, folder_start_time, ledger):
        sync_mgr = SyncManager()
        sync_mgr.import_from_excel()

        from mail_engine.stats.sender_session import active_claim_service
        from mail_engine.automation.sender_scheduler import DurableSenderQueue, requeue_verified
        claim_service = active_claim_service(ledger)

        excel_mgr = SenderManager()
        retry_scope = None
        requeued_rows = []
        if retry_verified:
            requeued_rows = (requeue_verified(claim_service) if claim_service is not None
                             else excel_mgr.requeue_verified_senders())
            # Keep this operator-confirmed run limited to the IDs that were
            # marked NEED_VERIFICATION.  Other pending/failed senders remain
            # untouched until a normal campaign run is requested.
            retry_scope = set(requeued_rows)
            if requeued_rows:
                # Persist before opening browsers.  A stop/crash before the
                # normal final export must not put manually verified IDs back
                # into NEED_VERIFICATION on the next import.
                sync_mgr.export_to_excel()
                logging.getLogger(__name__).debug("Requeued %s manually verified senders", len(requeued_rows))
            else:
                logging.getLogger(__name__).debug("No sender IDs need verification in this folder")
        num_instances = config.PARALLEL_INSTANCES

        def retryable_rows():
            """Rows still worth another attempt, for a drained queue to pull.

            The same pool the retry passes use. Feeding it into the live queue
            is what stops a finished browser idling through the tail of a pass
            while the last few accounts are still sending.
            """
            rows = excel_mgr.get_pending_rows()
            if retry_scope is not None:
                rows = [row for row in rows if row in retry_scope]
            return rows

        def run_pass(rows, is_retry=False, worker_id_base=1, refill=None):
            """Work through *rows* with a fixed pool of browser slots.

            Every worker draws from ONE shared queue instead of a pre-split
            slice, so the pass keeps up to ``num_instances`` browsers alive
            from start to finish: the moment a slot closes its browser it
            pulls the next sender, instead of the pass idling until every
            slot has drained before the next group starts.

            A slot keeps its ``worker_id`` / ``proxy_instance_id`` for the
            whole pass, so the browser profile and proxy tied to that slot
            stay stable across the senders it picks up.
            """
            from mail_engine.automation.sender_scheduler import DurableSenderQueue
            ledger.check_ready()
            if not rows:
                return

            # Only the unactivated compatibility path retains a per-pass queue.
            # Activated callers supply their durable queue without serve counters.
            row_queue = rows if isinstance(rows, DurableSenderQueue) else SenderRowQueue(
                rows, refill=refill, max_serves=2 + max(0, config.RETRY_ATTEMPTS),
            )
            pool_size = min(num_instances, len(rows))
            print(f"Browser pool: {pool_size}/{num_instances} slots "
                  f"({len(rows)} eligible senders; startup stagger "
                  f"{config.STAGGER_DELAY_MIN}-{config.STAGGER_DELAY_MAX}s)")
            # Reserve one first account per slot before any fast worker can
            # drain the queue during staggered startup. IDs remain queue tokens.
            initial_rows = [row_queue.next_row() for _ in range(pool_size)]
            threads = []
            # Keep Ctrl+C deferred across startup-to-shutdown handoff as well.
            with _defer_worker_interrupts(ledger):
                try:
                    for i in range(pool_size):
                        if i > 0:
                            stagger_delay = random.randint(config.STAGGER_DELAY_MIN, config.STAGGER_DELAY_MAX)
                            time.sleep(stagger_delay)
                        t = MultiBrowserWorker(
                            browser_name=config.BROWSER_NAME,
                            queue=row_queue,
                            worker_id=worker_id_base + i,
                            is_retry=is_retry,
                            proxy_instance_id=i,
                            initial_row=initial_rows[i],
                        )
                        threads.append(t)
                        _start_campaign_worker(t, ledger)

                except BaseException:
                    ledger.failed.set()
                    raise
                finally:
                    # Keep the run lock until every launched worker has stopped.
                    _join_campaign_workers(threads, ledger)
            ledger.check_ready()

        if claim_service is not None:
            # One activated scheduling loop; queue/pass counters never add or
            # withhold allowance. Each proposal still requires the durable claim.
            run_pass(DurableSenderQueue(claim_service, scope=retry_scope))
        else:
            if retry_scope is None:
                initial_rows = excel_mgr.get_available_rows()
            else:
                initial_rows = list(requeued_rows)

            # The main pass keeps its own pool full: when the fresh senders run out
            # it pulls failed/pending rows rather than waiting for the pass to end.
            run_pass(initial_rows, is_retry=False, worker_id_base=1, refill=retryable_rows)

            retry_rows = excel_mgr.get_deferred_retry_rows()
            if retry_scope is not None:
                retry_rows = [row for row in retry_rows if row in retry_scope]
            run_pass(retry_rows, is_retry=True, worker_id_base=90)

            # Additional pending-account retry rounds from config/settings.json
            max_retry_loops = config.RETRY_ATTEMPTS
            retry_loop_count = 0
            while retry_loop_count < max_retry_loops:
                pending_rows = excel_mgr.get_pending_rows()
                if retry_scope is not None:
                    pending_rows = [row for row in pending_rows if row in retry_scope]
                if not pending_rows:
                    break

                run_pass(
                    pending_rows,
                    is_retry=True,
                    worker_id_base=90 + (retry_loop_count * 10),
                )
                retry_loop_count += 1

            # FINAL ONE-SHOT SWEEP: catch any remaining senders after all retries
            final_remaining = excel_mgr.get_pending_rows()
            if retry_scope is not None:
                final_remaining = [row for row in final_remaining if row in retry_scope]
            run_pass(final_remaining, is_retry=True, worker_id_base=200)

        end_time = time.time()
        total_seconds = end_time - folder_start_time
        minutes = int(total_seconds // 60)
        seconds = int(total_seconds % 60)

        print(f"\n--- Automation Summary ({folder_name}) ---")
        print(f"⏱️ Total Runtime: {minutes}m {seconds}s")

        sync_mgr.export_to_excel()

        # WAL maintenance between folders (Bug 6)
        try:
            DatabaseManager().wal_checkpoint()
        except Exception as e:
            print(f"⚠️ WAL checkpoint failed: {e}")

        used_accounts = excel_mgr.get_used_accounts()
        print(f"\n✅ Used IDs: {len(used_accounts)}")
        for email in used_accounts:
            print(f"- {email}")

        failed_accounts = excel_mgr.get_failed_accounts()
        print(f"\n❌ Failed IDs: {len(failed_accounts)}")
        for email in failed_accounts:
            print(f"- {email}")

        blocked_accounts = excel_mgr.get_blocked_accounts()
        print(f"\n🚫 Blocked IDs: {len(blocked_accounts)}")
        for email in blocked_accounts:
            print(f"- {email}")

        not_logined_accounts = excel_mgr.get_not_logined_accounts()
        print(f"\n⚠️ Not Logined IDs: {len(not_logined_accounts)}")
        for email in not_logined_accounts:
            print(f"- {email}")

        need_verification_accounts = excel_mgr.get_need_verification_accounts()
        print(f"\n🧩 Needs Verification IDs: {len(need_verification_accounts)}")
        for email in need_verification_accounts:
            print(f"- {email}")

        limit_reached_accounts = excel_mgr.get_limit_reached_accounts()
        print(f"\n🛑 Limit Reached IDs: {len(limit_reached_accounts)}")
        for email in limit_reached_accounts:
            print(f"- {email}")

        rec_mgr = RecipientManager()
        used_recipients_count = rec_mgr.get_used_count()
        print(f"\n📊 Total used recipients in {folder_name}: {used_recipients_count}")

        if campaign is None:
            excel_mgr.Screen_sort_saver()
        else:
            excel_mgr.Screen_sort_saver(os.path.join(config.workspace_root(), SENDER_REPORT_PATH))


    # CLI main
    temp_mgr = BrowserManager()
    if not temp_mgr._find_browser_path("firefox"):
        print("\n❌ Firefox is required but was not found.")
        return

    workspace_dir = config.workspace_root()
    skipped_folders = []
    if campaign is not None:
        if not campaign.strip() or not os.path.isdir(workspace_dir):
            raise ValueError("The signed-in workspace is missing or invalid.")
        skipped_folders = _process_discovered_folders([campaign], process_folder)
    elif os.path.exists(workspace_dir):
        _SKIP = {"__pycache__", ".git", ".idea", ".vscode", ".venv", "venv", SENDER_REPORT_PATH.parent.name.lower()}
        discovered_folders = [
            f for f in os.listdir(workspace_dir)
            if os.path.isdir(os.path.join(workspace_dir, f))
            and f.lower() not in _SKIP
            and not f.startswith(".")
            and not f.startswith("_")
        ]
        skipped_folders = _process_discovered_folders(discovered_folders, process_folder)
    else:
        print(f"❌ Workspace directory not found: {workspace_dir}")

    try:
        import win32com.client as wincl
        speak = wincl.Dispatch("SAPI.SpVoice")
        speak.Speak("Automation finished with skipped folders; check the console."
                    if skipped_folders else "Automation finished for all folders.")
    except Exception:
        pass


if __name__ == "__main__":
    run_cli(retry_verified="--retry-verified" in sys.argv[1:])
