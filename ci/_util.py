"""Which browser this pipeline is for, and the shared plumbing under its own name.

Registers Camouwolf with camoucore's browser-ci (camou_browser_ci; see
ci/__init__.py), then is camou_browser_ci.util: paths, subprocess, JSON,
hashing, logging. What is Camouwolf's own below is data and the hooks the
shared stages call back into: where the binary under test is, how the
Playwright suite's interpreter gets the launcher, and how sundial is opened.
"""

from __future__ import annotations

import asyncio
import sys
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from camou_browser_ci import CHROMIUM, WORST, Browser, SuiteSetup, configure

REPO_ROOT = Path(__file__).resolve().parent.parent


def _require_binary(arg: Optional[Path]) -> Path:
    # Every browser stage takes `--binary` and falls back to $CAMOUWOLF_BINARY;
    # none of them has a default path, so a stage never tests a browser nobody chose.
    from camou_browser_ci.util import binary_from

    return binary_from(arg)


def _install_driver(venv: Path, reused: bool) -> None:
    # The suite launches through the camouwolf launcher from inside its own
    # interpreter. ci/driver-ref or the wrapper's pin may have moved since a
    # reused venv was made; the client the suite pins stays.
    from . import driver

    driver.install(venv, keep_playwright=reused)


@asynccontextmanager
async def _sundial_session(*, binary: Path, os_name: str, headless: bool, host: str, collect_url: str):
    from playwright.async_api import async_playwright

    from .browser import launcher_options, private_display

    del host
    loop = asyncio.get_running_loop()

    def forward(body: bytes) -> None:
        request = urllib.request.Request(
            collect_url, data=body, method="POST", headers={"Content-Type": "application/json"}
        )
        urllib.request.urlopen(request, timeout=30).close()  # noqa: S310 - loopback

    # The report is a public page POSTing to loopback, which Chromium holds
    # for a Local Network Access prompt nobody can answer. The request is
    # answered here, before the network stack sees it, and its body handed
    # to the collector -- so no permission is granted and the state the
    # page can read stays stock.
    async def relay(route) -> None:  # noqa: ANN001
        if route.request.method == "POST":
            await loop.run_in_executor(None, forward, route.request.post_data_buffer or b"")
        await route.fulfill(status=204, headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "*",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
        })

    with private_display():
        async with async_playwright() as playwright:
            options = launcher_options(binary, os_name=os_name, headless=headless)
            browser = await playwright.chromium.launch(**options)
            context = await browser.new_context(no_viewport=True)
            await context.route(collect_url, relay)
            yield context
            await context.close()
            await browser.close()


BROWSER = configure(Browser(
    name="camouwolf",
    title="Camouwolf",
    engine=CHROMIUM,
    repo_root=REPO_ROOT,
    # A constant on purpose: inverting it still needs the private vector list.
    id_salt="camouwolf-ci/v1",
    require_binary=_require_binary,
    binary_hint=(
        "A build tree's is <CAMOUWOLF_BUILD_DIR>/chromium/src/out/Camouwolf/chrome; a "
        "package's is camouwolf-<version>-<release>/camouwolf."
    ),
    # No test is retried: a test recorded twice keeps its failure.
    retried=WORST,
    suite=SuiteSetup(
        tests_dir=REPO_ROOT / "tests" / "playwright",
        # ci/pw_camouwolf_plugin.py reads ci/skiplist.yml from inside this
        # interpreter; tests/native counts processes with psutil and serves a
        # fake BlueZ with dbus-fast and an HTTP/3 origin with aioquic.
        # aioquic 1.9 needs a cryptography newer than the suite's pinned pyOpenSSL
        # takes, and the pyOpenSSL pip then installs breaks the suite's twisted
        # HTTPS server (its client certificate tests).
        requirements=("PyYAML>=6.0", "psutil>=5.9", "dbus-fast>=2", "aioquic>=1.2,<1.9"),
        # No `playwright install chromium`: every launch names the binary under
        # test, and a stock Chromium on the runner is one more browser a broken
        # redirect could silently test instead. ffmpeg alone, for the video tests.
        playwright_install=("ffmpeg",),
        required_modules=("yaml", "psutil", "dbus_fast", "aioquic", "cryptography", "browserforge", "camouwolf"),
        venv_hook=_install_driver,
    ),
    sundial_session=_sundial_session,
    summary_order=(
        "native_rules", "patch_guards", "prepare", "build", "install",
        "skiplist_audit", "native_browser", "build_tester", "playwright", "sundial",
    ),
    summary_footer=(
        "<sub>The Playwright suite is upstream playwright-python at the tag above, "
        "fetched fresh, with [`tests/playwright/`](tests/playwright) overlaid, and every "
        "launch made through this tree's launcher. No test is retried. Tests Camouwolf does not pass by "
        "design are deselected via [`ci/skiplist.yml`](ci/skiplist.yml), each with a "
        "stated reason. The stealth check reports a grade only; its per-vector detail is "
        "deliberately never published.</sub>"
    ),
    # browser/, tests/ and scripts/ hold the browser, its tests and tools.
    code_roots=("browser", "ci", ".github", "scripts", "tests"),
))

from camou_browser_ci import util as _shared  # noqa: E402

sys.modules[__name__] = _shared
