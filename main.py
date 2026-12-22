"""Launch the desktop app. The nested main.py remains the terminal entry point."""
import runpy

if __name__ == "__main__":
    runpy.run_module("desktop.automation_app", run_name="__main__")
