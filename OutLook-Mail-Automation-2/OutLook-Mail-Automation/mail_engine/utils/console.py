"""Quiet diagnostic logging; report print calls remain independent."""

import logging
import sys


def configure_console():
    # Avoid UnicodeEncodeError from diagnostic symbols on Windows terminals.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    logging.getLogger("WDM").setLevel(logging.WARNING)
