"""A claimed WebGL value costs what the host's answer costs (0007).

Chrome asks the GPU process for the renderer string and for limits such as
ALIASED_LINE_WIDTH_RANGE on every getParameter() call. An answer from the config
alone runs about a hundred times faster, which a page reads as a rewritten
value. Each call is timed against getError(), which makes the same round trip,
in alternating blocks in one page, so load on the machine slows both alike. The
same binary launched with no config, which answers as Chromium does, shows the
measure sees the trip.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options

ROUND_TRIP = 0.2
ACCELERATED = ["--ignore-gpu-blocklist", "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"]

# Time per getParameter() over time per getError(), from 200 blocks of each.
COST = """() => {
  const gl = document.createElement('canvas').getContext('webgl');
  const ext = gl.getExtension('WEBGL_debug_renderer_info');
  const block = (call) => { const t0 = performance.now(); for (let i = 0; i < 20; i++) call(); return performance.now() - t0; };
  const cost = (pname) => {
    let read = 0, roundTrip = 0;
    for (let n = 0; n < 200; n++) { read += block(() => gl.getParameter(pname)); roundTrip += block(() => gl.getError()); }
    return read / roundTrip;
  };
  return {renderer: cost(ext.UNMASKED_RENDERER_WEBGL), lineWidth: cost(gl.ALIASED_LINE_WIDTH_RANGE)};
}"""


def _cost(launch_options: dict) -> dict:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**launch_options)
        try:
            page = browser.new_page()
            page.goto("about:blank")
            return page.evaluate(COST)
        finally:
            browser.close()


def test_a_claimed_value_takes_the_hosts_round_trip(binary: Path) -> None:
    claimed = options(binary, args=ACCELERATED, rendering="spoofed")
    assert "webGl:renderer" in "".join(v for k, v in claimed["env"].items() if k.startswith("CAMOU_CONFIG_"))
    stock = {**claimed, "env": {k: v for k, v in claimed["env"].items() if not k.startswith("CAMOU_CONFIG_")}}
    claimed_cost, stock_cost = _cost(claimed), _cost(stock)
    for name, cost in claimed_cost.items():
        # An answer from memory measures 0.02 of a round trip or less, one that makes the trip 1 or
        # more (up to 5 under load); stock shows the measure sees the trip.
        assert stock_cost[name] > ROUND_TRIP, f"{name}: stock measured {stock_cost[name]:.3f} of a round trip"
        assert cost > ROUND_TRIP, f"{name}: {cost:.3f} of a round trip claimed against {stock_cost[name]:.3f} stock"
