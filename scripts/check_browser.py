"""Fail deployment early if Chromium or its system libraries are missing."""
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright

with sync_playwright() as playwright:
    browser = playwright.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
    page = browser.new_page()
    page.set_content("<title>Browser ready</title>")
    assert page.title() == "Browser ready"
    browser.close()
    # Google providers use a persistent context and the full Chromium binary.
    with TemporaryDirectory() as profile:
        context = playwright.chromium.launch_persistent_context(
            profile,
            headless=True,
            executable_path=playwright.chromium.executable_path,
            args=["--disable-dev-shm-usage"],
        )
        context.pages[0].set_content("<title>Persistent browser ready</title>")
        assert context.pages[0].title() == "Persistent browser ready"
        context.close()
print("Chromium launch check passed")
