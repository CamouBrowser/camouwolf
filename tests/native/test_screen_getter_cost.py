"""A configured screen value costs a page what the real one does (0004).

A configured screen.width or screen.colorDepth answered from the config and
skipped the screen lookup stock does, so it took less time than stock's against
the same control, a difference a page can time.
"""

from __future__ import annotations

import math
from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options
from ci.browser import claimed_config

PAGE = "<!doctype html><p>probe</p>"

# One round: each getter's cost over navigator.onLine's, 200000 calls of each.
# A getter of the same kind as the control: against document.hidden the ratio of
# every getter moved together from one browser process to the next, by up to 0.3
# (log2), which no getter's own change could be told from.
ROUND = """() => {
  const loop = (f) => { const t0 = performance.now(); let a = 0; for (let i = 0; i < 200000; i++) a += f(); return [performance.now() - t0, a]; };
  const control = loop(() => (navigator.onLine ? 1 : 0))[0];
  return {width: loop(() => screen.width)[0] / control, colorDepth: loop(() => screen.colorDepth)[0] / control};
}"""


def launch(playwright, launch_options: dict):
    browser = playwright.chromium.launch(**launch_options)
    page = browser.new_page()
    page.route("https://probe.test/", lambda route: route.fulfill(body=PAGE, content_type="text/html"))
    page.goto("https://probe.test/")
    return browser, page


def test_a_configured_screen_value_costs_what_the_real_one_does(binary: Path) -> None:
    # Two browsers side by side, their rounds alternated, so the machine's load
    # weighs on both alike; log2 of the median ratio of the configured to the real.
    with sync_playwright() as playwright:
        claimed = options(binary, headless=False)
        assert "screen.width" in claimed_config(claimed)
        # The same launch without the identity: stock's getters, on the same switches.
        stock = {**claimed, "env": {k: v for k, v in claimed["env"].items() if not k.startswith("CAMOU_CONFIG_")}}
        (b1, configured), (b2, real) = launch(playwright, claimed), launch(playwright, stock)
        try:
            rounds = [(configured.evaluate(ROUND), real.evaluate(ROUND)) for _ in range(21)]
        finally:
            b1.close()
            b2.close()
    # Answered from the config alone, the claimed values took 0.19 to 0.33 (log2)
    # less than the host's; read after the host's, -0.01 to 0.13 more. Both
    # getters together, as one alone overlaps.
    gaps = [math.log2(sorted(c[name] / r[name] for c, r in rounds)[len(rounds) // 2])
            for name in ("width", "colorDepth")]
    assert -0.1 < sum(gaps) / len(gaps) < 0.3, gaps
