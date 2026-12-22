from selenium import webdriver
from selenium.webdriver.firefox.service import Service as FirefoxService

from selenium.webdriver.firefox.options import Options as FirefoxOptions

from webdriver_manager.firefox import GeckoDriverManager

import json
import shutil
import os
from urllib.parse import urlparse


import sys
import psutil

# Add root directory to sys.path to allow imports when running directly
current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.abspath(os.path.join(current_dir, "../../"))
if project_root not in sys.path:
    sys.path.append(project_root)

from mail_engine.config import BROWSER_PATHS, GECKO_DRIVER_PATH, config

# =============================================
# CACHED DRIVER PATHS - Avoid GitHub rate limits
# =============================================
# Set this to your local geckodriver path to avoid GitHub API calls

FIREFOX_PASSKEY_BLOCK_PREFS = {
    # Disable WebAuthn/passkey APIs so Microsoft falls back to password login
    # instead of opening the Windows Security passkey prompt.
    "security.webauth.webauthn": False,
    "security.webauth.u2f": False,
    "security.webauthn.ctap2": False,
    "security.webauth.webauthn_enable_softtoken": False,
    "security.webauth.webauthn_enable_usbtoken": False,
    "security.webauthn.enable_conditional_mediation": False,
}

FIREFOX_AUTOMATION_PREFS = {
    # Every phrase in locators.json is English. Proxies land slots in other
    # regions, and a localized Outlook makes keys like USE_PASSWORD miss, which
    # reads as a login failure rather than a language mismatch. Pin the request
    # language so the registry keeps matching whatever exit IP the slot uses.
    "intl.accept_languages": "en-US, en",
    "intl.locale.requested": "en-US",
    "dom.webnotifications.enabled": False,
    "dom.push.enabled": False,
    "geo.enabled": False,
    "media.peerconnection.enabled": False,
    "media.navigator.enabled": False,
    "browser.cache.disk.enable": False,
    "browser.cache.memory.enable": False,
    "browser.cache.memory.capacity": 0,
    "browser.cache.offline.enable": False,
    "network.http.use-cache": False,
    "browser.sessionhistory.max_entries": 2,
    "browser.sessionhistory.max_total_viewers": 0,
    "signon.rememberSignons": False,
    "signon.autofillForms": False,
}




def get_geckodriver_path():
    """Get geckodriver path, using local cache if available to avoid GitHub rate limits"""
    if os.path.exists(GECKO_DRIVER_PATH):

        return GECKO_DRIVER_PATH
    else:
        try:
            path = GeckoDriverManager().install()
            # Cache it for future use
            os.makedirs(os.path.dirname(GECKO_DRIVER_PATH), exist_ok=True)
            shutil.copy(path, GECKO_DRIVER_PATH)
            return path
        except Exception as e:
            print(f"❌ Failed to download geckodriver: {e}")
            raise

class BrowserManager:
    def __init__(
        self,
        browser_name=None,
        headless=None,
        incognito=None,
        instance_id=0,
        proxy_instance_id=None
    ):
        """
        Initialize the browser manager
        :param browser_name: Name of the browser (firefox)
        :param headless: Run in headless mode (no UI)
        :param incognito: Run in incognito/private mode
        """
        self.browser_name = browser_name or config.BROWSER_NAME
        self.headless = config.HEADLESS if headless is None else headless
        self.incognito = config.INCOGNITO if incognito is None else incognito
        self.instance_id = instance_id
        self.proxy_instance_id = instance_id if proxy_instance_id is None else proxy_instance_id
        self.driver = None
        self.profile_dir = None

    # ======================
    # Browser Option Setups
    # ======================


    def _find_browser_path(self, browser_key):
        """Helper to find first existing path for a browser from config"""
        try:
            from mail_engine.browser.browser_locator import get_browser_path
            path = get_browser_path(browser_key)
            if path:
                return path
        except ImportError:
            pass

        paths = BROWSER_PATHS.get(browser_key, [])
        for path in paths:
            if os.path.exists(path):
                return path
        return None

    def _get_firefox_options(self, unique_profile=True):
        options = FirefoxOptions()
        # Find path from config
        binary_path = self._find_browser_path(self.browser_name)
        if binary_path:
             options.binary_location = binary_path
        
        # Create unique temp profile to avoid conflicts with multiple instances
        if unique_profile:
            import tempfile
            temp_profile = tempfile.mkdtemp(prefix=f"firefox_profile_{self.instance_id}_")
            self.profile_dir = temp_profile
            options.add_argument("-profile")
            options.add_argument(temp_profile)
            self._write_firefox_user_prefs(temp_profile)

        
        # Set headless mode if configured
        if self.headless:
            options.add_argument("--headless")
            # Firefox headless defaults to 800x600 — force a desktop-size viewport
            # so Outlook renders its full desktop layout (not mobile/narrow)
            try:
                w, h = config.WINDOW_SIZE.split(",")
                options.add_argument(f"--width={w.strip()}")
                options.add_argument(f"--height={h.strip()}")
            except Exception:
                options.add_argument("--width=1920")
                options.add_argument("--height=1080")
        
        self._apply_firefox_preferences(options)

        if self.incognito:
            options.set_preference("browser.privatebrowsing.autostart", True)
            if not self.headless:
                options.add_argument("-private")
        
        # Proxy support (loaded from proxy_config.py)
        try:
            from mail_engine.automation.proxy_handler import get_proxy_for_instance, USE_PROXIES
            if USE_PROXIES:
                proxy_slot = self.proxy_instance_id
                proxy = get_proxy_for_instance(proxy_slot)
                if not proxy:
                    raise RuntimeError(f"Proxy mode is enabled but slot {proxy_slot} has no usable proxy")
                parsed_proxy = self._parse_proxy(proxy)
                if not parsed_proxy:
                    raise RuntimeError(f"Invalid proxy configuration for slot {proxy_slot}")
                self._apply_proxy_preferences(options, parsed_proxy)
        except ImportError:
            pass  # proxy_config not found, continue without proxy

            
        return options

    def _apply_firefox_preferences(self, options):
        for name, value in {**FIREFOX_AUTOMATION_PREFS, **FIREFOX_PASSKEY_BLOCK_PREFS}.items():
            options.set_preference(name, value)

    def _write_firefox_user_prefs(self, profile_dir):
        try:
            prefs = {**FIREFOX_AUTOMATION_PREFS, **FIREFOX_PASSKEY_BLOCK_PREFS}
            if self.incognito:
                prefs["browser.privatebrowsing.autostart"] = True

            user_js = os.path.join(profile_dir, "user.js")
            with open(user_js, "w", encoding="utf-8") as f:
                f.write("// Generated by Outlook Mail Automation for Selenium Firefox profiles.\n")
                for name in sorted(prefs):
                    f.write(f"user_pref({json.dumps(name)}, {json.dumps(prefs[name])});\n")
        except OSError as e:
            print(f"⚠️ Could not write Firefox profile preferences: {e}")

    def _parse_proxy(self, proxy):
        if isinstance(proxy, dict):
            proxy_url = proxy.get("https") or proxy.get("http")
            if not proxy_url:
                return None
            parsed = self._parse_proxy_url(proxy_url)
            if parsed:
                parsed["no_proxy"] = proxy.get("no_proxy")
            return parsed

        if isinstance(proxy, str):
            proxy_value = proxy.strip()
            if not proxy_value:
                return None
            if "://" in proxy_value:
                return self._parse_proxy_url(proxy_value)

            host, port = proxy_value.rsplit(":", 1)
            return {
                "scheme": "http",
                "host": host,
                "port": int(port),
                "has_auth": False,
                "display": f"{host}:{port}",
                "no_proxy": "localhost,127.0.0.1",
            }

        return None

    def _parse_proxy_url(self, proxy_url):
        parsed = urlparse(proxy_url)
        if not parsed.hostname or not parsed.port:
            return None

        scheme = (parsed.scheme or "http").lower()
        return {
            "scheme": scheme,
            "host": parsed.hostname,
            "port": parsed.port,
            "has_auth": bool(parsed.username or parsed.password),
            "display": f"{scheme}://{parsed.hostname}:{parsed.port}",
            "no_proxy": "localhost,127.0.0.1",
        }

    def _apply_proxy_preferences(self, options, proxy):
        options.set_preference("network.proxy.type", 1)
        options.set_preference("network.proxy.share_proxy_settings", True)
        options.set_preference("network.proxy.no_proxies_on", proxy.get("no_proxy") or "")

        if proxy["scheme"].startswith("socks"):
            options.set_preference("network.proxy.socks", proxy["host"])
            options.set_preference("network.proxy.socks_port", proxy["port"])
            options.set_preference(
                "network.proxy.socks_version",
                5 if proxy["scheme"] in ("socks5", "socks5h") else 4
            )
            options.set_preference("network.proxy.socks_remote_dns", True)
            return

        options.set_preference("network.proxy.http", proxy["host"])
        options.set_preference("network.proxy.http_port", proxy["port"])
        options.set_preference("network.proxy.ssl", proxy["host"])
        options.set_preference("network.proxy.ssl_port", proxy["port"])

    # ======================
    # Browser Configurations
    # ======================
    def _get_browser_config(self):
        return {
            "firefox": {
                "driver": webdriver.Firefox,
                "service": lambda: FirefoxService(
                    executable_path=get_geckodriver_path(),
                    log_output=os.devnull,
                ),
                "options": self._get_firefox_options()
            }
        }

    # ======================
    # Public Methods
    # ======================
    def launch_browser(self):
        """Launch the browser and return driver instance"""
        config_map = self._get_browser_config()

        if self.browser_name not in config_map:
            raise ValueError(f"Unsupported browser: {self.browser_name}")

        browser_config = config_map[self.browser_name]

        try:
            service = browser_config["service"]()
            self.driver = browser_config["driver"](service=service, options=browser_config["options"])
            
            # --- AUTOMATIC LOW PRIORITY & CPU AFFINITY OPTIMIZATION ---
            # Now that the browser process is launched, we can tell Windows
            # to run it on low priority and limit the CPU cores it uses.
            try:
                # Get the process ID of the browser driver
                if hasattr(service, 'process') and service.process:
                    driver_pid = service.process.pid
                    driver_proc = psutil.Process(driver_pid)
                    
                    # Also lower priority of the driver itself
                    driver_proc.nice(psutil.IDLE_PRIORITY_CLASS)
                    
                    available_cores = psutil.cpu_count(logical=True)
                    if available_cores and available_cores > 2:
                        allowed_cores = list(range(0, available_cores, 2))
                        driver_proc.cpu_affinity(allowed_cores)
                        
                    # Now do it for all child processes (the actual Firefox/Chrome windows)
                    for child in driver_proc.children(recursive=True):
                        child.nice(psutil.IDLE_PRIORITY_CLASS)
                        if available_cores and available_cores > 2:
                            child.cpu_affinity(allowed_cores)
                            
            except Exception as ps_err:
                print(f"⚠️ Could not set browser priority: {ps_err}")
            # -----------------------------------------------------------
            
            if self.browser_name == "firefox" and not self.headless:
                self.driver.maximize_window()
            
            # Increase page load timeout to 120s (User Request)
            try:
                self.driver.set_page_load_timeout(120)
            except Exception:
                pass

            return self.driver
        except Exception as e:
            print(f"❌ Failed to launch {self.browser_name}: {str(e)}")
            return None

    def close_browser(self):
        """Close the active browser"""
        if self.driver:
            try:
                self.driver.quit()

            except Exception:
                pass
                
        # Space Complexity Fix: Ensure the temporary profile folder is deleted from disk
        if self.profile_dir and os.path.exists(self.profile_dir):
            try:
                shutil.rmtree(self.profile_dir, ignore_errors=True)
            except Exception:
                pass
