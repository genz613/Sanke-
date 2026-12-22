"""ActionExecutor — performs one declared act. Deliberately boring.

It classifies nothing and decides nothing. Given an act from ``states.json`` it
finds the element, does the thing, and reports what happened::

    find container -> find action INSIDE container -> click -> ExecutionResult

**The container boundary is part of the contract, not a convention.** Today's
overlay sweep keeps a stray "Close" out of reach only because every action
locator repeats its container's full XPath (``ADD_RECIPIENTS_CANCEL`` is the
whole ``ADD_RECIPIENTS_MODAL`` expression plus ``//button``), while the search
itself is document-wide. Edit one key and forget the other and the guarantee
disappears with no error.

Here the guarantee is structural: whatever the locator looks like, the element
that gets clicked **must be a descendant of the resolved container**, verified
against the DOM. Two lookup styles both work:

    ".//button[@aria-label='Close']"   relative, found inside the container
    "//*[@role=dialog]//button[...]"   absolute, found document-wide then
                                       rejected unless the container contains it

so the existing duplicated locators keep working and new ones can be short.
"""

from dataclasses import dataclass

from selenium.common.exceptions import (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

OK = "OK"
NO_CONTAINER = "NO_CONTAINER"
NOT_FOUND = "NOT_FOUND"
OUT_OF_CONTAINER = "OUT_OF_CONTAINER"
NOT_INTERACTABLE = "NOT_INTERACTABLE"
UNSUPPORTED = "UNSUPPORTED"

# One JS call to settle containment; `contains` is true for the node itself too,
# which is what we want when the action locator resolves to the container.
_CONTAINS_JS = "return arguments[0] === arguments[1] || arguments[0].contains(arguments[1]);"


@dataclass(frozen=True)
class ExecutionResult:
    """What the executor did, for the trace. Never a decision."""

    status: str
    action: str = ""
    detail: str = ""

    @property
    def ok(self):
        return self.status == OK


class ActionExecutor:
    def __init__(self, driver, locators, utils=None):
        self.driver = driver
        self.locators = locators
        # Reuse the Selenium layer's visibility/clickability rules when a
        # LoginUtils is supplied; this module does not reinvent them.
        self.utils = utils

    # ------------------------------------------------------------------
    def execute(self, act, values=None):
        """Perform *act*. ``values`` supplies text for ``fill`` acts."""
        act = act or {}
        kind = act.get("kind")

        if kind in ("terminal", "done"):
            # Nothing to press. Escalation reads these; the executor does not.
            return ExecutionResult(OK, kind, "no browser action for this kind")

        if kind == "fill":
            return self._fill(act, values or {})
        if kind in ("click", "dismiss"):
            return self._click(act)

        return ExecutionResult(UNSUPPORTED, str(kind), f"unknown act kind {kind!r}")

    # ------------------------------------------------------------------
    def _resolve_container(self, act):
        """Return (container_element, error_result). Either may be None."""
        key = act.get("container")
        if not key:
            return None, None
        locators = self.locators.get_locators_safe(key)
        if not locators:
            return None, ExecutionResult(NO_CONTAINER, key, f"{key} has no locator")
        element = next(self._document_candidates(locators), None)
        if element is None:
            return None, ExecutionResult(NO_CONTAINER, key, f"{key} is not on the page")
        return element, None

    def _document_candidates(self, locators):
        if self.utils is not None:
            yield from self.utils._candidates(locators, clickable=True)
            return
        for by, value in locators:
            try:
                for element in self.driver.find_elements(by, value):
                    if self._eligible(element):
                        yield element
            except WebDriverException:
                continue

    @staticmethod
    def _eligible(element):
        """Apply the same visible/enabled checks as the legacy login lookup."""
        try:
            return (element.is_displayed()
                    and element.get_attribute("aria-hidden") != "true"
                    and element.is_enabled()
                    and element.get_attribute("aria-disabled") != "true")
        except WebDriverException:
            return False

    @staticmethod
    def _relative(by, value):
        """Make an XPath usable from an element.

        ``element.find_elements(By.XPATH, "//button")`` searches from the
        document root, not the element — the classic Selenium trap, and exactly
        how a container guarantee leaks.
        """
        if by == By.XPATH and value.startswith("/"):
            return "." + value
        return value

    def _contains(self, container, element):
        try:
            return bool(self.driver.execute_script(_CONTAINS_JS, container, element))
        except WebDriverException:
            return False

    def _find_in_container(self, container, locators):
        """Descendants only — relative first, then document-wide + containment."""
        for by, value in locators:
            try:
                found = container.find_elements(by, self._relative(by, value))
            except (WebDriverException, StaleElementReferenceException):
                found = []
            for element in found:
                if self._eligible(element) and self._contains(container, element):
                    return element

        # An absolute locator that embeds the container (today's style) finds
        # nothing from inside it. Search the document, then prove containment.
        for element in self._document_candidates(locators):
            if self._contains(container, element):
                return element
        return None

    # ------------------------------------------------------------------
    def _target(self, act):
        """Resolve the act's element, honouring the container boundary."""
        key = act.get("locator")
        if not key:
            return None, ExecutionResult(NOT_FOUND, "", "act declares no locator")
        locators = self.locators.get_locators_safe(key)
        if not locators:
            return None, ExecutionResult(NOT_FOUND, key, f"{key} has no locator")

        container, error = self._resolve_container(act)
        if error is not None:
            return None, error

        if container is None:
            element = next(self._document_candidates(locators), None)
            if element is None:
                return None, ExecutionResult(NOT_FOUND, key, f"{key} is not on the page")
            return element, None

        element = self._find_in_container(container, locators)
        if element is None:
            # Say which failure it was: absent, or present but out of bounds.
            outside = next(self._document_candidates(locators), None)
            if outside is not None:
                return None, ExecutionResult(
                    OUT_OF_CONTAINER, key,
                    f"{key} exists but not inside {act.get('container')}",
                )
            return None, ExecutionResult(NOT_FOUND, key, f"{key} is not on the page")
        return element, None

    def _click(self, act):
        element, error = self._target(act)
        if error is not None:
            return error
        key = act.get("locator")
        try:
            element.click()
        except (ElementClickInterceptedException, ElementNotInteractableException,
                StaleElementReferenceException) as exc:
            return ExecutionResult(NOT_INTERACTABLE, key, type(exc).__name__)
        return ExecutionResult(OK, f"click {key}", "")

    def _fill(self, act, values):
        element, error = self._target(act)
        if error is not None:
            return error
        key = act.get("locator")
        source = act.get("from") or ""
        if source not in values:
            return ExecutionResult(NOT_FOUND, key, f"no value supplied for {source!r}")
        try:
            element.clear()
            element.send_keys(values[source])
        except (ElementNotInteractableException, StaleElementReferenceException) as exc:
            return ExecutionResult(NOT_INTERACTABLE, key, type(exc).__name__)
        if act.get("then_click"):
            return self._click({
                "kind": "click", "locator": act["then_click"],
                "container": act.get("container"),
            })
        return ExecutionResult(OK, f"fill {key}", f"from {source}")
