#!/usr/bin/env python3
"""Install the camouwolf driver: the one way CI, and a local run, gets the launcher.

The launcher is camoucore.camouwolf (npm: camoucore/camouwolf) in the one
`camoucore` package from https://github.com/CamouBrowser/camoucore; this
repository ships the browser and the `camouwolf` release wrapper (pyproject.toml,
camouwolf/ and camouwolf_pin/ at its root; npm/). The wrapper is always
installed from this checkout, so `import camouwolf` and the `camouwolf` CLI are
what users get:

  * by default it brings the exact camoucore release it pins, as
    `pip install camouwolf` and `npm i camouwolf` would;
  * if ci/driver-ref names a camoucore git ref, camoucore is first installed
    from that ref with camoucore's scripts/install-driver.sh, and the wrapper
    goes on top without its dependencies, so a browser change that needs an
    unreleased camoucore is tested before either ships.

    python3 -m ci.driver --venv DIR [--npm-dir DIR] [--extras geoip] [--keep-playwright]

The ref is checked out into .ci-work/camoucore, or taken from CAMOUCORE_DIR (a
camoucore checkout, used as it is). --keep-playwright puts the venv's
playwright back at the version it held before: the upstream suite's venv pins
the client its tests were written against, and installing camoucore would move
it to camoucore's newest allowed one. ci/check_wrapper.py then checks the
install against camoucore's wrapper contract (ci/README.md, "The driver").
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

from ._util import REPO_ROOT, WORK_DIR, log, run, set_output

CAMOUCORE_URL = "https://github.com/CamouBrowser/camoucore.git"
LAUNCHER = "camouwolf"


def driver_ref(root: Path = REPO_ROOT) -> Optional[str]:
    """The camoucore ref in ci/driver-ref, or None when CI uses the pinned release."""
    path = root / "ci" / "driver-ref"
    if not path.exists():
        return None
    refs = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")]
    return refs[0] if refs else None


def camoucore_checkout(ref: str) -> Path:
    """A camoucore checkout at `ref`: CAMOUCORE_DIR as it is, or .ci-work/camoucore."""
    given = os.environ.get("CAMOUCORE_DIR")
    if given:
        path = Path(given).resolve()
        head = run(["git", "rev-parse", "HEAD"], cwd=path).stdout.strip()
        if not head.startswith(ref) and head != run(["git", "rev-parse", ref], cwd=path).stdout.strip():
            log(f"CAMOUCORE_DIR {path} is at {head[:12]}, not ci/driver-ref's {ref}; using it as it is",
                level="WARN")
        return path
    path = WORK_DIR / "camoucore"
    if not (path / ".git").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout", CAMOUCORE_URL, str(path)],
            check=True)
    run(["git", "fetch", "--quiet", "origin", ref], cwd=path, check=True)
    run(["git", "checkout", "--quiet", "--detach", "FETCH_HEAD"], cwd=path, check=True)
    return path


def _pip(python: Path, *args: str) -> None:
    run([str(python), "-m", "pip", "install", "--quiet", *args], check=True)


def _npm_wrapper(npm_dir: Path) -> None:
    """Pack npm/ and install it into npm_dir."""
    npm_dir.mkdir(parents=True, exist_ok=True)
    if not (npm_dir / "package.json").exists():
        (npm_dir / "package.json").write_text('{"name":"driver-under-test","private":true,"type":"module"}\n')
    with tempfile.TemporaryDirectory() as pack:
        run(["npm", "pack", "--ignore-scripts", "--pack-destination", pack], cwd=REPO_ROOT / "npm", check=True)
        tarballs = sorted(Path(pack).glob(f"{LAUNCHER}-*.tgz"))
        run(["npm", "install", "--no-audit", "--no-fund", *map(str, tarballs)], cwd=npm_dir, check=True)


def install(venv: Path, npm_dir: Optional[Path] = None, extras: str = "geoip",
            keep_playwright: bool = False) -> str:
    """Install the driver into `venv` (and npm_dir); returns `pinned` or the camoucore ref."""
    python = venv / "bin" / "python"
    if not python.exists():
        run([sys.executable, "-m", "venv", str(venv)], check=True)
    before = None
    if keep_playwright:
        probe = run([str(python), "-c", "from importlib.metadata import version; print(version('playwright'))"])
        before = probe.stdout.strip() if probe.ok else None
    ref = driver_ref()
    if ref:
        checkout = camoucore_checkout(ref)
        log(f"camouwolf driver from CamouBrowser/camoucore@{ref} (ci/driver-ref)")
        run([str(checkout / "scripts" / "install-driver.sh"), LAUNCHER, str(venv),
             str(npm_dir) if npm_dir else "-", extras], check=True)
        # --no-deps: the camoucore just installed stands in for the release the wrapper pins.
        _pip(python, "--no-deps", "--force-reinstall", str(REPO_ROOT))
    else:
        _pip(python, "--upgrade", f"{REPO_ROOT}[{extras}]" if extras else str(REPO_ROOT))
    if before:
        _pip(python, f"playwright=={before}")
    if npm_dir:
        # camoucore is already in npm_dir at the ref's version when ci/driver-ref
        # is set, which satisfies the wrapper's pin while the two agree.
        _npm_wrapper(npm_dir)
    return ref or "pinned"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--venv", type=Path, required=True, help="a virtualenv; created when missing")
    ap.add_argument("--npm-dir", type=Path, help="also install the npm wrapper here")
    ap.add_argument("--extras", default="geoip", help="Python extras, comma separated ('' for none)")
    ap.add_argument("--keep-playwright", action="store_true",
                    help="put the venv's playwright back at the version it held before")
    args = ap.parse_args(argv)
    source = install(args.venv.resolve(), args.npm_dir.resolve() if args.npm_dir else None,
                     args.extras, args.keep_playwright)
    print(f"source={source}")
    set_output("source", source)
    return 0


if __name__ == "__main__":
    sys.exit(main())
