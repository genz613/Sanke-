"""Build the Windows desktop client with the original engine in a fresh output folder."""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "OutLook-Mail-Automation-2" / "OutLook-Mail-Automation"


def build(out):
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
        for package in (ROOT / "desktop", SOURCE / "mail_engine"):
            for path in package.rglob("*"):
                if path.suffix in {".py", ".qml", ".json"} and path.is_file():
                    dest = stage / path.relative_to(package.parent)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, dest)
        # Compile the same main.py used by the terminal without importing the old desktop.
        shutil.copyfile(SOURCE / "main.py", stage / "mail_engine/desktop_entry.py")
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--onedir", "--noconsole",
            "--name", "Automation", "--paths", str(stage), "--exclude-module", "engine_location",
            "--add-data", "desktop/qml:desktop/qml", "--add-data", "mail_engine/locators/*.json:mail_engine/locators",
            "--collect-submodules", "mail_engine", "--collect-submodules", "selenium",
            "--collect-data", "selenium", "--collect-submodules", "webdriver_manager",
            "desktop/automation_app.py",
        ], cwd=stage, check=True)
        app = stage / "dist/Automation"
        (app / "drivers").mkdir()
        shutil.copyfile(driver, app / "drivers" / driver.name)
        (app / "config").mkdir()
        for name in ("settings.json", "schedules.yaml"):
            shutil.copyfile(config / name, app / "config" / name)
        (app / "config/auth.json").write_text('{"url": ""}\n', encoding="utf-8")
        shutil.copytree(app, target)
    print(target / "Automation.exe")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    build(parser.parse_args().out.resolve())
