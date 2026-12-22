"""Use the existing driver only. No downloads or persistent Firefox profiles."""
import os
import pytest
from engine_location import ENGINE


@pytest.fixture(autouse=True, scope="session")
def local_driver():
    if os.getenv("OUTLOOK_UI_BROWSER_TESTS") != "1":
        yield
        return
    driver = ENGINE.parent / "drivers" / "geckodriver.exe"
    if not driver.is_file():
        pytest.fail("Local geckodriver is required")
    from mail_engine.browser import browser_manager
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("SE_GECKODRIVER", str(driver))
        patch.setenv("SE_OFFLINE", "true")
        patch.setattr(browser_manager, "GECKO_DRIVER_PATH", str(driver))
        yield
