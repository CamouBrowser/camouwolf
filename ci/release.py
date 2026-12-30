#!/usr/bin/env python3
"""Release planning: what gets published, under which version.

Three things ship from this repository, and release.yml asks this module about
each so the workflow holds no version arithmetic of its own:

  the browser   one archive per enabled target, on a GitHub release tagged
                `v<chromium version>-<release>` (browser/upstream.sh)
  the wrapper   the PyPI package `camouwolf` (pyproject.toml, camouwolf/)
  the wrapper   the npm package `camouwolf` (npm/)

Both packages are release wrappers over camoucore's launcher
(camoucore.camouwolf, npm camoucore/camouwolf), pinned to one exact camoucore
release, plus camouwolf_pin/browser-pin.json naming the browser release they
ship with (camoucore's RELEASING.md, "The wrapper packages"). They carry one
version, so a user can say "0.3.1" without saying which. `check` fails when
the checked-in versions or the camoucore pins differ.

A wrapper is not published while ci/driver-ref points CI at an unreleased
camoucore ref, or while the camoucore it pins is missing from either registry:
either way CI did not test what users would install.

Two channels:

  prerelease  every release run that is not a stable one. The checked-in
              version X.Y.Z becomes X.Y.Z.devN on PyPI and X.Y.Z-dev.N on npm,
              N one past the highest either registry has for X.Y.Z.
  stable      X.Y.Z exactly. Refused if either registry already has it: a
              registry version is immutable, so the fix is a version bump.

A registry that answers "no such package" is read as an empty version list,
not as an error.

Commands (each prints `key=value` lines and writes them to $GITHUB_OUTPUT):
    python3 -m ci.release check
    python3 -m ci.release browser-plan
    python3 -m ci.release lib-plan --channel prerelease [--browser-tag TAG] [--browser-built]
    python3 -m ci.release stamp --py-version 0.1.0.dev1 --npm-version 0.1.0-dev.1 [--browser-tag TAG]
    python3 -m ci.release pe-extract --zip Z --dir D  # a Windows package's .exe/.dll files, to sign
    python3 -m ci.release pe-replace --zip Z --dir D  # put the signed files back in the package
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tomllib
import urllib.error
import zipfile
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

from ._util import REPO_ROOT, gh_headers, http_json, read_upstream_sh, run, set_output
from .driver import driver_ref

PYPROJECT = REPO_ROOT / "pyproject.toml"
NPM_DIR = "npm"
PACKAGE_JSON = REPO_ROOT / NPM_DIR / "package.json"
PYPI_NAME = NPM_NAME = "camouwolf"
DRIVER_PACKAGE = "camoucore"
REPO = "CamouBrowser/camouwolf"
# The browser pin, once for each package; ci.release stamp writes both.
PIN_PATHS = ("camouwolf_pin/browser-pin.json", f"{NPM_DIR}/camouwolf_pin/browser-pin.json")
# `"camoucore==0.6.4",` / `"camoucore[geoip]==0.6.4",` in pyproject.toml.
_PY_DRIVER_PIN = re.compile(r'"camoucore(?![\w.-])(?:\[[^\]]*\])?\s*([^"]*)"')
# v<version>-<release>: `alpha.2` for a prerelease, a bare number for a stable build.
_BROWSER_TAG = re.compile(r"^v(?P<version>[^-]+)-(?P<build>(?:[a-z]+\.)?\d+)$")
STABLE = re.compile(r"^\d+\.\d+\.\d+$")


class LibVersion(NamedTuple):
    base: str  # X.Y.Z
    pypi: str  # PEP 440
    npm: str   # semver


# ---------------------------------------------------------------------------
# pure planning
# ---------------------------------------------------------------------------


def prerelease_numbers(base: str, pypi: Iterable[str], npm: Iterable[str]) -> List[int]:
    """Every N already used for `base` on either registry."""
    found = []
    for version in pypi:
        match = re.fullmatch(re.escape(base) + r"\.dev(\d+)", version)
        if match:
            found.append(int(match.group(1)))
    for version in npm:
        match = re.fullmatch(re.escape(base) + r"-dev\.(\d+)", version)
        if match:
            found.append(int(match.group(1)))
    return found


def plan_prerelease(checked_in: str, pypi: Sequence[str], npm: Sequence[str]) -> LibVersion:
    if not STABLE.match(checked_in):
        raise ValueError(f"checked-in version {checked_in!r} is not X.Y.Z")
    if checked_in in pypi or checked_in in npm:
        raise ValueError(
            f"{checked_in} is already published as a stable release; a prerelease of it would "
            "sort before a version users already have. Bump the checked-in version first."
        )
    number = max(prerelease_numbers(checked_in, pypi, npm), default=0) + 1
    return LibVersion(checked_in, f"{checked_in}.dev{number}", f"{checked_in}-dev.{number}")


def plan_stable(checked_in: str, pypi: Sequence[str], npm: Sequence[str]) -> LibVersion:
    if not STABLE.match(checked_in):
        raise ValueError(f"checked-in version {checked_in!r} is not X.Y.Z")
    taken = [name for name, versions in (("PyPI", pypi), ("npm", npm)) if checked_in in versions]
    if taken:
        raise ValueError(f"{checked_in} is already on {' and '.join(taken)}; registry versions are "
                         "immutable. Bump the checked-in version.")
    return LibVersion(checked_in, checked_in, checked_in)


def browser_tag(upstream: Dict[str, str]) -> str:
    return f"v{upstream['version']}-{upstream['release']}"


# ---------------------------------------------------------------------------
# the tree and the registries
# ---------------------------------------------------------------------------


def checked_in_versions(root: Path = REPO_ROOT) -> Tuple[str, str]:
    """(pyproject.toml's version, npm/package.json's)."""
    py = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    npm = json.loads((root / NPM_DIR / "package.json").read_text(encoding="utf-8"))["version"]
    return str(py), str(npm)


def driver_version(root: Path = REPO_ROOT) -> str:
    """The camoucore version the wrapper pins, the same in every manifest.

    pyproject.toml pins it in `dependencies` and again in each extra, and
    npm/package.json in `dependencies`; all must be one exact version, or pip
    and npm users would get different launchers from one release. The two
    copies of the browser pin must agree too.
    """
    pins = [m[1].strip() for m in _PY_DRIVER_PIN.finditer((root / "pyproject.toml").read_text(encoding="utf-8"))]
    if not pins:
        raise ValueError(f"pyproject.toml does not depend on {DRIVER_PACKAGE}")
    bad = [p for p in pins if not re.fullmatch(r"==\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?", p)]
    if bad:
        raise ValueError(f"pyproject.toml pins {DRIVER_PACKAGE} {', '.join(bad)}; only ==X.Y.Z is allowed")
    py = {p[2:] for p in pins}
    pkg = json.loads((root / NPM_DIR / "package.json").read_text(encoding="utf-8"))
    npm = pkg.get("dependencies", {}).get(DRIVER_PACKAGE)
    if npm is None:
        raise ValueError(f"{NPM_DIR}/package.json does not depend on {DRIVER_PACKAGE}")
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?", npm):
        raise ValueError(f"{NPM_DIR}/package.json pins {DRIVER_PACKAGE} {npm!r}; only an exact X.Y.Z is allowed")
    if len(py) != 1 or py != {npm.replace("-beta.", "b")}:
        raise ValueError(f"{DRIVER_PACKAGE} is pinned to {sorted(py)} in pyproject.toml "
                         f"but {npm} in {NPM_DIR}/package.json; pin one version")
    if "playwright-core" not in pkg.get("peerDependencies", {}):
        raise ValueError(f"{NPM_DIR}/package.json lost its playwright-core peer dependency")
    pins = {rel: (root / rel).read_bytes() for rel in PIN_PATHS}
    if len(set(pins.values())) != 1:
        raise ValueError(f"{' and '.join(PIN_PATHS)} differ; they are one pin (ci.release stamp writes both)")
    return npm


def _exists(url: str) -> bool:
    try:
        http_json(url)
    except urllib.error.HTTPError as err:
        if err.code != 404:
            raise
        return False
    return True


def driver_published(version: str) -> List[str]:
    """The registries that lack camoucore `version` (empty when both have it)."""
    py_version = version.replace("-beta.", "b")
    return [name for name, url in (
        ("PyPI", f"https://pypi.org/pypi/{DRIVER_PACKAGE}/{py_version}/json"),
        ("npm", f"https://registry.npmjs.org/{DRIVER_PACKAGE}/{version}"),
    ) if not _exists(url)]


def browser_published(tag: str) -> bool:
    return _exists(f"https://api.github.com/repos/{REPO}/releases/tags/{tag}")


def wrapper_blocker(root: Path = REPO_ROOT, published=driver_published) -> Optional[str]:
    """Why the wrapper cannot be published from `root` now, or None.

    A wrapper names camoucore by exact version, so publishing one whose
    camoucore is not on both registries ships a package nobody can install; and
    while ci/driver-ref is set, CI tested an unreleased camoucore ref, not that pin.
    """
    ref = driver_ref(root)
    if ref:
        return (f"ci/driver-ref names camoucore {ref}: CI tested an unreleased camoucore. Release "
                f"camoucore, pin it in pyproject.toml and {NPM_DIR}/package.json, and delete ci/driver-ref")
    try:
        version = driver_version(root)
    except ValueError as err:
        return str(err)
    missing = published(version)
    if missing:
        return f"{DRIVER_PACKAGE} {version} is not published on {' or '.join(missing)}"
    return None


def release_sha256(browser_tag: str, repo: str = REPO) -> Dict[str, str]:
    """The sha256 of each browser archive of a release, by file name. The launcher checks its download
    against these, because GitHub's own digest changes with a file that is replaced later."""
    release = http_json(f"https://api.github.com/repos/{repo}/releases/tags/{browser_tag}",
                        headers=gh_headers())
    sums = {a["name"]: (a.get("digest") or "").removeprefix("sha256:")
            for a in release["assets"] if a["name"].endswith(".zip")}
    if not sums or not all(re.fullmatch("[0-9a-f]{64}", s) for s in sums.values()):
        raise ValueError(f"{repo} {browser_tag}: GitHub names no sha256 for every browser archive "
                         f"({', '.join(sorted(sums)) or 'it has none'})")
    return dict(sorted(sums.items()))


def pin_json(browser_tag: str, sha256: Dict[str, str]) -> str:
    """camouwolf_pin/browser-pin.json for `browser_tag`, as camoucore.camouwolf.browser_pin reads it."""
    m = _BROWSER_TAG.match(browser_tag)
    if not m:
        raise ValueError(f"{browser_tag!r} is not a browser release tag")
    return json.dumps({
        "tag": browser_tag,
        "repo": REPO,
        "repo_name": "Official",
        "version": m["version"],
        "build": m["build"],
        "sha256": sha256,
    }, indent=2) + "\n"


def _versions(url: str, key: str) -> List[str]:
    try:
        return sorted((http_json(url) or {}).get(key) or {})
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return []  # never published
        raise


def registry_versions() -> Tuple[List[str], List[str]]:
    return (
        _versions(f"https://pypi.org/pypi/{PYPI_NAME}/json", "releases"),
        _versions(f"https://registry.npmjs.org/{NPM_NAME}", "versions"),
    )


def problems() -> List[str]:
    """What is wrong with the tree as a thing to release from."""
    found = []
    py, npm = checked_in_versions()
    if py != npm:
        found.append(f"pyproject.toml says {py}, {NPM_DIR}/package.json says {npm}; "
                     "the two wrappers release under one version")
    if not STABLE.match(py):
        found.append(f"pyproject.toml version {py!r} is not X.Y.Z")
    try:
        driver_version()
    except ValueError as err:
        found.append(str(err))
    up = read_upstream_sh()
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", up.get("version", "")):
        found.append(f"browser/upstream.sh version {up.get('version')!r} is not a Chromium version")
    if up.get("milestone") != up.get("version", "").split(".")[0]:
        found.append(f"browser/upstream.sh milestone {up.get('milestone')!r} is not the major of {up.get('version')!r}")
    if not up.get("release"):
        found.append("browser/upstream.sh has no release")
    return found


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def _emit(values: Dict[str, str]) -> None:
    for key, value in values.items():
        print(f"{key}={value}")
        set_output(key, value)


def browser_interface(root: Path = REPO_ROOT) -> int:
    """The browser interface this tree builds (browser/INTERFACE)."""
    lines = (root / "browser" / "INTERFACE").read_text(encoding="utf-8").splitlines()
    values = [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
    if len(values) != 1 or not values[0].isdigit():
        raise ValueError("browser/INTERFACE must hold one integer")
    return int(values[0])


def manifest(tag: str, commit: str, root: Path = REPO_ROOT) -> Dict[str, object]:
    """What every browser release carries as its manifest.json asset: the
    launchers read `interface` at install, and a release without one is
    interface 1, which leaves out every key a newer build reads."""
    return {"schema": 1, "tag": tag, "commit": commit, "interface": browser_interface(root)}


def cmd_manifest(args: argparse.Namespace) -> int:
    print(json.dumps(manifest(args.tag, args.commit), indent=2))
    return 0


def cmd_interface(_: argparse.Namespace) -> int:
    print(browser_interface())
    return 0


def cmd_check(_: argparse.Namespace) -> int:
    found = problems()
    for problem in found:
        print(f"release check: {problem}", file=sys.stderr)
    if not found:
        print("release check: the tree is releasable")
    return 1 if found else 0


RELEASE_CHECK = "release-check"


def release_checked(sha: str) -> bool:
    """Our release checks passed on the prerelease cut from exactly this commit.

    They run on the published prerelease and report as a commit status. No status yet is not a pass.
    """
    statuses = (http_json(f"https://api.github.com/repos/{REPO}/commits/{sha}/status?per_page=100") or {}).get("statuses", [])
    return any(s["context"] == RELEASE_CHECK and s["state"] == "success" for s in statuses)


def cmd_check_stable(args: argparse.Namespace) -> int:
    if not release_checked(args.commit):
        raise SystemExit(f"'{RELEASE_CHECK}' has not passed on {args.commit[:10]}: publish it as a prerelease first, "
                         "and release it as stable once that prerelease has passed")
    return 0


def cmd_browser_plan(_: argparse.Namespace) -> int:
    up = read_upstream_sh()
    _emit({
        "tag": browser_tag(up),
        "version": up["version"],
        "release": up["release"],
        "prerelease": "false" if re.fullmatch(r"\d+", up["release"]) else "true",
    })
    return 0


def cmd_lib_plan(args: argparse.Namespace) -> int:
    py, npm = checked_in_versions()
    if py != npm:
        raise SystemExit(f"pyproject.toml says {py}, {NPM_DIR}/package.json says {npm}; "
                         "run `python -m ci.release check`")
    args.browser_tag = args.browser_tag or browser_tag(read_upstream_sh())
    blocker = wrapper_blocker()
    if blocker:
        raise SystemExit(f"the wrapper cannot be released: {blocker}")
    # The pin names this browser release: one this run publishes, or one already out.
    if not args.browser_built and not browser_published(args.browser_tag):
        raise SystemExit(f"the wrapper would pin browser {args.browser_tag}, which is not released and "
                         "this run does not build it; release the browser with it")
    pypi_versions, npm_versions = registry_versions()
    try:
        plan = (plan_prerelease if args.channel == "prerelease" else plan_stable)(py, pypi_versions, npm_versions)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    _emit({"base": plan.base, "py_version": plan.pypi, "npm_version": plan.npm,
           "npm_dist_tag": "latest" if args.channel == "stable" else "dev"})
    return 0


def stamp(py_version: str, npm_version: str, browser_tag: str, sha256: Dict[str, str],
          root: Path = REPO_ROOT) -> None:
    """Write the planned versions and the browser pin into the wrapper the packages are built from.

    The launcher's own version (LIBRARY_VERSION) is camoucore's; the wrapper's
    is its package metadata, which is all this writes.
    """
    for rel, pattern, version in (
        ("pyproject.toml", r'(?m)^(version = )"[^"]+"$', py_version),
        (f"{NPM_DIR}/package.json", r'(?m)^(\s*"version":\s*)"[^"]+"', npm_version),
    ):
        path = root / rel
        new, count = re.subn(pattern, lambda m: f'{m.group(1)}"{version}"', path.read_text(encoding="utf-8"), count=1)
        if count != 1:
            raise SystemExit(f"{rel} has no version to stamp")
        path.write_text(new, encoding="utf-8")
    pin = pin_json(browser_tag, sha256)
    for rel in PIN_PATHS:
        (root / rel).write_text(pin, encoding="utf-8")


def cmd_stamp(args: argparse.Namespace) -> int:
    # Without --browser-tag this is tests.yml's trial build, whose browser may not be released yet.
    sha256 = release_sha256(args.browser_tag) if args.browser_tag else {}
    stamp(args.py_version, args.npm_version, args.browser_tag or browser_tag(read_upstream_sh()), sha256)
    run(["git", "diff", "--stat", "--", "pyproject.toml", f"{NPM_DIR}/package.json", *PIN_PATHS],
        cwd=REPO_ROOT, tee=True)
    return 0


def pe_entries(z: zipfile.ZipFile) -> List[zipfile.ZipInfo]:
    """The executables and libraries in a Windows package: what Authenticode signs."""
    return [i for i in z.infolist() if not i.is_dir() and i.filename.lower().endswith((".exe", ".dll"))]


def cmd_pe_extract(args: argparse.Namespace) -> int:
    with zipfile.ZipFile(args.zip) as z:
        entries = pe_entries(z)
        if not entries:
            raise SystemExit(f"{args.zip} holds no .exe or .dll: not a Windows package")
        for info in entries:
            # extract() rewrites an unsafe name, and pe-replace reads by the original one.
            if z.extract(info, args.dir) != os.path.normpath(os.path.join(args.dir, info.filename)):
                raise SystemExit(f"{args.zip} holds an unsafe path: {info.filename}")
    print(f"extracted {len(entries)} files to sign from {args.zip}")
    return 0


def cmd_pe_replace(args: argparse.Namespace) -> int:
    """Rewrite the package with the signed files, every entry under its original ZipInfo.

    The ZipInfo carries each entry's Unix mode, name, timestamp and
    compression, so only the signed bytes change. The .sha256 beside the
    package is rewritten to match.
    """
    src = Path(args.zip)
    tmp = src.with_name(src.name + ".signing")
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w") as zout:
        signed = {i.filename for i in pe_entries(zin)}
        for info in zin.infolist():
            data = (Path(args.dir) / info.filename).read_bytes() if info.filename in signed else zin.read(info)
            zout.writestr(info, data)
    tmp.replace(src)
    with src.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    src.with_name(src.name + ".sha256").write_bytes(f"{digest}  {src.name}\n".encode())
    print(f"replaced {len(signed)} signed files in {src}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    sub.add_parser("browser-plan").set_defaults(fn=cmd_browser_plan)
    sub.add_parser("interface").set_defaults(fn=cmd_interface)
    manifest_parser = sub.add_parser("manifest")
    manifest_parser.add_argument("--tag", required=True)
    manifest_parser.add_argument("--commit", required=True)
    manifest_parser.set_defaults(fn=cmd_manifest)
    stable = sub.add_parser("check-stable")
    stable.add_argument("--commit", required=True)
    stable.set_defaults(fn=cmd_check_stable)
    plan = sub.add_parser("lib-plan")
    plan.add_argument("--channel", choices=["prerelease", "stable"], required=True)
    plan.add_argument("--browser-tag", help="the browser release the wrapper will pin (default: upstream.sh's)")
    plan.add_argument("--browser-built", action="store_true", help="this run builds and publishes that browser")
    plan.set_defaults(fn=cmd_lib_plan)
    stamp_parser = sub.add_parser("stamp")
    stamp_parser.add_argument("--py-version", required=True)
    stamp_parser.add_argument("--npm-version", required=True)
    stamp_parser.add_argument("--browser-tag", help="the browser release to pin (default: upstream.sh's)")
    stamp_parser.set_defaults(fn=cmd_stamp)
    for name, fn in (("pe-extract", cmd_pe_extract), ("pe-replace", cmd_pe_replace)):
        pe = sub.add_parser(name)
        pe.add_argument("--zip", required=True)
        pe.add_argument("--dir", required=True)
        pe.set_defaults(fn=fn)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
