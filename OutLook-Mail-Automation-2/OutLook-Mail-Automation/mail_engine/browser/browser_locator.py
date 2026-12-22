import os
from mail_engine.browser.browser_cache import load_browser_cache, save_browser_cache
from mail_engine.browser.browser_detector import detect_browser

# Load into memory ONCE when the script starts
_MEMORY_CACHE = None

def get_browser_path(browser_name):
    global _MEMORY_CACHE
    
    # Only load from the JSON file on the very first time this function is called
    if _MEMORY_CACHE is None:
        _MEMORY_CACHE = load_browser_cache()

    if browser_name in _MEMORY_CACHE:
        cached_path = _MEMORY_CACHE[browser_name]

        if os.path.isfile(cached_path):
            return cached_path
        else:
            # Remove invalid cache entry
            del _MEMORY_CACHE[browser_name]
            save_browser_cache(_MEMORY_CACHE)

    detected_path = detect_browser(browser_name)

    if detected_path:
        _MEMORY_CACHE[browser_name] = detected_path
        save_browser_cache(_MEMORY_CACHE)

        return detected_path

    print(f"[ERROR] {browser_name.capitalize()} not found in system.")
    return None
