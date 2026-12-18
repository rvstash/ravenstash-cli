"""Filesystem path helpers for rvs user state."""

import os
from pathlib import Path

from .identity import HOME_DIRECTORY, HOME_ENVIRONMENT


def rvs_home() -> Path:
    """Return the rvs user-state directory.

    Defaults to ``~/.rvs`` and can be overridden with ``RVS_HOME``.  This keeps
    packaged installs independent from user configuration and runtime state.
    An insiders build uses ``~/.rvs-insiders`` and ``RVS_INSIDERS_HOME``
    instead, so it never reads or migrates the stable channel's state.
    """
    configured = os.environ.get(HOME_ENVIRONMENT)
    if configured:
        return Path(configured).expanduser()
    return Path.home() / HOME_DIRECTORY


def rvs_path(*parts: str) -> Path:
    """Return a path below :func:`rvs_home`."""
    return rvs_home().joinpath(*parts)
