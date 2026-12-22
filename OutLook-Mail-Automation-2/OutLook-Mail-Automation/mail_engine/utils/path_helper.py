"""
Path Helper — PyInstaller-compatible path resolution.
"""

import os
import sys


def get_base_dir():
    """
    Returns the application base directory.
    When running from PyInstaller bundle, uses sys._MEIPASS.
    Otherwise uses the project root (parent of this file's directory).
    """
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        return sys._MEIPASS
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def get_runtime_dir():
    """
    Returns the runtime working directory.
    For PyInstaller EXE, this is the directory containing the .exe.
    For dev, same as get_base_dir().
    """
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return get_base_dir()


def get_config_path():
    """Returns the config/settings.json file path."""
    return os.path.join(get_runtime_dir(), "config", "settings.json")
