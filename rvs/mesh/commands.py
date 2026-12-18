"""The `rvs mesh` command group: this device's Mesh client, and Mesh administration.

``install`` installs the Mesh client on Linux (:mod:`.install`).
``up`` mints a one-use registration key and runs ``rvs-mesh up`` with it.
``down``, ``status``, ``ping``, ``netcheck``, ``ip``, and ``logout`` run the
``rvs-mesh`` command of the same name with every argument unchanged, ``--help``
included. ``network``, ``device``, ``key``, ``policy``, ``dns``, and ``route``
call the Ravenstash API (``dns status`` runs ``rvs-mesh dns status``).
"""

import re
from typing import TYPE_CHECKING, Any

import typer
from typer.core import TyperCommand

from .. import output
from ..code.cli import CodeTyper
from ..identity import COMMAND
from . import client_program, device, dns, install, key, network, policy, route
from .context import (
    account_option,
    context,
    label,
    network_option,
    network_path,
    profile_option,
    resolve_network,
)
from .errors import UsageError, mesh_command


if TYPE_CHECKING:
    from collections.abc import Callable


_FORWARDED_KEY = "rvs_mesh_forwarded"
# `rvs mesh up`'s own options: whether each takes a value.
_UP_OPTIONS = {"--network": True, "--account": True, "--profile": True, "--ephemeral": False}
_HELP_OPTIONS = frozenset({"--help", "-h"})
# An http(s) origin without a path, as the server names its control server.
_CONTROL_URL_RE = re.compile(r"https?://[A-Za-z0-9.\-]+(?::[0-9]{1,5})?", re.ASCII)


def forwarded(ctx: typer.Context) -> list[str]:
    """The arguments a command passes to ``rvs-mesh`` unchanged."""
    return list(ctx.meta.get(_FORWARDED_KEY, []))


def split_up_arguments(arguments: list[str]) -> tuple[list[str], list[str]]:
    """Split `rvs mesh up`'s arguments into its own options and those of ``rvs-mesh up``.

    The own options may appear anywhere before a ``--``; everything else keeps
    its order. A ``--`` and what follows it go to ``rvs-mesh up``.
    """
    own: list[str] = []
    rest: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--":
            rest.extend(arguments[index:])
            break
        name, has_value, _ = argument.partition("=")
        if name in _UP_OPTIONS or argument in _HELP_OPTIONS:
            own.append(argument)
            if _UP_OPTIONS.get(name) and not has_value and index + 1 < len(arguments):
                own.append(arguments[index + 1])
                index += 1
        else:
            rest.append(argument)
        index += 1
    return own, rest


class UpCommand(TyperCommand):
    """`rvs mesh up`: parses its own options; the others go to ``rvs-mesh up``."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        own, rest = split_up_arguments(args)
        ctx.meta[_FORWARDED_KEY] = rest
        return super().parse_args(ctx, own)


class ForwardCommand(TyperCommand):
    """A command whose every argument goes to ``rvs-mesh`` unchanged."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        ctx.meta[_FORWARDED_KEY] = list(args)
        return super().parse_args(ctx, [])


app = CodeTyper(
    name="mesh",
    help=(
        "Join this device to Ravenstash Mesh networks, and manage networks, devices, "
        "registration keys, and access policies."
    ),
)


app.command("install")(install.mesh_install)


@app.command("up", cls=UpCommand)
@mesh_command
def mesh_up(
    ctx: typer.Context,
    network: str | None = network_option(),
    ephemeral: bool = typer.Option(
        False,
        "--ephemeral",
        help="Register this device as ephemeral: removed soon after it goes offline.",
    ),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Join this device to a Mesh network.

    Mints a short-lived, one-use registration key with your sign-in and runs
    `rvs-mesh up` with it; the device belongs to you. Every other option goes to
    `rvs-mesh up` unchanged, such as --hostname NAME, --ssh, --accept-routes, or
    --force-reauth to sign in again. The key never appears on a command line:
    `rvs-mesh up` reads it from a file only you can read, removed when it ends.
    The network's control server goes to `rvs-mesh up` as --login-server, unless
    you pass one.
    """
    arguments = forwarded(ctx)
    if client_program.passes_a_key(arguments):
        raise UsageError(
            f"{COMMAND} mesh up mints its own registration key; it takes no --auth-key.",
            hint="To join with a key of your own, run `rvs-mesh up --auth-key ...`.",
        )
    program = client_program.client_program()
    mesh = context(profile, account)
    target = resolve_network(mesh, network, fetch=False)
    minted = mesh.client.post(
        network_path(target["ref"], "registration-keys", "mint"), json={"ephemeral": ephemeral}
    ).json()
    secret = minted.get("secret") if isinstance(minted, dict) else None
    if not isinstance(secret, str) or not secret:
        raise ValueError("the minted registration key has no secret")
    login_server = None
    if not client_program.passes_a_login_server(arguments):
        login_server = control_url(minted)
    output.note(f"Joining Mesh network {label(target)} with a one-use registration key.")
    client_program.run_up(program, secret, arguments, login_server=login_server)


def control_url(minted: dict[str, Any]) -> str | None:
    """The control server a minted key answer names, if any."""
    value = minted.get("control_url")
    if value is None:
        return None
    if not isinstance(value, str) or _CONTROL_URL_RE.fullmatch(value) is None:
        raise ValueError("the minted registration key names an invalid control server")
    return value


def _forwarder(command: str, summary: str) -> Callable[..., None]:
    @mesh_command
    def forward(ctx: typer.Context) -> None:
        client_program.run(client_program.client_program(), [command, *forwarded(ctx)])

    forward.__name__ = f"mesh_{command}"
    forward.__doc__ = f"{summary}\n\nRuns `rvs-mesh {command}` with the same arguments."
    return forward


_FORWARDED_COMMANDS = (
    ("down", "Disconnect this device from its Mesh network; it stays registered."),
    ("status", "Show this device's Mesh connection and its peers."),
    ("ping", "Ping a Mesh peer by name or address, over Mesh."),
    ("netcheck", "Check this device's network conditions for Mesh."),
    ("ip", "Show this device's Mesh addresses, or a peer's."),
    ("logout", "Sign this device out of its Mesh network and remove its key."),
)

for _command, _summary in _FORWARDED_COMMANDS:
    app.command(
        _command,
        cls=ForwardCommand,
        context_settings={"help_option_names": []},
        add_help_option=False,
    )(_forwarder(_command, _summary))

app.add_typer(network.app, name="network")
app.add_typer(device.app, name="device")
app.add_typer(key.app, name="key")
app.add_typer(policy.app, name="policy")
app.add_typer(dns.app, name="dns")
app.add_typer(route.app, name="route")


def command_names() -> list[str]:
    """Every command of `rvs mesh`, for tests and documentation checks."""
    return [
        "install",
        "up",
        *(name for name, _ in _FORWARDED_COMMANDS),
        "network",
        "device",
        "key",
        "policy",
        "dns",
        "route",
    ]


__all__ = ["app", "command_names", "forwarded", "split_up_arguments"]
