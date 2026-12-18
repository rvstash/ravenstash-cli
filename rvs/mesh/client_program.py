"""Finding and running ``rvs-mesh``, the command-line program of the Mesh client.

``rvs-mesh`` runs through the shared process runner (:mod:`rvs.subprocesses`),
as every wrapped tool does: it stays in the terminal's foreground job, signals
reach it once, and its exit status (or the signal that ended it) becomes
``rvs``'s own. It gets the environment of a wrapped tool, without the
credentials ``rvs`` signs in with.

``rvs mesh up`` hands ``rvs-mesh up`` its one-use registration key as
``--auth-key=file:PATH``, and the network's control server as
``--login-server`` unless the arguments name one: the key is never on a command line, where other
local users could read it, nor in the environment. The file is readable by its
owner only, and is removed when ``rvs-mesh`` ends, also when a signal stops it.
"""

import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from ..identity import COMMAND
from ..subprocesses import (
    child_environment,
    exit_like,
    find_program,
    spawn_and_wait,
    terminate_after_cleanup,
)
from .errors import MESH_CLIENT_NOT_FOUND, CodeError


if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence


CLIENT_PROGRAM = "rvs-mesh"
INSTALL_HINT = (
    "Install the Ravenstash Mesh client (rvs-mesh and its service, rvs-meshd), "
    f"on Linux with `{COMMAND} mesh install`, then run this command again."
)
# The options of `rvs-mesh up` that carry a registration key, and the control server.
_KEY_OPTIONS = frozenset({"-auth-key", "--auth-key", "-authkey", "--authkey"})
_LOGIN_SERVER_OPTIONS = frozenset({"-login-server", "--login-server"})


def client_program() -> str:
    """The absolute path of ``rvs-mesh`` on ``PATH``; stop when it is missing."""
    program = find_program(CLIENT_PROGRAM)
    if program is None:
        raise CodeError(
            f"{CLIENT_PROGRAM} is not installed, or not on PATH.",
            code=MESH_CLIENT_NOT_FOUND,
            hint=INSTALL_HINT,
        )
    return program


def _passes(arguments: Sequence[str], options: frozenset[str]) -> bool:
    for argument in arguments:
        if argument == "--":
            return False
        if argument.split("=", 1)[0] in options:
            return True
    return False


def passes_a_key(arguments: Sequence[str]) -> bool:
    """Whether *arguments* give ``rvs-mesh up`` a registration key of their own."""
    return _passes(arguments, _KEY_OPTIONS)


def passes_a_login_server(arguments: Sequence[str]) -> bool:
    """Whether *arguments* give ``rvs-mesh up`` a control server of their own."""
    return _passes(arguments, _LOGIN_SERVER_OPTIONS)


def run(program: str, arguments: Sequence[str]) -> None:
    """Run *program* with *arguments*; return when it succeeds, else end like it."""
    status = spawn_and_wait([program, *arguments], child_environment())
    if not status.succeeded:
        exit_like(status)


@contextmanager
def key_file(secret: str) -> Iterator[Path]:
    """A file that holds *secret*, readable by its owner only, removed on exit."""
    directory = Path(tempfile.mkdtemp(prefix="rvs-mesh-"))
    try:
        path = directory / "auth-key"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(secret)
        yield path
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def run_up(
    program: str, secret: str, arguments: Sequence[str], *, login_server: str | None = None
) -> None:
    """Run ``rvs-mesh up`` with the registration key *secret* and *arguments*.

    *login_server*, when given, goes first as ``--login-server``.
    """
    server = [f"--login-server={login_server}"] if login_server else []
    with terminate_after_cleanup(), key_file(secret) as path:
        # Raised inside the block, so the key file goes first.
        run(program, ["up", f"--auth-key=file:{path}", *server, *arguments])


__all__ = [
    "CLIENT_PROGRAM",
    "INSTALL_HINT",
    "client_program",
    "key_file",
    "passes_a_key",
    "passes_a_login_server",
    "run",
    "run_up",
]
