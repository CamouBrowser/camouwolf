"""Behind a SOCKS5 proxy the browser speaks HTTP/3 as Chrome at the exit does (0065).

QUIC goes through the proxy's UDP ASSOCIATE relay (RFC 1928 section 7), one
association per connection. A proxy whose UDP does not work leaves the page on
TCP, as a machine whose UDP is blocked is left.

The origins live on the internet behind the test's own proxy (_socks5.py):
HTTP/1.1 over TLS with an Alt-Svc header, and HTTP/3. Their names resolve
nowhere but at the proxy and their HTTP/3 side has no socket at all, so every
QUIC packet they see came through a relay.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime
import hashlib
import json
import socket
import ssl
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
from aioquic import tls
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.asyncio.server import QuicServer
from aioquic.buffer import Buffer
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import DatagramReceived, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import ProtocolNegotiated
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from playwright.sync_api import Browser, Page, sync_playwright

from _procs import options
from _socks5 import EXIT, Internet, Socks5Proxy, run, running_loop, splice

NAMES = {"one.h3.test": "198.51.100.11", "two.h3.test": "198.51.100.12"}
ONE, TWO = NAMES
# A page is held up by its proxy's UDP when a request takes this long. The
# internet here has no latency; a QUIC handshake that hears nothing gives up
# after five seconds.
HELD_UP = 2.0

FETCH = """async ([url, count, gap]) => {
  const seen = [];
  for (let i = 0; i < count; i++) {
    const start = performance.now();
    const body = await (await fetch(`${url}?${i}`, {cache: 'no-store', mode: 'cors'})).json();
    seen.push([body.via, (performance.now() - start) / 1000]);
    await new Promise((done) => setTimeout(done, gap));
  }
  return seen;
}"""

WEBTRANSPORT = """async ([url, hash]) => {
  const value = Uint8Array.from(atob(hash), (c) => c.charCodeAt(0));
  const transport = new WebTransport(url, {serverCertificateHashes: [{algorithm: 'sha-256', value}]});
  await transport.ready;
  const writer = transport.datagrams.writable.getWriter();
  await writer.write(new Uint8Array([7, 8, 9]));
  const {value: echoed} = await transport.datagrams.readable.getReader().read();
  transport.close();
  return [...echoed];
}"""


class Certificate:
    """Self-signed, and short-lived as WebTransport's certificate hashes ask."""

    def __init__(self, directory: Path) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "h3.test")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=9))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in NAMES]), critical=False)
                .sign(key, hashes.SHA256()))
        self.cert, self.key = directory / "cert.pem", directory / "key.pem"
        self.cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        self.hash = base64.b64encode(cert.fingerprint(hashes.SHA256())).decode()
        spki = key.public_key().public_bytes(serialization.Encoding.DER,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)
        # Forcing QUIC on for a port nothing uses is how Chrome lets a host
        # speak it with a certificate from no public authority.
        self.args = ["--ignore-certificate-errors-spki-list=" + base64.b64encode(hashlib.sha256(spki).digest()).decode(),
                     "--origin-to-force-quic-on=" + ",".join(f"{n}:1" for n in NAMES)]


class Origin:
    """An HTTPS server on the internet, over TCP and over QUIC."""

    def __init__(self, net: Internet, name: str, certificate: Certificate) -> None:
        self.net, self.address, self.certificate = net, (NAMES[name], 443), certificate
        self.url = f"https://{name}/"
        self.quic_clients: List[Tuple[str, int]] = []  # where each connection's packets came from
        self.hellos: List[bytes] = []  # each connection's ClientHello
        self.hold = asyncio.Event()  # answers wait for it, once cleared
        self.hold.set()

    async def start(self) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certificate.cert, self.certificate.key)
        self.tcp = await asyncio.start_server(self.serve, "127.0.0.1", 0, ssl=context)
        self.net.servers[self.address] = self.tcp.sockets[0].getsockname()[:2]
        config = QuicConfiguration(is_client=False, alpn_protocols=H3_ALPN, max_datagram_frame_size=65536)
        config.load_cert_chain(self.certificate.cert, self.certificate.key)
        origin = self

        class Protocol(QuicConnectionProtocol):
            http: Optional[H3Connection] = None

            def quic_event_received(self, event: Any) -> None:
                if isinstance(event, ProtocolNegotiated):
                    self.http = H3Connection(self._quic, enable_webtransport=True)
                    origin.quic_clients.append(self._quic._network_paths[0].addr[:2])
                for received in self.http.handle_event(event) if self.http else []:
                    if isinstance(received, HeadersReceived):
                        asyncio.ensure_future(self.answer(received.stream_id, dict(received.headers)))
                    elif isinstance(received, DatagramReceived):
                        self.http.send_datagram(received.stream_id, received.data)
                        self.transmit()

            async def answer(self, stream: int, headers: Dict[bytes, bytes]) -> None:
                if headers.get(b":protocol") == b"webtransport":
                    self.http.send_headers(stream, [(b":status", b"200"), (b"sec-webtransport-http3-draft", b"draft02")])
                else:
                    await origin.hold.wait()
                    self.http.send_headers(stream, [(b":status", b"200"), *origin.headers("h3")])
                    self.http.send_data(stream, origin.body("h3"), end_stream=True)
                self.transmit()

        class Transport(asyncio.DatagramTransport):
            def sendto(self, data: bytes, addr: Any = None) -> None:
                origin.net.send(bytes(data), origin.address, addr[:2])

        server = QuicServer(configuration=config, create_protocol=Protocol)
        # aioquic sets an option on its transport's socket; nothing is sent on this one.
        server.connection_made(Transport({"socket": socket.socket(socket.AF_INET, socket.SOCK_DGRAM)}))

        def receive(data: bytes, source: Tuple[str, int]) -> None:
            parse = tls.pull_client_hello

            def recorded(buf: Buffer) -> Any:
                origin.hellos.append(buf.data_slice(buf.tell(), buf.capacity))
                return parse(buf)

            tls.pull_client_hello = recorded
            try:
                server.datagram_received(data, source)
            finally:
                tls.pull_client_hello = parse

        self.net.hosts[self.address] = receive

    @staticmethod
    def body(via: str) -> bytes:
        return json.dumps({"via": via}).encode()

    def headers(self, via: str) -> List[Tuple[bytes, bytes]]:
        return [(b"content-type", b"application/json"), (b"access-control-allow-origin", b"*"),
                (b"content-length", str(len(self.body(via))).encode()), (b"alt-svc", b'h3=":443"; ma=3600')]

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                await reader.readuntil(b"\r\n\r\n")
                head = b"".join(b"%s: %s\r\n" % h for h in self.headers("tcp"))
                writer.write(b"HTTP/1.1 200 OK\r\n" + head + b"\r\n" + self.body("tcp"))
                await writer.drain()
        writer.close()


class World:
    def __init__(self, loop: asyncio.AbstractEventLoop, certificate: Certificate) -> None:
        self.loop, self.certificate = loop, certificate
        self.net = Internet()
        self.net.names.update(NAMES)
        self.one, self.two = (Origin(self.net, name, certificate) for name in NAMES)
        run(loop, self.one.start())
        run(loop, self.two.start())

    def proxy(self, **kwargs: Any) -> Tuple[Socks5Proxy, Dict[str, str]]:
        proxy = Socks5Proxy(self.net, **kwargs)
        return proxy, {"server": run(self.loop, proxy.start())}


@pytest.fixture(scope="module")
def loop() -> Iterator[asyncio.AbstractEventLoop]:
    yield from running_loop()


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> Certificate:
    return Certificate(tmp_path_factory.mktemp("h3"))


@pytest.fixture
def world(loop: asyncio.AbstractEventLoop, certificate: Certificate) -> World:
    return World(loop, certificate)


@contextlib.contextmanager
def launched(binary: Path, world: World, args: List[str] = [], **kwargs: Any) -> Iterator[Browser]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary, args=[*world.certificate.args, *args], **kwargs))
        try:
            yield browser
        finally:
            browser.close()


def opened(browser: Browser, origin: Origin, **context: Any) -> Page:
    page = browser.new_context(**context).new_page()
    page.goto(origin.url)
    return page


def fetched(page: Page, origin: Origin, count: int = 8, gap: int = 150) -> List[Tuple[str, float]]:
    return [tuple(answer) for answer in page.evaluate(FETCH, [origin.url, count, gap])]


def test_behind_socks5_http3_goes_through_the_relay(binary: Path, world: World) -> None:
    proxy, server = world.proxy()
    with launched(binary, world, proxy=server) as browser:
        page = opened(browser, world.one)
        first = fetched(page, world.one)
        protocol = page.evaluate("performance.getEntriesByType('resource').at(-1).nextHopProtocol")
        second = fetched(page, world.two)
    # The first answer from an origin brings its Alt-Svc.
    assert [via for via, _ in first][-4:] == ["h3"] * 4 and [via for via, _ in second][-4:] == ["h3"] * 4, (first, second)
    assert second[0][0] == "tcp" and protocol == "h3", (second, protocol)
    # Each connection has a relay of its own, as it has a socket of its own
    # without a proxy.
    clients = [*world.one.quic_clients, *world.two.quic_clients]
    assert len(clients) == len(set(clients)) == len(proxy.relays) and {ip for ip, _ in clients} == {EXIT}, clients
    # The origin's name goes to the proxy as a name, and the address its answers
    # came from is used from then on.
    assert proxy.destinations[0] == (3, ONE, 443), proxy.destinations[:3]
    assert set(proxy.destinations) <= {(3, ONE, 443), (1, NAMES[ONE], 443), (3, TWO, 443), (1, NAMES[TWO], 443)}


def test_a_socks5_password_is_given_for_the_relay(binary: Path, world: World) -> None:
    proxy, server = world.proxy(credentials=(b"user", b"secret"))
    with launched(binary, world, proxy={**server, "username": "user", "password": "secret"}) as browser:
        answers = fetched(opened(browser, world.one), world.one)
    assert answers[-1][0] == "h3" and set(proxy.logins) == {(b"user", b"secret")}, (answers, proxy.logins)


@pytest.mark.parametrize("udp", ["refuse", "ignore", "drop"])
def test_a_proxy_without_udp_leaves_the_page_on_tcp(binary: Path, world: World, udp: str) -> None:
    proxy, server = world.proxy(udp=udp)
    with launched(binary, world, proxy=server) as browser:
        start = time.monotonic()
        page = opened(browser, world.one)
        loaded = time.monotonic() - start
        answers = fetched(page, world.one, count=12)
    assert 3 in proxy.commands, proxy.commands  # it was asked
    if udp == "drop":  # the one that shows which host the asking was for
        assert (3, ONE, 443) in proxy.destinations, proxy.destinations
    assert {via for via, _ in answers} == {"tcp"} and world.one.quic_clients == [], answers
    assert loaded < HELD_UP and max(took for _, took in answers) < HELD_UP, (loaded, answers)


def test_an_http_proxy_is_sent_no_quic(binary: Path, world: World) -> None:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            method, target = (await reader.readuntil(b"\r\n\r\n")).split(b" ")[:2]
            host, port = target.decode().rsplit(":", 1)
            server = world.net.servers.get((NAMES.get(host, host), int(port))) if method == b"CONNECT" else None
            if server:
                writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
                await splice(reader, writer, *await asyncio.open_connection(*server))
        writer.close()

    server = run(world.loop, asyncio.start_server(serve, "127.0.0.1", 0))
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    with launched(binary, world, proxy={"server": url}) as browser:
        answers = fetched(opened(browser, world.one), world.one)
    assert {via for via, _ in answers} == {"tcp"} and max(took for _, took in answers) < HELD_UP, answers


def test_a_lost_association_does_not_hold_up_the_page(binary: Path, world: World) -> None:
    """The proxy ends the association while a request is on it: the request goes
    again over TCP, not after QUIC's thirty-second idle timeout."""
    proxy, server = world.proxy()
    with launched(binary, world, proxy=server) as browser:
        page = opened(browser, world.one)
        assert fetched(page, world.one)[-1][0] == "h3"
        world.loop.call_soon_threadsafe(world.one.hold.clear)
        page.evaluate("url => { window.waiting = fetch(url + '?held', {cache: 'no-store'}).then((r) => r.json()); }",
                      world.one.url)
        page.wait_for_timeout(300)

        def cut() -> None:
            proxy.udp = "refuse"
            for control in proxy.controls:
                control.close()

        start = time.monotonic()
        world.loop.call_soon_threadsafe(cut)
        held = page.evaluate("window.waiting")
        took = time.monotonic() - start
        world.loop.call_soon_threadsafe(world.one.hold.set)
        after = fetched(page, world.one)
    assert held == {"via": "tcp"} and took < HELD_UP, (held, took)
    assert {via for via, _ in after} == {"tcp"} and max(t for _, t in after) < HELD_UP, after


def test_each_context_uses_its_own_proxy(binary: Path, world: World) -> None:
    exits = {ONE: "203.0.113.21", TWO: "203.0.113.22"}
    with launched(binary, world) as browser:
        proxies = {}
        for origin, name in ((world.one, ONE), (world.two, TWO)):
            proxies[name], server = world.proxy(exit_ip=exits[name])
            assert fetched(opened(browser, origin, proxy=server), origin)[-1][0] == "h3"
    for origin, name in ((world.one, ONE), (world.two, TWO)):
        assert {ip for ip, _ in origin.quic_clients} == {exits[name]}, origin.quic_clients
        assert {host for _, host, _ in proxies[name].destinations} == {name, NAMES[name]}, proxies[name].destinations


def test_a_webtransport_session_opens_through_the_relay(binary: Path, world: World) -> None:
    proxy, server = world.proxy()
    with launched(binary, world, proxy=server) as browser:
        page = opened(browser, world.one)
        echoed = page.evaluate(WEBTRANSPORT, [world.two.url, world.certificate.hash])
    assert echoed == [7, 8, 9], echoed
    assert {ip for ip, _ in world.two.quic_clients} == {EXIT} and (3, TWO, 443) in proxy.destinations


def hello_shape(hello: bytes) -> Dict[str, Any]:
    """What two ClientHellos of one browser share: random values, GREASE and
    the order Chrome shuffles are left out."""
    def grease(value: int) -> bool:
        return value & 0x0F0F == 0x0A0A and value >> 8 == value & 0xFF

    buf = Buffer(data=hello)
    buf.pull_uint8()  # handshake type
    buf.pull_bytes(3)
    buf.pull_uint16()
    buf.pull_bytes(32)
    buf.pull_bytes(buf.pull_uint8())
    ciphers = [c for c in (buf.pull_uint16() for _ in range(buf.pull_uint16() // 2)) if not grease(c)]
    buf.pull_bytes(buf.pull_uint8())
    end = buf.pull_uint16() + buf.tell()
    extensions: Dict[int, Any] = {}
    parameters: Dict[int, Any] = {}
    while buf.tell() < end:
        kind, data = buf.pull_uint16(), buf.pull_bytes(buf.pull_uint16())
        if kind == 0x39:
            inner = Buffer(data=data)
            while not inner.eof():
                parameter, value = inner.pull_uint_var(), inner.pull_bytes(inner.pull_uint_var())
                if parameter % 31 != 27:  # RFC 9000 section 18.1: reserved
                    # initial_source_connection_id and version_information carry random values.
                    parameters[parameter] = len(value) if parameter in (0x0F, 0x11) else value.hex()
        elif not grease(kind):
            # The key share is random, and encrypted_client_hello is GREASE of
            # a random size.
            extensions[kind] = {0x33: len(data), 0xFE0D: None}.get(kind, data.hex())
    # GREASE leads the groups and versions lists.
    for kind, skip in ((0x0A, 4), (0x2B, 2)):
        extensions[kind] = extensions[kind][:skip] + extensions[kind][skip + 4:]
    return {"ciphers": ciphers, "extensions": extensions, "parameters": parameters}


def test_the_relayed_handshake_is_the_direct_one(binary: Path, world: World) -> None:
    """The origin reads the ClientHello, transport parameters and packet sizes
    it reads from the same browser with no proxy."""
    sizes: List[int] = []

    class Direct(asyncio.DatagramProtocol):
        def connection_made(self, transport: Any) -> None:
            self.transport = transport

        def datagram_received(self, data: bytes, addr: Tuple[str, int]) -> None:
            sizes.append(len(data))
            world.net.hosts[addr] = lambda payload, _: self.transport.sendto(payload, addr)
            world.net.send(data, addr, world.one.address)

    # Without a proxy the name is mapped to where the origin's TCP side is, and
    # its UDP side is opened on the same port.
    port = world.net.servers[world.one.address][1]
    run(world.loop, world.loop.create_datagram_endpoint(Direct, local_addr=("127.0.0.1", port)))
    with launched(binary, world, args=[f"--host-resolver-rules=MAP {ONE} 127.0.0.1:{port}"]) as browser:
        assert fetched(opened(browser, world.one), world.one)[-1][0] == "h3"
    direct = hello_shape(world.one.hellos[0])
    proxy, server = world.proxy()
    before = len(world.one.hellos)
    with launched(binary, world, proxy=server) as browser:
        assert fetched(opened(browser, world.one), world.one)[-1][0] == "h3"
    relayed = hello_shape(world.one.hellos[before])
    assert relayed == direct
    assert sizes[:2] == proxy.relays[0].sizes[:2] and max(sizes) == max(proxy.relays[0].sizes), (
        sizes[:5], proxy.relays[0].sizes[:5])
