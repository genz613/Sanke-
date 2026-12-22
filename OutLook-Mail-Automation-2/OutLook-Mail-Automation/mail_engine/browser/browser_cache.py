import json
import os

from mail_engine.utils.path_helper import get_runtime_dir

CACHE_FILE = os.path.join(get_runtime_dir(), ".cache", "browser_paths.json")

def load_browser_cache():
    if not os.path.exists(CACHE_FILE):
        return {}

    with open(CACHE_FILE, "r") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {}

def save_browser_cache(data):
    # Ensure config directory exists before saving
    os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
    with open(CACHE_FILE, "w") as f:
        json.dump(data, f, indent=4)
