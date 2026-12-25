"""The driver's own CustomEvents stay in the driver's world (0040).

Playwright dispatches __playwright_mark_target__ and __playwright_reset_targets__
on the target of every click, hover and locator action. They came from its
isolated world and reached the page's listeners, which no browser a person uses
dispatches.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from playwright.sync_api import sync_playwright

from _procs import options

PAGE = """<!doctype html><title>driver events</title>
<button id="b">go</button><input id="d" type="date">
<script>
  window.seen = {driver: [], page: [], input: []};
  for (const type of ['__playwright_mark_target__', '__playwright_reset_targets__'])
    document.addEventListener(type, () => seen.driver.push(type), true);
  document.addEventListener('page-signal', () => seen.page.push('page-signal'));
  document.getElementById('d').addEventListener('input', e => seen.input.push(e.isTrusted));
</script>"""


def drive(binary: Path) -> Dict[str, Any]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary, headless=False))
        try:
            page = browser.new_page()
            page.route("https://events.test/", lambda route: route.fulfill(body=PAGE, content_type="text/html"))
            page.goto("https://events.test/")
            page.locator("#b").hover()
            page.locator("#b").click()
            page.locator("#d").fill("2026-12-22")
            page.evaluate("document.dispatchEvent(new CustomEvent('page-signal'))")
            return page.evaluate("seen")
        finally:
            browser.close()


def test_the_page_never_sees_the_drivers_signals(binary: Path) -> None:
    seen = drive(binary)
    assert seen["driver"] == []
    # A page's own CustomEvent still reaches it, and a fill's input event is
    # still the page's, trusted as a user's.
    assert seen["page"] == ["page-signal"]
    assert seen["input"] == [True]
