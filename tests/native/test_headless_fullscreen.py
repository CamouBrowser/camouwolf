"""A headless fullscreen covers the whole screen, as headed does (0059).

Headless Chromium sized a fullscreen window to the screen's work area, the size
it gives a maximized one, so outerHeight stopped short of screen.height by the
taskbar. A fullscreen window covers the taskbar.

The screen is one recorded at 150%: 2560x1600 pixels, 1706.67 CSS pixels wide,
which a size rounded twice on its way through DIPs measured as 1708.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options

PAGE = """<button onclick="document.documentElement.requestFullscreen()">go</button>"""

SCREEN = {"screen.width": 1707, "screen.height": 1067, "screen.availWidth": 1707, "screen.availHeight": 1019,
          "screen.availLeft": 0, "screen.availTop": 0, "window.devicePixelRatio": 1.5}

SIZES = "() => [outerWidth, outerHeight, screen.width, screen.height]"


def test_a_headless_fullscreen_covers_the_screen(binary: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary, os_name="windows", headless=True, config=SCREEN))
        try:
            page = browser.new_page(no_viewport=True)
            page.set_content(PAGE)
            page.click("button")
            page.wait_for_function("() => matchMedia('(display-mode: fullscreen)').matches")
            outer_width, outer_height, width, height = page.evaluate(SIZES)
        finally:
            browser.close()
    assert (outer_width, outer_height) == (width, height)
