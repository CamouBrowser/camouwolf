"""A proxied launch's WebRTC looks like Chrome on a machine at the proxy's exit (0031).

Behind a SOCKS5 proxy, STUN goes through the proxy's UDP ASSOCIATE relay
(RFC 1928), so the srflx candidate is the address the STUN server saw: the
exit's. A STUN server named by host name is named to the relay, which resolves
it. The host candidate, the SDP and getStats() hold the identity's address
(`webrtc:ipv4`), never one of this machine's. Behind an HTTP proxy, which cannot
carry UDP, nothing is sent. An unproxied launch is unchanged.

The test runs its own SOCKS5 proxy and the internet behind it. The relay appears
there at the exit address, and the STUN server at a TEST-NET address that
nothing on this machine answers, so every request it sees came through the
relay. Where a leak would go straight from this machine, a STUN server listens
on this machine's own address instead, and must hear nothing.

Capture permission (a fake microphone) is what opens a real host candidate in
stock Chrome, so the no-host-address checks capture.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import struct
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

import psutil
import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from _procs import browser_processes, options
from _socks5 import EXIT, PROXIED_BODY, Internet, Socks5Proxy, run, running_loop

STUN_ADDR = ("198.51.100.1", 3478)
STUN_NAME = "stun.relay.test"
MAPPED_IP = "198.51.100.20"
COOKIE = 0x2112A442
PAGE = "https://webrtc.test/"
# The proxy answers this one itself.
PROXIED_PAGE = "http://exit.test/"
CREDENTIALS = (b"user", "pass wörd".encode())
MEDIA = ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"]

GATHER = """async ([urls, capture]) => {
  const stream = capture ? await navigator.mediaDevices.getUserMedia({audio: true}) : null;
  const pc = new RTCPeerConnection({iceServers: [{urls}]});
  if (stream) stream.getTracks().forEach((t) => pc.addTrack(t, stream));
  else pc.createDataChannel('x');
  const candidates = [];
  const ended = new Promise((done) => {
    setTimeout(done, 30000);
    pc.onicecandidate = (e) => e.candidate ? candidates.push(e.candidate.candidate) : done();
  });
  await pc.setLocalDescription(await pc.createOffer());
  await ended;
  const stats = [];
  (await pc.getStats()).forEach((s) => s.type === 'local-candidate' && stats.push(s));
  const sdp = pc.localDescription.sdp;
  pc.close();
  if (stream) stream.getTracks().forEach((t) => t.stop());
  return {candidates, sdp, stats};
}"""


def binding_response(request: bytes, ip: str, port: int) -> Optional[bytes]:
    """The answer to an RFC 8489 Binding request, mapping it to ip:port; None if it is not one."""
    if len(request) < 20:
        return None
    kind, _, cookie = struct.unpack("!HHI", request[:8])
    if kind != 0x0001 or cookie != COOKIE:
        return None
    attr = struct.pack("!HHBBHI", 0x0020, 8, 0, 1, port ^ (COOKIE >> 16),
                       int(ipaddress.IPv4Address(ip)) ^ COOKIE)
    return struct.pack("!HHI", 0x0101, len(attr), COOKIE) + request[8:20] + attr


def own_address() -> str:
    """This machine's address on its default route. A UDP connect sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(STUN_ADDR)
        return probe.getsockname()[0]


def host_addresses() -> Set[str]:
    """Every address of this machine's interfaces but loopback."""
    found = set()
    for addrs in psutil.net_if_addrs().values():
        for addr in addrs:
            if addr.family in (socket.AF_INET, socket.AF_INET6):
                ip = addr.address.split("%")[0]
                if not ipaddress.ip_address(ip).is_loopback:
                    found.add(ip)
    return found


class Stun:
    """Answers Binding requests with the source it saw. `mapped` overrides the
    address, for one on this machine that sees its clients across a NAT."""

    def __init__(self, mapped: Optional[str] = None) -> None:
        self.mapped = mapped
        self.requests: List[Tuple[str, int]] = []
        self.answered: Set[str] = set()

    def answer(self, data: bytes, src: Tuple[str, int]) -> Optional[bytes]:
        ip = self.mapped or src[0]
        response = binding_response(data, ip, src[1])
        if response:
            self.requests.append(src)
            self.answered.add(f"{ip}:{src[1]}")
        return response


class LocalStun(Stun, asyncio.DatagramProtocol):
    """A STUN server on this machine's own address, where a leak would arrive."""

    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: Tuple[str, int]) -> None:
        response = self.answer(data, addr)
        if response:
            self.transport.sendto(response, addr)


@pytest.fixture(scope="module")
def loop() -> Iterator[asyncio.AbstractEventLoop]:
    yield from running_loop()


def start_internet(loop: asyncio.AbstractEventLoop,
                   credentials: Optional[Tuple[bytes, bytes]] = None) -> Tuple[Internet, Stun, str, Socks5Proxy]:
    net = Internet()
    net.names[STUN_NAME] = STUN_ADDR[0]
    stun = Stun()

    def on_stun(data: bytes, src: Tuple[str, int]) -> None:
        response = stun.answer(data, src)
        if response:
            net.send(response, STUN_ADDR, src)

    net.hosts[STUN_ADDR] = on_stun
    proxy = Socks5Proxy(net, credentials)
    return net, stun, run(loop, proxy.start()), proxy


@pytest.fixture
def internet(loop: asyncio.AbstractEventLoop) -> Tuple[Internet, Stun, str, Socks5Proxy]:
    return start_internet(loop)


@pytest.fixture
def password_internet(loop: asyncio.AbstractEventLoop) -> Tuple[Internet, Stun, str, Socks5Proxy]:
    return start_internet(loop, CREDENTIALS)


@pytest.fixture
def local_stun(loop: asyncio.AbstractEventLoop) -> Iterator[Tuple[LocalStun, str]]:
    async def start() -> Tuple[Any, LocalStun]:
        return await loop.create_datagram_endpoint(
            lambda: LocalStun(MAPPED_IP), local_addr=(own_address(), 0))

    transport, stun = run(loop, start())
    yield stun, "stun:{}:{}".format(*transport.get_extra_info("sockname"))
    loop.call_soon_threadsafe(transport.close)


def gather(binary: Path, urls: Any, capture: bool, **kwargs: Any) -> Dict[str, Any]:
    launch = options(binary, args=MEDIA, config={"webrtc:ipv4": EXIT}, **kwargs)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**launch)
        try:
            argv = [arg for proc in browser_processes() for arg in proc.cmdline()]
            try:
                visited = browser.new_page().goto(PROXIED_PAGE).body().decode()
            except PlaywrightError as exc:
                visited = exc.message
            context = browser.new_context(permissions=["microphone"] if capture else [])
            # getUserMedia needs a secure context; the route answers in-process, so nothing reaches the proxy.
            context.route(PAGE, lambda route: route.fulfill(body="<!doctype html>", content_type="text/html"))
            page = context.new_page()
            page.goto(PAGE)
            return {**page.evaluate(GATHER, [urls, capture]), "argv": argv, "visited": visited}
        finally:
            browser.close()


def readable(got: Dict[str, Any]) -> str:
    """Everything the page read, as one string to search for addresses."""
    return json.dumps({key: got[key] for key in ("candidates", "sdp", "stats")})


def srflx(got: Dict[str, Any]) -> Dict[str, Set[str]]:
    """The srflx address:port a page reads, from each of the three places."""
    pattern = re.compile(r" (\S+) (\d+) typ srflx")
    return {
        "candidates": {":".join(m) for c in got["candidates"] for m in pattern.findall(c)},
        "sdp": {":".join(m) for m in pattern.findall(got["sdp"])},
        "stats": {f"{s['address']}:{s['port']}" for s in got["stats"] if s.get("candidateType") == "srflx"},
    }


@pytest.mark.parametrize("server", [f"stun:{STUN_ADDR[0]}:{STUN_ADDR[1]}", f"stun:{STUN_NAME}:{STUN_ADDR[1]}"],
                         ids=["address", "name"])
def test_behind_socks5_the_srflx_is_the_exit(binary: Path, internet: Any, server: str) -> None:
    _, stun, proxy_url, proxy = internet
    got = gather(binary, server, capture=False, proxy={"server": proxy_url})
    assert stun.requests and {ip for ip, _ in stun.requests} == {EXIT}, (stun.requests, got)
    assert all(found == stun.answered for found in srflx(got).values()), (srflx(got), stun.answered)
    # A name goes to the relay as a name (ATYP 3); a placeholder never leaves.
    named = server.startswith(f"stun:{STUN_NAME}")
    assert {(atyp, host) for atyp, host, _ in proxy.destinations} == (
        {(3, STUN_NAME)} if named else {(1, STUN_ADDR[0])}), proxy.destinations


def test_behind_socks5_a_capturing_page_finds_no_host_address(
    binary: Path, internet: Any, local_stun: Tuple[LocalStun, str]
) -> None:
    _, stun, proxy_url, _ = internet
    leak, leak_url = local_stun
    got = gather(binary, [f"stun:{STUN_ADDR[0]}:{STUN_ADDR[1]}", leak_url], capture=True,
                 proxy={"server": proxy_url})
    seen = readable(got)
    assert any(f" {EXIT} " in c and " typ host " in c for c in got["candidates"]), got
    assert [ip for ip in host_addresses() if ip in seen] == [], seen
    assert stun.requests and leak.requests == [], (stun.requests, leak.requests)


# Two peers in one page, with no ICE server: only host candidates, as a page
# testing whether its UDP goes anywhere uses.
LOOPBACK = """async () => {
  const a = new RTCPeerConnection(), b = new RTCPeerConnection();
  a.onicecandidate = (e) => e.candidate && b.addIceCandidate(e.candidate);
  b.onicecandidate = (e) => e.candidate && a.addIceCandidate(e.candidate);
  const channel = a.createDataChannel('x');
  const opened = new Promise((done) => { channel.onopen = () => done('open'); setTimeout(() => done('timeout'), 10000); });
  await a.setLocalDescription(); await b.setRemoteDescription(a.localDescription);
  await b.setLocalDescription(); await a.setRemoteDescription(b.localDescription);
  const result = await opened;
  a.close(); b.close();
  return result;
}"""


def test_behind_socks5_two_peers_on_this_machine_connect(binary: Path, internet: Any) -> None:
    """Chrome on a machine with UDP reaches itself over its host candidates."""
    _, _, proxy_url, proxy = internet
    launch = options(binary, config={"webrtc:ipv4": EXIT}, proxy={"server": proxy_url})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**launch)
        try:
            context = browser.new_context()
            context.route(PAGE, lambda route: route.fulfill(body="<!doctype html>", content_type="text/html"))
            page = context.new_page()
            page.goto(PAGE)
            # A send to the identity's address is one to this machine, never to the relay.
            assert page.evaluate(LOOPBACK) == "open", proxy.destinations[:5]
        finally:
            browser.close()


def test_behind_an_http_proxy_nothing_is_sent(binary: Path, local_stun: Tuple[LocalStun, str]) -> None:
    leak, leak_url = local_stun
    got = gather(binary, leak_url, capture=True, proxy={"server": "http://127.0.0.1:1"})
    assert leak.requests == [], leak.requests
    assert all(found == set() for found in srflx(got).values()), got
    seen = readable(got)
    assert [ip for ip in host_addresses() if ip in seen] == [], seen


def test_an_unproxied_launch_is_unchanged(binary: Path, local_stun: Tuple[LocalStun, str]) -> None:
    """The control for the checks above: they can see this machine's address and a leaked STUN request."""
    stun, url = local_stun
    got = gather(binary, url, capture=True)
    assert stun.requests and all(found == stun.answered for found in srflx(got).values()), (srflx(got), stun.answered)
    assert own_address() in readable(got) and EXIT not in readable(got), got


def test_behind_a_socks5_proxy_with_a_password_both_paths_log_in(binary: Path, password_internet: Any) -> None:
    """RFC 1929 (0041): the page load (CONNECT) and the relay (UDP ASSOCIATE)
    each authenticate, and the password is on no browser command line."""
    _, stun, proxy_url, proxy = password_internet
    username, password = (part.decode() for part in CREDENTIALS)
    got = gather(binary, f"stun:{STUN_ADDR[0]}:{STUN_ADDR[1]}", capture=False,
                 proxy={"server": proxy_url, "username": username, "password": password})
    assert got["visited"] == PROXIED_BODY.decode(), got["visited"]
    assert {ip for ip, _ in stun.requests} == {EXIT}, (stun.requests, got)
    assert set(proxy.commands) == {1, 3} and set(proxy.logins) == {CREDENTIALS}, (proxy.commands, proxy.logins)
    assert got["argv"] and not [arg for arg in got["argv"] if password in arg], got["argv"]


def test_a_refused_password_reaches_nothing(binary: Path, password_internet: Any) -> None:
    _, stun, proxy_url, proxy = password_internet
    got = gather(binary, f"stun:{STUN_ADDR[0]}:{STUN_ADDR[1]}", capture=False,
                 proxy={"server": proxy_url, "username": "user", "password": "wrong"})
    assert got["visited"] != PROXIED_BODY.decode() and stun.requests == [], (got["visited"], stun.requests)
    assert proxy.logins and set(proxy.logins) == {(b"user", b"wrong")} and proxy.commands == [], proxy.commands
