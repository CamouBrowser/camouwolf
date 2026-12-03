"""Where the camouwolf launcher keeps its data and source.

The launcher is camoucore.camouwolf in the one `camoucore` package
(https://github.com/CamouBrowser/camoucore, source in python/camouwolf/src);
this repository's `camouwolf` package is only the release wrapper's stubs, so
it carries none of the launcher's files.

* Checks (scripts/check-*.py, the tribal rules, ci's tests) read the INSTALLED
  launcher: launcher_dir(). `python3 -m ci.driver --venv DIR` installs it.
* Generators (scripts/gen-*.py) write into a camoucore CHECKOUT:
  camoucore_launcher_source(). Name it with --camoucore DIR or CAMOUCORE_DIR;
  the default is a `camoucore` directory beside this repository. Their output
  lands through a camoucore pull request, and reaches this repository's CI once
  that camoucore is released and pinned (or, before that, through ci/driver-ref).
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = "camoucore.camouwolf"
CAMOUCORE_ENV = "CAMOUCORE_DIR"
# The launcher's source inside a camoucore checkout.
LAUNCHER_SOURCE = Path("python") / "camouwolf" / "src"


def launcher_dir() -> Path:
    """camoucore.camouwolf's folder, found without importing the launcher.

    It is found as itself, never as camoucore's folder plus camouwolf/: an
    editable camoucore maps it from python/camouwolf/src through setuptools'
    import finder, so each finder on sys.meta_path is asked, as an import would.
    """
    parent = importlib.util.find_spec("camoucore")
    if parent is not None and parent.submodule_search_locations:
        for finder in sys.meta_path:
            find = getattr(finder, "find_spec", None)
            spec = find(LAUNCHER, list(parent.submodule_search_locations)) if find else None
            if spec is not None and spec.submodule_search_locations:
                return Path(next(iter(spec.submodule_search_locations))).resolve()
    raise SystemExit(f"{LAUNCHER} is not installed: `python3 -m ci.driver --venv <venv>` installs the "
                     "launcher (ci/README.md, 'The driver')")


def core_dir() -> Path:
    """camoucore's own folder (the shared core: locales.py and the rest)."""
    spec = importlib.util.find_spec("camoucore")
    if spec is None or not spec.submodule_search_locations:
        raise SystemExit("camoucore is not installed: `python3 -m ci.driver --venv <venv>` installs it")
    return Path(next(iter(spec.submodule_search_locations))).resolve()


def add_camoucore_argument(ap: argparse.ArgumentParser) -> None:
    """The --camoucore option every generator takes."""
    ap.add_argument("--camoucore", metavar="DIR", type=Path,
                    help=f"camoucore checkout to write the launcher's data into "
                         f"(default: ${CAMOUCORE_ENV}, else a camoucore directory beside this repository)")


def camoucore_launcher_source(given: Optional[Path] = None) -> Path:
    """The launcher's source folder in the camoucore checkout a generator writes into."""
    root = Path(given or os.environ.get(CAMOUCORE_ENV) or REPO_ROOT.parent / "camoucore").expanduser().resolve()
    src = root / LAUNCHER_SOURCE
    if not src.is_dir():
        raise SystemExit(
            f"no camoucore checkout at {root} ({LAUNCHER_SOURCE} is missing). The generators write the "
            "launcher's data into camoucore (https://github.com/CamouBrowser/camoucore): clone it, pass "
            f"--camoucore DIR or set {CAMOUCORE_ENV}, and open a camoucore pull request with the result.")
    return src
