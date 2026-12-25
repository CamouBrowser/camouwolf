"""A thrown error costs the same at any stack depth under a client (0056).

With the Runtime domain enabled, as Playwright enables it, V8 took a 200-frame
trace of every error in case it went uncaught, so a throw cost time in proportion
to the stack's depth. A page times throws at depths 10 to 200 and fits a line:
with no client the cost stays under the timer's resolution and no line fits.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options

# r² of a line through the cost of a throw and a stack read at depths 10..200.
FIT = """() => {
  const at = (depth) => {
    if (depth > 0) return at(depth - 1);
    const t0 = performance.now();
    let sink = 0;
    for (let i = 0; i < 3; i++) { try { throw new Error('probe'); } catch (e) { sink += e.stack.length; } }
    return (performance.now() - t0) / 3 + sink * 0;
  };
  const xs = [], ys = [];
  for (let depth = 10; depth <= 200; depth += 10) {
    let total = 0;
    for (let n = 0; n < 4; n++) total += at(depth);
    xs.push(depth); ys.push(total / 4);
  }
  const mean = (v) => v.reduce((a, b) => a + b, 0) / v.length;
  const mx = mean(xs), my = mean(ys);
  let sxy = 0, sxx = 0;
  for (let i = 0; i < xs.length; i++) { sxy += (xs[i] - mx) * (ys[i] - my); sxx += (xs[i] - mx) ** 2; }
  const slope = sxy / sxx, icept = my - slope * mx;
  let res = 0, tot = 0;
  for (let i = 0; i < xs.length; i++) { res += (ys[i] - slope * xs[i] - icept) ** 2; tot += (ys[i] - my) ** 2; }
  return tot ? 1 - res / tot : 0;
}"""


def test_a_throw_costs_the_same_at_any_depth(binary: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary))
        try:
            page = browser.new_page()
            page.goto("about:blank")
            fits = sorted(page.evaluate(FIT) for _ in range(5))
        finally:
            browser.close()
    # Under a 200-frame capture the fit was 0.66 to 0.95; with no client, 0 to 0.17.
    assert fits[2] < 0.4, f"a throw's cost follows the stack's depth (r² {fits})"
