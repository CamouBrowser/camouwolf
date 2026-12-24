"""A permission request waits for an answer headless, as headed (0058).

Headed, a request no one answers stays pending behind its prompt. Chromium's
headless mode denied every request at once, which a page tells from a person's
browser in a few milliseconds.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from _procs import options

PAGE = "<!doctype html><button>go</button>"

# Each request's state 2 s after it was made, a click having activated the page.
REQUESTS = """async () => {
  const after = (p) => Promise.race([p.then(() => 'answered', (e) => 'refused ' + e.name),
                                     new Promise((r) => setTimeout(() => r('pending'), 2000))]);
  return {
    geolocation: await after(new Promise((res, rej) => navigator.geolocation.getCurrentPosition(res, (e) => rej({name: 'code' + e.code})))),
    screenDetails: await after(window.getScreenDetails()),
    midi: await after(navigator.requestMIDIAccess({sysex: true})),
  };
}"""


@pytest.mark.parametrize("headless", [True, False])
def test_an_unanswered_request_stays_pending(binary: Path, headless: bool) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary, headless=headless))
        try:
            page = browser.new_page(no_viewport=True)
            page.route("https://probe.test/", lambda route: route.fulfill(body=PAGE, content_type="text/html"))
            page.goto("https://probe.test/")
            page.click("button")
            states = page.evaluate(REQUESTS)
        finally:
            browser.close()
    assert states == {"geolocation": "pending", "screenDetails": "pending", "midi": "pending"}, states
