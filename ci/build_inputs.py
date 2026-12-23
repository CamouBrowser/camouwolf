#!/usr/bin/env python3
"""What a browser build is made from, so a run builds only what changed.

Two uses, both in build-browser.yml:

  key       A hash of every tracked file the build and the package read. A run
            whose key a finished build of this repository already has takes
            that build instead of compiling it again: a change to the tests,
            the docs or the launcher pin does not rebuild Chromium.
  sources   The out/ seed. A run whose key is new starts from the out/ of the
            last finished build of the same Chromium, restored from the
            Actions cache. Every job of the chain gives the whole source tree
            one old time (build-stage), which would hide the files the series
            changed since the seed, so out/ carries a manifest of the files
            the series writes, and `touch` dates the ones that differ after
            the seed was built: ninja then recompiles what they reach and
            nothing else.

Standard library only, and run as a file, not as `-m ci.build_inputs`: the
lookup job runs it before anything is installed, and importing the ci package
fetches the shared stages.

Run:
    python3 ci/build_inputs.py key
    python3 ci/build_inputs.py files
    python3 ci/build_inputs.py record --src <chromium/src> --out <out dir>
    python3 ci/build_inputs.py touch --src <chromium/src> --out <out dir> [--seeded]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent

# Every tracked file the build and the package read: the series and all it
# installs, the scripts that sync, patch, compile and package, the ci stages
# they run in (with the pin of the shared package those import), and the
# workflow and actions that drive them. ci/browser-ci-ref pins the shared
# stages those import. ci/tests checks the stages' imports stay inside this list.
INPUTS = (
    "browser",
    "scripts/release-camouwolf.sh",
    "ci/__init__.py",
    "ci/_bootstrap.py",
    "ci/_util.py",
    "ci/browser-ci-ref",
    "ci/build_inputs.py",
    "ci/requirements.txt",
    "ci/results.py",
    "ci/run_build.py",
    "ci/run_prepare.py",
    "ci/targets.py",
    ".github/actions/build-host",
    ".github/actions/build-stage",
    ".github/workflows/build-browser.yml",
)

# What apply-patches.sh writes into the source tree, each a list of paths
# relative to it: the files the series patches, the ones it creates, and the
# additions and branding it installs.
WRITTEN_LISTS = (".camouwolf-patched-files", ".camouwolf-created-files", ".camouwolf-installed-files")
MANIFEST = ".camouwolf-sources.json"
# Set by the first job that restores a seed and read by every later job of the
# chain, so they all date a changed file alike: after the seed's objects, before
# anything this run compiles.
SEED_TIME = ".camouwolf-seed-time"


def tracked(repo: Path = REPO_ROOT) -> List[str]:
    """`git ls-files -s` over INPUTS: mode, blob and path of every tracked input."""
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-s", "--", *INPUTS],
        check=True, capture_output=True, text=True,
    ).stdout
    return sorted(line for line in out.splitlines() if line)


def key(repo: Path = REPO_ROOT) -> str:
    return hashlib.sha256("\n".join(tracked(repo)).encode()).hexdigest()[:32]


def _written(src: Path) -> List[str]:
    paths = set()
    for name in WRITTEN_LISTS:
        listing = src / name
        if listing.is_file():
            paths.update(line.strip() for line in listing.read_text().splitlines() if line.strip())
    return sorted(paths)


def _digest(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def snapshot(src: Path, paths: Iterable[str]) -> Dict[str, Optional[str]]:
    return {rel: _digest(src / rel) for rel in paths}


def record(src: Path, out: Path) -> None:
    """Write the manifest of the source a finished out/ was built from."""
    (out / MANIFEST).write_text(json.dumps(snapshot(src, _written(src)), sort_keys=True, indent=0))
    (out / SEED_TIME).unlink(missing_ok=True)


def changed(src: Path, out: Path) -> List[str]:
    """Files the series writes whose content differs from the seed's manifest.

    A seed without a manifest predates it, and nothing can say what it was built
    from: every file the series writes counts as changed.
    """
    manifest_path = out / MANIFEST
    now = _written(src)
    if not manifest_path.is_file():
        return now
    seed: Dict[str, Optional[str]] = json.loads(manifest_path.read_text())
    current = snapshot(src, sorted(set(now) | set(seed)))
    return sorted(rel for rel, digest in current.items() if digest is not None and digest != seed.get(rel))


def touch(src: Path, out: Path, seeded: bool = False) -> List[str]:
    """Date the files changed since a seed after its objects; returns them.

    `seeded` is the job that restored the seed. Every later job of the chain
    finds its time in out/ and dates the same files alike; an out/ without one
    was built by this run from the start, and nothing needs dating.
    """
    marker = out / SEED_TIME
    if seeded:
        when = time.time()
        marker.write_text(repr(when))
    elif marker.is_file():
        when = float(marker.read_text())
    else:
        return []
    paths = changed(src, out)
    for rel in paths:
        os.utime(src / rel, (when, when), follow_symlinks=False)
    return paths


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("key", "files", "record", "touch"))
    parser.add_argument("--src", type=Path, help="the patched chromium/src")
    parser.add_argument("--out", type=Path, help="the build's out directory (out/Camouwolf)")
    parser.add_argument("--seeded", action="store_true", help="this job restored the seed")
    args = parser.parse_args(argv)
    if args.command == "key":
        print(key())
    elif args.command == "files":
        print("\n".join(tracked()))
    elif not (args.src and args.out):
        parser.error(f"{args.command} needs --src and --out")
    elif args.command == "record":
        record(args.src, args.out)
    else:
        paths = touch(args.src, args.out, args.seeded)
        print(f"{len(paths)} file(s) the series writes date after the seed")
        for rel in paths[:200]:
            print(f"  {rel}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
