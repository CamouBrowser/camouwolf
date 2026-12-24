"""A page a protocol client navigates to has the focus, as one typed into the address bar does (0060).

A launch's first tab starts on a blank page with the focus in the address bar.
A person's Enter there moves it to the page; Playwright's goto left it in the
bar, so the page could not take pointer lock (WrongDocumentError where a
person's page gets NotAllowedError or the lock) and its frames never had focus.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options

PAGE = "<!doctype html><p>probe</p>"

# Run in an evaluation, which carries a gesture: a page with the focus gets the lock.
LOCK = "() => document.body.requestPointerLock().then(() => 'locked', (e) => e.name)"


def test_a_navigated_first_tab_has_the_focus(binary: Path, tmp_path: Path) -> None:
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(tmp_path, **options(binary, headless=False))
        try:
            page = context.pages[0]
            page.route("https://probe.test/", lambda route: route.fulfill(body=PAGE, content_type="text/html"))
            page.goto("https://probe.test/")
            lock = page.evaluate(LOCK)
        finally:
            context.close()
    assert lock == "locked"
