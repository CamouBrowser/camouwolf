"""A launch's switches show no infobar (0055).

Chrome showed "You are using an unsupported command-line flag" in the first tab
of a headed launch for --no-sandbox, which Playwright passes on Linux, and for
--host-resolver-rules, which a SOCKS proxy brings. The bar takes its height from
the page, and a person's Chrome has neither switch, so it shows no bar.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options

CHROME_HEIGHT = "() => outerHeight - innerHeight"


def chrome_height(page) -> int:
    # A tab brought to the front has no viewport until its first layout: innerHeight reads 0 there.
    page.wait_for_function("innerHeight > 0")
    return page.evaluate(CHROME_HEIGHT)


def test_the_startup_tab_has_no_flag_bar(binary: Path) -> None:
    # The bar is browser UI, so headed only, and it belongs to the tab Chrome opens at startup: a
    # persistent context's first page. A tab opened later in the same window never has it.
    launch = options(binary, headless=False, args=["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE localhost"])
    with tempfile.TemporaryDirectory(prefix="cw-infobar-") as profile, sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(profile, no_viewport=True, **launch)
        try:
            startup = context.pages[0]
            startup.goto("about:blank")
            later = context.new_page()
            later.goto("about:blank")
            later.bring_to_front()
            later_height = chrome_height(later)
            startup.bring_to_front()
            startup_height = chrome_height(startup)
        finally:
            context.close()
    assert startup_height == later_height, f"the startup tab lost {startup_height - later_height}px to a bar"
