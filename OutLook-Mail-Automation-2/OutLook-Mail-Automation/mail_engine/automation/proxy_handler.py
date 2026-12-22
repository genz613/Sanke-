# =============================================================================
# PROXY CONFIGURATION
# =============================================================================
# Proxies are OPTIONAL - set USE_PROXIES = False to disable.
# =============================================================================

import os
import threading

import requests

# =============================================================================
# GLOBAL TOGGLE
# =============================================================================
USE_PROXIES = False

# =============================================================================
# MODE CONFIGURATION
# =============================================================================
USE_AUTHENTICATED_PROXIES = False
REUSE_PROXIES_IF_NEEDED = True

# =============================================================================
# PROXY NETWORK / PROTOCOL CONSTANTS
# =============================================================================
DEFAULT_PROXY_SCHEME = "http://"
NO_PROXY_BYPASS = "localhost,127.0.0.1"
HTTP_KEY = "http"
HTTPS_KEY = "https"
NO_PROXY_KEY = "no_proxy"

# =============================================================================
# FILE & PARSING CONSTANTS
# =============================================================================
PROXY_FILE_NAME = "proxies.txt"
PROXY_LINE_DELIMITER = ":"
SEPARATOR_LINE = "=" * 50

# =============================================================================
# VALIDATION SETTINGS
# =============================================================================
VALIDATE_PROXY_IPS = True
VALIDATION_URLS = (
    "https://outlook.live.com",
)
VALIDATION_TIMEOUT_SECONDS = 6
VALIDATION_RETRIES = 2
VALIDATION_MAX_WORKERS = 30

# =============================================================================
# STATUS / SUCCESS HTTP RANGE
# =============================================================================
HTTP_SUCCESS_MIN = 200
HTTP_SUCCESS_MAX = 400

# =============================================================================
# LOG MESSAGE TEMPLATES
# =============================================================================
_MSG_VALIDATING = "📌 Validating proxies before assigning to slots..."
_MSG_TESTING = "🔄 Testing proxy {proxy}..."
_MSG_ONLINE = "✅ Proxy {proxy} is online and operational."
_MSG_FAILED = "❌ Proxy {proxy} failed validation or timed out. ({err})"
_MSG_FOUND_ENOUGH = "🎯 Found {count} working proxies. Stopping further validation."
_MSG_NO_WORKING = "⚠️ Cannot find any working proxy IPs after checking."
_MSG_USING_DIRECT = "📌 Using proxies directly from {file} (no pre-test)."
_MSG_FILE_ERROR = "❌ ERROR: Cannot find valid proxy IPs in '{file}'."
_MSG_FILE_HELP_1 = "Please create the file and add at least one proxy IP."
_MSG_FILE_HELP_2 = "Format: 'IP:PORT' (e.g., 127.0.0.1:8080)"

# =============================================================================
# ERROR STRING CONSTANTS
# =============================================================================
_ERR_EMPTY_PROXY = "Empty proxy value"
_ERR_INVALID_FORMAT = "Invalid proxy format"
_ERR_VALIDATION = "Validation failed"
_ERR_DEFAULT_FAIL = "failed validation or timed out"


# =============================================================================
# HELPER: BUILD PROXY DICT
# =============================================================================
def _build_proxy_dict(host, port, username="", password="", scheme=None):
    """Build a standardised proxy dict from components."""
    scheme = scheme or DEFAULT_PROXY_SCHEME
    if username and password:
        proxy_url = f"{scheme}{username}:{password}@{host}:{port}"
    else:
        proxy_url = f"{scheme}{host}:{port}"
    return {
        HTTP_KEY: proxy_url,
        HTTPS_KEY: proxy_url,
        NO_PROXY_KEY: NO_PROXY_BYPASS,
    }


# =============================================================================
# PROXY FILE LOADER
# =============================================================================
def load_proxies_from_file():
    from mail_engine.utils.path_helper import get_runtime_dir
    settings_dir = os.path.join(get_runtime_dir(), "config")
    proxy_file = os.path.join(settings_dir, PROXY_FILE_NAME)

    if os.path.exists(proxy_file):
        with open(proxy_file, "r", encoding="utf-8") as file_handle:
            lines = [
                line.strip()
                for line in file_handle
                if PROXY_LINE_DELIMITER in line.strip()
            ]
            if lines:
                return lines

    if USE_PROXIES:
        print(_MSG_FILE_ERROR.format(file=PROXY_FILE_NAME))
    return []


PROXY_LIST = []

# [UNUSED in this mode] Authenticated proxies — configure via _build_proxy_dict()
AUTHENTICATED_PROXY_LIST = [
    _build_proxy_dict(
        host="ip", port="port",
        username="username", password="password",
    ),
]


# =============================================================================
# INTERNAL STATE
# =============================================================================
_PROXY_LOCK = threading.Lock()
PROXY_SLOT_ASSIGNMENTS = {}
_PREPARED_SLOT_COUNT = 0
SUCCESSFUL_PROXIES = set()
FAILED_PROXY_ERRORS = {}


def configure(enabled, proxies):
    """Apply saved proxies and discard assignments/validation from the previous run.

    A nonempty Settings list is authoritative. An empty list uses proxies.txt.
    Disabled proxy mode does not read the file or print missing-file errors.
    """
    global USE_PROXIES, PROXY_LIST, _PREPARED_SLOT_COUNT
    with _PROXY_LOCK:
        USE_PROXIES = bool(enabled)
        PROXY_LIST = [str(proxy).strip() for proxy in proxies if str(proxy).strip()]
        if USE_PROXIES and not PROXY_LIST:
            PROXY_LIST = load_proxies_from_file()
        PROXY_SLOT_ASSIGNMENTS.clear()
        SUCCESSFUL_PROXIES.clear()
        FAILED_PROXY_ERRORS.clear()
        _PREPARED_SLOT_COUNT = 0


# =============================================================================
# HELPERS
# =============================================================================
def _proxy_url(proxy_value):
    """Normalise a proxy value to a full URL."""
    value = str(proxy_value).strip()
    if not value:
        return None
    if "://" in value:
        return value
    return f"{DEFAULT_PROXY_SCHEME}{value}"


def check_proxy(proxy_str):
    """Validate a proxy against Outlook endpoints."""
    key = str(proxy_str).strip()
    if not key:
        FAILED_PROXY_ERRORS[key] = _ERR_EMPTY_PROXY
        return False

    if key in SUCCESSFUL_PROXIES:
        return True

    proxy_url = _proxy_url(key)
    if not proxy_url:
        FAILED_PROXY_ERRORS[key] = _ERR_INVALID_FORMAT
        return False

    proxies = {
        HTTP_KEY: proxy_url,
        HTTPS_KEY: proxy_url,
    }

    last_error = _ERR_VALIDATION
    for _ in range(VALIDATION_RETRIES):
        for test_url in VALIDATION_URLS:
            try:
                response = requests.get(
                    test_url,
                    proxies=proxies,
                    timeout=VALIDATION_TIMEOUT_SECONDS,
                    allow_redirects=True,
                )
                if HTTP_SUCCESS_MIN <= response.status_code < HTTP_SUCCESS_MAX:
                    SUCCESSFUL_PROXIES.add(key)
                    return True
                last_error = f"HTTP {response.status_code} for {test_url}"
            except Exception as exc:
                last_error = str(exc)

    FAILED_PROXY_ERRORS[key] = last_error
    return False


def _assign_proxies_to_slots(proxy_pool, instance_count):
    slot_map = {}
    if instance_count <= 0:
        return slot_map

    if not proxy_pool:
        for slot in range(instance_count):
            slot_map[slot] = None
        return slot_map

    for slot in range(instance_count):
        if slot < len(proxy_pool):
            slot_map[slot] = proxy_pool[slot]
        elif REUSE_PROXIES_IF_NEEDED:
            slot_map[slot] = proxy_pool[slot % len(proxy_pool)]
        else:
            slot_map[slot] = None
    return slot_map


# =============================================================================
# PUBLIC API
# =============================================================================
def prepare_proxies_for_instances(instance_count):
    """
    Assign proxies for N browser instances.
    If VALIDATE_PROXY_IPS=True, only validated proxies are used.
    """
    global PROXY_SLOT_ASSIGNMENTS, _PREPARED_SLOT_COUNT

    if not USE_PROXIES:
        return {}

    with _PROXY_LOCK:
        if PROXY_SLOT_ASSIGNMENTS and _PREPARED_SLOT_COUNT >= instance_count:
            return {i: PROXY_SLOT_ASSIGNMENTS.get(i) for i in range(instance_count)}

        if USE_AUTHENTICATED_PROXIES:
            auth_pool = [p for p in AUTHENTICATED_PROXY_LIST if isinstance(p, dict)]
            PROXY_SLOT_ASSIGNMENTS = _assign_proxies_to_slots(auth_pool, instance_count)
        else:
            candidates = [str(proxy).strip() for proxy in PROXY_LIST if str(proxy).strip()]
            pool = []

            if VALIDATE_PROXY_IPS:
                import concurrent.futures

                def _test_p(p):
                    if check_proxy(p):
                        return p
                    else:
                        err = FAILED_PROXY_ERRORS.get(p, _ERR_DEFAULT_FAIL)
                        print(_MSG_FAILED.format(proxy=p, err=err))
                        return None

                with concurrent.futures.ThreadPoolExecutor(max_workers=VALIDATION_MAX_WORKERS) as executor:
                    future_to_proxy = {executor.submit(_test_p, p): p for p in candidates}
                    for future in concurrent.futures.as_completed(future_to_proxy):
                        res = future.result()
                        if res:
                            pool.append(res)
                            if len(pool) >= instance_count:
                                for f in future_to_proxy:
                                    f.cancel()
                                break

                if not pool:
                    print(_MSG_NO_WORKING)
            else:
                pool = candidates

            PROXY_SLOT_ASSIGNMENTS = _assign_proxies_to_slots(pool, instance_count)

        _PREPARED_SLOT_COUNT = instance_count
        return dict(PROXY_SLOT_ASSIGNMENTS)


def get_proxy_for_instance(instance_id):
    """
    Returns proxy config for a given Firefox instance.
    """
    if not USE_PROXIES:
        return None

    if USE_AUTHENTICATED_PROXIES:
        if not AUTHENTICATED_PROXY_LIST:
            return None
        if REUSE_PROXIES_IF_NEEDED:
            return AUTHENTICATED_PROXY_LIST[instance_id % len(AUTHENTICATED_PROXY_LIST)]
        return AUTHENTICATED_PROXY_LIST[instance_id] if instance_id < len(AUTHENTICATED_PROXY_LIST) else None

    with _PROXY_LOCK:
        if instance_id in PROXY_SLOT_ASSIGNMENTS:
            return PROXY_SLOT_ASSIGNMENTS.get(instance_id)

    prepare_proxies_for_instances(instance_id + 1)

    with _PROXY_LOCK:
        # Never fall back to a raw proxy that just failed validation.
        return PROXY_SLOT_ASSIGNMENTS.get(instance_id)
