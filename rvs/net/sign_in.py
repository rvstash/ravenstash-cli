"""Which private network this device is in, as the client's service reports it.

The service keeps a sign-in for each network this device joined and uses one at
a time. ``rvs net up`` reads the one in use before anything else
(:func:`current`), to stay in its network, to leave it only when asked, and to
mint no key for a device that comes up without one. ``rvs-net status --json``
tells the state. The network and its control server come from the client's
current profile: the status leaves the network out while the device has not
reached its control server since the service started.

Reading the profile needs the right that ``rvs-net up`` needs. A user without it
therefore stops here, before a key exists that the client would refuse.
"""

import enum
import json
import subprocess
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..identity import COMMAND
from ..subprocesses import child_environment
from .client_program import CLIENT_PROGRAM, CLIENT_SERVICE, OPERATOR_COMMAND
from .errors import (
    NET_OPERATOR_REQUIRED,
    NET_SERVICE_UNAVAILABLE,
    NET_SWITCH_FAILED,
    CodeError,
)


if TYPE_CHECKING:
    from collections.abc import Sequence


STATUS_QUERY = ("status", "--json", "--peers=false")
CURRENT_QUERY = ("debug", "localapi", "/localapi/v0/profiles/current")
SAVED_QUERY = ("debug", "localapi", "/localapi/v0/profiles/")
SERVERS_QUERY = ("server", "list")
_QUERY_TIMEOUT_SECONDS = 15.0
# `rvs-net switch` waits until the device is connected to the other network.
_SWITCH_TIMEOUT_SECONDS = 45.0


class State(enum.Enum):
    """What it takes to connect the device with a sign-in."""

    CONNECTED = "connected"
    # Down, or connecting: `rvs-net up` needs no new key.
    READY = "ready"
    # Registered, but a Network Admin has to approve the device first.
    UNAPPROVED = "unapproved"
    # Its key expired, it was signed out, or the server refused its last registration key.
    NEEDS_KEY = "needs-key"


@dataclass(frozen=True)
class SignIn:
    """One of the device's sign-ins: to one network, on one control server."""

    # The client's ID for it, which `rvs-net switch` takes.
    ref: str
    # The DNS domain of the network (see dns_domain). Up to 0.1.8, the client may forget it
    # when a registration key fails.
    domain: str | None
    # The control server, exactly as the client holds it.
    control_url: str
    # Known only for the sign-in in use.
    state: State | None = None

    @property
    def name(self) -> str:
        """How messages name the network."""
        return self.domain or "it was in"


def dns_domain(value: object) -> str | None:
    """A DNS domain in one form for comparing: lower case, without a final dot."""
    if not isinstance(value, str):
        return None
    return value.strip().rstrip(".").casefold() or None


def same_control_server(first: str, second: str) -> bool:
    """Whether two control server origins name the same server."""
    return first.strip().rstrip("/").casefold() == second.strip().rstrip("/").casefold()


def _ask(program: str, arguments: Sequence[str]) -> str:
    """What *program* prints for a read-only query; stop when the service does not answer it."""
    query = " ".join([CLIENT_PROGRAM, *arguments])
    try:
        completed = subprocess.run(
            [program, *arguments],
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=_QUERY_TIMEOUT_SECONDS,
            env=child_environment(),
        )
    except subprocess.TimeoutExpired:
        raise _no_answer(f"`{query}` did not end within {_QUERY_TIMEOUT_SECONDS:g} s.") from None
    except OSError as exc:
        raise _no_answer(f"`{query}` could not start: {exc}.") from None
    if completed.returncode == 0:
        return completed.stdout.decode("utf-8", "replace")
    said = completed.stderr.decode("utf-8", "replace")
    if "403 Forbidden" in said:
        raise CodeError(
            "Your user may not manage the Private Networks client on this device.",
            code=NET_OPERATOR_REQUIRED,
            hint=f"Allow it once with `{OPERATOR_COMMAND}`, then run this command again.",
        )
    # The client says best why its service does not answer, and how to start it.
    raise _no_answer(said.strip() or f"`{query}` failed with exit status {completed.returncode}.")


def _no_answer(message: str) -> CodeError:
    return CodeError(
        message,
        code=NET_SERVICE_UNAVAILABLE,
        hint=(
            f"`{COMMAND} net up` needs the client's service, {CLIENT_SERVICE}: once "
            f"`{CLIENT_PROGRAM} status` answers, run this command again."
        ),
    )


def _ask_json(program: str, arguments: Sequence[str]) -> Any:
    try:
        return json.loads(_ask(program, arguments))
    except ValueError:
        query = " ".join([CLIENT_PROGRAM, *arguments])
        raise _no_answer(f"`{query}` printed something other than JSON.") from None


def _from_profile(profile: Any) -> SignIn | None:
    """A sign-in as the client lists it; ``None`` for the empty one of a new device."""
    if not isinstance(profile, dict):
        return None
    ref, control = profile.get("ID"), profile.get("ControlURL")
    network = profile.get("NetworkProfile")
    domain = dns_domain(network.get("DomainName")) if isinstance(network, dict) else None
    if not isinstance(ref, str) or not ref or not isinstance(control, str):
        return None
    return SignIn(ref=ref, domain=domain, control_url=control)


def current(program: str) -> SignIn | None:
    """The sign-in this device uses; ``None`` when it is in no network.

    Stops when the service does not answer or the user may not manage it.
    """
    status = _ask_json(program, STATUS_QUERY)
    found = _from_profile(_ask_json(program, CURRENT_QUERY))
    if found is None or not isinstance(status, dict):
        return None
    # The network's domain can change once; the profile may still have the old one.
    tailnet = status.get("CurrentTailnet")
    live = dns_domain(tailnet.get("Name")) if isinstance(tailnet, dict) else None
    domain = live or found.domain
    state = State.NEEDS_KEY if domain is None else _state(status, datetime.now(UTC))
    return replace(found, domain=domain, state=state)


def _state(status: dict[str, Any], now: datetime) -> State:
    backend = status.get("BackendState")
    if (
        backend == "NeedsLogin"
        or status.get("HaveNodeKey") is not True
        # `rvs-net up` would use the refused key again, connected or not.
        or status.get("LoginRefused") is True
        or _key_expired(status.get("Self"), now)
    ):
        return State.NEEDS_KEY
    if backend == "NeedsMachineAuth":
        return State.UNAPPROVED
    # Down, connecting, or (NoState) not yet in touch with the control server.
    return State.CONNECTED if backend == "Running" else State.READY


def _key_expired(device: Any, now: datetime) -> bool:
    """Whether the device's node key expired; an unreadable expiry counts as expired."""
    if not isinstance(device, dict):
        return False
    if device.get("Expired", False) is not False:
        return True
    expiry = device.get("KeyExpiry")
    if expiry is None:
        # It never expires, or the service does not know its network yet.
        return False
    try:
        moment = datetime.fromisoformat(expiry)
    except TypeError, ValueError:
        return True
    return moment.tzinfo is None or moment <= now


def saved(program: str) -> list[SignIn]:
    """Every sign-in the client keeps, the one in use included."""
    profiles = _ask_json(program, SAVED_QUERY)
    items = profiles if isinstance(profiles, list) else []
    return [found for item in items if (found := _from_profile(item)) is not None]


def server_url(program: str, server: str) -> str | None:
    """The URL of *server*: ``--login-server`` takes a URL or a name of ``rvs-net server list``."""
    if "://" in server:
        return server
    try:
        listed = _ask(program, SERVERS_QUERY)
    except CodeError:
        return None
    for line in listed.splitlines():
        words = line.split()
        if len(words) >= 2 and words[0] == server and "://" in words[1]:
            return words[1]
    return None


def switch(program: str, ref: str) -> None:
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


def switch_to(program: str, wanted: SignIn) -> SignIn:
    """Make this device use the sign-in *wanted*, and return it with its state."""
    switch(program, wanted.ref)
    now = current(program)
    if now is None or now.ref != wanted.ref:
        raise CodeError(
            f"This device could not switch to the private network {wanted.name}.",
            code=NET_SWITCH_FAILED,
            hint=f"Run `{CLIENT_PROGRAM} switch {wanted.ref}` to see why.",
        )
    return now


__all__ = [
    "CURRENT_QUERY",
    "SAVED_QUERY",
    "SERVERS_QUERY",
    "STATUS_QUERY",
    "SignIn",
    "State",
    "current",
    "dns_domain",
    "same_control_server",
    "saved",
    "server_url",
    "switch",
    "switch_to",
]
