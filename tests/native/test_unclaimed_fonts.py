"""A font the identity does not claim is not installed, however a page asks (0021).

A name the platform serves with a face of a claimed family resolves, as Linux
serves Arial as Liberation Sans: gated on the name alone, an identity claiming
every family fontconfig lists lost the names stock finds through its substitutes.

The selector refused an unclaimed family, but FontFallbackList then looked it up
on the system by name and rendered it, and src: local() went to the font cache
past the selector, so a page could see every font the browser had behind any
claimed list.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from _procs import options

PAGE = "<!doctype html><p>probe</p>"

ALIASES = ("Arial", "Helvetica", "Times New Roman", "Courier New")

# For each face: whether text in it measures apart from a fallback, named as a
# family and as local() under a family of its own. document.fonts.check() is
# no oracle: Chromium answers true for any family no web font matches.
PROBE = """async (faces) => {
  const text = 'mmmmmmmmmmlli1WwQ@#', ctx = document.createElement('canvas').getContext('2d');
  const width = (family) => { ctx.font = `72px ${family}`; return ctx.measureText(text).width; };
  const apart = (family) => ['monospace', 'serif'].some((base) => width(`${family}, ${base}`) !== width(base));
  const out = {};
  for (const [i, {family, fullname}] of faces.entries()) {
    const local = new FontFace(`camouwolf-local-${i}`, `local("${fullname}")`);
    document.fonts.add(local);
    await local.load().catch(() => {});
    out[family] = {named: apart(`"${family}"`), local: apart(`camouwolf-local-${i}`)};
  }
  return out;
}"""


def launch_options(binary: Path, os_name: str, fonts: list[str] | None = None) -> dict:
    if fonts is None:
        return options(binary, os_name=os_name, headless=False)
    return options(binary, os_name=os_name, headless=False, fonts=fonts, custom_fonts_only=True)


def fc_list(binary: Path, os_name: str, pattern: str) -> list[str]:
    """fc-list over the font set the launcher gives the browser."""
    fc_list = shutil.which("fc-list")
    assert fc_list, "fc-list (fontconfig) is required to list the browser's fonts"
    env = {**os.environ, **launch_options(binary, os_name)["env"]}
    return subprocess.run([fc_list, "--format", pattern], capture_output=True, text=True, check=True,
                          env=env).stdout.splitlines()


def browser_faces(binary: Path, os_name: str) -> list[dict]:
    """A face of each family in the font set the launcher gives the browser."""
    lines = fc_list(binary, os_name, "%{family[0]}|%{fullname[0]}\n")
    faces = {}
    for line in sorted(lines):
        family, _, fullname = line.partition("|")
        if family and fullname and family not in faces:
            faces[family] = {"family": family, "fullname": fullname}
    assert len(faces) > 1, f"the browser has too few fonts to test with: {sorted(faces)}"
    return list(faces.values())


def probe(playwright, binary: Path, os_name: str, faces: list[dict], fonts: list[str]) -> dict:
    browser = playwright.chromium.launch(**launch_options(binary, os_name, fonts))
    try:
        page = browser.new_page()
        page.route("https://probe.test/", lambda route: route.fulfill(body=PAGE, content_type="text/html"))
        page.goto("https://probe.test/")
        return page.evaluate(PROBE, faces)
    finally:
        browser.close()


@pytest.mark.parametrize("os_name", ["linux", "windows"])
def test_a_page_finds_only_the_fonts_the_identity_claims(binary: Path, os_name: str) -> None:
    faces = browser_faces(binary, os_name)
    # Names Linux serves through an alternate where it lacks the font itself.
    aliases = [{"family": name, "fullname": name} for name in ALIASES
               if name not in {f["family"] for f in faces}]
    faces += aliases
    with sync_playwright() as playwright:
        # With every family claimed, one a page can tell apart from both
        # fallbacks is the one to claim: it proves the claimed list still renders.
        seen = probe(playwright, binary, os_name, faces, [f["family"] for f in faces])
        families = sorted({name.strip() for line in fc_list(binary, os_name, "%{family}\n")
                           for name in line.split(",") if name.strip()})
        substituted = probe(playwright, binary, os_name, aliases, families)
        claimed = next(f for f in faces if all(seen[f["family"]].values()))["family"]
        names = [claimed, *(a["family"] for a in aliases)]
        got = probe(playwright, binary, os_name, faces, names)
    assert got[claimed] == {"named": True, "local": True}, got[claimed]
    if os_name == "linux":
        assert any(seen[a["family"]]["named"] for a in aliases), "no alternate to check on Linux"
    assert {a["family"]: got[a["family"]]["named"] for a in aliases} == {
        a["family"]: seen[a["family"]]["named"] for a in aliases}
    assert {a["family"]: substituted[a["family"]]["named"] for a in aliases} == {
        a["family"]: seen[a["family"]]["named"] for a in aliases}
    leaked = {family: ways for family, ways in got.items()
              if family not in names and any(ways.values())}
    assert not leaked, leaked
