"""Runtime settings shared by the CLI and automation workers.

Editable files live in config/: settings.json for runtime preferences,
schedules.yaml for authoritative weekly volumes. Environment defaults use .env.
"""

import os
import datetime
import json
import logging
import re
import threading
from dataclasses import dataclass
from mail_engine.utils.path_helper import get_config_path, get_runtime_dir

from dotenv import load_dotenv

# Load .env from project root
_PROJECT_ROOT = get_runtime_dir()
load_dotenv(os.path.join(_PROJECT_ROOT, ".env"))

def _env_bool(key: str, default: bool = False) -> bool:
    return os.getenv(key, str(default)).strip().lower() in ("true", "1", "yes")


@dataclass(frozen=True)
class FeatureFlags:
    """Immutable snapshot of rollout flags for one process."""

    # WIRED — MailSender routes retry/recovery through the policy layer.
    recovery_v1: bool = False

    @classmethod
    def from_env(cls) -> "FeatureFlags":
        """Build the registry from environment variables."""
        return cls(
            recovery_v1=_env_bool("ENABLE_RECOVERY_V1", False),
        )


# Process-wide singleton. Import this, not the class.
flags = FeatureFlags.from_env()

def _env_int(key, default=0):
    """Parse integer from environment variable."""
    try:
        return int(os.getenv(key, str(default)))
    except (ValueError, TypeError):
        return default


# =============================================================================
# ENVIRONMENT DEFAULTS
# =============================================================================

# Paths
BASE_DIR = _PROJECT_ROOT
GECKO_DRIVER_PATH = os.path.join(BASE_DIR, "drivers", "geckodriver.exe")

# Browser
BROWSER_NAME = os.getenv("BROWSER_NAME", "firefox")
HEADLESS = _env_bool("HEADLESS", False)
WINDOW_SIZE = os.getenv("WINDOW_SIZE", "500,584")
INCOGNITO = _env_bool("INCOGNITO", True)
BROWSER_PATHS = {}

# Multi-instance
PARALLEL_FIREFOX_INSTANCES = 8  # startup default; ConfigManager applies the sole JSON file
STAGGER_DELAY_MIN = _env_int("STAGGER_DELAY_MIN", 2)
STAGGER_DELAY_MAX = _env_int("STAGGER_DELAY_MAX", 5)

# Mail
TO_FIELD = _env_bool("TO_FIELD", False)
FIXED_TO_EMAIL = os.getenv("FIXED_TO_EMAIL", "")

# Outlook browser waits are shared by login and compose; each lookup uses one total budget.
UI_POLL_INTERVAL = 0.2
UI_POPUP_TIMEOUT = max(1, _env_int("UI_POPUP_TIMEOUT", 2))
UI_MAX_OVERLAY_DISMISSALS = 3
UI_COMPOSE_TIMEOUT = max(1, _env_int("UI_COMPOSE_TIMEOUT", 15))
UI_SEND_CONFIRM_TIMEOUT = max(1, _env_int("UI_SEND_CONFIRM_TIMEOUT", 15))
UI_SEND_ERROR_DETAILS_TIMEOUT = 3
UI_SEND_SUCCESS_SETTLE = 2
UI_LOGIN_PAGE_TIMEOUT = max(1, _env_int("UI_LOGIN_PAGE_TIMEOUT", 90))
UI_LOGIN_STEP_TIMEOUT = max(1, _env_int("UI_LOGIN_STEP_TIMEOUT", 45))
# How many times one sender session may reload the mailbox to recover a
# compose surface before giving up on the account. A hung page is far more
# common than a broken account, so this is tried before counting a strike.
UI_MAILBOX_RECOVERY_ATTEMPTS = max(0, _env_int("UI_MAILBOX_RECOVERY_ATTEMPTS", 2))
UI_LOGIN_ACTION_INTERVAL = 3.0
UI_LOGIN_MAX_ACTION_ATTEMPTS = 3

# Which engine drives login. Rollout is cohort-based: a run is entirely one or
# the other, never both against a single live account.
LOGIN_MODE_LEGACY = "legacy"
LOGIN_MODE_STATE = "state"
LOGIN_MODES = (LOGIN_MODE_LEGACY, LOGIN_MODE_STATE)


class ConfigurationError(ValueError):
    """A setting is present but not a value this build understands."""


def validate_navigation_mode(value):
    """Fail closed. An unrecognised value is an error, never a silent default.

    During rollout, accidentally activating the new engine is worse than an
    obvious startup failure, so this never falls back to ``state`` — and never
    quietly to ``legacy`` either, which would hide a typo'd cohort setting.
    """
    mode = (value or LOGIN_MODE_LEGACY).strip().lower()
    if mode not in LOGIN_MODES:
        raise ConfigurationError(
            f"LOGIN_NAVIGATION_MODE must be one of {list(LOGIN_MODES)}, got {value!r}"
        )
    return mode


LOGIN_NAVIGATION_MODE = validate_navigation_mode(os.getenv("LOGIN_NAVIGATION_MODE"))

# Feature flags — canonical source is the FeatureFlags registry. This module
# re-exports ENABLE_RECOVERY_V1 as a backward-compatible shim so existing
# importers (MailSender) keep working unchanged while the registry is the single
# place flags are defined. Defaults OFF — the legacy inline retry path stays
# authoritative until behavioural parity is proven.
feature_flags = flags

ENABLE_RECOVERY_V1 = feature_flags.recovery_v1

# Schedules — loaded from YAML
import yaml

_SCHEDULES_PATH = os.path.join(_PROJECT_ROOT, "config", "schedules.yaml")
DEFAULT_RECIPIENT_CAP = 800

def _pair(value, default):
    """Coerce a [min, max] list into a validated (min, max) int tuple."""
    try:
        lo, hi = int(value[0]), int(value[1])
        return (lo, hi) if lo <= hi else (hi, lo)
    except (TypeError, ValueError, IndexError):
        return default


def schedule_limits(limits):
    """Resolve a saved cap, while respecting lower pre-existing email limits until edited."""
    bcc = _pair(limits.get("bcc"), (35, 40))
    minimum, maximum = _pair(limits.get("emails"), (22, 26))
    cap = limits.get("recipient_cap", DEFAULT_RECIPIENT_CAP)
    if type(cap) is not int or cap < 1:
        cap = DEFAULT_RECIPIENT_CAP
    derived_max = cap // max(1, bcc[1])
    maximum = derived_max if "recipient_cap" in limits else min(maximum, derived_max)
    return {"emails": (min(minimum, maximum), maximum), "bcc": bcc, "recipient_cap": cap}


def _load_schedules():
    """Load folder schedules from YAML config."""
    if os.path.exists(_SCHEDULES_PATH):
        try:
            with open(_SCHEDULES_PATH, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            raw = data.get("folders", {})
            return {folder: {day: schedule_limits(limits) for day, limits in days.items()}
                    for folder, days in raw.items()}
        except Exception as e:
            print(f"⚠️ Failed to load schedules.yaml: {e}")
    return {}


FOLDERS_CONFIG = _load_schedules()


def _normalized_folder_name(name):
    """Normalize names for schedule matching."""
    return " ".join(str(name or "").strip().lower().split())


def schedule_folder_key(folder_name):
    """Resolve the schedule profile used for a campaign by the engine and desktop."""
    normalized = _normalized_folder_name(folder_name)
    if "jgm73" in normalized:
        return "JGM73"
    # Whole first word only: "Bingo_2" and "Dev 2" match, "Devika" does not.
    match = re.match(r"(grow ?more|bingo|dhruv|dev)(?![^\W\d_])", normalized)
    if not match:
        return ""
    return "Grow More" if match[1].startswith("grow") else "Dhruv : Bingo"


# =============================================================================
# LIVE AUTOMATION CONFIGURATION
# =============================================================================
class AppConfig:
    def __init__(self):
        self.BASE_DIR = BASE_DIR
        # Root that holds the campaign folders. None keeps the historical <install>/workspace;
        # Automation.exe sets the signed-in user's authorized root (set_workspace_root).
        self.WORKSPACE_ROOT = os.getenv("AUTOMATION_WORKSPACE_ROOT") or None
        self.DATA_DIR = self.workspace_root()
        # Name of the workspace folder currently being processed. Every sender
        # and recipient row is stamped with this on import, and every selection
        # query filters on it, so a folder's senders can only ever reach that
        # same folder's recipients (hard folder-isolation invariant).
        self.ACTIVE_FOLDER = ""
        self.update_paths()

        # Browser settings
        self.BROWSER_NAME = BROWSER_NAME
        self.HEADLESS = HEADLESS
        self.WINDOW_SIZE = WINDOW_SIZE
        self.INCOGNITO = INCOGNITO

        # Multi-instance / pacing — live values, loaded from settings and read
        # at call time. Never imported by value, to avoid stale bindings.
        self.PARALLEL_INSTANCES = PARALLEL_FIREFOX_INSTANCES
        self.STAGGER_DELAY_MIN = STAGGER_DELAY_MIN
        self.STAGGER_DELAY_MAX = STAGGER_DELAY_MAX

        # Read through this live object so saved settings reach existing importers.
        self.TO_FIELD = TO_FIELD
        self.FIXED_TO_EMAIL = FIXED_TO_EMAIL
        self.EMAIL_DELAY_SECONDS = 5
        self.RETRY_ATTEMPTS = 3

        # Default stays legacy for the whole rollout; a cohort opts in.
        self.LOGIN_NAVIGATION_MODE = LOGIN_NAVIGATION_MODE

        # Default limits
        self.EMAILS_PER_ACCOUNT_MIN = 22
        self.EMAILS_PER_ACCOUNT_MAX = 26
        self.BCC_PER_EMAIL_MIN = 35
        self.BCC_PER_EMAIL_MAX = 40
        self.DAILY_RECIPIENT_CAP = None

    def _detect_file(self, base_name):
        """Detect the actual file format (.csv or .xlsx) for a given base name."""
        for ext in (".csv", ".xlsx"):
            path = os.path.join(self.DATA_DIR, base_name + ext)
            if os.path.exists(path):
                return path
        return os.path.join(self.DATA_DIR, base_name + ".csv")

    def workspace_root(self):
        return self.WORKSPACE_ROOT or os.path.join(self.BASE_DIR, "workspace")

    def set_workspace_root(self, path):
        """Point every later set_active_folder() at this root. Path resolution only."""
        self.WORKSPACE_ROOT = os.path.abspath(path) if path else None
        self.DATA_DIR = self.workspace_root()
        self.ACTIVE_FOLDER = ""
        self.update_paths()

    def update_paths(self):
        self.SENDER_EXCEL_PATH = self._detect_file("sender_list")
        self.RECIPIENT_EXCEL_PATH = self._detect_file("recipient_list")
        self.DB_PATH = os.path.join(self.DATA_DIR, "automation.db")
        self.TEMPLATES_DIR = os.path.join(self.DATA_DIR, "Body")
        self.ATTACHMENTS_DIR = os.path.join(self.DATA_DIR, "Attachments")

    def set_active_folder(self, folder_name, *, flat=False):
        """Changes the targeted data directory and applies specific daily configuration limits."""
        self.DATA_DIR = self.workspace_root() if flat else os.path.join(self.workspace_root(), folder_name)
        self.ACTIVE_FOLDER = folder_name
        self.update_paths()

        current_day = datetime.datetime.now().strftime('%A')

        config_key = schedule_folder_key(folder_name)

        if config_key and config_key in FOLDERS_CONFIG and current_day in FOLDERS_CONFIG[config_key]:
            day_config = FOLDERS_CONFIG[config_key][current_day]
            self.EMAILS_PER_ACCOUNT_MIN = day_config["emails"][0]
            self.EMAILS_PER_ACCOUNT_MAX = day_config["emails"][1]
            self.BCC_PER_EMAIL_MIN = day_config["bcc"][0]
            self.BCC_PER_EMAIL_MAX = day_config["bcc"][1]
            self.DAILY_RECIPIENT_CAP = day_config["recipient_cap"]
        else:
            self.EMAILS_PER_ACCOUNT_MIN = 22
            self.EMAILS_PER_ACCOUNT_MAX = 26
            self.BCC_PER_EMAIL_MIN = 35
            self.BCC_PER_EMAIL_MAX = 40
            self.DAILY_RECIPIENT_CAP = None


# Singleton config instance
config = AppConfig()

logger = logging.getLogger("OutlookBot.config")

# Default configuration values
DEFAULTS = {
    "headless": HEADLESS,
    "incognito": INCOGNITO,
    "delay": 5,
    "retry_attempts": 3,
    "parallel_instances": PARALLEL_FIREFOX_INSTANCES,
    "proxy_enabled": False,
    "proxy_list": [],
    "stagger_delay_min": STAGGER_DELAY_MIN,
    "stagger_delay_max": STAGGER_DELAY_MAX,
    "to_field": TO_FIELD,
    "fixed_to_email": FIXED_TO_EMAIL,
    "login_navigation_mode": LOGIN_NAVIGATION_MODE,
}


class ConfigManager:
    """Load JSON runtime preferences without rewriting user settings."""

    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self):
        # Bug 7 sibling: acquire the class lock so a concurrent constructor
        # cannot observe _initialized=True before load() has completed.
        with self._lock:
            if self._initialized:
                return
            self._config_path = get_config_path()
            self._data = dict(DEFAULTS)
            self._file_lock = threading.Lock()
            self.load()
            # Published last — after _data is fully populated.
            self._initialized = True


    def load(self):
        """Load configuration from JSON file. Missing keys get defaults."""
        with self._file_lock:
            if not os.path.exists(self._config_path):
                os.makedirs(os.path.dirname(self._config_path), exist_ok=True)
                try:
                    with open(self._config_path, "x", encoding="utf-8") as f:
                        json.dump(DEFAULTS, f, indent=2)
                        f.write("\n")
                except FileExistsError:
                    pass  # another startup created it; read that file below
            try:
                with open(self._config_path, "r", encoding="utf-8-sig") as f:
                    file_data = json.load(f)
            except (ValueError, OSError) as exc:
                raise ConfigurationError(f"Cannot read settings from {self._config_path}: {exc}") from exc
            if not isinstance(file_data, dict):
                raise ConfigurationError(f"Settings must be a JSON object: {self._config_path}")
            self._data = dict(DEFAULTS)
            # Retired desktop settings and volume overrides remain ignored.
            self._data.update({key: value for key, value in file_data.items() if key in DEFAULTS})

    def get(self, key, default=None):
        """Get a configuration value with optional default."""
        return self._data.get(key, default if default is not None else DEFAULTS.get(key))

    def sync_to_app_config(self):
        """Apply loaded preferences to the live configuration used by workers."""
        try:
            from mail_engine.config import config as app_config
            import mail_engine.automation.proxy_handler as proxy_cfg

            # Browser settings — written to the live config object only.
            # Never rebind module-level constants: importers bind by value, so a
            # rebind is invisible to code that already imported them.
            app_config.HEADLESS = self.get("headless", False)
            app_config.INCOGNITO = self.get("incognito", True)

            # Multi-instance / pacing — live on the config object.
            parallel = self.get("parallel_instances")
            if type(parallel) is not int or parallel < 1:
                raise ConfigurationError("parallel_instances in config/settings.json must be a positive integer")
            app_config.PARALLEL_INSTANCES = parallel
            stagger = sorted((max(0, int(self.get("stagger_delay_min", 2))),
                              max(0, int(self.get("stagger_delay_max", 5)))))
            app_config.STAGGER_DELAY_MIN, app_config.STAGGER_DELAY_MAX = stagger
            app_config.EMAIL_DELAY_SECONDS = max(0, int(self.get("delay", 5)))
            app_config.RETRY_ATTEMPTS = max(0, int(self.get("retry_attempts", 3)))
            # Validated the same way as the environment variable: a bad value
            # stops the run rather than picking an engine on the user's behalf.
            app_config.LOGIN_NAVIGATION_MODE = validate_navigation_mode(
                self.get("login_navigation_mode", LOGIN_NAVIGATION_MODE)
            )
            from mail_engine.config import TO_FIELD, FIXED_TO_EMAIL
            app_config.TO_FIELD = self.get("to_field", TO_FIELD)
            app_config.FIXED_TO_EMAIL = self.get("fixed_to_email", FIXED_TO_EMAIL).strip()

            # Email / BCC volume is driven SOLELY by the weekly plan in
            # config/schedules.yaml, applied per-folder by
            # set_active_folder(). The settings.json to_limit/bcc_limit values are
            # intentionally NOT applied here so the weekly schedule stays the
            # single source of truth for how many emails/BCC each account sends.

            # Proxy toggle — read live via proxy_handler.USE_PROXIES at call time.
            proxy_cfg.configure(self.get("proxy_enabled", False), self.get("proxy_list", []))

        except ImportError:
            logger.warning("sync_to_app_config: settings/proxy module import failed", exc_info=True)
