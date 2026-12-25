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

Before it mints a key, ``rvs net up`` asks the client's service what this device
is signed in to (:func:`current_sign_in`): ``rvs-net status --json`` for its
state, network, and node key, and ``rvs-net debug prefs`` for its control
server. Both only read; an answer that is missing, unreadable, or incomplete
means that a new key is needed, as before.

The service keeps a sign-in for each network this device joined and uses one at
a time (:func:`saved_sign_ins`). For another network, ``rvs net up`` switches to
the sign-in it has there (:func:`switch_to`), else adds one with ``rvs-net
login`` (:func:`run_login`), which keeps the others.

When ``rvs-net`` is missing, the hint says how to install the client on this
operating system: ``rvs net install`` on Linux once this build pins the client's
keys, else the client package installed by hand; the client's installer on
Windows and macOS.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from typer.core import TyperCommand

from ..identity import COMMAND
from ..subprocesses import (
    child_environment,
    exit_like,
    find_program,
    spawn_and_wait,
    terminate_after_cleanup,
)
from .errors import NET_CLIENT_NOT_FOUND, NET_SWITCH_FAILED, CodeError


if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    import typer


CLIENT_PROGRAM = "rvs-net"
CLIENT_SERVICE = "rvs-netd"
_GET_THE_CLIENT = "Private Networks is in private beta; Ravenstash support gives you the client."
INSTALLER_HINT = (
    f"Install the Ravenstash Private Networks client ({CLIENT_PROGRAM} and its service, "
    f"{CLIENT_SERVICE}) with `{COMMAND} net install`, then run this command again."
)
LINUX_HINT = (
    f"{_GET_THE_CLIENT} Install its package ({CLIENT_PROGRAM}, with its service {CLIENT_SERVICE}) "
    f"with your package manager, start the service with `sudo systemctl enable --now "
    f"{CLIENT_SERVICE}`, then run this command again."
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
# `rvs-net login` always signs in again, with new settings: it has neither option.
_UP_ONLY_OPTIONS = _REAUTH_OPTIONS | {"-reset", "--reset"}
# The values that turn off a boolean option of `rvs-net` (Go's strconv.ParseBool).
_FALSE_VALUES = frozenset({"0", "f", "F", "false", "FALSE", "False"})
# An http(s) origin without a path, as the server names its control server.
_CONTROL_URL_RE = re.compile(r"https?://[A-Za-z0-9.\-]+(?::[0-9]{1,5})?", re.ASCII)
# What `rvs net up` reads from the client's service before it mints a key.
STATUS_QUERY = ("status", "--json", "--peers=false")
PREFS_QUERY = ("debug", "prefs")
SERVERS_QUERY = ("server", "list")
# The sign-ins the service keeps, one per network this device joined, and the one in use.
SIGN_INS_QUERY = ("debug", "localapi", "/localapi/v0/profiles/")
CURRENT_SIGN_IN_QUERY = ("debug", "localapi", "/localapi/v0/profiles/current")
_QUERY_TIMEOUT_SECONDS = 15.0
# `rvs-net switch` waits until the device is connected to the other network.
_SWITCH_TIMEOUT_SECONDS = 45.0
# The states of a device that is signed in: connected, connecting, or down.
_SIGNED_IN_STATES = frozenset({"Running", "Starting", "Stopped"})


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
    end = arguments.index("--") if "--" in arguments else len(arguments)
    kept = [item for item in arguments[:end] if item.split("=", 1)[0] not in _UP_ONLY_OPTIONS]
    return [*kept, *arguments[end:]]


def same_control_server(first: str, second: str) -> bool:
    """Whether two control server origins name the same server."""
    return first.strip().rstrip("/").casefold() == second.strip().rstrip("/").casefold()


def dns_domain(value: object) -> str | None:
    """A DNS domain in one form for comparing: lower case, without a final dot."""
    if not isinstance(value, str):
        return None
    return value.strip().rstrip(".").casefold() or None


@dataclass(frozen=True)
class SignIn:
    """What the client's service reports about this device's sign-in."""

    # The DNS domain of the network the device is signed in to (see dns_domain).
    domain: str
    # The control server, exactly as the service holds it.
    control_url: str
    # Whether the device is connected; else it is connecting, or down.
    connected: bool = False


def _output(program: str, arguments: Sequence[str]) -> bytes | None:
    """What *program* prints for *arguments*; ``None`` when it fails."""
    try:
        completed = subprocess.run(
            [program, *arguments],
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=_QUERY_TIMEOUT_SECONDS,
            env=child_environment(),
        )
    except OSError, subprocess.SubprocessError:
        return None
    return completed.stdout if completed.returncode == 0 else None


def _query(program: str, arguments: Sequence[str]) -> Any:
    """The JSON that *program* prints for *arguments*; ``None`` when it fails or prints none."""
    text = _output(program, arguments)
    try:
        return None if text is None else json.loads(text)
    except ValueError:
        return None


def server_url(program: str, server: str) -> str | None:
    """The URL of *server*: ``--login-server`` takes a URL or a name of ``rvs-net server list``."""
    if "://" in server:
        return server
    listed = _output(program, SERVERS_QUERY) or b""
    for line in listed.decode("utf-8", "replace").splitlines():
        words = line.split()
        if len(words) >= 2 and words[0] == server and "://" in words[1]:
            return words[1]
    return None


def _key_expired(self_status: dict[str, Any], now: datetime) -> bool:
    """Whether the device's node key expired; an unreadable expiry counts as expired."""
    if self_status.get("Expired", False) is not False:
        return True
    expiry = self_status.get("KeyExpiry")
    if expiry is None:
        # A key that never expires.
        return False
    if not isinstance(expiry, str):
        return True
    try:
        moment = datetime.fromisoformat(expiry)
    except ValueError:
        return True
    return moment.tzinfo is None or moment <= now


def current_sign_in(program: str, *, now: datetime | None = None) -> SignIn | None:
    """This device's sign-in, when the client's service reports one it can use as it is.

    ``None`` whenever a new registration key is needed or the answers cannot
    tell: the service is not running or answers something else; the device
    needs a login (``NeedsLogin``, ``NoState``, ``NeedsMachineAuth``), has no
    node key, its key expired, or it is logged out; or a field is missing.
    """
    status = _query(program, STATUS_QUERY)
    if not isinstance(status, dict) or status.get("BackendState") not in _SIGNED_IN_STATES:
        return None
    self_status = status.get("Self")
    if status.get("HaveNodeKey") is not True or not isinstance(self_status, dict):
        return None
    if _key_expired(self_status, now or datetime.now(UTC)):
        return None
    tailnet = status.get("CurrentTailnet")
    domain = dns_domain(tailnet.get("Name")) if isinstance(tailnet, dict) else None
    if domain is None:
        return None
    prefs = _query(program, PREFS_QUERY)
    if not isinstance(prefs, dict) or prefs.get("LoggedOut") is not False:
        return None
    control = prefs.get("ControlURL")
    if not isinstance(control, str) or not control.strip():
        return None
    connected = status["BackendState"] == "Running"
    return SignIn(domain=domain, control_url=control, connected=connected)


@dataclass(frozen=True)
class SavedSignIn:
    """A sign-in the client's service keeps for one network."""

    ref: str
    domain: str
    control_url: str

    def as_sign_in(self) -> SignIn:
        return SignIn(domain=self.domain, control_url=self.control_url)


def _saved_sign_in(profile: Any) -> SavedSignIn | None:
    if not isinstance(profile, dict):
        return None
    ref, control = profile.get("ID"), profile.get("ControlURL")
    network = profile.get("NetworkProfile")
    domain = dns_domain(network.get("DomainName")) if isinstance(network, dict) else None
    if not isinstance(ref, str) or not ref or not isinstance(control, str) or domain is None:
        return None
    return SavedSignIn(ref=ref, domain=domain, control_url=control)


def saved_sign_ins(program: str) -> list[SavedSignIn]:
    """The sign-ins the client's service keeps; none when it cannot tell."""
    profiles = _query(program, SIGN_INS_QUERY)
    if not isinstance(profiles, list):
        return []
    return [found for item in profiles if (found := _saved_sign_in(item)) is not None]


def _switch(program: str, ref: str) -> None:
    """Run ``rvs-net switch``, whose exit status also fails for a network that is down."""
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            [program, "switch", ref],
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=_SWITCH_TIMEOUT_SECONDS,
            env=child_environment(),
        )


def switch_to(program: str, saved: SavedSignIn) -> SignIn | None:
    """Switch this device to *saved*; ``None`` when it cannot connect there without a new key."""
    _switch(program, saved.ref)
    current = _saved_sign_in(_query(program, CURRENT_SIGN_IN_QUERY))
    if current is None or current.ref != saved.ref:
        raise CodeError(
            f"This device could not switch to the private network {saved.domain}.",
            code=NET_SWITCH_FAILED,
            hint=f"Run `{CLIENT_PROGRAM} switch {saved.domain}` to see why.",
        )
    status = _query(program, STATUS_QUERY)
    state = status.get("BackendState") if isinstance(status, dict) else None
    if state not in _SIGNED_IN_STATES:
        return None
    return SignIn(saved.domain, saved.control_url, connected=state == "Running")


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


def run_up(
    program: str,
    secret: str,
    arguments: Sequence[str],
    *,
    login_server: str | None = None,
    command: str = "up",
) -> None:
    """Run ``rvs-net up`` with the registration key *secret* and *arguments*.

    *login_server*, when given, goes first as ``--login-server``.
    """
    server = [f"--login-server={login_server}"] if login_server else []
    with terminate_after_cleanup(), key_file(secret) as path:
        # Raised inside the block, so the key file goes first.
        run(program, [command, f"--auth-key=file:{path}", *server, *arguments])


def run_login(
    program: str,
    secret: str,
    arguments: Sequence[str],
    *,
    login_server: str | None = None,
    back_to: SavedSignIn | None = None,
) -> None:
    """Run ``rvs-net login``: this device joins another network and keeps the ones it has.

    When it fails, the device goes back to *back_to*, the sign-in it used before.
    """
    try:
        run_up(program, secret, arguments, login_server=login_server, command="login")
    except BaseException:
        if back_to is not None:
            _switch(program, back_to.ref)
        raise


__all__ = [
    "CLIENT_PROGRAM",
    "CLIENT_SERVICE",
    "CURRENT_SIGN_IN_QUERY",
    "FORWARDED_KEY",
    "PREFS_QUERY",
    "SERVERS_QUERY",
    "SIGN_INS_QUERY",
    "STATUS_QUERY",
    "ForwardCommand",
    "SavedSignIn",
    "SignIn",
    "auth_key_command",
    "client_program",
    "control_url",
    "current_sign_in",
    "dns_domain",
    "forces_reauth",
    "forwarded",
    "given_login_server",
    "install_hint",
    "key_file",
    "login_arguments",
    "passes_a_key",
    "passes_a_login_server",
    "run",
    "run_login",
    "run_up",
    "same_control_server",
    "saved_sign_ins",
    "server_url",
    "switch_to",
]
