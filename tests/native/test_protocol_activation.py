"""A protocol evaluation activates the page only while it runs (patch 0053).

Playwright evaluates with `userGesture`, which left the page with transient
activation for seconds after the call and `hasBeenActive` for its life, with no
input behind either. The page's own code records what it sees on a timer, so
the read is never made inside an evaluation.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options

PAGE = """<button>b</button><script>
  window.seen = [];
  setInterval(() => window.seen.push([navigator.userActivation.hasBeenActive, navigator.userActivation.isActive]), 20);
</script>"""


def latest(page) -> list:
    page.wait_for_timeout(200)
    return page.evaluate("() => window.seen[window.seen.length - 1]")


def test_page_code_after_an_evaluate_has_no_activation(binary: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary))
        try:
            page = browser.new_page()
            page.set_content(PAGE)
            page.evaluate("() => 1")
            assert latest(page) == [False, False]
            # A timer the evaluation set runs after it, as the page's own code: the popup blocker stops it.
            page.evaluate("() => setTimeout(() => { window.blocked = window.open('about:blank') === null; }, 50)")
            page.wait_for_function("() => 'blocked' in window")
            assert page.evaluate("() => window.blocked")
        finally:
            browser.close()


def test_what_an_evaluate_opens_itself_still_opens(binary: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary))
        try:
            page = browser.new_page()
            page.set_content(PAGE)
            with page.expect_popup():
                assert page.evaluate("() => window.open('about:blank') !== null")
            assert latest(page) == [False, False]
        finally:
            browser.close()


def test_input_activates_the_page_and_an_evaluate_keeps_it(binary: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary))
        try:
            page = browser.new_page()
            page.set_content(PAGE)
            page.click("button")
            page.evaluate("() => 1")
            assert latest(page) == [True, True]
        finally:
            browser.close()
