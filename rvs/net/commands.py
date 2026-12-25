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
networks, and an account without one gets its first. A device is connected to
one network at a time and keeps its sign-in to each: ``up`` for another network
switches to the sign-in the device has there, else runs ``rvs-net login`` with
a new key instead of ``rvs-net up``.
``down``, ``switch``, ``status``, ``ping``, ``netcheck``, ``ip``, and ``logout`` run the
``rvs-net`` command of the same name with every argument unchanged, ``--help``
included. The network commands and ``device``, ``key``, ``policy``, ``dns``, and
``route`` call the Ravenstash API (``dns status`` runs ``rvs-net dns status``).
"""

import functools
from typing import TYPE_CHECKING, Any

import typer
from typer.core import TyperCommand

from .. import output
from ..api import net_path
from ..client import ApiError
from ..code.cli import CodeTyper
from ..identity import COMMAND
from ..subprocesses import SignalExit
from . import client_program, device, dns, install, key, policy, route
from . import network as network_commands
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
for _name, _function in network_commands.COMMANDS:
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
    `rvs-net up` with it; the device belongs to you. The first device of an
    account creates its network. A device that `rvs-net status` shows signed in
    already, with a key that has not expired, comes up without a new one, and
    without options its settings stay as they are.

    A device is connected to one network at a time and keeps its sign-in to
    each. Without --network, --account, or --profile, it stays in the network it
    is in. For another one, it switches to the sign-in it has there, else signs
    in with a new key (`rvs-net login`). `rvs-net switch` takes it back.

    --force-reauth, which also goes to `rvs-net up`, and --ephemeral always mint
    a key. Every other option goes to `rvs-net up` unchanged, such as
    --hostname NAME, --shields-up, or --accept-routes.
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
    sign_in = client_program.current_sign_in(program)
    new_key = ephemeral or client_program.forces_reauth(arguments)
    chosen = (network, account, profile, client_program.given_login_server(arguments))
    if sign_in is not None and not new_key and all(choice is None for choice in chosen):
        _bring_up(program, sign_in.domain, sign_in, arguments, others=True)
        return
    net = context(profile, account)
    # The network's DNS domain tells whether the device is signed in to it; without
    # --network, the network it is signed in to is the default among several.
    target = resolve_network(
        net,
        network,
        fetch=sign_in is not None,
        prefer=None if sign_in is None else lambda item: _in_network(item, sign_in),
        first=lambda: network_commands.first_network(net),
    )
    if sign_in is not None and _in_another_network(target, sign_in):
        _move(net, program, target, sign_in, arguments, new_key=new_key, ephemeral=ephemeral)
        return
    if (
        sign_in is not None
        and not new_key
        and _signed_in_to(net, program, target, sign_in, arguments)
    ):
        _bring_up(program, label(target), sign_in, arguments)
        return
    output.note(f"Joining private network {label(target)} with a one-use registration key.")
    _join(net, program, target, arguments, client_program.run_up, ephemeral=ephemeral)


def _bring_up(
    program: str,
    network: str,
    sign_in: client_program.SignIn,
    arguments: list[str],
    *,
    others: bool = False,
) -> None:
    """Bring up a device that is signed in to *network*, without a new registration key.

    Without options, ``rvs-net up`` gets none either: only then does it keep
    every setting of the device instead of asking for those that differ from
    the defaults. With *others*, the note says how to reach another network.
    """
    advice = "Pass --force-reauth to register it again"
    advice += ", or --network or --account for another network." if others else "."
    if not arguments and sign_in.connected:
        output.note(f"This device is connected to private network {network} already. {advice}")
        return
    output.note(
        f"This device is signed in to private network {network} already; bringing it up "
        f"without a new registration key. {advice}"
    )
    if arguments and not client_program.passes_a_login_server(arguments):
        # The server it is signed in to, as it holds it: rvs-net up keeps it unchanged.
        arguments = [f"--login-server={sign_in.control_url}", *arguments]
    client_program.run(program, ["up", *arguments])


def _join(
    net: Context,
    program: str,
    target: dict[str, Any],
    arguments: list[str],
    run: Callable[..., None],
    *,
    ephemeral: bool = False,
) -> None:
    """Mint a key for *target* and *run* the client with it; revoke the key when that fails."""
    minted = create_registration_key(net, target["ref"], {"ephemeral": ephemeral}, mint=True)
    try:
        secret = minted.get("secret")
        if not isinstance(secret, str) or not secret:
            raise ValueError("the minted registration key has no secret")
        login_server = None
        if not client_program.passes_a_login_server(arguments):
            login_server = client_program.control_url(minted)
        run(program, secret, arguments, login_server=login_server)
    except BaseException as exc:
        # rvs-net up failed, was interrupted, or never ran: the key must not stay usable.
        revoke_minted_key(net, target["ref"], minted)
        if (
            run is client_program.run_up
            and isinstance(exc, SystemExit)
            and not isinstance(exc, SignalExit)
        ):
            # rvs-net may have refused the settings this device has unless they are
            # repeated, with a command that names the key file.
            output.note(
                f"If {client_program.CLIENT_PROGRAM} showed a command to run, its registration key "
                f"is gone: run `{COMMAND} net up` again, with the options that command lists, "
                "such as --accept-routes."
            )
        raise


def _move(
    net: Context,
    program: str,
    target: dict[str, Any],
    sign_in: client_program.SignIn,
    arguments: list[str],
    *,
    new_key: bool,
    ephemeral: bool,
) -> None:
    """Take this device from the network of *sign_in* to *target*.

    ``rvs-net up`` would keep the sign-in the device uses, so the device first
    switches to the one it has in *target*; without one, or for a new key,
    ``rvs-net login`` adds it.
    """
    saved = client_program.saved_sign_ins(program)
    output.note(f"This device leaves the private network {sign_in.domain} for {label(target)}.")
    there = [
        item
        for item in saved
        if not new_key and _signed_in_to(net, program, target, item.as_sign_in(), arguments)
    ]
    if not there:
        here = [
            item
            for item in saved
            if item.domain == sign_in.domain
            and client_program.same_control_server(item.control_url, sign_in.control_url)
        ]
        login = functools.partial(
            client_program.run_login, back_to=here[0] if len(here) == 1 else None
        )
        login_arguments = client_program.login_arguments(arguments)
        _join(net, program, target, login_arguments, login, ephemeral=ephemeral)
        return
    now = client_program.switch_to(program, there[0])
    if now is None:
        # Its key there expired, or it was signed out.
        _join(net, program, target, arguments, client_program.run_up)
        return
    if now.connected and not arguments:
        output.note(f"This device is connected to private network {label(target)}.")
        return
    _bring_up(program, label(target), now, arguments)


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
    ("switch", "Switch this device to another network it joined; --list shows them."),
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
        *(name for name, _ in network_commands.COMMANDS),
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
