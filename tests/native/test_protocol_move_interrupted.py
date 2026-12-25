"""A page that goes while a mouse move is pending takes only itself down (0064).

A move is answered before the page has it, and one sent within 8 ms of the last
waits its turn. A page closed in between never answered, the browser's cleanup
waited for it for ever, and every other page of the browser froze with it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Awaitable, Callable

import pytest
from playwright.async_api import Browser, Error, Page, async_playwright

from _procs import main_processes, options

ROUNDS = 60
PAGE = "<!doctype html><title>{}</title><body style='height: 500px'>"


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


async def drive(binary: Path, step: Callable[[Page, int], Awaitable[None]]) -> None:
    async def serve(route) -> None:
        host = route.request.url.split("/")[2]
        await route.fulfill(body=PAGE.format(host), content_type="text/html")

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
    "step", [close_during_a_click, close_during_moves_and_held_commands, leave_during_moves], ids=lambda s: s.__name__
)
def test_a_page_that_goes_during_a_move_leaves_the_browser_working(binary: Path, step) -> None:  # noqa: ANN001
    asyncio.run(drive(binary, step))
