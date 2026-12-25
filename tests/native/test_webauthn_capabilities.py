"""WebAuthn's capabilities are the identity's machine's, not the host's (0061).

getClientCapabilities() answered as the Linux host: no payment extension, no
Windows Hello. A Windows identity gave a Linux browser's answer.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from playwright.sync_api import sync_playwright

from _procs import options

PAGE = "<!doctype html><title>webauthn</title>"

PROBE = """async () => ({
  capabilities: await PublicKeyCredential.getClientCapabilities(),
  uvpaa: await PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable(),
  conditional: await PublicKeyCredential.isConditionalMediationAvailable(),
})"""


def probe(binary: Path, **kwargs: Any) -> Dict[str, Any]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary, os_name="windows", headless=False, **kwargs))
        try:
            page = browser.new_page()
            # PublicKeyCredential exists only in a secure context.
            page.route("https://webauthn.test/", lambda route: route.fulfill(body=PAGE, content_type="text/html"))
            page.goto("https://webauthn.test/")
            return page.evaluate(PROBE)
        finally:
            browser.close()


def test_the_capabilities_are_the_identitys(binary: Path) -> None:
    drawn = probe(binary)
    # Each answer the opposite of the last launch's, so none can pass by
    # agreeing with the host's or with a drawn identity's.
    claimed = {name: not value for name, value in drawn["capabilities"].items()}
    claimed["unknownToThisBuild"] = True
    got = probe(binary, config={"webauthn:capabilities": claimed})
    # The record's keys stay this build's; only the answers are the identity's.
    assert got["capabilities"] == {name: claimed[name] for name in drawn["capabilities"]}
    assert got["uvpaa"] is claimed["userVerifyingPlatformAuthenticator"]
    assert got["conditional"] is claimed["conditionalGet"]
