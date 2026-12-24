"""A claimed MAX_SAMPLES is one the driver honours (0007).

A page reads the sample counts a format offers (getInternalformatParameter)
and allocates a multisampled renderbuffer at MAX_SAMPLES. With the claimed
GPU's MAX_SAMPLES above the host's, the counts stopped at the host's and the
allocation failed: a limit reported and not honoured. The claimed counts are
offered, a count only the claimed GPU has is allocated at the host's largest
and reported as asked, and one above the claim is refused. The host's own
counts come from the same binary launched with no config. (WebGL2 requires a
MAX_SAMPLES of at least 4, SwiftShader's, so no claim falls below it here.)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from playwright.sync_api import sync_playwright

from _procs import options

ACCELERATED = ["--ignore-gpu-blocklist", "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"]
MAX_SAMPLES = 0x8D57
INVALID_ENUM = 0x0500
INVALID_OPERATION = 0x0502

SAMPLES = """(requests) => {
  const gl = document.createElement('canvas').getContext('webgl2');
  const out = {
    max: gl.getParameter(gl.MAX_SAMPLES),
    counts: Array.from(gl.getInternalformatParameter(gl.RENDERBUFFER, gl.RGBA8, gl.SAMPLES)),
    storage: {},
  };
  for (const requested of requests) {
    gl.bindRenderbuffer(gl.RENDERBUFFER, gl.createRenderbuffer());
    gl.renderbufferStorageMultisample(gl.RENDERBUFFER, requested, gl.RGBA8, 16, 16);
    const error = gl.getError();
    gl.bindFramebuffer(gl.FRAMEBUFFER, gl.createFramebuffer());
    gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.RENDERBUFFER,
                               gl.getParameter(gl.RENDERBUFFER_BINDING));
    out.storage[requested] = {
      error,
      samples: gl.getRenderbufferParameter(gl.RENDERBUFFER, gl.RENDERBUFFER_SAMPLES),
      complete: gl.checkFramebufferStatus(gl.FRAMEBUFFER) === gl.FRAMEBUFFER_COMPLETE,
    };
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
  }
  return out;
}"""


def _samples(binary: Path, requests: List[int], claim: Any = None) -> Dict[str, Any]:
    config = {"webGl2:parameters": {str(MAX_SAMPLES): claim}} if claim else {}
    launch = options(binary, args=ACCELERATED, config=config)
    if not claim:
        launch["env"] = {k: v for k, v in launch["env"].items() if not k.startswith("CAMOU_CONFIG_")}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**launch)
        try:
            page = browser.new_page()
            page.goto("about:blank")
            return page.evaluate(SAMPLES, requests)
        finally:
            browser.close()


def test_a_claimed_max_samples_above_the_hosts_is_honoured(binary: Path) -> None:
    host = _samples(binary, [])["counts"]
    assert host, "the host offers no multisampled RGBA8"
    claim = 4 * host[0]
    got = _samples(binary, [claim, 3 * host[0], claim + 1], claim)
    assert got["max"] == claim
    assert got["counts"] == [claim, 2 * host[0], *host]
    assert got["storage"][str(claim)] == {"error": 0, "samples": claim, "complete": True}
    # Rounded up to the next count offered, as a driver allocates.
    assert got["storage"][str(3 * host[0])] == {"error": 0, "samples": claim, "complete": True}
    assert got["storage"][str(claim + 1)]["error"] == INVALID_OPERATION



GATED = """() => {
  const gl = document.createElement('canvas').getContext('webgl');
  const read = (pname) => { const value = gl.getParameter(pname); return [value, gl.getError()]; };
  const out = {webgl2Only: read(0x8D57), extensionBefore: read(0x8824)};
  gl.getExtension('WEBGL_draw_buffers');
  out.extensionAfter = read(0x8824);
  return out;
}"""


def test_a_claimed_name_the_context_does_not_take_answers_null(binary: Path) -> None:
    # MAX_SAMPLES is WebGL2's, and MAX_DRAW_BUFFERS_WEBGL is WEBGL_draw_buffers' until it is enabled.
    # The drawn identity's extensions vary; this one lists WEBGL_draw_buffers, as most GPUs do.
    config = {"webGl:parameters": {str(MAX_SAMPLES): 16, str(0x8824): 4},
              "webGl:supportedExtensions": ["WEBGL_draw_buffers"]}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary, args=ACCELERATED, config=config))
        try:
            page = browser.new_page()
            page.goto("about:blank")
            got = page.evaluate(GATED)
        finally:
            browser.close()
    assert got == {"webgl2Only": [None, INVALID_ENUM], "extensionBefore": [None, INVALID_ENUM],
                   "extensionAfter": [4, 0]}
