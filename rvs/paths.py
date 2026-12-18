"""Filesystem path helpers for rvs user state."""

import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from .identity import HOME_DIRECTORY, HOME_ENVIRONMENT


if TYPE_CHECKING:
    from collections.abc import Callable


# Why another local user could have written a file: see write_access_problem.
NOT_OWNED = "not-owned"
SHARED_WRITE = "shared-write"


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


def write_access_problem(
    status: os.stat_result, *, private_group: Callable[[int], bool] | None = None
) -> str | None:
    """Why a local user other than the current one could have written *status*'s file.

    :data:`NOT_OWNED` when the current user does not own it, :data:`SHARED_WRITE`
    when others may write it, or its group may and *private_group* does not
    accept that group as the user's own, else ``None``. Always ``None`` on
    Windows, where access lists, not POSIX mode bits, decide.
    """
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        return None
    if status.st_uid != geteuid():
        return NOT_OWNED
    if status.st_mode & stat.S_IWOTH:
        return SHARED_WRITE
    if status.st_mode & stat.S_IWGRP and not (private_group and private_group(status.st_gid)):
        return SHARED_WRITE
    return None
