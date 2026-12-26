"""Logging an object costs a page what logging a string does (0050).

Playwright enables the Runtime domain, and the inspector then describes every
logged value for it, previews included. Done inside console.log, that made an
object take 1.7 times a string's time, which a page measures in a loop and
reads as an attached client. The description now runs after the page's script.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options

# The page's own script times 1000 console.log calls of an object against the
# same of a string, a small object as a detector logs and a large one, over 40
# rounds. A block of 200 lasted 2 ms, a few ticks of performance.now(), and the
# pause before each round lets the client take what was logged before it.
#
# A round times both kinds back to back in one task and only they are compared:
# on a shared core the machine's speed changes between rounds, and the fastest
# object block over the fastest string block read 0.63 to 1.67 when one kind met
# a fast moment the other did not. Rounds alternate which kind goes first, and
# the two orders weigh the same.
PAGE = """<!doctype html><script>
const big = Object.fromEntries(Array.from({length: 40}, (_, i) => ['key' + i, {value: i, list: [i, i + 1]}]));
const block = (f) => { const t0 = performance.now(); for (let i = 0; i < 1000; i++) f(i); return performance.now() - t0; };
const quiet = () => new Promise((r) => setTimeout(r, 20));
const median = (a) => { a.sort((x, y) => x - y); return (a[9] + a[10]) / 2; };
const ratio = async (object) => {
  const stringFirst = [], objectFirst = [], string = () => console.log('cfp');
  for (let n = 0; n < 20; n++) {
    await quiet();
    const s1 = block(string), o1 = block(object);
    stringFirst.push(o1 / s1);
    await quiet();
    const o2 = block(object), s2 = block(string);
    objectFirst.push(o2 / s2);
  }
  return Math.sqrt(median(stringFirst) * median(objectFirst));
};
(async () => { window.ratios = {small: await ratio((i) => console.log({i})), large: await ratio(() => console.log(big))}; })();
</script>"""


def test_a_logged_object_costs_what_a_string_does(binary: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary))
        try:
            page = browser.new_page()
            logged = []
            page.on("console", lambda message: logged.append(message))
            page.route("https://probe.test/", lambda route: route.fulfill(body=PAGE, content_type="text/html"))
            page.goto("https://probe.test/")
            page.wait_for_function("() => window.ratios")
            ratios = page.evaluate("() => window.ratios")
            page.evaluate("() => console.log({kept: 1})")
            page.wait_for_function("() => true")
        finally:
            browser.close()
    # With no client an object takes 1.0 to 1.15 times a string. Described inside the
    # call it took 1.7 times; reported later while a string was not, half.
    assert all(0.8 < r < 1.35 for r in ratios.values()), ratios
    # The client still reads what was logged, in order, with the object described.
    assert logged and logged[-1].text == "{kept: 1}"
