import random
import time
import threading
from urllib.parse import urlparse

import pyperclip
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

from mail_engine.locators import Locators
from mail_engine.auth import LoginUtils
from mail_engine.templates import ContentManager
from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.recipient import RecipientManager
from mail_engine.utils.selenium_input import clear_input
from mail_engine.failed_checker import capture_failure
from mail_engine.automation.run_control import control as run_control
from mail_engine.recovery import (
    ActionKind,
    DailyLimitReachedError,
    ElementNotFoundError,
    RecoveryAction,
    RecoveryContext,
    RecoveryEvent,
    RecoveryManager,
)

from mail_engine.config import (
    config, ENABLE_RECOVERY_V1,
    UI_COMPOSE_TIMEOUT, UI_MAILBOX_RECOVERY_ATTEMPTS, UI_POLL_INTERVAL,
    UI_SEND_CONFIRM_TIMEOUT, UI_SEND_ERROR_DETAILS_TIMEOUT, UI_SEND_SUCCESS_SETTLE,
)

class MailSender:
    # Class default so instances built without __init__ (tests, recovery paths)
    # still have a reload budget.
    _batch_ledger = None  # isolated UI tests use __new__; production __init__ requires a run
    _active_batch = None
    _send_not_invoked = False
    _mailbox_recoveries = 0
    # Failed Checker bookkeeping (diagnostic only; never read by automation decisions).
    _last_unfound_locator = None
    sender_session = None

    def __init__(self, driver, sender_excel_mgr=None, sender_row=None, current_email=None,
                 enable_recovery=None, sender_session=None):
        self._batch_ledger = BatchLedger.current()
        self.sender_session = sender_session
        self.driver = driver
        self.sender_excel_mgr = sender_excel_mgr
        self.sender_row = sender_row
        self.current_email = current_email

        # Feature-flagged policy layer. OFF → the legacy inline retry paths run
        # unchanged. ON → retry/recovery *decisions* come from RecoveryManager /
        # RetryManager while MailSender still performs every action (the
        # decision/execution split). enable_recovery overrides the global flag
        # (used by integration tests); None means "use the configured flag".
        self._recovery_enabled = (
            ENABLE_RECOVERY_V1 if enable_recovery is None else bool(enable_recovery)
        )
        self._recovery = RecoveryManager() if self._recovery_enabled else None
        # Audit trail of executed recoveries — built HERE (the executor), never
        # by RecoveryManager. Also logged; ready to stream to telemetry later.
        self.recovery_events: list[RecoveryEvent] = []

        self.loc = Locators()
        self.utils = LoginUtils(driver)
        
        self.content_mgr = ContentManager()
        self.recipient_mgr = RecipientManager()

        self.to_email_id = config.FIXED_TO_EMAIL
        # Bounded per sender session: a reload fixes a hung page, but repeating
        # it forever would hide a genuinely unusable mailbox.
        self._mailbox_recoveries = 0

# ---------------------------------------------------------
# SAFETY CHECK
# ---------------------------------------------------------
    def _is_driver_alive(self):
        try:
            _ = self.driver.current_url
            return True
        except Exception:
            return False

    def _safe_action(self):
        if not self._is_driver_alive():
            raise RuntimeError("Driver died mid-session")

    def _capture_failed_checker(self, operation, exception=None, classification=""):
        """Failed Checker hook: evidence just before a failure-driven browser close.

        Diagnostic only and unconditionally safe — it cannot raise, click, reload or
        alter any automation decision.
        """
        try:
            key = self._last_unfound_locator
            selectors = None
            if key:
                try:
                    selectors = self.loc.get_locators_safe(key)
                except Exception:
                    selectors = None
            capture_failure(
                self.driver, stage="send_process", operation=operation, exception=exception,
                worker_id=f"row-{self.sender_row}", locator_key=key or "", selectors=selectors,
                classification=classification)
        except Exception:
            pass

# ---------------------------------------------------------
# CLIPBOARD
# ---------------------------------------------------------
    _clipboard_lock = threading.Lock()

    def _clipboard_copy_and_paste(self, text, input_element, use_enter=False, use_tab=False):
        """
        Atomically copies text to clipboard AND pastes it into an element,
        holding the lock throughout to prevent race conditions between
        parallel threads overwriting the clipboard.
        """
        with self._clipboard_lock:
            try:
                pyperclip.copy(str(text))
            except Exception as e:
                print(f"⚠️ Clipboard error: {e}")
                return False

            # Clear field and paste (while still holding the lock)
            if not clear_input(input_element, settle=0.1):
                return self._compose_field_failed("Bcc", "the input could not be cleared")
            if not self._field_is_empty(input_element):
                return self._compose_field_failed("Bcc", "the input could not be verified empty")
            input_element.send_keys(Keys.CONTROL, "v")

        # Post-paste keys (outside lock - clipboard no longer needed)
        if use_enter:
            input_element.send_keys(Keys.ENTER)
        if use_tab:
            input_element.send_keys(Keys.TAB)
        return True

# ---------------------------------------------------------
# HELPER: Fill Field via send_keys
# ---------------------------------------------------------
    @staticmethod
    def _field_is_empty(element):
        """Confirm that a clearing gesture actually removed editable text."""
        try:
            value = element.get_attribute("value")
            if value is None:
                value = element.get_attribute("textContent")
            return not str(value or "").strip()
        except Exception:
            return False

    @staticmethod
    def _compose_field_failed(field, reason):
        print(f"❌ Compose stopped before Send. {field}: {reason}.")
        return False

    def _fill_field_via_sendkeys(self, element, text, field_name, use_tab=False):
        """Clear a field and type text using send_keys. Optionally press TAB after."""
        try:
            if not clear_input(element):
                return self._compose_field_failed(field_name, "the field could not be cleared")
            if not self._field_is_empty(element):
                return self._compose_field_failed(field_name, "the field could not be verified empty")
            element.send_keys(text)
            if use_tab:
                element.send_keys(Keys.TAB)
            return True
        except Exception as e:
            print(f"⚠️ {field_name} send_keys failed: {e}")
            return False

# ---------------------------------------------------------
# HELPER: Robust Find with Retry & JS Fallback
# ---------------------------------------------------------
    def _retry_find(self, key, timeout=0.5, retries=2, recipient=False):
        """
        Try to find an element using strategies in locators.json.
        If it fails, retry 'retries' times.
        If still fails, auto-lookup JS fallback from locators.json (KEY -> KEY_JS).

        When ENABLE_RECOVERY_V1 is on, the *decision* of whether to retry comes
        from the RetryManager/RecoveryManager instead of the inline loop. The
        attempt counts are identical (find_element=2, find_recipient=5), so the
        number of ``safe_find_any`` calls is unchanged.
        """
        if self._recovery_enabled:
            return self._retry_find_v1(key, timeout, recipient)

        # ---- LEGACY PATH (unchanged) ----
        for i in range(retries):
            element = self.utils.safe_find_any(self.loc.get_locators(key), timeout=timeout)
            if element:
                return element
        return self._find_after_overlay_sweep(key, timeout)

    def _find_after_overlay_sweep(self, key, timeout):
        """Last resort before JS: a recognized card may be covering the field.

        A missing element is far more often an interstitial sitting on top of the
        mailbox than a genuinely absent control, so sweep the known screens and
        look once more before giving up on standard locators.
        """
        if self._handle_unexpected_modal():
            element = self.utils.safe_find_any(self.loc.get_locators(key), timeout=timeout)
            if element:
                print(f"Found {key} after clearing an interstitial.")
                return element
        return self._js_fallback_find(key)

    def _retry_find_v1(self, key, timeout, recipient):
        """RecoveryManager-driven variant of _retry_find (decision layer only)."""
        policy = "find_recipient" if recipient else "find_element"
        attempt = 1
        retried = False
        while True:
            element = self.utils.safe_find_any(self.loc.get_locators(key), timeout=timeout)
            if element:
                if retried:
                    self._record_recovery(
                        RecoveryAction.retry(0, f"{key} found after retry"),
                        policy=policy, attempt=attempt, success=True,
                    )
                return element
            # Ask the policy layer whether the NEXT attempt is allowed.
            action = self._recovery.resolve(
                ElementNotFoundError(key),
                RecoveryContext(attempt=attempt + 1, operation=key, recipient_field=recipient),
            )
            if action.kind is ActionKind.RETRY:
                retried = True
                if action.backoff_seconds:
                    time.sleep(action.backoff_seconds)  # MailSender performs the wait
                attempt += 1
                continue
            # Attempts exhausted → give up on standard locators (legacy parity).
            self._record_recovery(action, policy=policy, attempt=attempt, success=False)
            break
        return self._find_after_overlay_sweep(key, timeout)

    def _js_fallback_find(self, key):
        """JS fallback lookup (KEY -> KEY_JS). Shared by both retry paths, unchanged."""
        js_fallback = self.loc.get_js_inject_safe(f"{key}_JS")
        if js_fallback:
            try:
                element = self.driver.execute_script(js_fallback)
                if element:
                    return element
            except Exception as e:
                print(f"❌ JS Fallback error for {key}: {e}")

        self._last_unfound_locator = key
        return None

    def _record_recovery(self, action, policy, attempt, success):
        """Build + log a RecoveryEvent for an executed recovery (executor-owned)."""
        event = RecoveryEvent.from_action(
            action, success=success, policy=policy, attempt=attempt,
            folder=getattr(config, "ACTIVE_FOLDER", None), sender=self.current_email,
        )
        self.recovery_events.append(event)
        return event

# ---------------------------------------------------------
# EXPLICIT RECIPIENT FILLER (TO / BCC)
# ---------------------------------------------------------
    def _handle_unexpected_modal(self):
        """Dismiss only recognized overlays and verify that they disappeared."""
        return self.utils.dismiss_known_overlays(self.loc)

    def _open_compose_via_shortcut(self):
        """Press Outlook's "N" shortcut when the New mail button can't be found.

        Only safe while no editor exists and focus is not in a text box — a stray
        "n" would otherwise land in a draft. Returns True once the editor renders.
        """
        try:
            if self.utils.safe_find_any(self.loc.get_locators("BODY_FIELD"), timeout=0,
                                        skip_loading_check=True):
                return False
            focus_is_text = self.driver.execute_script(
                "var e = document.activeElement;"
                "return !!e && (e.isContentEditable || /^(input|textarea|select)$/i.test(e.tagName));"
            )
            if focus_is_text:
                return False
            body = self.driver.find_element(By.TAG_NAME, "body")
            body.send_keys("n")
        except Exception as e:
            print(f"⚠️ New mail shortcut failed: {e}")
            return False
        opened = bool(self.utils.safe_find_any(
            self.loc.get_locators("BODY_FIELD"), timeout=UI_COMPOSE_TIMEOUT
        ))
        print("Compose opened via the N shortcut." if opened
              else "N shortcut did not open the editor.")
        return opened

    def _hard_refresh(self):
        """Ctrl+Shift+R, falling back to a normal reload.

        The profile already disables every cache, so the value here is the full
        re-render rather than cache busting: it clears a hung compose surface,
        a stuck overlay and any half-built draft in one gesture.
        """
        try:
            body = self.driver.find_element(By.TAG_NAME, "body")
            body.send_keys(Keys.CONTROL, Keys.SHIFT, "r")
            return True
        except Exception:
            try:
                self.driver.refresh()
                return True
            except Exception as exc:
                print(f"⚠️ Mailbox reload failed: {type(exc).__name__}")
                return False

    def _mailbox_is_ready(self, timeout=UI_COMPOSE_TIMEOUT):
        """Positive evidence the mailbox can be used again.

        Either the New mail button or a recognised mailbox chrome indicator is
        enough; a compose surface already on screen also counts.
        """
        for key in ("NEW_MAIL", "LOGIN_SUCCESS_INDICATORS", "BODY_FIELD"):
            if self.utils.safe_find_any(self.loc.get_locators(key), timeout=timeout):
                return True
            timeout = 0      # only the first lookup pays the wait
        return False

    def _recover_mailbox(self, reason=""):
        """Reload the page and confirm the mailbox came back.

        A compose failure is almost always a hung or half-rendered page, not a
        broken account. Reloading discards whatever was on screen — which is
        safe, because a failed batch is released back to the recipient pool, so
        nothing is lost and nobody is emailed twice. What must never happen is
        *sending* a leftover draft, and a reload removes it rather than sending
        it.
        """
        if self._mailbox_recoveries >= UI_MAILBOX_RECOVERY_ATTEMPTS:
            print("Mailbox reload budget spent; not reloading again.")
            return False
        self._mailbox_recoveries += 1
        label = f" ({reason})" if reason else ""
        print(f"Reloading the mailbox{label} "
              f"[{self._mailbox_recoveries}/{UI_MAILBOX_RECOVERY_ATTEMPTS}].")

        if not self._hard_refresh():
            return False
        self._handle_unexpected_modal()
        ready = self._mailbox_is_ready()
        print("Mailbox is usable again; resuming mailing."
              if ready else "Mailbox did not come back after the reload.")
        return ready

    def _start_new_mail(self):
        """Use an open editor, opening New mail only when none is usable."""
        self._handle_unexpected_modal()
        if self._usable_compose_editor():
            return True
        menu = self.loc.get_locators("NEW_MAIL_MENU")
        menu_visible = bool(self.utils.safe_find_any(menu, timeout=0))
        if self.utils.safe_click_any(self.loc.get_locators("NEW_MAIL"),
                                     timeout=0 if menu_visible else UI_COMPOSE_TIMEOUT):
            return self._usable_compose_editor(timeout=UI_COMPOSE_TIMEOUT)
        if self._usable_compose_editor():
            return True
        if menu_visible or self.utils.safe_find_any(menu, timeout=0):
            return self._open_compose_from_menu(menu)
        return self._open_compose_via_shortcut()

    def _open_compose_from_menu(self, menu):
        item = self.loc.get_locators("NEW_MAIL_MENU_ITEM")
        if not self.utils.safe_find_any(item, timeout=0):
            if not self.utils.safe_click_any(menu, timeout=UI_COMPOSE_TIMEOUT):
                return self._usable_compose_editor()
        if self._usable_compose_editor():
            return True
        clicked = self.utils.safe_click_any(item, timeout=UI_COMPOSE_TIMEOUT)
        return self._usable_compose_editor(timeout=UI_COMPOSE_TIMEOUT if clicked else 0)

    def _usable_compose_editor(self, timeout=0):
        """A visible, enabled body is sufficient to reuse the current draft."""
        editor = self.utils.safe_find_any(
            self.loc.get_locators("BODY_FIELD"), timeout=timeout,
            skip_loading_check=True,
        )
        if editor is None:
            return False
        try:
            return editor.is_enabled() and editor.get_attribute("aria-disabled") != "true"
        except Exception:
            # The editor may have detached during lookup; let New mail or the
            # normal compose-unavailable path handle the changed surface.
            return False

    def _new_mail_diagnostics(self):
        """Report what was on screen when New mail could not be opened.

        Without this the failure is silent and every account looks identical in
        the log, which makes a systemic cause impossible to tell from a one-off.
        """
        try:
            url = urlparse(self.driver.current_url or "")
            page = f"{url.hostname or ''}{url.path or ''}"
        except Exception:
            page = "<unreadable>"
        seen = [
            key for key in ("NEW_MAIL", "NEW_MAIL_MENU", "NEW_MAIL_MENU_ITEM", "LOGIN_SUCCESS_INDICATORS", "BODY_FIELD",
                            "SEND_BUTTON", "DAILY_LIMIT_REACHED", "SEND_ERROR",
                            "IDENTITY_VERIFICATION", "BLOCKED_INDICATORS")
            if self.utils.safe_find_any(self.loc.get_locators_safe(key), timeout=0,
                                        skip_loading_check=True)
        ]
        print(f"   page={page or '<blank>'}; visible={seen or 'nothing recognised'}")

    def _wait_for_send_result(self):
        """A vanished Send button plus a live mailbox is UI confirmation.

        The Send button belongs to the compose window, so it disappears exactly
        when the compose closes. The Bcc, subject and body boxes are **not**
        used as the signal: Outlook can re-render them after a send, which reads
        as "still composing" when the mail has already gone.

        Outlook needs a moment to close the compose after Send, so the first
        thing this does is wait UI_SEND_SUCCESS_SETTLE (2s) and only then look.
        Checking instantly would read the button that is still on screen as
        "still sending" and burn poll cycles for nothing.

        This is UI evidence, never proof of delivery.
        """
        # Settle first, then look — the wait is per browser, each worker has its
        # own driver and none of the others are held up by it.
        time.sleep(UI_SEND_SUCCESS_SETTLE)

        deadline = time.monotonic() + UI_SEND_CONFIRM_TIMEOUT
        while time.monotonic() < deadline:
            failure = self._inspect_send_failure()
            if failure:
                return failure
            # Outlook's own "message sent" status is positive proof, and unlike
            # the vanished-editor check it survives a card opening over compose.
            if self.utils.safe_find_any(self.loc.get_locators("SEND_CONFIRMATION"),
                                        timeout=0, skip_loading_check=True):
                print("Send confirmed by Outlook's sent status.")
                return True
            # Still showing Send means the compose is still open: keep waiting,
            # and only this browser waits — each worker has its own driver.
            send_button = self.utils.safe_find_any(
                self.loc.get_locators("SEND_BUTTON"), timeout=0, skip_loading_check=True
            )
            mailbox = self.utils.safe_find_any(
                self.loc.get_locators("LOGIN_SUCCESS_INDICATORS"), timeout=0, skip_loading_check=True
            )
            # The settle already happened above, so a gone Send button is
            # confirmation now — no second waiting period. One last look for an
            # error card first: Outlook can close the compose and only then
            # report a rejection, and calling that a success would mark its
            # recipients USED for a message that never went out.
            if send_button is None and mailbox is not None:
                late_failure = self._inspect_send_failure()
                if late_failure:
                    return late_failure
                print("Send confirmed: the Send button is gone.")
                return True
            self._handle_unexpected_modal()
            time.sleep(UI_POLL_INTERVAL)
        print("Send was attempted but not confirmed; recipient batch requires review.")
        return "SEND_UNCONFIRMED"

    def _handle_attachment_reminder(self):
        """Check for 'Attachment reminder' popup and click Send if found."""
        try:
            return self._click_send(timeout=1.0, locator_key="ATTACHMENT_REMINDER_SEND")
        except LedgerError:
            raise
        except Exception:
            return False

    def _handle_inline_images_modal(self):
        """Handle the 'Please wait to send — inline images are still loading' modal.

        Outlook shows this blocking dialog when the body has inline images. The
        rendered body strips images, so this should rarely fire; if it does, we
        click its scoped OK control and preserve the draft for review.
        Returns True when the modal was present (the email did NOT send).
        """
        try:
            modal = self.utils.safe_find_any(
                self.loc.get_locators("INLINE_IMAGES_MODAL"), timeout=0.5, skip_loading_check=True
            )
            if modal:
                self.utils.safe_click_any(
                    self.loc.get_locators("INLINE_IMAGES_OK"), timeout=1.5, skip_loading_check=True
                )
                return True
        except Exception as e:
            pass
        return False

    def _handle_missing_subject(self, subject):
        """Check for 'Missing subject' popup, click 'Don't send', fill subject and return True."""
        try:
            if self.utils.safe_find_any(self.loc.get_locators("MISSING_SUBJECT_MODAL"), timeout=1.5):
                if self.utils.safe_click_any(self.loc.get_locators("MISSING_SUBJECT_DONT_SEND"), timeout=2):
                    subject_input = self._retry_find("SUBJECT_FIELD", retries=2)
                    if subject_input:
                        subject_input.click()
# ADDED to clean the BCC if there was any issue to send mail 
                        # TEST: Using send_keys() instead of clipboard paste to check speed
                        # self._copy_to_clipboard(subject)
                        # self._paste_clipboard_to_element(subject_input, use_tab=True)
                        return self._fill_field_via_sendkeys(subject_input, subject, "Subject refill", use_tab=True)
        except Exception:
            pass
        return False

    def _retry_send_after_missing_subject(self):
        """Helper to retry sending the email after refilling a missing subject."""
        if not self._click_send(timeout=5):
            print("❌ Send button missing after subject refill")
            return False
        self._handle_attachment_reminder()
        return True

    def _click_send(self, timeout, *, locator_key="SEND_BUTTON"):
        """The single native submission boundary, including modal Send controls."""
        if locator_key not in {"SEND_BUTTON", "ATTACHMENT_REMINDER_SEND"}:
            raise ValueError("Unknown Send-capable locator")
        self._send_not_invoked = False
        if self._batch_ledger is None:
            return self.utils.safe_click_any(self.loc.get_locators(locator_key), timeout=timeout)

        batch_id = self._active_batch
        # Arm commits before lookup, or validates the same already-armed batch
        # on a modal retry. It also validates campaign/run ownership and stops
        # the entire run if persistence cannot establish this boundary.
        self._batch_ledger.arm(batch_id)

        def before_click():
            # Recheck after lookup/overlay waits, immediately before every native
            # invocation. A different worker may have stopped persistence.
            self._batch_ledger.check_ready()
            if self._active_batch != batch_id:
                self._batch_ledger.failed.set()
                raise LedgerError("Active batch changed during Send lookup")
            self._send_attempted = True
            self._send_not_invoked = False

        clicked = self.utils.safe_click_any(
            self.loc.get_locators(locator_key), timeout=timeout, before_click=before_click)
        # Only a completed search with no invocation supplies this evidence.
        # Exceptions and an earlier modal-triggering click cannot supply it.
        self._send_not_invoked = clicked is False and not self._send_attempted
        return clicked

    def _format_to_email(self, to_email):
        """TO must be a single email id."""
        if isinstance(to_email, (list, tuple)):
            for item in to_email:
                item_str = str(item).strip()
                if item_str:
                    return item_str
            return ""
        return str(to_email or "").strip()

    def _fill_recipient_field(self, field_name, value):
        try:
# For BCC, check visibility and click button if needed
            if field_name == "BCC_FIELD":
                for bcc_attempt in range(3):
                    if self.utils.safe_find_any(self.loc.get_locators("BCC_FIELD"), timeout=0):
                        break
                    # Click the Bcc toggle to reveal the inline field
                    self.utils.safe_click_any(self.loc.get_locators("BCC_BUTTON"), timeout=3)
                    # If the click accidentally opened the 'Add recipients' picker, close it
                    self._handle_unexpected_modal()
                    # Wait for BCC field to actually appear (not just a static sleep)
                    bcc_appeared = self.utils.safe_find_any(self.loc.get_locators("BCC_FIELD"), timeout=3)
                    if bcc_appeared:
                        break
            self._handle_unexpected_modal()

# Retry with JS Fallback (auto-lookup from locators.json)
            input_element = self._retry_find(field_name, timeout=2.0, retries=5, recipient=True)

            if not input_element:
                print(f"❌ {field_name} not found")
                return False

            if not self.utils.safe_click_any(self.loc.get_locators(field_name), timeout=3):
                return self._compose_field_failed(field_name, "the field could not be focused")
            input_element = self._retry_find(field_name, timeout=2, recipient=True)
            if input_element is None:
                return self._compose_field_failed(field_name, "the field disappeared after focus")

            value_str = str(value or "").strip()
            if not value_str:
                print(f"❌ {field_name} value is empty")
                return False

            if field_name == "BCC_FIELD":
                return self._clipboard_copy_and_paste(value_str, input_element, use_enter=True)
            if not self._fill_field_via_sendkeys(input_element, value_str, field_name):
                return False
            input_element.send_keys(Keys.ENTER)
            return True
            
        except Exception as e:
            print(f"❌ {field_name} failed: {e}")
            # self.utils._take_screenshot(f"{field_name}_failure")
            return False

    def _check_daily_limit(self):
        """Recognize explicit sending-limit text, not a generic send failure."""
        try:
            msg = self.utils.safe_find_any(self.loc.get_locators("DAILY_LIMIT_REACHED"), timeout=0, skip_loading_check=True)
            if msg:
                return True
        except Exception:
            pass
        return False

    def _inspect_send_failure(self):
        """Inspect the error card's More details before classifying a limit.

        Never dismiss the notification or press Retry/Send. Unknown failures keep
        the batch on review hold rather than recording success or a guessed limit.
        """
        if self._check_daily_limit():
            return "LIMIT_REACHED"
        if self.utils.safe_find_any(self.loc.get_locators("SEND_ERROR"), timeout=0,
                                    skip_loading_check=True) is None:
            return None
        if self.utils.safe_click_any(self.loc.get_locators("SEND_ERROR_DETAILS"), timeout=0,
                                     skip_loading_check=True):
            limit = self.utils.safe_find_any(
                self.loc.get_locators("DAILY_LIMIT_REACHED"),
                timeout=UI_SEND_ERROR_DETAILS_TIMEOUT, skip_loading_check=True,
            )
            if limit is not None:
                return "LIMIT_REACHED"
        print("Outlook reported a send failure without a confirmed sending-limit reason.")
        return "SEND_UNCONFIRMED"

# ---------------------------------------------------------
# COMPOSE + SEND
# ---------------------------------------------------------
    def _compose_and_send(self, to_email, bcc_payload, subject, body, check_limit=True, send=True):
        """send=False fills and verifies every field, then stops before Send ("DRAFT_READY")."""
        self._send_attempted = False
        self._send_not_invoked = False
        self._safe_action()
        # Outlook's sending-limit notice can already be on screen from an earlier
        # send. Catching it here marks the sender L(<mails sent>) instead of
        # spending a whole compose-and-fill cycle, and a failure strike, on a
        # mailbox that cannot send anything more today.
        #
        # check_limit is the cadence from the caller: emails 1, 2, 3 then every
        # 5th. It was previously passed in and never read, so this proactive
        # check never ran and the limit was only ever noticed after a send had
        # already failed.
        if check_limit and self._check_daily_limit():
            print("Sending-limit notice already on screen; not composing another message.")
            return "LIMIT_REACHED"
        if not str(subject or "").strip() or not str(getattr(body, "text", body) or "").strip():
            print("Subject/body is empty; nothing was sent.")
            return False
        if not self._start_new_mail():
            # A mailbox that refuses to open a new message is very often one
            # that has hit its daily limit: Outlook keeps the banner up and
            # saves further messages to Drafts. Check before spending strikes
            # and reloads on an account that is simply done for the day.
            if self._check_daily_limit():
                print("Sending limit reached; not opening another message.")
                return "LIMIT_REACHED"
            print("❌ Could not open a new mail window; nothing was sent.")
            self._new_mail_diagnostics()
            # Distinct from a send failure: the surface never opened, so the
            # caller can reload and retry instead of spending a strike.
            return "COMPOSE_UNAVAILABLE"
# TO
        if config.TO_FIELD:
            to_value = self._format_to_email(to_email)
            if not to_value:
                print("❌ TO email is missing")
                return False
            if not self._fill_recipient_field("TO_FIELD", to_value):
                return False
        else:
            # A reused draft can hold a previous To recipient. Never send if
            # we cannot clear a visible To input before filling Bcc.
            to_input = self._retry_find("TO_FIELD", retries=2)
            if to_input is None:
                print("❌ TO field missing; cannot verify that the draft is clear")
                return False
            try:
                to_input.click()
                if not clear_input(to_input):
                    return self._compose_field_failed("To", "the field could not be cleared")
                if not self._field_is_empty(to_input):
                    return self._compose_field_failed("To", "the field could not be verified empty")
            except Exception as exc:
                return self._compose_field_failed("To", f"checking the field raised {type(exc).__name__}")

# BCC
        bcc_value = str(bcc_payload or "").strip()
        if not bcc_value:
            print("❌ BCC payload is empty")
            return False
        if not self._fill_recipient_field("BCC_FIELD", bcc_value):
            return False

# SUBJECT
        subject_input = self._retry_find("SUBJECT_FIELD", retries=2)
        
        if not subject_input:
            print("❌ Subject field missing")
            return False

        if not self.utils.safe_click_any(self.loc.get_locators("SUBJECT_FIELD"), timeout=3):
            return self._compose_field_failed("Subject", "the field could not be focused")
        subject_input = self._retry_find("SUBJECT_FIELD", timeout=3)
        if subject_input is None:
            return self._compose_field_failed("Subject", "the field disappeared after focus")

        if not self._fill_field_via_sendkeys(subject_input, subject, "Subject", use_tab=True):
            return False

# BODY
        body_input = self._retry_find("BODY_FIELD", retries=2)

        if not body_input:
            print("❌ Body field missing")
            return False

        if not self.utils.safe_click_any(self.loc.get_locators("BODY_FIELD"), timeout=3):
            return self._compose_field_failed("Body", "the editor could not be focused")
        body_input = self._retry_find("BODY_FIELD", timeout=3)
        if body_input is None:
            return self._compose_field_failed("Body", "the editor disappeared after focus")

        # Type the template's text into Outlook's HTML editor using the original
        # send_keys method. Clipboard paste is reserved for Bcc; HTML source is
        # not typed as markup and no HTML insertion fallback is used here.
        body_text = getattr(body, "text", body)
        if not self._fill_field_via_sendkeys(body_input, body_text, "Body"):
            return False

# Verify the rendered values before clicking Send.
        self._handle_unexpected_modal()
        subject_input = self.utils.safe_find_any(self.loc.get_locators("SUBJECT_FIELD"), timeout=3)
        body_input = self.utils.safe_find_any(self.loc.get_locators("BODY_FIELD"), timeout=3)
        if subject_input is None:
            return self._compose_field_failed("Subject", "the field disappeared before verification")
        if body_input is None:
            return self._compose_field_failed("Body", "the editor disappeared before verification")
        if (subject_input.get_attribute("value") or "").strip() != str(subject).strip():
            return self._compose_field_failed("Subject", "the displayed value did not match the expected value")
        if not (body_input.get_attribute("textContent") or "").strip():
            return self._compose_field_failed("Body", "the editor was empty after typing")

        if not send:
            return "DRAFT_READY"   # no-send check: nothing armed, Send never touched

# SEND
        # The durable marker must commit before the helper can invoke Send.
        # Arming is not evidence that the native Send action was invoked.
        if self._batch_ledger is not None:
            self._batch_ledger.prepare(self._active_batch)
        if not self._click_send(timeout=10):
            print("❌ Send control did not confirm a successful click.")
            return False
        self._send_attempted = True

# --- INLINE IMAGES LOADING MODAL (blocks the send) ---
        if self._handle_inline_images_modal():
            return "SEND_UNCONFIRMED"

# --- ATTACHMENT REMINDER HANDLING ---
        self._handle_attachment_reminder()
        
# --- MISSING SUBJECT REMINDER HANDLING ---
        if self._handle_missing_subject(subject):
            if not self._retry_send_after_missing_subject():
                return "SEND_UNCONFIRMED"
        
        self._safe_action()

        return self._wait_for_send_result()

# ---------------------------------------------------------
# MAIN LOOP
# ---------------------------------------------------------
    def _update_recipient_status(self, rows, status):
        if self._batch_ledger is None:
            self.recipient_mgr.update_batch_status(rows, status)

    def send_process(self, start_round=1):
        if self.sender_session is not None:
            start_round = 1  # compatibility strings never establish activated progress
            iterations = self.sender_session.work_iterations()
        else:
            count_to_send = random.randint(config.EMAILS_PER_ACCOUNT_MIN, config.EMAILS_PER_ACCOUNT_MAX)
            iterations = range(start_round, count_to_send + 1)
        
        sent_count_session = 0
        consecutive_failures = 0

        for i in iterations:
            # Pause/stop is honoured only here, before any batch is reserved.
            if not run_control.checkpoint():
                if self.sender_session is None and sent_count_session == 0:
                    return False, 0  # nothing sent: the account stays retryable
                break
            if not self._is_driver_alive():
                print("💀 Driver is dead. Exiting sender cleanly.")
                self._capture_failed_checker('driver not responding', classification='DRIVER_DEAD')
                if self.sender_session is not None:
                    self.sender_session.stop('SESSION_FAILED','DRIVER_UNAVAILABLE')
                return False, sent_count_session

            # Apply the saved delay only between attempts, never after the last mail.
            if i > start_round and config.EMAIL_DELAY_SECONDS:
                time.sleep(config.EMAIL_DELAY_SECONDS)
                self._safe_action()

            # Clear a stale Add Recipients picker before allocating the next
            # recipient batch. This runs once for every new mail.
            self._handle_unexpected_modal()


            
            batch_size = random.randint(config.BCC_PER_EMAIL_MIN, config.BCC_PER_EMAIL_MAX)
            if self._batch_ledger is not None:
                if self.sender_session is not None:
                    batch = self._batch_ledger.reserve(self.sender_row, batch_size, sender_session=self.sender_session)
                else:
                    batch = self._batch_ledger.reserve(self.sender_row, batch_size)
                self._active_batch = batch.id if batch else None
                bcc_payload, rows = (batch.payload, list(batch.recipient_ids)) if batch else ("", [])
            else:
                bcc_payload, rows = self.recipient_mgr.get_batch_recipients_payload(batch_size, self.sender_row or 0)

            if not bcc_payload:
                print(f"❌ BCC payload is empty for {self.current_email}")
                if self.sender_session is not None:
                    self.sender_session.stop(self.sender_session.reservation_stop or 'NO_RECIPIENTS')
                return False, sent_count_session

            try:
                subject = self.content_mgr.get_random_subject()
                # RenderedBody carries template text for the send_keys body path.
                body = self.content_mgr.get_random_template()
            except Exception:
                if self._batch_ledger is not None:
                    self._batch_ledger.record_result(self._active_batch, False)
                raise
            
# Check on 1st, 2nd, 3rd, then every 5th. When recovery is on the cadence
# comes from SendPolicy (identical formula); otherwise the inline legacy one.
            if self._recovery_enabled:
                check_limit = self._recovery.send.should_check_limit(i)
            else:
                check_limit = (i % 5 == 1) or (i <= 3)
            self._send_attempted = False
            self._send_not_invoked = False
            last_exc = None
            self._last_unfound_locator = None
            try:
                result = self._compose_and_send(self.to_email_id, bcc_payload, subject, body, check_limit=check_limit)
            except LedgerError:
                raise
            except Exception as exc:
                print(f"Compose/send interrupted: {type(exc).__name__}")
                last_exc = exc
                result = "SEND_UNCONFIRMED" if self._send_attempted else False

            if self._batch_ledger is not None:
                result = self._batch_ledger.record_result(
                    self._active_batch, result, send_not_invoked=self._send_not_invoked)
                if self.sender_session is not None:
                    self.sender_session.refresh_projection()

            # A missing compose surface is a page problem, not an account
            # problem. Reload and try again before this counts against the
            # sender's three strikes.
            if result == "COMPOSE_UNAVAILABLE":
                if self._recover_mailbox("compose unavailable"):
                    self._update_recipient_status(rows, None)
                    continue
                result = False      # recovery exhausted → normal failure path

            if result == "SEND_UNCONFIRMED":
                # The Send click landed but the outcome could not be read, so
                # this batch is quarantined and NEVER resent — Outlook may well
                # have delivered it, and a retry would duplicate the mail.
                self._update_recipient_status(rows, "SEND_UNCONFIRMED")
                print("Batch held for Sent Items review; it will not be resent.")
                # A stuck compose is usually just a stuck page. Reload and carry
                # on with the NEXT batch: the held one is never re-offered, so no
                # duplicate can come of it. Bounded by the reload budget, so
                # repeated unconfirmed sends still end the session.
                if self._recover_mailbox("send result unconfirmed"):
                    continue
                print("Stopping this sender session.")
                self._capture_failed_checker('send result unconfirmed; mailbox recovery exhausted', classification='SEND_UNCONFIRMED')
                if self.sender_session is not None:
                    self.sender_session.stop('CAPACITY_HELD','SEND_UNCONFIRMED')
                return False, sent_count_session

# LIMIT REACHED HANDLING
            if result == "LIMIT_REACHED":
                if self.sender_session is not None:
                    self.sender_session.stop('DAILY_LIMIT')
                print(f"🛑 limit reached for {self.current_email} -> Marking L({sent_count_session})")
                if self._recovery_enabled:
                    action = self._recovery.resolve(
                        DailyLimitReachedError(),
                        RecoveryContext(sent_count=sent_count_session),
                    )
                    self._record_recovery(action, policy="send", attempt=1, success=True)
                if self.sender_excel_mgr:
                     self.sender_excel_mgr.mark_sender_limit_reached(self.sender_row, sent_count_session)
                self._update_recipient_status(rows, None)
                return False, sent_count_session

# the people who were supposed to receive the failed email aren't accidentally marked as "emailed", so they can be targeted again later.
            if not result:
                consecutive_failures += 1
                account = getattr(self, "current_email", "") or "this account"
                print(f"❌ Send attempt failed for {account} (failure {consecutive_failures}/3).")
                self._update_recipient_status(rows, None) # Release recipients

                if self._recovery_enabled:
                    # DECISION from ComposePolicy (abort at >=3, mark plain count
                    # on partial success). EXECUTION (marking) stays here.
                    action = self._recovery.on_session_failure(consecutive_failures, sent_count_session)
                    self._record_recovery(
                        action, policy="sender_session", attempt=consecutive_failures,
                        success=action.kind is ActionKind.CONTINUE,
                    )
                    if action.kind is ActionKind.ABORT_SENDER:
                        if self.sender_session is not None:
                            self.sender_session.stop('SESSION_FAILED','CONSECUTIVE_SEND_FAILURES')
                        print(f"🛑 Three failures in a row for {getattr(self, 'current_email', '') or 'this account'}; moving to the next account.")
                        self._capture_failed_checker('three consecutive send failures', exception=last_exc, classification='CONSECUTIVE_SEND_FAILURES')
                        if action.mark_status is not None and self.sender_excel_mgr:
                            self.sender_excel_mgr.mark_sender_used(self.sender_row, sent_count_session)
                        return False, sent_count_session
                    continue  # CONTINUE — tolerate and retry next batch

                if consecutive_failures >= 3:
                     if self.sender_session is not None:
                         self.sender_session.stop('SESSION_FAILED','CONSECUTIVE_SEND_FAILURES')
                     print(f"🛑 Three failures in a row for {getattr(self, 'current_email', '') or 'this account'}; moving to the next account.")
                     self._capture_failed_checker('three consecutive send failures', exception=last_exc, classification='CONSECUTIVE_SEND_FAILURES')
                     # PARTIAL SUCCESS — mark with the plain count, same as full success
                     if sent_count_session > 0:
                        if self.sender_excel_mgr:
                            self.sender_excel_mgr.mark_sender_used(self.sender_row, sent_count_session)
                     else:
                        print("❌ Sending failed completely (0 sent).")
                     return False, sent_count_session
                else:
                    continue

# Success
            consecutive_failures = 0 # Reset counter on success
            self._update_recipient_status(rows, "USED")
            sent_count_session += 1

        if self.sender_session is not None:
            self.sender_session.loop_completed()
            return self.sender_session.outcome == 'TARGET_REACHED', sent_count_session
        return True, sent_count_session
