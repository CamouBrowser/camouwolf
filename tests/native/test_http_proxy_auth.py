"""Behind an HTTP proxy with a password, the cache works as in Chrome (0052).

Playwright answers a proxy's 407 by intercepting every request, which turns
the cache off, and a page sees what it re-fetches. The launcher gives the
credentials to the browser instead (proxy:httpCredentials), which answers the
challenge itself. The test runs its own proxy, which demands Basic credentials
and serves a resource the browser may cache for an hour.
"""

from __future__ import annotations

import base64
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator, List, Tuple

import pytest
from playwright.sync_api import sync_playwright

from _procs import options

CREDENTIALS = ("user", "pass wörd")
PAGE = "http://cache.test/"
CACHED = "http://cache.test/cached.js"

FETCH_TWICE = """async (url) => {
  for (let i = 0; i < 2; i++) await (await fetch(url)).text();
}"""


class Proxy(BaseHTTPRequestHandler):
    """A forward proxy that wants CREDENTIALS and serves every URL itself."""

    seen: List[Tuple[str, str]] = []

    def do_GET(self) -> None:
        authorization = self.headers.get("Proxy-Authorization", "")
        self.seen.append((self.path, authorization))
        expected = "Basic " + base64.b64encode(":".join(CREDENTIALS).encode()).decode()
        if authorization != expected:
            self.send_response(407)
            self.send_header("Proxy-Authenticate", 'Basic realm="test"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"<!doctype html><title>proxied</title>" if self.path == PAGE else b"0;"
        self.send_response(200)
        self.send_header("Content-Type", "text/html" if self.path == PAGE else "text/javascript")
        self.send_header("Cache-Control", "max-age=3600")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def proxy() -> Iterator[ThreadingHTTPServer]:
    Proxy.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_behind_an_http_proxy_with_a_password_the_cache_works(binary: Path, proxy: ThreadingHTTPServer) -> None:
    server = f"http://127.0.0.1:{proxy.server_address[1]}"
    username, password = CREDENTIALS
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(
            binary, os_name="linux", proxy={"server": server, "username": username, "password": password}))
        try:
            page = browser.new_page()
            page.goto(PAGE)
            page.evaluate(FETCH_TWICE, CACHED)
        finally:
            browser.close()
    fetched = [authorization for path, authorization in Proxy.seen if path == CACHED]
    assert len(fetched) == 1, Proxy.seen
    assert fetched[0].startswith("Basic ")
