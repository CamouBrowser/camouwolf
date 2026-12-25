"""Proxied WebRTC cut off at any moment takes only itself down, and never goes round the proxy (0031).

A peer connection's UDP goes through a SOCKS5 association its socket owns, made
in several steps. Pages gather candidates and open data channels while the page
closes, loads another one or is left, the association is dropped, refused, left
unanswered or granted by a proxy talking nonsense. Every call must answer, the
network process must be the one that started, and a STUN server on this
machine's own address, where a leak would arrive, must hear nothing.
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Browser, Error, async_playwright

from _procs import main_processes, options
from _socks5 import EXIT, Socks5Proxy
from test_http3_interrupted import Nonsense, network_processes
from test_webrtc_proxied import (  # noqa: F401 - loop and local_stun are fixtures
    LOOPBACK, PAGE, STUN_ADDR, STUN_NAME, LocalStun, local_stun, loop, start_internet,
)

SECONDS = float(os.environ.get("CAMOUWOLF_WEBRTC_SECONDS", "25"))
PAGES = 4
LIMIT = 25.0
GATHER = """async (urls) => {
  const pc = new RTCPeerConnection({iceServers: urls.map((u) => ({urls: u}))});
  pc.createDataChannel('x');
  const found = [];
  const ended = new Promise((done) => {
    setTimeout(done, 1500);
    pc.onicecandidate = (e) => e.candidate ? found.push(e.candidate.candidate) : done();
  });
  await pc.setLocalDescription();
  await ended;
  if (Math.random() < 0.5) pc.close();
  return found.length;
}"""


async def interrupted(browser: Browser, proxy: Socks5Proxy, leak_url: str, draw: random.Random) -> str:
    proxy.udp = draw.choice(["relay", "relay", "relay", "refuse", "ignore", "drop"])
    urls = [f"stun:{STUN_ADDR[0]}:{STUN_ADDR[1]}", f"stun:{STUN_NAME}:{STUN_ADDR[1]}",
            f"stun:n{draw.randrange(40)}.relay.test:3478", leak_url]
    context = await browser.new_context()
    await context.route("**/*", lambda route: route.fulfill(body="<!doctype html>", content_type="text/html"))
    page = await context.new_page()
    await page.goto(PAGE)
    cut = draw.choice(["close", "reload", "leave", "context", "association", "nothing"])
    outcome = Counter()

    async def use(script: str, *args: Any) -> None:
        try:
            await page.evaluate(script, *args)
        except Error:
            outcome["cut"] += 1  # what was cut may fail; it may not hang

    async def interrupt() -> None:
        await asyncio.sleep(draw.choice([0, 0.002, 0.01, 0.03]) + draw.random() * draw.choice([0.02, 0.3, 1.5]))
        if cut == "close":
            await page.close()
        elif cut == "reload":
            await page.reload()
        elif cut == "leave":
            await page.goto("https://elsewhere.test/")
        elif cut == "context":
            await context.close()
        elif cut == "association":
            for _ in range(5):
                for control in list(proxy.controls):
                    proxy.server.get_loop().call_soon_threadsafe(control.close)
                await asyncio.sleep(0.05)

    await asyncio.gather(use(GATHER, urls), use(GATHER, urls), use(LOOPBACK), interrupt())
    await context.close()
    return cut


async def drive(binary: Path, proxy: Socks5Proxy, proxy_url: str, leak_url: str, seed: int) -> Counter:
    draw, rounds = random.Random(seed), Counter()
    async with async_playwright() as playwright:
        launch = options(binary, config={"webrtc:ipv4": EXIT}, proxy={"server": proxy_url})
        browser = await playwright.chromium.launch(**launch)
        (main,) = main_processes()
        warm = await browser.new_page()
        await warm.goto("http://exit.test/")
        network = network_processes(main)
        assert len(network) == 1, network

        async def worker() -> None:
            while time.monotonic() < end:
                rounds[await asyncio.wait_for(interrupted(browser, proxy, leak_url, draw), LIMIT)] += 1

        end = time.monotonic() + SECONDS
        try:
            await asyncio.gather(*(worker() for _ in range(PAGES)))
        except asyncio.TimeoutError:
            for process in main_processes():
                process.kill()
            pytest.fail(f"a page stopped answering after {sum(rounds.values())} rounds: {dict(rounds)}")
        assert network_processes(main) == network, f"the network process went, in {dict(rounds)}"
        await browser.close()
    return rounds


@pytest.mark.parametrize("nonsense", [False, True], ids=["proxy", "nonsense"])
def test_webrtc_cut_off_at_any_moment_harms_nothing_else(
    binary: Path, loop: asyncio.AbstractEventLoop, local_stun: Any, nonsense: bool  # noqa: F811
) -> None:
    leak: LocalStun
    leak, leak_url = local_stun
    net, stun, proxy_url, proxy = start_internet(loop)
    if nonsense:
        proxy = Nonsense(net)
        proxy_url = asyncio.run_coroutine_threadsafe(proxy.start(), loop).result(10)
    seed = int(os.environ.get("CAMOUWOLF_WEBRTC_SEED", "1"))
    rounds = asyncio.run(drive(binary, proxy, proxy_url, leak_url, seed))
    print(f"rounds {dict(rounds)}, associations {proxy.associations}, STUN requests {len(stun.requests)}")
    assert stun.requests, "nothing was relayed, so nothing was tested"
    assert leak.requests == [], leak.requests[:5]
