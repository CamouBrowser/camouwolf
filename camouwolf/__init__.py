"""camouwolf: the Camouwolf launcher, under its own name.

The `camouwolf` release wrapper (https://github.com/CamouBrowser/camouwolf)
carries no launcher code: everything here is camoucore.camouwolf from
https://github.com/CamouBrowser/camoucore, at the one release pyproject.toml
pins, so `import camouwolf.sync_api` and `camoucore.camouwolf.sync_api` are the
same module. The layout follows camoucore's RELEASING.md, "The wrapper
packages"; launcher changes go to camoucore.
"""

import camoucore.camouwolf as _impl
from camoucore.camouwolf import *  # noqa: F403
from camoucore.camouwolf import __all__  # noqa: F401


def __getattr__(name):
    return getattr(_impl, name)
