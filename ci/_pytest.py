"""Pytest plumbing for the suite runners.

Running pytest and reading its JUnit XML back are camoucore's browser-ci
(camou_browser_ci.junit, at ci/browser-ci-ref), re-exported here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from ._util import binary_from
from camou_browser_ci.junit import junit_test_id, parse_junit, run_pytest  # noqa: F401


def require_binary(arg: Optional[Path] = None) -> Path:
    """The browser under test (`--binary` or $CAMOUWOLF_BINARY), or FileNotFoundError."""
    return binary_from(arg)
