"""Finding and running ``rvs-net``, the command-line program of the client.

``rvs-net`` runs through the shared process runner (:mod:`rvs.subprocesses`),
as every wrapped tool does: it stays in the terminal's foreground job, signals
reach it once, and its exit status (or the signal that ended it) becomes
``rvs``'s own. It gets the environment of a wrapped tool, without the
credentials ``rvs`` signs in with.

``rvs net up`` hands ``rvs-net up`` its one-use registration key as
``--auth-key=file:PATH``, and the network's control server as
``--login-server`` unless the arguments name one: the key is never on a command line, where other
local users could read it, nor in the environment. The file is readable by its
owner only, and is removed when ``rvs-net`` ends, also when a signal stops it.

When ``rvs-net`` is missing, the hint says how to install the client on this
operating system: ``rvs net install`` on Linux once this build pins the client's
keys, else the client package installed by hand; the client's installer on
Windows and macOS.
"""

import os
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from typer.core import TyperCommand

from ..identity import COMMAND
from ..subprocesses import child_environment, exit_like, find_program, spawn_and_wait
from .errors import NET_CLIENT_NOT_FOUND, CodeError, UsageError


if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    import typer


CLIENT_PROGRAM = "rvs-net"
CLIENT_SERVICE = "rvs-netd"
# Without it, only root may run `rvs-net up` on Linux.
OPERATOR_COMMAND = f"sudo {CLIENT_PROGRAM} set --operator=$USER"
_GET_THE_CLIENT = "Private Networks is in private beta; Ravenstash support gives you the client."
INSTALLER_HINT = (
    f"Install the Ravenstash Private Networks client ({CLIENT_PROGRAM} and its service, "
    f"{CLIENT_SERVICE}) with `{COMMAND} net install`, then run this command again."
)
LINUX_HINT = (
    f"{_GET_THE_CLIENT} Install its package ({CLIENT_PROGRAM}, with its service {CLIENT_SERVICE}) "
    f"with your package manager, start the service with `sudo systemctl enable --now "
    f"{CLIENT_SERVICE}`, let your user manage it with `{OPERATOR_COMMAND}`, then run this "
    "command again."
)
# How to install the client where `rvs net install` cannot, by the name of the system.
INSTALL_BY_HAND = {
    "windows": (
        f"{_GET_THE_CLIENT} Run its installer, which needs an administrator: it adds "
        f"{CLIENT_PROGRAM} to PATH and starts the service, {CLIENT_SERVICE}."
    ),
    "darwin": (
        f"{_GET_THE_CLIENT} Install its package with `sudo installer -pkg FILE.pkg -target /`: "
        f"it installs {CLIENT_PROGRAM} and starts the service, {CLIENT_SERVICE}."
    ),
}
WINDOWS_HINT = f"{INSTALL_BY_HAND['windows']} Then run this command again in a new terminal."
MACOS_HINT = f"{INSTALL_BY_HAND['darwin']} Then run this command again."
# The options of `rvs-net up` that carry a registration key, and the control server.
_KEY_OPTIONS = frozenset({"-auth-key", "--auth-key", "-authkey", "--authkey"})
_LOGIN_SERVER_OPTIONS = frozenset({"-login-server", "--login-server"})
_REAUTH_OPTIONS = frozenset({"-force-reauth", "--force-reauth"})
_RISK_OPTIONS = frozenset({"-accept-risk", "--accept-risk"})
# `rvs-net login` always signs in again and asks about no risk: it has neither option.
_NEEDLESS_FOR_LOGIN = _REAUTH_OPTIONS | _RISK_OPTIONS
# It lacks these too, but the result would differ without them. Up to 0.1.8 a login
# starts with default settings; a later one keeps the settings of the device.
_REFUSED_FOR_LOGIN = {
    "--json": f"Leave it out; `{CLIENT_PROGRAM} status --json` shows the result.",
    "--reset": f"Leave it out, then run `{COMMAND} net up --reset` in that network.",
}
# The values that turn off a boolean option of `rvs-net` (Go's strconv.ParseBool).
_FALSE_VALUES = frozenset({"0", "f", "F", "false", "FALSE", "False"})
# An http(s) origin without a path, as the server names its control server.
_CONTROL_URL_RE = re.compile(r"https?://[A-Za-z0-9.\-]+(?::[0-9]{1,5})?", re.ASCII)


def _installer_works() -> bool:
    """Whether this build pins every key that `rvs net install` needs on this device."""
    from . import install_plan, install_trust

    try:
        method = install_plan.choose_method(install_plan.detect_system(), "auto").method
    except CodeError:
        return False
    return not install_trust.missing(install_plan.METHOD_INFO[method].trust)


def install_hint(platform: str | None = None) -> str:
    """How to install the Private Networks client on *platform* (``sys.platform`` by default)."""
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        return WINDOWS_HINT
    if platform == "darwin":
        return MACOS_HINT
    if platform.startswith("linux") and _installer_works():
        return INSTALLER_HINT
    return LINUX_HINT


def client_program() -> str:
    """The absolute path of ``rvs-net`` on ``PATH``; stop when it is missing."""
    program = find_program(CLIENT_PROGRAM)
    if program is None:
        raise CodeError(
            f"{CLIENT_PROGRAM} is not installed, or not on PATH.",
            code=NET_CLIENT_NOT_FOUND,
            hint=install_hint(),
        )
    return program


def control_url(answer: dict[str, Any]) -> str | None:
    """The control server a new registration key's answer names, if any.

    It goes to ``rvs-net up`` as ``--login-server``; anything but an http(s)
    origin without a path is refused.
    """
    value = answer.get("control_url")
    if value is None:
        return None
    if not isinstance(value, str) or _CONTROL_URL_RE.fullmatch(value) is None:
        raise ValueError("the registration key names an invalid control server")
    return value


def auth_key_command(login_server: str | None) -> str:
    """The command that joins a Linux device with a registration key saved in ``KEY_FILE``."""
    server = f" --login-server={login_server}" if login_server else ""
    return f"sudo {CLIENT_PROGRAM} up --auth-key=file:KEY_FILE{server}"


def _passes(arguments: Sequence[str], options: frozenset[str]) -> bool:
    for argument in arguments:
        if argument == "--":
            return False
        if argument.split("=", 1)[0] in options:
            return True
    return False


def passes_a_key(arguments: Sequence[str]) -> bool:
    """Whether *arguments* give ``rvs-net up`` a registration key of their own."""
    return _passes(arguments, _KEY_OPTIONS)


def passes_a_login_server(arguments: Sequence[str]) -> bool:
    """Whether *arguments* give ``rvs-net up`` a control server of their own."""
    return _passes(arguments, _LOGIN_SERVER_OPTIONS)


def given_login_server(arguments: Sequence[str]) -> str | None:
    """The control server *arguments* give ``rvs-net up``, the last one when several do."""
    value = None
    index = 0
    while index < len(arguments) and arguments[index] != "--":
        name, separator, given = arguments[index].partition("=")
        if name in _LOGIN_SERVER_OPTIONS:
            if separator:
                value = given
            elif index + 1 < len(arguments):
                index += 1
                value = arguments[index]
            else:
                value = None
        index += 1
    return value


def forces_reauth(arguments: Sequence[str]) -> bool:
    """Whether *arguments* make ``rvs-net up`` sign in again (``--force-reauth``).

    As in ``rvs-net``, ``--force-reauth=false`` turns it off and the last one counts.
    """
    forced = False
    for argument in arguments:
        if argument == "--":
            break
        name, separator, value = argument.partition("=")
        if name in _REAUTH_OPTIONS:
            forced = not separator or value not in _FALSE_VALUES
    return forced


def login_arguments(arguments: Sequence[str]) -> list[str]:
    """The arguments of ``rvs-net up`` as ``rvs-net login`` takes them."""
    for option, hint in _REFUSED_FOR_LOGIN.items():
        if _passes(arguments, frozenset({option, option.removeprefix("-")})):
            raise UsageError(
                f"`{CLIENT_PROGRAM} login`, which signs this device in to another network, "
                f"takes no {option}.",
                hint=hint,
            )
    kept: list[str] = []
    remaining = iter(arguments)
    for argument in remaining:
        if argument == "--":
            kept.append(argument)
            break
        name, separator, _ = argument.partition("=")
        if name not in _NEEDLESS_FOR_LOGIN:
            kept.append(argument)
        elif name in _RISK_OPTIONS and not separator:
            # Its value is the next argument.
            next(remaining, None)
    return [*kept, *remaining]


# Where a command keeps the arguments it passes to ``rvs-net`` unchanged.
FORWARDED_KEY = "rvs_net_forwarded"


class ForwardCommand(TyperCommand):
    """A command whose every argument goes to ``rvs-net`` unchanged (:func:`forwarded`)."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        ctx.meta[FORWARDED_KEY] = list(args)
        return super().parse_args(ctx, [])


def forwarded(ctx: typer.Context) -> list[str]:
    """The arguments a command passes to ``rvs-net`` unchanged."""
    return list(ctx.meta.get(FORWARDED_KEY, []))


def run(program: str, arguments: Sequence[str]) -> None:
    """Run *program* with *arguments*; return when it succeeds, else end like it."""
    status = spawn_and_wait([program, *arguments], child_environment())
    if not status.succeeded:
        exit_like(status)


@contextmanager
def key_file(secret: str) -> Iterator[Path]:
    """A file that holds *secret*, readable by its owner only, removed on exit."""
    directory = Path(tempfile.mkdtemp(prefix="rvs-net-"))
    try:
        path = directory / "auth-key"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(secret)
        yield path
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def run_with_key(
    program: str,
    command: str,
    secret: str,
    arguments: Sequence[str],
    *,
    login_server: str | None = None,
) -> None:
    """Run ``rvs-net up`` or ``login`` with the registration key *secret* and *arguments*.

    *login_server*, when given, goes first as ``--login-server``. Run it inside
    :func:`rvs.subprocesses.terminate_after_cleanup`, so that a signal also removes
    the key file.
    """
    server = [f"--login-server={login_server}"] if login_server else []
    with key_file(secret) as path:
        # Raised inside the block, so the key file goes first.
        run(program, [command, f"--auth-key=file:{path}", *server, *arguments])


__all__ = [
    "CLIENT_PROGRAM",
    "CLIENT_SERVICE",
    "FORWARDED_KEY",
    "OPERATOR_COMMAND",
    "ForwardCommand",
    "auth_key_command",
    "client_program",
    "control_url",
    "forces_reauth",
    "forwarded",
    "given_login_server",
    "install_hint",
    "key_file",
    "login_arguments",
    "passes_a_key",
    "passes_a_login_server",
    "run",
    "run_with_key",
]
