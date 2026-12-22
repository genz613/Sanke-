import orjson
import os
from selenium.webdriver.common.by import By

class Locators:
    # Used only when locators.json carries no INTERSTITIAL_SEQUENCE block, so an
    # older registry keeps the behaviour it had when the list lived in code.
    DEFAULT_INTERSTITIALS = (
        ("ADD_RECIPIENTS_MODAL", "ADD_RECIPIENTS_CANCEL"),
        ("DOWNLOAD_APP_MODAL", "DOWNLOAD_APP_CLOSE"),
        ("OPTIONAL_PROMPT", "OPTIONAL_PROMPT_CLOSE"),
        ("ADVERTISEMENT", "ADVERTISEMENT_CLOSE"),
    )

    def __init__(self):
        base_path = os.path.dirname(__file__)
        json_path = os.path.join(base_path, "locators.json")
        with open(json_path, "rb") as file:
            self.locators = orjson.loads(file.read())

    def get_locators(self, key):
        """
        Returns a list of tuples (By, value) for all valid strategies for the given key.
        This allows the caller to try multiple strategies (e.g. ID, then XPath).
        """
        locator = self.locators.get(key)
        if not locator:
            raise Exception(f"Locator key not found: {key}")

        methods = [
            ("id", By.ID),
            ("name", By.NAME),
            ("css", By.CSS_SELECTOR),
            ("xpath", By.XPATH),
            ("link_text", By.LINK_TEXT)
        ]

        strategies = []
        for method_key, by in methods:
            value = locator.get(method_key)
            if value:
                if isinstance(value, list):
                    # Flatten list into multiple strategies
                    for v in value:
                        strategies.append((by, v))
                else:
                    strategies.append((by, value))
        
        if not strategies:
            raise Exception(f"No valid locator found for key: {key}")
            
        return strategies



    def get_locators_safe(self, key):
        """Like get_locators but returns [] for a missing or empty key.

        Sweep entries are data, so a registry key that has not been filled in
        yet must skip that screen rather than abort the whole sweep.
        """
        try:
            return self.get_locators(key)
        except Exception:
            return []

    def get_interstitials(self):
        """Ordered (container_key, action_key) pairs for the overlay sweep.

        Read from the INTERSTITIAL_SEQUENCE block so a newly recognised Outlook
        card is added by editing locators.json alone — no code change. Specific
        screens come first; a generic safe-dismiss tier belongs last.
        """
        entry = self.locators.get("INTERSTITIAL_SEQUENCE")
        sequence = entry.get("sequence") if isinstance(entry, dict) else None
        if not sequence:
            return list(self.DEFAULT_INTERSTITIALS)
        return [(pair[0], pair[1]) for pair in sequence if len(pair) == 2]

    def get_js_inject_safe(self, key):
        """
        Like get_js_inject but returns None instead of raising if not found.
        Used for auto-lookup of JS fallbacks by convention (e.g. KEY -> KEY_JS).
        """
        locator = self.locators.get(key)
        if not locator:
            return None
        return locator.get("js_inject")
