"""Headless draws fallback glyphs as headed does at the claimed scale (0057).

Glyphs from a fallback font take their rendering settings from the browser
process, which places them at subpixel offsets when the screen's scale is above
1. The X11 and GTK code tell it the scale; the headless screen never did, so at
devicePixelRatio 1.25 an emoji drawn on a canvas came out differently headless
than headed for the same identity.
"""

from __future__ import annotations

import copy
from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options

EMOJI = """() => { const c = document.createElement('canvas'); c.width = 120; c.height = 40;
  const g = c.getContext('2d'); g.font = '24px sans-serif'; g.fillText('😀🎉 quiz', 4, 30); return c.toDataURL(); }"""


def test_a_fallback_glyph_is_drawn_alike_headless_and_headed(binary: Path) -> None:
    headed = options(binary, os_name="windows", headless=False, config={"window.devicePixelRatio": 1.25})
    headless = copy.deepcopy(headed)
    headless.update(headless=True, ignore_default_args=options(binary, headless=True)["ignore_default_args"])
    drawn = []
    with sync_playwright() as playwright:
        for launch in (headed, headless):
            browser = playwright.chromium.launch(**launch)
            try:
                # Playwright's default viewport would emulate a scale of 1.
                page = browser.new_page(no_viewport=True)
                page.goto("about:blank")
                assert page.evaluate("devicePixelRatio") == 1.25
                drawn.append(page.evaluate(EMOJI))
            finally:
                browser.close()
    assert drawn[0] == drawn[1], "the emoji was drawn differently headless"
