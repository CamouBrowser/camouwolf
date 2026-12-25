"""A SOCKS5 proxy with UDP ASSOCIATE, and an internet behind it, for the proxied tests.

The internet is this process's: its addresses are TEST-NET ones that nothing on
this machine answers, so whatever reaches them came through the proxy.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import struct
import threading
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

EXIT = "203.0.113.9"
PROXIED_BODY = b"<!doctype html><title>through the proxy</title>"
# Chrome's own background requests (the search engine's preconnect, its AI
# eligibility check). It knows Google speaks QUIC without being told, so they
# are relayed too, at any moment. Kept apart from what a test's pages send.
BROWSERS_OWN = ("www.google.com", 443)


class Internet:
    """The network behind the proxy: datagrams between registered addresses, and
    TCP servers that listen on this machine."""

    def __init__(self) -> None:
        self.names: Dict[str, str] = {}
        self.hosts: Dict[Tuple[str, int], Callable[[bytes, Tuple[str, int]], None]] = {}
        self.servers: Dict[Tuple[str, int], Tuple[str, int]] = {}

    def send(self, payload: bytes, src: Tuple[str, int], dst: Tuple[str, int]) -> None:
        if dst in self.hosts:
            self.hosts[dst](payload, src)


async def splice(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 far_reader: asyncio.StreamReader, far_writer: asyncio.StreamWriter) -> None:
    """Copies both ways until both ends are done."""
    async def copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        try:
            while data := await source.read(65536):
                sink.write(data)
                await sink.drain()
        except ConnectionError:
            pass
        finally:
            sink.close()

    await asyncio.gather(copy(reader, far_writer), copy(far_reader, writer))


class Relay(asyncio.DatagramProtocol):
    """One association: its socket here, and the exit address on the internet."""

    def __init__(self, proxy: "Socks5Proxy", public: Tuple[str, int]) -> None:
        self.proxy, self.public = proxy, public
        self.client: Optional[Tuple[str, int]] = None
        self.sizes: List[int] = []  # of the datagrams the browser sent
        proxy.net.hosts[public] = self.to_client

    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def connection_lost(self, exc: Optional[Exception]) -> None:
        self.proxy.net.hosts.pop(self.public, None)

    def datagram_received(self, data: bytes, addr: Tuple[str, int]) -> None:
        self.client = addr
        if len(data) < 10 or data[:3] != b"\0\0\0" or data[3] not in (1, 3):
            return
        if data[3] == 1:
            host, rest = socket.inet_ntoa(data[4:8]), data[8:]
        else:
            host, rest = data[5:5 + data[4]].decode(), data[5 + data[4]:]
        port, payload = struct.unpack("!H", rest[:2])[0], rest[2:]
        if (host, port) == BROWSERS_OWN:
            return
        self.proxy.destinations.append((data[3], host, port))
        self.sizes.append(len(payload))
        if self.proxy.udp == "drop":
            return
        self.proxy.net.send(payload, self.public, (self.proxy.net.names.get(host, host), port))

    def to_client(self, payload: bytes, src: Tuple[str, int]) -> None:
        if self.client:
            header = b"\0\0\0\x01" + socket.inet_aton(src[0]) + struct.pack("!H", src[1])
            self.transport.sendto(header + payload, self.client)


class Socks5Proxy:
    """A SOCKS5 proxy: UDP ASSOCIATE relays from the exit address, and CONNECT
    reaches a server of the internet's, or is answered by the proxy itself with
    PROXIED_BODY. With `credentials` it takes only RFC 1929 username/password.

    `udp` is what becomes of UDP ASSOCIATE: "relay"; "refuse"; "ignore" (no
    reply); or "drop", which grants it and relays nothing."""

    def __init__(self, net: Internet, credentials: Optional[Tuple[bytes, bytes]] = None,
                 udp: str = "relay", exit_ip: str = EXIT) -> None:
        self.net = net
        self.udp, self.exit_ip = udp, exit_ip
        self.controls: List[asyncio.StreamWriter] = []  # one per association
        self.credentials = credentials
        self.logins: List[Tuple[bytes, bytes]] = []
        self.commands: List[int] = []  # CONNECT (1) and UDP ASSOCIATE (3) past authentication
        self.destinations: List[Tuple[int, str, int]] = []  # (atyp, host, port) relayed, BROWSERS_OWN left out
        self.connects: List[Tuple[str, int]] = []
        self.opened: List[Relay] = []  # every association's, the browser's own included
        self.associations = 0

    @property
    def relays(self) -> List[Relay]:
        """The relays a test's pages sent datagrams to."""
        return [relay for relay in self.opened if relay.sizes]

    async def start(self) -> str:
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        return f"socks5://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def authenticate(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        _, count = await reader.readexactly(2)
        methods = await reader.readexactly(count)
        if not self.credentials:
            writer.write(b"\x05\x00")
            return True
        if 2 not in methods:
            writer.write(b"\x05\xff")
            return False
        writer.write(b"\x05\x02")
        _, length = await reader.readexactly(2)
        username = await reader.readexactly(length)
        password = await reader.readexactly((await reader.readexactly(1))[0])
        self.logins.append((username, password))
        accepted = (username, password) == self.credentials
        writer.write(b"\x01" + (b"\x00" if accepted else b"\x01"))
        return accepted

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if not await self.authenticate(reader, writer):
                return
            _, cmd, _, atyp = await reader.readexactly(4)
            host = await reader.readexactly({1: 4, 4: 16}.get(atyp) or (await reader.readexactly(1))[0])
            port = struct.unpack("!H", await reader.readexactly(2))[0]
            self.commands.append(cmd)
            if cmd == 1:
                writer.write(b"\x05\x00\x00\x01" + bytes(6))
                name = host.decode(errors="replace") if atyp == 3 else str(ipaddress.ip_address(host))
                self.connects.append((name, port))
                server = self.net.servers.get((self.net.names.get(name, name), port))
                if server:
                    await splice(reader, writer, *await asyncio.open_connection(*server))
                    return
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n"
                             b"Content-Length: %d\r\n\r\n%s" % (len(PROXIED_BODY), PROXIED_BODY))
                await writer.drain()
                return
            if cmd == 3 and self.udp == "ignore":
                await reader.read()
                return
            if cmd != 3 or self.udp == "refuse":
                writer.write(b"\x05\x07\x00\x01" + bytes(6))
                return
            # Taken before the await, so concurrent associations get distinct exit ports.
            public = (self.exit_ip, 40000 + self.associations)
            self.associations += 1
            _, relay = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: Relay(self, public), local_addr=("127.0.0.1", 0))
            self.opened.append(relay)
            self.controls.append(writer)
            port = relay.transport.get_extra_info("sockname")[1]
            writer.write(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", port))
            await writer.drain()
            # The association lives as long as its control connection.
            await reader.read()
            relay.transport.close()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


def running_loop() -> Iterator[asyncio.AbstractEventLoop]:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join()


def run(loop: asyncio.AbstractEventLoop, coro: Any) -> Any:
    return asyncio.run_coroutine_threadsafe(coro, loop).result(10)
