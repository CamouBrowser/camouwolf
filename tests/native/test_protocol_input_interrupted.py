"""A page that goes while a client's input is on its way takes only itself down (0062, 0064).

A move is answered before the page has it, and one sent within 8 ms of the last
waits its turn. A page closed in between never answered, the browser's cleanup
waited for it for ever, and every other page of the browser froze with it. Text
is pasted and shifted keys are typed over some 200 ms of timed steps, which a
page can leave in the middle of as well.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Awaitable, Callable

import pytest
from playwright.async_api import Browser, Error, Page, async_playwright

from _procs import main_processes, options

ROUNDS = 60
PAGE = "<!doctype html><title>{}</title><body style='height: 500px'><textarea></textarea><iframe src='https://frame.test/'></iframe>"


async def quietly(action: Awaitable) -> None:
    # A page that is going may refuse what it is asked; only a hang is a failure.
    try:
        await action
    except Error:
        pass


async def close_during_a_click(page: Page, n: int) -> None:
    await asyncio.gather(page.close(), quietly(page.mouse.click(1, 2)))


async def close_during_moves_and_held_commands(page: Page, n: int) -> None:
    await asyncio.gather(
        quietly(page.mouse.move(10 + n, 10, steps=5)),
        quietly(page.evaluate("() => 1")),
        quietly(page.mouse.click(20, 20 + n)),
        quietly(page.title()),
        page.close(),
    )


async def leave_during_moves(page: Page, n: int) -> None:
    # Another site, so the page's renderer is replaced under the moves. They are
    # the client's to make and must not fail because the page went.
    await page.goto("https://one.test/")
    await asyncio.gather(page.goto("https://two.test/"), page.mouse.move(100, 10 + n, steps=8))
    assert await page.title() == "two.test"


async def remove_the_frame_under_moves(page: Page, n: int) -> None:
    await page.goto("https://one.test/")
    box = await page.locator("iframe").bounding_box()
    await asyncio.gather(
        page.mouse.move(box["x"] + 50, box["y"] + 50 + n % 20, steps=6),
        page.evaluate("document.querySelector('iframe').remove()"),
    )
    assert await page.title() == "one.test"


async def leave_during_text(page: Page, n: int) -> None:
    # At a different moment of the paste or of the Shift each round. The text is
    # the client's to enter: it must be answered, and not fail because the page
    # went, unless the client closed the page itself.
    await page.goto("https://one.test/")
    await page.focus("textarea")
    leave = [page.close, page.reload, lambda: page.goto("https://two.test/")][n % 3]

    async def leaves() -> None:
        await asyncio.sleep(n % 12 * 0.02)
        await leave()

    text = page.keyboard.insert_text("a whole string") if n // 3 % 2 else page.keyboard.type("A!")
    await asyncio.gather(quietly(text) if n % 3 == 0 else text, leaves())
    if not page.is_closed():
        # No key is left down and no text is left over for the next page.
        await page.fill("textarea", "after")
        assert await page.input_value("textarea") == "after"


KEYS = """() => {
  window.keys = [];
  for (const type of ['keydown', 'keyup'])
    addEventListener(type, (e) => keys.push([type, e.key, e.shiftKey]), true);
  document.querySelector('textarea').focus();
}"""


async def leave_with_a_shifted_key_down(page: Page, n: int) -> None:
    # The page goes in the wait between the Shift and its key, and the key's own
    # release comes to the next page, or never comes. That page is owed no
    # release of a Shift it never saw, and its own shifted keys still get one.
    await page.goto("https://one.test/")
    await page.focus("textarea")
    down = asyncio.ensure_future(page.keyboard.down("A"))
    await asyncio.sleep(n % 6 * 0.01)
    await page.goto("https://two.test/")
    await down
    await page.evaluate(KEYS)
    if n % 2:
        await page.keyboard.up("A")
        released = await page.evaluate("keys.splice(0)")
        assert released == [["keyup", "A", False]], released
    await page.keyboard.press("B")
    pressed = await page.evaluate("keys")
    assert pressed == [["keydown", "Shift", True], ["keydown", "B", True],
                       ["keyup", "B", True], ["keyup", "Shift", False]], pressed


async def drive(binary: Path, step: Callable[[Page, int], Awaitable[None]]) -> None:
    async def serve(route) -> None:
        host = route.request.url.split("/")[2]
        body = "<!doctype html>" if host == "frame.test" else PAGE.format(host)
        await route.fulfill(body=body, content_type="text/html")

    async def one(browser: Browser, n: int) -> None:
        context = await browser.new_context()
        await context.route("**/*", serve)
        await step(await context.new_page(), n)
        await context.close()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(**options(binary))
        for n in range(ROUNDS):
            try:
                await asyncio.wait_for(one(browser, n), 20)
            except asyncio.TimeoutError:
                # Closing would wait for the frozen browser as well.
                for process in main_processes():
                    process.kill()
                pytest.fail(f"the browser stopped answering in round {n + 1}")
        await browser.close()


@pytest.mark.parametrize(
    "step",
    [close_during_a_click, close_during_moves_and_held_commands, leave_during_moves, remove_the_frame_under_moves,
     leave_during_text, leave_with_a_shifted_key_down],
    ids=lambda s: s.__name__,
)
def test_a_page_that_goes_during_input_leaves_the_browser_working(binary: Path, step) -> None:  # noqa: ANN001
    asyncio.run(drive(binary, step))
