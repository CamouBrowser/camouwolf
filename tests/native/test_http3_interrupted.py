"""The relayed QUIC connections of 0065 end cleanly wherever they are cut.

A page closes, an association drops or a proxy talks nonsense at any step: the
greeting, the association, the handshake, a request, a WebTransport session.
Each step's objects are freed by different owners, so a mistake is a crash of
the network process, which every page of the browser shares and which the
browser restarts without a word.
"""

from __future__ import annotations

import asyncio
import random
from pathlib import Path
from typing import Any, List

import psutil
from playwright.async_api import Browser, Error, async_playwright

from _procs import main_processes, options
from _socks5 import Socks5Proxy
from test_http3_proxied import FETCH, WEBTRANSPORT, World, certificate, loop, world  # noqa: F401 -- fixtures

ROUNDS = 40
AT_ONCE = 3
# Replies to UDP ASSOCIATE no proxy should give: cut short, of an unknown
# address type, a name longer than what follows, and noise.
NONSENSE = (b"", b"\x05\x00\x00", b"\x05\x00\x00\x09" + bytes(20), b"\x05\x00\x00\x03\xff" + b"a" * 10,
            bytes(range(256)) * 12)


class Nonsense(Socks5Proxy):
    """Grants CONNECT as ever, and answers UDP ASSOCIATE with NONSENSE."""

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        write, asked = writer.write, len(self.commands)

        def answer(data: bytes) -> None:
            refused = data[:2] == b"\x05\x07" and 3 in self.commands[asked:]
            write(random.choice(NONSENSE) if refused else data)

        writer.write = answer  # type: ignore[method-assign]
        await super().serve(reader, writer)


def network_processes(browser_main: psutil.Process) -> List[int]:
    found = []
    for child in browser_main.children(recursive=True):
        try:
            if any("network.mojom.NetworkService" in arg for arg in child.cmdline()):
                found.append(child.pid)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
    return found


async def interrupted(browser: Browser, world: World, number: int, draw: random.Random) -> None:  # noqa: F811
    kind = draw.choice(["relay", "relay", "relay", "nonsense", "refuse", "ignore", "drop"])
    # An exit address of its own, as two proxies' relays may not answer for each other.
    exit_ip = f"203.0.{number // 250}.{number % 250 + 1}"
    proxy = (Nonsense(world.net, udp="refuse", exit_ip=exit_ip) if kind == "nonsense"
             else Socks5Proxy(world.net, udp=kind, exit_ip=exit_ip))
    server = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(proxy.start(), world.loop))
    context = await browser.new_context(proxy={"server": server})
    page = await context.new_page()
    cut, wait = draw.choice(["context", "page", "association", "nothing"]), draw.uniform(0, 1.2)

    async def use() -> None:
        try:
            await page.goto(world.one.url)
            for origin in (world.one, world.two, world.one):
                await page.evaluate(FETCH, [origin.url, 4, 30])
            if kind == "relay":
                await page.evaluate(WEBTRANSPORT, [world.one.url, world.certificate.hash])
        except Error:
            pass  # what was cut may fail; it may not hang or take others down

    async def stop() -> None:
        await asyncio.sleep(wait)
        if cut == "context":
            await context.close()
        elif cut == "page":
            await page.close()
        elif cut == "association":
            world.loop.call_soon_threadsafe(lambda: [control.close() for control in proxy.controls])

    await asyncio.gather(use(), stop())
    if cut != "context":
        await context.close()
    world.loop.call_soon_threadsafe(proxy.server.close)


def test_the_network_process_outlives_every_cut(binary: Path, world: World) -> None:  # noqa: F811
    async def drive() -> Any:
        draw = random.Random(65)
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(**options(binary, args=world.certificate.args))
            (main,) = main_processes()
            before = None
            try:
                for n in range(0, ROUNDS * AT_ONCE, AT_ONCE):
                    await asyncio.wait_for(
                        asyncio.gather(*(interrupted(browser, world, n + i, draw) for i in range(AT_ONCE))), 30)
                    before = before or network_processes(main)
                after = network_processes(main)
            except asyncio.TimeoutError:
                main.kill()
                raise AssertionError(f"a page was still waiting 30 s into round {n // AT_ONCE + 1}")
            await browser.close()
            return before, after

    before, after = asyncio.run(drive())
    assert before and before == after, (before, after)
    assert len(world.one.quic_clients) > ROUNDS, "too few connections got as far as HTTP/3 to be cut"
