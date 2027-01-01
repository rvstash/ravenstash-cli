"""`rvs net up`: join this device to a private network, or bring it up again.

It reads which network the device is in (:mod:`.sign_in`) and stays there unless
``--network``, ``--account``, or ``--profile`` leads to another one. A device
that comes up without a new key gets none. Otherwise ``up`` mints a one-use
registration key, runs ``rvs-net up`` with it, and revokes the key when that
fails or is interrupted. For another network, the device switches to the sign-in
it has there, or ``rvs-net login`` adds one, and it goes back when that fails.

A device joins as its owner's, or with tags (:func:`_membership`): with ``--tag``,
or with a CI job's, a pod's, or a token's own right to join devices with tags. It
then belongs to its tags, needs no approval, and a workload's device is ephemeral
unless ``--keep``.
"""

from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import typer
from typer.core import TyperCommand

from .. import output
from ..api import net_path
from ..auth import control
from ..client import ApiError
from ..identity import COMMAND
from ..subprocesses import SignalExit, terminate_after_cleanup
from . import client_program, sign_in
from .client_program import FORWARDED_KEY, forwarded
from .context import (
    KEY_REF_RE,
    Context,
    account_option,
    context,
    create_registration_key,
    label,
    list_networks,
    network_option,
    network_path,
    profile_option,
    resolve_network,
)
from .errors import NOT_FOUND, CodeError, UsageError, net_command
from .key import tag
from .network import first_network
from .sign_in import SignIn, State


if TYPE_CHECKING:
    from collections.abc import Sequence


# `rvs net up`'s own options: whether each takes a value.
_UP_OPTIONS = {
    "--network": True,
    "--account": True,
    "--profile": True,
    "--tag": True,
    "--ephemeral": False,
    "--keep": False,
}
_HELP_OPTIONS = frozenset({"--help", "-h"})
# Revoking the minted key after a failure must not hold up the command for long: this
# is the limit of each of its attempts.
_REVOKE_TIMEOUT_SECONDS = 5.0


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


@dataclass(frozen=True)
class Membership:
    """What a new key makes of this device in its network."""

    # Whose it is: its tags', or with none, the person's who signs it in.
    tags: tuple[str, ...]
    # Removed soon after it goes offline.
    ephemeral: bool


@net_command
def net_up(
    ctx: typer.Context,
    network: str | None = network_option(),
    tags: list[str] | None = typer.Option(
        None,
        "--tag",
        metavar="TAG",
        help=(
            "Join with this tag (NAME or tag:NAME) instead of as your own device; repeat for "
            "several. A CI job or pod whose access has one tag joins with it unasked."
        ),
    ),
    ephemeral: bool | None = typer.Option(
        None,
        "--ephemeral/--keep",
        help=(
            "Whether the network removes this device soon after it goes offline. Default: only "
            "the device of a CI job, a pod, or a token that may only join devices. A CI job's "
            "is always removed."
        ),
    ),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Join this device to a private network, or bring it up again.

    Mints a short-lived, one-use registration key with your sign-in and runs
    `rvs-net up` with it; the device belongs to you. The first device of an
    account creates its network. A device that is signed in already, with a key
    that has not expired, comes up without a new one, and without options its
    settings stay as they are.

    A device is connected to one network at a time and keeps its sign-in to
    each. Without --network, --account, or --profile, it stays in the network it
    is in. For another one, it switches to the sign-in it has there, else signs
    in with a new key (`rvs-net login`), and goes back when that fails.
    `rvs-net switch` takes it back later.

    With --tag, the device belongs to its tags instead of to you and needs no
    approval; the network's policy says who may apply a tag. A CI job or a pod
    that signs in with its own identity joins this way, without a stored key.

    --force-reauth, which also goes to `rvs-net up`, --tag, and --ephemeral
    always make a key. Every other option goes to `rvs-net up` unchanged, such as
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
    here = sign_in.current(program)
    new_key = bool(tags) or ephemeral is True or client_program.forces_reauth(arguments)
    needs_key = new_key or here is None or here.state is State.NEEDS_KEY
    stays = network is None and account is None and profile is None
    if here is not None and stays and not needs_key and _keeps_server(program, here, arguments):
        _bring_up(program, here.name, here, arguments, others=True)
        return
    net = context(profile, account)
    source = control.credential_source()
    if here is not None and stays:
        target = _network_of(net, here)
    else:
        target = resolve_network(
            net,
            network,
            # Only the answer says what a credential that is no sign-in may join as.
            fetch=here is not None or bool(tags) or source != control.SESSION,
            prefer=None if here is None else lambda item: _in_network(item, here),
            first=_no_network_to_join if source == control.OIDC else lambda: first_network(net),
        )
    membership = _membership(target, tags, ephemeral, workload=source == control.OIDC)
    # From here on, a signal also ends in the cleanup: the key revoked, the device back.
    with terminate_after_cleanup():
        if here is not None and _in_another_network(target, here):
            _move(net, program, target, here, arguments, membership, new_key=new_key)
        elif (
            here is not None
            and not needs_key
            and _signed_in_to(net, program, target, here, arguments)
        ):
            _bring_up(program, label(target), here, arguments)
        else:
            _join(net, program, "up", target, arguments, membership)


def _no_network_to_join() -> dict[str, Any]:
    """A workload's account always has its network before the workload may join it."""
    raise CodeError(
        "This workload may not join a private network.",
        code=NOT_FOUND,
        hint=(
            "In the web app, give the workload access to enroll tagged devices in the network, "
            "with a trust rule of Read + Publish."
        ),
    )


def _membership(
    target: dict[str, Any], tags: Sequence[str] | None, ephemeral: bool | None, *, workload: bool
) -> Membership:
    """How this device joins *target*: with the tags given, or those its credential joins with.

    A credential that may only join devices with tags (role ``enroll``), and a CI
    job or pod that may, joins with its tag unasked; with several, it has to choose.
    """
    given = tuple(dict.fromkeys(tag(value) for value in tags or ()))
    offered = target.get("enroll_tags")
    offered = [str(value) for value in offered] if isinstance(offered, list) else []
    enrolls = target.get("role") == "enroll" or (workload and bool(offered))
    if enrolls and not given:
        if len(offered) != 1:
            raise UsageError(
                f"This access joins devices to private network {label(target)} with tags; "
                "choose which.",
                hint="Pass --tag TAG; repeat it for several.",
                lines=offered,
            )
        given = (offered[0],)
    return Membership(given, (enrolls or workload) if ephemeral is None else ephemeral)


def _network_of(net: Context, here: SignIn) -> dict[str, Any]:
    """The network this device is in, among those of the acting account.

    Another one is never taken instead: the device would leave its network unasked.
    """
    if here.domain is None:
        raise CodeError(
            "The Private Networks client does not know the name of the network this device is in.",
            code=NOT_FOUND,
            hint="Pass --network NETWORK to sign in to it again, or to another one.",
        )
    found = [item for item in list_networks(net) if _in_network(item, here)]
    if len(found) != 1:
        raise CodeError(
            f"This device is in the private network {here.domain}, which the account you act "
            "for does not have.",
            code=NOT_FOUND,
            hint=(
                "Pass --account with that network's account to stay in it, or --network or "
                "--account to take the device to another one."
            ),
        )
    return found[0]


def _bring_up(
    program: str, network: str, here: SignIn, arguments: list[str], *, others: bool = False
) -> None:
    """Bring up a device that is signed in to *network*, without a new registration key.

    Without options, ``rvs-net up`` gets none either: only then does it keep
    every setting of the device instead of asking for those that differ from
    the defaults. With *others*, the note says how to reach another network.
    """
    advice = "Pass --force-reauth to register it again"
    advice += ", or --network or --account for another network." if others else "."
    if here.state is State.CONNECTED and not arguments:
        output.note(f"This device is connected to private network {network} already. {advice}")
        return
    if here.state is State.UNAPPROVED:
        output.note(_waits_for_approval(network))
    else:
        output.note(
            f"This device is signed in to private network {network} already; bringing it up "
            f"without a new registration key. {advice}"
        )
    if arguments and not client_program.passes_a_login_server(arguments):
        # The server it is signed in to, as it holds it: rvs-net up keeps it unchanged.
        arguments = [f"--login-server={here.control_url}", *arguments]
    try:
        client_program.run(program, ["up", *arguments])
    except SystemExit as exc:
        if not isinstance(exc, SignalExit):
            _explain_refused_key(program)
        raise


def _explain_refused_key(program: str) -> None:
    """Say how to go on when the client still tried a key that an earlier command revoked.

    That command was interrupted before the server could answer: only then does
    the service not know yet that the key is refused.
    """
    now = None
    with suppress(CodeError):
        now = sign_in.current(program)
    if now is not None and now.state is State.NEEDS_KEY:
        output.note(f"Run `{COMMAND} net up` again: it signs this device in with a new key.")


def _waits_for_approval(network: str) -> str:
    return (
        f"This device is registered in private network {network} and connects once a Network "
        f"Admin approves it (`{COMMAND} net device approve`). Until then, you can stop this "
        "command and run it again later: the device stays registered."
    )


def _join(
    net: Context,
    program: str,
    command: str,
    target: dict[str, Any],
    arguments: list[str],
    membership: Membership,
) -> None:
    """Run ``rvs-net up`` or ``login`` with a new one-use key for *target*; revoke it on failure."""
    as_tags = f" as {', '.join(membership.tags)}" if membership.tags else ""
    output.note(
        f"Joining private network {label(target)}{as_tags} with a one-use registration key."
    )
    minted = _one_use_key(net, target["ref"], membership)
    try:
        secret = minted.get("secret")
        if not isinstance(secret, str) or not secret:
            raise ValueError("the minted registration key has no secret")
        login_server = None
        if not client_program.passes_a_login_server(arguments):
            login_server = client_program.control_url(minted)
        client_program.run_with_key(program, command, secret, arguments, login_server=login_server)
    except BaseException as exc:
        # rvs-net failed, was interrupted, or never ran: the key must not stay usable.
        revoke_minted_key(net, target["ref"], minted)
        if isinstance(exc, SystemExit) and not isinstance(exc, SignalExit):
            _explain_failure(program, command, target)
        raise


def _one_use_key(net: Context, network_ref: str, membership: Membership) -> dict[str, Any]:
    """A key bound to the person who signs in, or one for devices with tags."""
    if not membership.tags:
        return create_registration_key(
            net, network_ref, {"ephemeral": membership.ephemeral}, mint=True
        )
    created = create_registration_key(
        net,
        network_ref,
        {
            "tags": list(membership.tags),
            "ephemeral": membership.ephemeral,
            "pre_approved": True,
            "reusable": False,
            "expires_in_days": 1,
        },
    )
    key = created.get("key")
    if not membership.ephemeral and isinstance(key, dict) and key.get("ephemeral") is True:
        output.note("The device of a CI job is never kept: the network removes it after the job.")
    return created


def _explain_failure(program: str, command: str, target: dict[str, Any]) -> None:
    """Say what rvs-net cannot know: what became of the key, or that only an admin is missing."""
    now = None
    with suppress(CodeError):
        now = sign_in.current(program)
    if now is not None and now.state is State.UNAPPROVED and not _in_another_network(target, now):
        output.note(_waits_for_approval(label(target)))
    elif command == "up":
        # rvs-net may have refused the settings this device has unless they are
        # repeated, with a command that names the key file.
        output.note(
            f"If {client_program.CLIENT_PROGRAM} showed a command to run, its registration key "
            f"is gone: run `{COMMAND} net up` again, with the options that command lists, "
            "such as --accept-routes."
        )


def _move(
    net: Context,
    program: str,
    target: dict[str, Any],
    here: SignIn,
    arguments: list[str],
    membership: Membership,
    *,
    new_key: bool,
) -> None:
    """Take this device from the network of *here* to *target*, and back when that fails.

    ``rvs-net up`` would keep the sign-in the device uses, so the device first
    switches to the one it has in *target*, also for a new key: that sign-in
    keeps its settings, such as the routes it advertises. Without one,
    ``rvs-net login`` adds it.
    """
    kept = sign_in.saved(program)
    there = next(
        (item for item in kept if _signed_in_to(net, program, target, item, arguments)), None
    )
    command = "up"
    if there is None:
        command, arguments = "login", client_program.login_arguments(arguments)
    output.note(f"This device leaves the private network {here.name} for {label(target)}.")
    try:
        if there is not None:
            there = sign_in.switch_to(program, there)
        if there is None or new_key or there.state is State.NEEDS_KEY:
            _join(net, program, command, target, arguments, membership)
            return
        if there.state is State.UNAPPROVED:
            _bring_up(program, label(target), there, arguments)
            return
    except BaseException:
        output.note(f"This device goes back to the private network {here.name}.")
        sign_in.switch(program, here.ref)
        raise
    if there.state is State.CONNECTED and not arguments:
        output.note(f"This device is connected to private network {label(target)}.")
        return
    _bring_up(program, label(target), there, arguments)


def _keeps_server(program: str, here: SignIn, arguments: list[str]) -> bool:
    """Whether the control server *arguments* name, if any, is the one of *here*."""
    given = client_program.given_login_server(arguments)
    if given is None:
        return True
    wanted = sign_in.server_url(program, given)
    return wanted is not None and sign_in.same_control_server(wanted, here.control_url)


def _signed_in_to(
    net: Context, program: str, target: dict[str, Any], item: SignIn, arguments: list[str]
) -> bool:
    """Whether *item* is to the network *target* on the control server ``up`` would use.

    That server is the one the arguments name, else the one the Ravenstash API
    names (``GET /v0/net/meta``). When either side is unknown, the answer is no.
    """
    if not _in_network(target, item):
        return False
    if client_program.passes_a_login_server(arguments):
        return _keeps_server(program, item, arguments)
    wanted = _control_server(net)
    return wanted is not None and sign_in.same_control_server(wanted, item.control_url)


def _in_network(network: dict[str, Any], item: SignIn) -> bool:
    """Whether *item* is a sign-in to *network*: the network has its DNS domain."""
    return item.domain is not None and item.domain == sign_in.dns_domain(network.get("dns_domain"))


def _in_another_network(network: dict[str, Any], here: SignIn) -> bool:
    """Whether *here* is to a network other than *network*; ``False`` when it cannot tell."""
    domain = sign_in.dns_domain(network.get("dns_domain"))
    return domain is not None and domain != here.domain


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
            network_path(network_ref, "registration-keys", ref),
            timeout=_REVOKE_TIMEOUT_SECONDS,
            idempotent=True,
        )
    except Exception, KeyboardInterrupt:
        output.warn(
            f"The one-use registration key {ref} could not be revoked; it expires on its own."
        )


__all__ = ["UpCommand", "net_up", "split_up_arguments"]
