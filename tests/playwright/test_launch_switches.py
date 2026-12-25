"""The launch carries none of Playwright's switches a page can measure.

The launcher leaves them out (camoucore's IGNORED_DEFAULT_ARGS); stock Chrome
has none of them.
"""

from playwright.async_api import Page


async def test_a_history_burst_is_rate_limited(page: Page) -> None:
    # Chrome's IPC flooding protection ignores history updates past 200 in ten
    # seconds; --disable-ipc-flooding-protection let all 300 through.
    await page.goto("about:blank")
    await page.set_content("<p>history</p>")
    state = await page.evaluate(
        """() => {
            for (let i = 0; i < 300; i++) history.replaceState({i}, '', '#' + i);
            return history.state.i;
        }"""
    )
    assert state == 199
