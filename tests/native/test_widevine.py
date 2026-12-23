"""Widevine answers as Chrome's does, or not at all.

A build that grants Widevine access must hold the CDM it names: a CdmInfo with
no library granted access and then killed the browser at createMediaKeys(). A
build that claims Chrome must grant it, since Linux Chrome bundles the CDM.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from _procs import options
from ci.browser import binary_product

# A secure context without the network: requestMediaKeySystemAccess needs one.
ORIGIN = "https://camouwolf.test/"

KEYS = """() => navigator.requestMediaKeySystemAccess('com.widevine.alpha', [{
    initDataTypes: ['cenc'],
    videoCapabilities: [{contentType: 'video/mp4; codecs="avc1.42E01E"'}],
  }]).then(
    access => access.createMediaKeys().then(keys => 'keys', error => 'keys failed: ' + error),
    error => error.name)"""


def test_widevine_access_comes_with_working_keys(binary: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary, os_name="linux"))
        try:
            page = browser.new_page()
            page.route(ORIGIN, lambda route: route.fulfill(content_type="text/html", body="<p>eme</p>"))
            page.goto(ORIGIN)
            answer = page.evaluate(KEYS)
            assert browser.is_connected()
        finally:
            browser.close()
    allowed = {"keys"} if binary_product(binary) == "chrome" else {"keys", "NotSupportedError"}
    assert answer in allowed
