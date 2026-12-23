"""Build Automation (with the original engine) and Admin (without it) in a fresh output folder.

python packaging/build_desktop.py --auth-url https://your-server --out dist/new
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "OutLook-Mail-Automation-2" / "OutLook-Mail-Automation"


def release_url(value):
    """The address compiled into a release. A missing or local one shipped once and nobody could sign in."""
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.path.strip("/") or url.query or url.fragment:
        raise argparse.ArgumentTypeError("use the server's https address without a path, for example https://example.com")
    return f"https://{url.netloc}"


def _stage(stage, packages, auth_url):
    for package in packages:
        for path in package.rglob("*"):
            if path.suffix in {".py", ".qml", ".json"} and path.is_file():
                dest = stage / path.relative_to(package.parent)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
    (stage / "desktop/_release.py").write_text(f"AUTH_URL = {auth_url!r}\n", encoding="utf-8")


def _freeze(stage, name, entry, *options):
    subprocess.run([sys.executable, "-m", "PyInstaller", "--onedir", "--noconsole", "--name", name,
                    "--paths", str(stage), "--exclude-module", "engine_location",
                    "--hidden-import", "desktop._release", "--add-data", "desktop/qml:desktop/qml", *options, entry],
                   cwd=stage, check=True)
    return stage / "dist" / name


def build_admin(out, auth_url):
    target = out / "Admin"
    if target.exists():
        raise SystemExit(f"Pick a fresh --out directory to preserve {target}.")
    with tempfile.TemporaryDirectory(prefix="admin-build-") as tmp:
        _stage(Path(tmp), [ROOT / "desktop"], auth_url)
        shutil.copytree(_freeze(Path(tmp), "Admin", "desktop/admin_app.py", "--exclude-module", "mail_engine"), target)
    print(target / "Admin.exe")


def build(out, auth_url):
    target = out / "Automation"
    if target.exists():
        raise SystemExit(f"Pick a fresh --out directory to preserve {target} and its local config.")
    config = SOURCE / "config"
    driver = SOURCE / "drivers/geckodriver.exe"
    if not driver.is_file() or not (SOURCE / "mail_engine/cli.py").is_file():
        raise SystemExit("The local engine or GeckoDriver is missing.")
    settings = json.loads((config / "settings.json").read_text(encoding="utf-8-sig"))
    schedule = yaml.safe_load((config / "schedules.yaml").read_text(encoding="utf-8"))
    if not isinstance(settings, dict) or not schedule.get("folders"):
        raise SystemExit("Invalid engine settings or schedule.")

    # Isolate the two source trees. Neither the root import shim nor the old desktop
    # belongs in the bundle. Only the selected runtime files are copied below.
    with tempfile.TemporaryDirectory(prefix="automation-build-") as tmp:
        stage = Path(tmp)
        _stage(stage, [ROOT / "desktop", SOURCE / "mail_engine"], auth_url)
        # Compile the same main.py used by the terminal without importing the old desktop.
        shutil.copyfile(SOURCE / "main.py", stage / "mail_engine/desktop_entry.py")
        app = _freeze(stage, "Automation", "desktop/automation_app.py",
                      "--add-data", "mail_engine/locators/*.json:mail_engine/locators",
                      "--collect-submodules", "mail_engine", "--collect-submodules", "selenium",
                      "--collect-data", "selenium", "--collect-submodules", "webdriver_manager")
        (app / "drivers").mkdir()
        shutil.copyfile(driver, app / "drivers" / driver.name)
        (app / "config").mkdir()
        for name in ("settings.json", "schedules.yaml"):
            shutil.copyfile(config / name, app / "config" / name)
        shutil.copytree(app, target)
    print(target / "Automation.exe")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument("--auth-url", type=release_url, required=True, help="https address of the sign-in server")
    parser.add_argument("--app", choices=("automation", "admin", "all"), default="all")
    args = parser.parse_args()
    if args.app != "admin":
        build(args.out.resolve(), args.auth_url)
    if args.app != "automation":
        build_admin(args.out.resolve(), args.auth_url)
