"""Visibility-aware Selenium lookups and bounded, scoped overlay recovery."""

import time

from selenium.common.exceptions import (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    JavascriptException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from mail_engine.config import UI_MAX_OVERLAY_DISMISSALS, UI_POLL_INTERVAL, UI_POPUP_TIMEOUT


class LoginUtils:
    def __init__(self, driver):
        self.driver = driver
        self._dismissing_overlay = False

    @staticmethod
    def _visible(element):
        return element.is_displayed() and element.get_attribute("aria-hidden") != "true"

    def _candidates(self, locators, clickable=False):
        seen = set()
        for by, value in locators:
            try:
                found = self.driver.find_elements(by, value)
            except JavascriptException:
                # Firefox evaluates locators in page script. While a document is
                # unloading — which Microsoft's auth flow does constantly — that
                # can fail transiently ("dead object"). It means "the DOM moved,
                # look again", exactly like a stale element, not that the account
                # failed. The caller's bounded wait retries; a persistent problem
                # still ends as a normal timeout.
                continue
            except StaleElementReferenceException:
                continue
            for element in found:
                try:
                    if element.id in seen:
                        continue
                    seen.add(element.id)
                    if not self._visible(element):
                        continue
                    if clickable and (not element.is_enabled() or element.get_attribute("aria-disabled") == "true"):
                        continue
                    yield element
                except StaleElementReferenceException:
                    continue

    def _loading(self):
        return any(self._candidates([(By.ID, "loadingScreen")]))


    def wait_for_absence(self, locators, timeout=10):
        try:
            WebDriverWait(self.driver, timeout, poll_frequency=UI_POLL_INTERVAL).until(
                lambda _: not any(self._candidates(locators))
            )
            return True
        except TimeoutException:
            return False


    def safe_find_any(self, locators, timeout=10, skip_loading_check=False):
        """Poll all strategies/matches in one budget, ignoring hidden duplicates."""
        def find(_):
            if not skip_loading_check and self._loading():
                return False
            return next(self._candidates(locators), False)

        try:
            return WebDriverWait(self.driver, timeout, poll_frequency=UI_POLL_INTERVAL).until(find)
        except (TimeoutException, StaleElementReferenceException):
            return None

    def safe_click(self, by, value, timeout=10, skip_loading_check=False):
        return self.safe_click_any([(by, value)], timeout, skip_loading_check)

    def safe_click_any(self, locators, timeout=10, skip_loading_check=False, *, before_click=None):
        """Use native clicks; reacquire on rerender and recover known blockers.

        A blocked click never falls back to JavaScript or clicks behind a dialog.
        Loading and overlay recovery share the caller's deadline.
        ``before_click`` observes each native action before invocation; failures
        from this guard propagate, rather than being treated as lookup failures.
        """
        deadline = time.monotonic() + timeout

        def click(_):
            if not skip_loading_check and self._loading():
                return False
            for element in self._candidates(locators, clickable=True):
                if before_click is not None:
                    before_click()
                try:
                    element.click()
                    return True
                except (ElementClickInterceptedException, ElementNotInteractableException):
                    if not self._dismissing_overlay:
                        self.dismiss_known_overlays(timeout=max(0, deadline - time.monotonic()))
                    return False
                except StaleElementReferenceException:
                    continue
            return False

        try:
            return WebDriverWait(self.driver, timeout, poll_frequency=UI_POLL_INTERVAL).until(click)
        except TimeoutException:
            return False

    def dismiss_known_overlays(self, locators=None, timeout=UI_POPUP_TIMEOUT):
        """Close recognized optional UI and confirm the container vanished.

        The screens swept, and their dismiss controls, come from the registry's
        INTERSTITIAL_SEQUENCE, so recognising a new Outlook card is a
        locators.json edit. Compose, verification and send warnings are excluded
        by those locators themselves, and an unrelated Close/Cancel control is
        never reachable because every action locator is scoped inside its own
        container. No Escape, refresh, DOM removal or cross-frame clicks.
        """
        from mail_engine.locators import Locators

        locators = locators or Locators()
        sequence = getattr(locators, "get_interstitials", None)
        sequence = sequence() if sequence else list(Locators.DEFAULT_INTERSTITIALS)
        # A key that is absent or still an empty stub skips its screen.
        resolve = getattr(locators, "get_locators_safe", locators.get_locators)

        deadline = time.monotonic() + timeout
        dismissed = False
        self._dismissing_overlay = True
        try:
            for _ in range(UI_MAX_OVERLAY_DISMISSALS):
                progressed = False
                for container_key, action_key in sequence:
                    if time.monotonic() >= deadline:
                        return dismissed
                    container_locators = resolve(container_key)
                    action_locators = resolve(action_key)
                    if not container_locators or not action_locators:
                        continue
                    container = self.safe_find_any(container_locators, 0, True)
                    if container is None:
                        continue
                    button = next(self._candidates(action_locators, clickable=True), None)
                    if button is None:
                        continue
                    try:
                        button.click()
                    except (ElementClickInterceptedException, ElementNotInteractableException,
                            StaleElementReferenceException):
                        continue
                    if self.wait_for_absence(container_locators,
                                             max(0, deadline - time.monotonic())):
                        print(f"Dismissed interstitial: {container_key}")
                        dismissed = progressed = True
                if not progressed:
                    break
            return dismissed
        finally:
            self._dismissing_overlay = False
