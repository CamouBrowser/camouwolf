"""A driven page's fullscreen is the window's, as a person's is (0054).

Playwright turns on focus emulation, which Chrome counts as a visible capture of
the tab, and a captured tab goes fullscreen inside the tab: fullscreenElement is
set, but display-mode stays 'browser' and the window is never asked to fill the
screen. A page reads that as a driven browser. How large the window then grows
is the window manager's, which the test display does not run.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options

PAGE = """<button onclick="document.documentElement.requestFullscreen()">go</button>"""


def test_fullscreen_under_playwright_is_the_windows(binary: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary, headless=False))
        try:
            page = browser.new_page()
            page.set_content(PAGE)
            page.click("button")
            page.wait_for_function("() => document.fullscreenElement !== null")
            # A detector allows the window 2.5 s; within the tab it never changes.
            page.wait_for_function("(end) => matchMedia('(display-mode: fullscreen)').matches || Date.now() > end",
                                   arg=page.evaluate("Date.now() + 2500"))
            within_tab = not page.evaluate("() => matchMedia('(display-mode: fullscreen)').matches")
        finally:
            browser.close()
    assert not within_tab, "the fullscreen stayed inside the tab"
