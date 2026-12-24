"""The `rvs net` command group: private networks, and this device's client.

``rvs network`` is a hidden alias of the group (see :mod:`rvs.cli`).
``create``, ``list``, ``get``, ``set``, and ``delete`` manage the networks
themselves (:mod:`.network`); there is no ``network`` subgroup.
``install`` installs the Private Networks client on Linux (:mod:`.install`).
``up`` mints a one-use registration key and runs ``rvs-net up`` with it; when
``rvs-net up`` fails or is interrupted, it revokes that key. A device that
``rvs-netd`` reports signed in to the network already, on the same control
server, gets no new key: ``up`` runs ``rvs-net up`` without one, or says that
the device is connected when it is and no option asks for a change.
Without ``--network``, that network is also the default among the account's
networks. A device signed in to another network stops ``up`` before it mints a
key: ``rvs-net up`` keeps a sign-in without ``--force-reauth``.
``down``, ``status``, ``ping``, ``netcheck``, ``ip``, and ``logout`` run the
``rvs-net`` command of the same name with every argument unchanged, ``--help``
included. The network commands and ``device``, ``key``, ``policy``, ``dns``, and
``route`` call the Ravenstash API (``dns status`` runs ``rvs-net dns status``).
"""

from typing import TYPE_CHECKING, Any

import typer
from typer.core import TyperCommand

from .. import output
from ..api import net_path
from ..client import ApiError
from ..code.cli import CodeTyper
from ..identity import COMMAND
from ..subprocesses import SignalExit
from . import client_program, device, dns, install, key, network, policy, route
from .client_program import FORWARDED_KEY, ForwardCommand, forwarded
from .context import (
    KEY_REF_RE,
    Context,
    account_option,
    context,
    create_registration_key,
    label,
    network_option,
    network_path,
    profile_option,
    resolve_network,
)
from .errors import UsageError, net_command


if TYPE_CHECKING:
    from collections.abc import Callable


# `rvs net up` on a device signed in to another network: rvs-net up would keep it.
SIGNED_IN_ELSEWHERE = "NetSignedInElsewhere"
# `rvs net up`'s own options: whether each takes a value.
_UP_OPTIONS = {"--network": True, "--account": True, "--profile": True, "--ephemeral": False}
_HELP_OPTIONS = frozenset({"--help", "-h"})
# Revoking the minted key after a failure must not hold up the command for long.
_REVOKE_TIMEOUT_SECONDS = 10.0


def split_up_arguments(arguments: list[str]) -> tuple[list[str], list[str]]:
    """Split `rvs net up`'s arguments into its own options and those of ``rvs-net up``.

    The own options may appear anywhere before a ``--``; everything else keeps
    its order. A ``--`` and what follows it go to ``rvs-net up``.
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
    """`rvs net up`: parses its own options; the others go to ``rvs-net up``."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        own, rest = split_up_arguments(args)
        ctx.meta[FORWARDED_KEY] = rest
        return super().parse_args(ctx, own)


app = CodeTyper(
    name="net",
    help=(
        "Join this device to Ravenstash private networks, and manage networks, devices, "
        "registration keys, and access policies."
    ),
)


# The network commands come first: `rvs net create|list|get|set|delete`.
for _name, _function in network.COMMANDS:
    app.command(_name)(_function)
app.command("install")(install.net_install)


@app.command("up", cls=UpCommand)
@net_command
def net_up(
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
    """Join this device to a private network, or bring it up again.

    Mints a short-lived, one-use registration key with your sign-in and runs
    `rvs-net up` with it; the device belongs to you. Without --network, an
    account with several networks uses the one this device is signed in to,
    else asks. When `rvs-net status` shows this device signed in to the network
    already, on the same control server and with a key that has not expired, it
    brings the device up without a new key, and without options its settings
    stay as they are; signed in to another network, it stops, since
    `rvs-net up` would keep that one. --force-reauth, which also goes to
    `rvs-net up`, and --ephemeral always mint a key. Every other option goes to
    `rvs-net up` unchanged, such as --hostname NAME, --shields-up, or --accept-routes.
    The key never appears on a command line: `rvs-net up` reads it from a file
    only you can read, removed when it ends. The network's control server goes to `rvs-net up` as
    --login-server, unless you pass one. When `rvs-net up` fails or is
    interrupted, the minted key is revoked.
    """
    arguments = forwarded(ctx)
    if client_program.passes_a_key(arguments):
        raise UsageError(
            f"{COMMAND} net up mints its own registration key; it takes no --auth-key.",
            hint="To join with a key of your own, run `rvs-net up --auth-key ...`.",
        )
    program = client_program.client_program()
    net = context(profile, account)
    sign_in = None
    if not client_program.forces_reauth(arguments):
        sign_in = client_program.current_sign_in(program)
    # The network's DNS domain tells whether the device is signed in to it; without
    # --network, the network it is signed in to is the default among several.
    target = resolve_network(
        net,
        network,
        fetch=sign_in is not None,
        prefer=None if sign_in is None else lambda item: _in_network(item, sign_in),
    )
    if sign_in is not None and _in_another_network(target, sign_in):
        # rvs-net up keeps the sign-in a device has: a new key would go unused.
        raise UsageError(
            f"This device is signed in to another private network ({sign_in.domain}); "
            f"{client_program.CLIENT_PROGRAM} up keeps that sign-in.",
            code=SIGNED_IN_ELSEWHERE,
            hint=f"Pass --force-reauth to move it to {label(target)}.",
        )
    if (
        sign_in is not None
        and not ephemeral
        and _signed_in_to(net, program, target, sign_in, arguments)
    ):
        _bring_up(program, target, sign_in, arguments)
        return
    minted = create_registration_key(net, target["ref"], {"ephemeral": ephemeral}, mint=True)
    try:
        secret = minted.get("secret")
        if not isinstance(secret, str) or not secret:
            raise ValueError("the minted registration key has no secret")
        login_server = None
        if not client_program.passes_a_login_server(arguments):
            login_server = client_program.control_url(minted)
        output.note(f"Joining private network {label(target)} with a one-use registration key.")
        client_program.run_up(program, secret, arguments, login_server=login_server)
    except BaseException as exc:
        # rvs-net up failed, was interrupted, or never ran: the key must not stay usable.
        revoke_minted_key(net, target["ref"], minted)
        if isinstance(exc, SystemExit) and not isinstance(exc, SignalExit):
            # rvs-net may have refused the settings this device has unless they are
            # repeated, with a command that names the key file.
            output.note(
                f"If {client_program.CLIENT_PROGRAM} showed a command to run, its registration key "
                f"is gone: run `{COMMAND} net up` again, with the options that command lists, "
                "such as --accept-routes."
            )
        raise


def _bring_up(
    program: str, target: dict[str, Any], sign_in: client_program.SignIn, arguments: list[str]
) -> None:
    """Bring up a device that is signed in to *target*, without a new registration key.

    Without options, ``rvs-net up`` gets none either: only then does it keep
    every setting of the device instead of asking for those that differ from
    the defaults.
    """
    network = f"private network {label(target)}"
    if not arguments and sign_in.connected:
        output.note(
            f"This device is connected to {network} already. "
            "Pass --force-reauth to register it again."
        )
        return
    output.note(
        f"This device is signed in to {network} already; bringing it up "
        "without a new registration key. Pass --force-reauth to register it again."
    )
    if arguments and not client_program.passes_a_login_server(arguments):
        # The server it is signed in to, as it holds it: rvs-net up keeps it unchanged.
        arguments = [f"--login-server={sign_in.control_url}", *arguments]
    client_program.run(program, ["up", *arguments])


def _signed_in_to(
    net: Context,
    program: str,
    target: dict[str, Any],
    sign_in: client_program.SignIn,
    arguments: list[str],
) -> bool:
    """Whether *sign_in* is to the network *target* on the control server ``up`` would use.

    That server is the one the arguments name, else the one the Ravenstash API
    names (``GET /v0/net/meta``). When either side is unknown, the answer is no.
    """
    if not _in_network(target, sign_in):
        return False
    if client_program.passes_a_login_server(arguments):
        given = client_program.given_login_server(arguments)
        wanted = None if given is None else client_program.server_url(program, given)
    else:
        wanted = _control_server(net)
    return wanted is not None and client_program.same_control_server(wanted, sign_in.control_url)


def _in_network(network: dict[str, Any], sign_in: client_program.SignIn) -> bool:
    """Whether *sign_in* is to *network*: the network's DNS domain is the one it reports."""
    return client_program.dns_domain(network.get("dns_domain")) == sign_in.domain


def _in_another_network(network: dict[str, Any], sign_in: client_program.SignIn) -> bool:
    """Whether *sign_in* is to a network other than *network*; ``False`` when it cannot tell."""
    domain = client_program.dns_domain(network.get("dns_domain"))
    return domain is not None and domain != sign_in.domain


def _control_server(net: Context) -> str | None:
    """The control server devices sign in to, or ``None`` when the service does not say."""
    try:
        answer = net.client.get(net_path("meta")).json()
    except ApiError, ValueError:
        return None
    if not isinstance(answer, dict):
        return None
    try:
        return client_program.control_url(answer)
    except ValueError:
        return None


def revoke_minted_key(net: Context, network_ref: str, minted: dict[str, Any]) -> None:
    """Revoke a minted key that did not join this device; on failure, only say so.

    Best effort: the error that made ``rvs net up`` fail is what the command
    reports, and an unused minted key expires on its own within minutes.
    """
    key = minted.get("key")
    ref = key.get("ref") if isinstance(key, dict) else None
    if not isinstance(ref, str) or KEY_REF_RE.match(ref) is None:
        output.warn("The one-use registration key could not be revoked; it expires on its own.")
        return
    try:
        net.client.delete(
            network_path(network_ref, "registration-keys", ref), timeout=_REVOKE_TIMEOUT_SECONDS
        )
    except Exception, KeyboardInterrupt:
        output.warn(
            f"The one-use registration key {ref} could not be revoked; it expires on its own."
        )


def _forwarder(command: str, summary: str) -> Callable[..., None]:
    @net_command
    def forward(ctx: typer.Context) -> None:
        client_program.run(client_program.client_program(), [command, *forwarded(ctx)])

    forward.__name__ = f"net_{command}"
    forward.__doc__ = f"{summary}\n\nRuns `rvs-net {command}` with the same arguments."
    return forward


_FORWARDED_COMMANDS = (
    ("down", "Disconnect this device from its private network; it stays registered."),
    ("status", "Show this device's private network connection and its peers."),
    ("ping", "Ping a peer by name or address, over the private network."),
    ("netcheck", "Check this device's network conditions for Private Networks."),
    ("ip", "Show this device's private network addresses, or a peer's."),
    ("logout", "Sign this device out of its private network and remove its key."),
)

for _command, _summary in _FORWARDED_COMMANDS:
    app.command(
        _command,
        cls=ForwardCommand,
        context_settings={"help_option_names": []},
        add_help_option=False,
    )(_forwarder(_command, _summary))

app.add_typer(device.app, name="device")
app.add_typer(key.app, name="key")
app.add_typer(policy.app, name="policy")
app.add_typer(dns.app, name="dns")
app.add_typer(route.app, name="route")


def command_names() -> list[str]:
    """Every command of `rvs net`, for tests and documentation checks."""
    return [
        *(name for name, _ in network.COMMANDS),
        "install",
        "up",
        *(name for name, _ in _FORWARDED_COMMANDS),
        "device",
        "key",
        "policy",
        "dns",
        "route",
    ]


__all__ = ["app", "command_names", "forwarded", "split_up_arguments"]
