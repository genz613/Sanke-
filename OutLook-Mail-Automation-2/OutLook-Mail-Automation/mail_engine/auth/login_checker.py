import time
import logging
from urllib.parse import urlparse
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.common.exceptions import (
    ElementClickInterceptedException, ElementNotInteractableException,
    JavascriptException, NoSuchWindowException, StaleElementReferenceException,
    TimeoutException,
)
from mail_engine.auth.login_result import LoginResult
from mail_engine.config import LOGIN_MODE_STATE, config
from mail_engine.recovery.policies import TimeoutPolicy
from mail_engine.locators import Locators
from mail_engine.auth.login_utils import LoginUtils
from mail_engine.config import (
    UI_LOGIN_PAGE_TIMEOUT, UI_LOGIN_STEP_TIMEOUT, UI_LOGIN_ACTION_INTERVAL,
    UI_LOGIN_MAX_ACTION_ATTEMPTS, UI_POLL_INTERVAL,
)

class Login:
    # Public entry may redirect through regional marketing and mobile app cards.
    OUTLOOK_LOGIN_URL = "https://outlook.live.com/mail/"

    def __init__(self, driver):
        self.driver = driver
        self.loc = Locators()
        self.utils = LoginUtils(driver)
        self.account_blocked = False
        self.needs_verification = False
        # "human" (CAPTCHA/abuse gate), "otp" (code prompt) or "security_info"
        # (Microsoft's "Is your security info still accurate?" reminder, which
        # only the account owner may confirm). All mark NEED_VERIFICATION
        # today; the split lets a policy treat them differently later without
        # re-detecting the screens.
        self.verification_kind = None
        # Always present, so a caller reading it before a login attempt gets an
        # empty result rather than an AttributeError.
        self.result = LoginResult(engine=config.LOGIN_NAVIGATION_MODE)
        self._login_actions = {}

    def outlook_login(self, email, password):
        """Sign in with whichever engine this cohort is configured for.

        The external contract is unchanged: returns a bool and leaves
        ``account_blocked`` / ``needs_verification`` / ``verification_kind`` set.
        ``self.result`` additionally carries a normalised ``LoginResult`` for
        telemetry, tagged with which engine ran.
        """
        started = time.monotonic()
        self.account_blocked = self.needs_verification = False
        self.verification_kind = None
        self.result = LoginResult(engine=config.LOGIN_NAVIGATION_MODE)

        if config.LOGIN_NAVIGATION_MODE == LOGIN_MODE_STATE:
            success = self._login_with_navigator(email, password)
        else:
            success = self._login_legacy(email, password)

        self.result = LoginResult(
            success=success,
            blocked=self.account_blocked,
            needs_verification=self.needs_verification,
            verification_kind=self.verification_kind or "",
            error=self.result.error,
            engine=config.LOGIN_NAVIGATION_MODE,
            duration_seconds=time.monotonic() - started,
            detail=self.result.detail,
        )
        return success

    def _login_with_navigator(self, email, password):
        """Drive the state engine, and normalise what it reports.

        An internal engine failure is recorded and normalised to a retryable
        failure. It never falls back to the legacy path inside the same attempt:
        that would drive one live account twice and hide navigator defects. The
        next run picks an engine from cohort policy, not from this failure.
        """
        from mail_engine.locators import Locators, Navigator, REACHED, StateRegistry
        from mail_engine.recovery.exceptions import AccountBlockedError, NeedsVerificationError

        try:
            self._original_handles = set(self.driver.window_handles)
            self.driver.get(self.OUTLOOK_LOGIN_URL)
        except TimeoutException:
            print("Login navigation timed out; checking the rendered sign-in controls.")
        except Exception as exc:
            self.result = LoginResult(error=exc, detail="navigation failed")
            print(f"Login navigation failed: {type(exc).__name__}")
            return False

        try:
            locators = Locators()
            navigator = Navigator(self.driver, locators,
                                  registry=StateRegistry(locators=locators))
            outcome = navigator.run({"email": email, "password": password})
        except Exception as exc:
            # Engine defect, not a page verdict. Retryable, and logged as such.
            self.result = LoginResult(error=exc, detail=f"state engine failed: {type(exc).__name__}")
            logging.getLogger(__name__).exception("State navigation engine failed")
            return False

        trace = " -> ".join(outcome.trace.path()) if outcome.trace else ""
        self.result = LoginResult(error=outcome.error, detail=trace)

        if outcome.status == REACHED:
            return True
        if isinstance(outcome.error, AccountBlockedError):
            self.account_blocked = True
        elif isinstance(outcome.error, NeedsVerificationError):
            self.needs_verification = True
            self.verification_kind = getattr(outcome.error, "kind", "") or None
        return False

    def _login_legacy(self, email, password):
        """The five fixed steps. Unchanged; still the default path."""

        from selenium.common.exceptions import WebDriverException

        try:
            try:
                self._login_actions.clear()
                self._original_handles = set(self.driver.window_handles)
                self.driver.get(self.OUTLOOK_LOGIN_URL)
            except TimeoutException:
                # DOM controls may already be usable while remote assets still load.
                print("Login navigation timed out; checking the rendered sign-in controls.")
            except WebDriverException as e:
                print(f"❌ Proxy or Connection Error during initial load: {getattr(e, 'msg', str(e))}")
                return False

            # A URL alone does not prove that the mailbox has finished loading.
            if self._login_success():
                return True
            if not self._ensure_on_login_page():
                print("Login did not reach an editable credential form; see the stage diagnostics above.")
                return False

            if self._login_success():
                return True

            steps = [
                lambda: self._enter_email(email),
                lambda: self._click_next(),
                lambda: self._handle_password_selection(),
                lambda: self._enter_password(password),
                lambda: self._submit_password()    
            ]

            step_names = [
                "Email entry",
                "Next click",
                "Password selection",
                "Password entry",
                "Password submit"
            ]

            for step, name in zip(steps, step_names):
                if not step():
                    print(f"❌ Failed at step: {name}")
                    return False

            # Unified Post-Login Handler (Replaces Check Blocked -> Skip -> Yes -> Detect Home)
            if self._handle_post_login(email, password):
                return True
            
            if not (self.needs_verification or self.account_blocked):
                print("Login did not reach mailbox readiness within the post-login window.")
            return False

        except Exception as e:
            print(f"Login browser/connection failure: {type(e).__name__}")
            self._log_post_login_diagnostics("browser connection")
            return False

    def _wait_for_stage(self, predicate, timeout, stage):
        """A single deadline per transition; rerenders do not end the wait."""
        end = time.monotonic() + timeout
        while True:
            try:
                if self._terminal_login_state():
                    return False
                if predicate():
                    return True
            except NoSuchWindowException:
                self._switch_to_sign_in_window(getattr(self, "_original_handles", set()))
            except StaleElementReferenceException:
                # A new auth document/tab can replace the one being inspected.
                pass
            except JavascriptException:
                # Same class: the document went away mid-lookup. Keep polling
                # within this stage's deadline rather than failing the account.
                pass
            remaining = end - time.monotonic()
            if remaining <= 0:
                if self._check_any_locator("IDENTITY_VERIFICATION", timeout=0):
                    self.needs_verification = True
                    # Keep a kind already recorded; an unlabeled code prompt is "otp".
                    self.verification_kind = self.verification_kind or "otp"
                    print("Login requires account verification; recording NEED_VERIFICATION.")
                print(f"Login wait expired at {stage} ({timeout:g}s).")
                self._log_post_login_diagnostics(stage)
                return False
            time.sleep(min(UI_POLL_INTERVAL, remaining))

    def _terminal_login_state(self):
        if self._is_human_verification():
            self.needs_verification = True
            self.verification_kind = "human"
            print("Human-verification challenge detected; recording NEED_VERIFICATION.")
            return True
        # The security-info reminder is a distinct account-owner confirmation
        # screen. It is only recognised: nothing here clicks "Looks good!" or
        # "Update now", because the owner must confirm their own security info.
        if self._is_security_info_reminder():
            self.needs_verification = True
            self.verification_kind = "security_info"
            print("Security-info confirmation page detected; recording NEED_VERIFICATION.")
            return True
        # A code prompt ends the stage on the poll that sees it, but only when
        # the account has no way forward. Microsoft's "Verify your email" card
        # commonly ships a "Use your password" escape hatch, and that path still
        # signs in — _handle_password_selection clicks it and the flow resumes.
        # Ending the stage there would mark a healthy account NEED_VERIFICATION.
        # With no password route on offer, waiting cannot clear the prompt, so
        # the stage stops now instead of holding the slot for the full timeout.
        if self._check_any_locator("IDENTITY_VERIFICATION", timeout=0):
            password_route = (
                self._check_any_locator("USE_PASSWORD", timeout=0)
                or self._check_any_locator("PASSWORD_FIELD", timeout=0)
            )
            if not password_route:
                self.needs_verification = True
                self.verification_kind = "otp"
                print("Verification code prompt detected; recording NEED_VERIFICATION.")
                return True
        if self._check_account_blocked():
            self.account_blocked = True
            print("Account lock/block detected; recording BLOCKED.")
            return True
        error = self.utils.safe_find_any(self.loc.get_locators("LOGIN_ERROR"), timeout=0, skip_loading_check=True)
        if error is not None and error.text.strip():
            print("Microsoft rejected the sign-in details.")
            return True
        return False

    def _try_login_action(self, key):
        """Retry a no-op action at most three times, separately on each page."""
        url = urlparse(self.driver.current_url or "")
        signature = (self.driver.current_window_handle, url.hostname, url.path, key)
        count, last = self._login_actions.get(signature, (0, float("-inf")))
        if count >= UI_LOGIN_MAX_ACTION_ATTEMPTS or time.monotonic() - last < UI_LOGIN_ACTION_INTERVAL:
            return False
        clicked = self.utils.safe_click_any(self.loc.get_locators(key), timeout=0, skip_loading_check=True)
        if clicked:
            self._login_actions[signature] = (count + 1, time.monotonic())
            logging.getLogger(__name__).debug("Login transition: %s", key.lower().replace('_', ' '))
        return clicked

    def _ensure_on_login_page(self):
        """Follow Sign in / Continue cards and auth tabs until email is editable."""
        original_handles = getattr(self, "_original_handles", set(self.driver.window_handles))

        def ready():
            self._switch_to_sign_in_window(original_handles)
            host = urlparse(self.driver.current_url or "").hostname or ""
            if host in {"login.live.com", "login.microsoftonline.com"}:
                if self._check_any_locator("IDENTITY_VERIFICATION", timeout=0):
                    return False  # A recovery-email box is not the username box.
                field = self.utils.safe_find_any(self.loc.get_locators("EMAIL_FIELD"), timeout=0,
                                                 skip_loading_check=True)
                return field is not None and field.is_enabled() and field.get_attribute("readonly") is None
            if self._login_success():
                return True
            if host in {"outlook.live.com", "www.microsoft.com", "microsoft.com", "www.outlook.com"}:
                if self._try_login_action("CONTINUE_TO_SIGN_IN"):
                    return False
                self.utils.dismiss_known_overlays(self.loc)
                self._try_login_action("SIGN_IN")
            return False

        return self._wait_for_stage(ready, UI_LOGIN_PAGE_TIMEOUT, "sign-in page")

    def _switch_to_sign_in_window(self, original_handles):
        """Prefer auth tabs; also follow a new regional landing tab and late redirects."""
        handles = list(self.driver.window_handles)
        if not handles:
            raise NoSuchWindowException("No browser windows remain")
        try:
            current = self.driver.current_window_handle
            current_host = urlparse(self.driver.current_url or "").hostname
            if current_host in {"login.live.com", "login.microsoftonline.com"}:
                return False
        except NoSuchWindowException:
            current = None
        landing = None
        # Search newest tabs first, skipping tabs that existed before navigation.
        for handle in reversed(handles):
            if handle in original_handles and handle != current:
                continue
            try:
                self.driver.switch_to.window(handle)
                host = urlparse(self.driver.current_url or "").hostname
                if host in {"login.live.com", "login.microsoftonline.com",
                            "outlook.live.com", "outlook.office.com", "outlook.office365.com"}:
                    return handle != current
                if handle not in original_handles and host in {"www.microsoft.com", "microsoft.com", "www.outlook.com"}:
                    landing = landing or handle
            except NoSuchWindowException:
                continue
        target = landing or (current if current in handles else handles[0])
        self.driver.switch_to.window(target)
        return target != current

    def _enter_email(self, email):
        """Step 2: Enter Email"""
        return self._enter_text_field("EMAIL_FIELD", email, fallback_key="EMAIL_FIELD_FALLBACK", primary_name="loginfmt")

    def _click_next(self):
        """Submit the username step, never a recovery-email Send code form."""
        def submit():
            if self._check_any_locator("IDENTITY_VERIFICATION", timeout=0):
                return False
            if self.utils.safe_find_any(self.loc.get_locators("EMAIL_FIELD"), timeout=0) is None:
                return False
            return self._try_login_action("NEXT_BUTTON")

        return self._wait_for_stage(submit, UI_LOGIN_STEP_TIMEOUT, "email submit")

    def _handle_password_selection(self):
        """Wait for Password, choosing the supported password option when offered."""
        def ready():
            if self.utils.safe_find_any(self.loc.get_locators("PASSWORD_FIELD"), timeout=0):
                return True
            if self.utils.safe_find_any(self.loc.get_locators("USE_PASSWORD"), timeout=0):
                self._try_login_action("USE_PASSWORD")
            else:
                self._try_login_action("PASSKEY_BYPASS")
            return False

        return self._wait_for_stage(ready, UI_LOGIN_STEP_TIMEOUT, "password choice")

    def _enter_text_field(self, locator_key, text, fallback_key=None, primary_name=None,
                          timeout=UI_LOGIN_STEP_TIMEOUT, retry=True):
        """Reacquire editable credential fields across document transitions."""
        locators = [(By.NAME, primary_name)] if primary_name else []
        locators.extend(self.loc.get_locators(locator_key))
        if fallback_key:
            locators.extend(self.loc.get_locators(fallback_key))

        def fill():
            if urlparse(self.driver.current_url or "").hostname not in {"login.live.com", "login.microsoftonline.com"}:
                return False
            if locator_key == "EMAIL_FIELD" and self._check_any_locator("IDENTITY_VERIFICATION", timeout=0):
                return False
            field = self.utils.safe_find_any(locators, timeout=0, skip_loading_check=True)
            if field is None or not field.is_enabled() or field.get_attribute("readonly") is not None:
                return False
            try:
                field.click()
                field.clear()
                field.send_keys(text)
                return field.get_attribute("value") == str(text)
            except (ElementClickInterceptedException, ElementNotInteractableException):
                self.utils.dismiss_known_overlays(self.loc)
                return False

        return self._wait_for_stage(fill, timeout, locator_key.lower())

    def _enter_password(self, password, retry=True):
        return self._enter_text_field("PASSWORD_FIELD", password)

    def _submit_password(self, timeout=UI_LOGIN_STEP_TIMEOUT):
        """Submit only from the current password field, never a desktop hotkey."""
        def submit():
            field = self.utils.safe_find_any(self.loc.get_locators("PASSWORD_FIELD"), timeout=0)
            if field is None or not field.is_enabled():
                return False
            field.send_keys(Keys.RETURN)
            return True

        return self._wait_for_stage(submit, timeout, "password submit")

    # -------------------------------------------------------------------------
    # IMPROVED LOGIN LOGIC (User Requested)
    # -------------------------------------------------------------------------
    def _check_account_blocked(self):
        """Check for EXPLICIT block messages."""
        return self._check_any_locator("BLOCKED_INDICATORS")

    def _login_success(self):
        """Require both an Outlook mailbox route and rendered mailbox controls."""
        return self._is_on_mailbox_url() and self._check_any_locator("LOGIN_SUCCESS_INDICATORS", timeout=0)

    def _is_on_mailbox_url(self):
        """True when the browser is on the actual OWA mailbox (post-login)."""
        try:
            url = urlparse(self.driver.current_url or "")
        except Exception:
            return False
        return url.hostname in {"outlook.live.com", "outlook.office.com", "outlook.office365.com"} and (
            url.path.lower().rstrip("/") in {"/mail", "/owa"}
            or url.path.lower().startswith(("/mail/", "/owa/"))
        )

    def _is_human_verification(self):
        """Detect Microsoft's 'prove you're human' / abuse challenge page.

        This is an anti-automation gate that cannot (and will not) be solved
        here — we only recognize it so the account is marked NEED_VERIFICATION
        and skipped, instead of eating the full 60s timeout + retries.
        """
        try:
            url = (self.driver.current_url or "").lower()
        except Exception:
            url = ""
        if "account.live.com/abuse" in url or "/abuse?" in url:
            return True
        return self._check_any_locator("HUMAN_VERIFICATION")

    def _is_security_info_reminder(self):
        """Detect Microsoft's 'Is your security info still accurate?' page.

        Matches the account.live.com/proofs/remind route or the page heading.
        Detection only; this page is never confirmed or dismissed here.
        """
        try:
            url = urlparse(self.driver.current_url or "")
            if url.hostname == "account.live.com" and url.path.lower().rstrip("/") == "/proofs/remind":
                return True
        except Exception:
            pass
        return self._check_any_locator("SECURITY_INFO_REMINDER")

    def _handle_post_login(self, email, password, retry_count=0):
        # The full policy budget is shared by every intermediate card. No recursion
        # restarts the deadline, and Yes/Skip never proves mailbox readiness.
        password_switch_requested = False

        def ready():
            nonlocal password_switch_requested
            self.utils.dismiss_known_overlays(self.loc)
            if self._login_success():
                return True
            if password_switch_requested:
                field = self.utils.safe_find_any(self.loc.get_locators("PASSWORD_FIELD"), timeout=0)
                if field is not None:
                    if self._enter_text_field("PASSWORD_FIELD", password, timeout=0):
                        self._submit_password(timeout=0)
                    password_switch_requested = False
            elif self._try_login_action("USE_PASSWORD"):
                password_switch_requested = True
                return False
            for key in ("TERMS_UPDATE_NEXT", "YES_BUTTON", "SKIP_FOR_NOW", "SKIP_GENERIC", "CONTINUE_TO_SIGN_IN"):
                if self._try_login_action(key):
                    break
            return False

        return self._wait_for_stage(ready, TimeoutPolicy().timeout_for("post_login"), "mailbox readiness")

    def _log_post_login_diagnostics(self, stage="mailbox readiness"):
        """Print useful failure evidence without credentials or URL query tokens."""
        try:
            url = urlparse(self.driver.current_url or "")
            state = self.driver.execute_script("return document.readyState")
            visible = [key for key in ("SIGN_IN", "CONTINUE_TO_SIGN_IN", "EMAIL_FIELD", "USE_PASSWORD",
                                       "PASSWORD_FIELD", "STAY_SIGNED_IN", "TERMS_UPDATE_NEXT",
                                       "IDENTITY_VERIFICATION", "LOGIN_SUCCESS_INDICATORS")
                       if self._check_any_locator(key, timeout=0)]
            print(f"Login diagnostics: stage={stage}; page={url.hostname}{url.path}; "
                  f"readyState={state}; windows={len(self.driver.window_handles)}; visible={visible}")
        except Exception as exc:
            print(f"Login diagnostics unavailable: {type(exc).__name__}")

    def _check_any_locator(self, key, timeout=0):
        """Helper to check if any locator for a key is present."""
        return self.utils.safe_find_any(
            self.loc.get_locators(key), timeout=timeout, skip_loading_check=True
        ) is not None
