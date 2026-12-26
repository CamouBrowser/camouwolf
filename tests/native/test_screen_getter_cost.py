"""A configured screen value costs a page what the real one does (0004).

A configured screen.width or screen.colorDepth answered from the config and
skipped the screen lookup stock does, so it took less time than stock's against
the same control, a difference a page can time.
"""

from __future__ import annotations

import math
from statistics import median
from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options
from ci.browser import claimed_config

PAGE = "<!doctype html><p>probe</p>"

# One round: each getter's cost over navigator.onLine's, twelve times over, in
# blocks of 50000 calls that rotate which goes first. A getter of the same kind
# as the control: against document.hidden the ratio of every getter moved together
# from one browser process to the next, by up to 0.3 (log2), which no getter's own
# change could be told from. One block of 200000 of each a round let the machine's
# speed change between a getter and its control: on shared cores the test's answer
# then ranged over -0.09 to 0.32, and over 0.15 to 0.22 with these blocks.
ROUND = """() => {
  const loop = (f) => { const t0 = performance.now(); let a = 0; for (let i = 0; i < 50000; i++) a += f(); return performance.now() - t0; };
  const kinds = {control: () => (navigator.onLine ? 1 : 0), width: () => screen.width, colorDepth: () => screen.colorDepth};
  const names = Object.keys(kinds), ratios = {width: [], colorDepth: []};
  for (let n = 0; n < 12; n++) {
    const took = {};
    for (let k = 0; k < 3; k++) { const name = names[(n + k) % 3]; took[name] = loop(kinds[name]); }
    for (const name in ratios) ratios[name].push(took[name] / took.control);
  }
  return ratios;
}"""


def launch(playwright, launch_options: dict):
    browser = playwright.chromium.launch(**launch_options)
    page = browser.new_page()
    page.route("https://probe.test/", lambda route: route.fulfill(body=PAGE, content_type="text/html"))
    page.goto("https://probe.test/")
    return browser, page


def test_a_configured_screen_value_costs_what_the_real_one_does(binary: Path) -> None:
    # Two browsers side by side, their rounds alternated, so the machine's load
    # weighs on both alike; log2 of the configured's median ratio over the real's.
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
    gaps = [math.log2(median(x for c, _ in rounds for x in c[name]) / median(x for _, r in rounds for x in r[name]))
            for name in ("width", "colorDepth")]
    assert -0.1 < sum(gaps) / len(gaps) < 0.3, gaps
