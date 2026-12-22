"""
Outlook Mail Automation — Root Proxy Entry Point (CLI)
Delegates to mail_engine/cli.py for terminal execution.
"""

import sys
import os

# Ensure project root is on sys.path
project_root = os.path.dirname(os.path.abspath(__file__))
if __name__ == "__main__" and project_root not in sys.path:
    sys.path.insert(0, project_root)

from mail_engine.cli import run_cli


def main(*, retry_verified=False, campaign=None):
    """The desktop provides one signed-in campaign. The terminal retains folder discovery."""
    run_cli(retry_verified=retry_verified, campaign=campaign)


if __name__ == "__main__":
    main(retry_verified="--retry-verified" in sys.argv[1:])
