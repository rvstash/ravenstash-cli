"""`rvs net create|list|get|set|delete`: manage private networks.

These commands create, list, show, change, and delete networks. They sit at the
top of `rvs net`, in no group of their own (:data:`COMMANDS`). Creating,
changing, and deleting one is for its Network Admins, who include the account's
admins; reading one needs a role in it.

A network belongs to an account, and almost every account has one:
``rvs net up`` creates it with the account's first device (:func:`first_network`).
"""

from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..code.cli import confirm_typed_name, interactive, yes_option
from ..identity import COMMAND
from . import render
from .context import (
    Context,
    account_not_found,
    account_option,
    context,
    json_option,
    list_networks,
    network_path,
    networks_path,
    profile_option,
    resolve_network,
    write,
)
from .errors import ADMIN_REQUIRED, NAME_CONFLICT, NOT_FOUND, CodeError, UsageError, net_command


# The name of an account's first network, which only accounts with several ever see.
FIRST_NETWORK_NAME = "main"
MEMBER_ROLES = ("none", "user", "admin")
NETWORK_ARGUMENT_HELP = "The network's name or nw_... ID. Default: the account's only network."


def _network_argument() -> Any:
    return typer.Argument(None, metavar="[NETWORK]", help=NETWORK_ARGUMENT_HELP, show_default=False)


def _device_approval_option() -> Any:
    return typer.Option(
        None,
        "--device-approval/--no-device-approval",
        help="Whether a Network Admin must approve each new device.",
        show_default=False,
    )


def _key_expiry_option() -> Any:
    return typer.Option(
        None,
        "--key-expiry-days",
        min=1,
        max=365,
        metavar="DAYS",
        help="Days until a device's key expires and it must sign in again.",
    )


def _ipv4_pool_option() -> Any:
    return typer.Option(
        None,
        "--ipv4-pool",
        metavar="CIDR",
        help="IPv4 range devices get addresses from, inside 100.64.0.0/10; repeat for several.",
    )


def _member_role_option() -> Any:
    return typer.Option(
        None,
        "--member-role",
        metavar="ROLE",
        help=(
            "Role of every member of the organization in the network: user, admin, or none "
            "for organization admins and Teams with a role only."
        ),
    )


def _settings(
    device_approval: bool | None,
    key_expiry_days: int | None,
    ipv4_pool: list[str] | None,
    member_role: str | None,
) -> dict[str, Any]:
    """The body fields of a create or change: ``settings`` holds only the settings given,
    in the shape the network answers; the IPv4 pool stays beside it."""
    body: dict[str, Any] = {}
    settings: dict[str, Any] = {}
    if device_approval is not None:
        settings["device_approval"] = device_approval
    if key_expiry_days is not None:
        settings["key_expiry_days"] = key_expiry_days
    if member_role is not None:
        role = member_role.strip().casefold()
        if role not in MEMBER_ROLES:
            raise UsageError(
                f'Invalid value "{member_role}" for --member-role: use {", ".join(MEMBER_ROLES)}.'
            )
        settings["member_role"] = role
    if settings:
        body["settings"] = settings
    if ipv4_pool:
        body["ipv4_pool"] = ipv4_pool
    return body


def create_network(net: Context, payload: dict[str, Any]) -> dict[str, Any]:
    """Create a network in the acting account and return it."""
    params = {"account_ref": net.account_ref} if net.account_ref else None
    try:
        return write(net, "POST", networks_path(), payload, params=params)
    except ApiError as exc:
        if exc.status_code != 404 or not net.account_ref:
            raise
        raise account_not_found(exc, net.account_ref) from None


def first_network(net: Context) -> dict[str, Any]:
    """The account's first network, created as this device joins it.

    An organization's network is for every member, so its admin confirms it in a
    terminal; without one, they run ``rvs net create``.
    """
    from ..account.commands import ensure_active_account

    _, account = ensure_active_account(net.profile_name, net.account_ref)
    if account.account_type != "personal":
        name = f"org:{account.account_handle}" if account.account_handle else "The organization"
        if not interactive():
            raise CodeError(
                f"{name} has no private network you can join.",
                code=NOT_FOUND,
                hint=(
                    f"One of its admins turns it on for every member with `{COMMAND} net create`. "
                    "For another account, pass --account."
                ),
            )
        output.note(f"{name} has no private network you can join.")
        if not typer.confirm("Turn on Private Networks for every member?", err=True):
            raise typer.Exit(1)
    try:
        created = create_network(net, {"name": FIRST_NETWORK_NAME})
    except ApiError as exc:
        if exc.code == NAME_CONFLICT:
            # Another device of the account was first.
            return resolve_network(net, None)
        if exc.code != ADMIN_REQUIRED:
            raise
        raise CodeError(
            "This account has no private network you can join, and only its admins can create it.",
            code=ADMIN_REQUIRED,
            hint=f"Ask one of them to run `{COMMAND} net create`, or pass --account for another account.",
            http_status=exc.status_code,
        ) from None
    output.success("Turned on Private Networks for the account.")
    return created


@net_command
def network_list(
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """List the private networks of the account that you have a role in."""
    as_json = render.use_json(json_output)
    networks = list_networks(context(profile, account))
    if as_json:
        render.print_json(networks)
        return
    if not networks:
        output.note(f"No private networks. `{COMMAND} net up` creates one with your first device.")
        return
    render.network_table(networks)


@net_command
def network_get(
    network: str | None = _network_argument(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Show a private network: its settings, addresses, and your role."""
    as_json = render.use_json(json_output)
    net = context(profile, account)
    # A listed network is the whole network, as a read of it answers.
    found = resolve_network(net, network)
    if as_json:
        render.print_json(found)
        return
    render.network_view(found)


@net_command
def network_create(
    name: str = typer.Argument(
        FIRST_NETWORK_NAME,
        metavar="[NAME]",
        help="Lowercase letters, digits, and single hyphens, starting with a letter.",
    ),
    device_approval: bool | None = _device_approval_option(),
    key_expiry_days: int | None = _key_expiry_option(),
    member_role: str | None = _member_role_option(),
    ipv4_pool: list[str] | None = _ipv4_pool_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Create a private network in the account.

    One network is enough for most accounts. Another keeps devices apart, such
    as production and a lab: a device is connected to one at a time. In an
    organization, every member can connect devices to it, unless --member-role
    says otherwise. Device approval is on by default for organizations and off
    for personal accounts. Without --key-expiry-days, device keys last
    Ravenstash's default.
    """
    payload = {"name": name, **_settings(device_approval, key_expiry_days, ipv4_pool, member_role)}
    as_json = render.use_json(json_output)
    net = context(profile, account)
    created = create_network(net, payload)
    if as_json:
        render.print_json(created)
        return
    output.success(f"Created private network {created.get('name')} ({created.get('ref')}).")
    render.network_view(created)
    output.note(f"Join this device with `{COMMAND} net up`.")


@net_command
def network_set(
    network: str | None = _network_argument(),
    new_name: str | None = typer.Option(None, "--name", metavar="NAME", help="New name."),
    device_approval: bool | None = _device_approval_option(),
    key_expiry_days: int | None = _key_expiry_option(),
    member_role: str | None = _member_role_option(),
    ipv4_pool: list[str] | None = _ipv4_pool_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Change a private network's name or settings."""
    payload = _settings(device_approval, key_expiry_days, ipv4_pool, member_role)
    if new_name is not None:
        payload["name"] = new_name
    if not payload:
        raise UsageError(
            "Nothing to change: pass --name, --device-approval or --no-device-approval, "
            "--key-expiry-days, --member-role, or --ipv4-pool."
        )
    as_json = render.use_json(json_output)
    net = context(profile, account)
    target = resolve_network(net, network, fetch=False)
    changed = write(net, "PATCH", network_path(target["ref"]), payload)
    if as_json:
        render.print_json(changed)
        return
    output.success(f"Changed private network {changed.get('name')} ({changed.get('ref')}).")
    render.network_view(changed)


@net_command
def network_delete(
    network: str = typer.Argument(..., metavar="NETWORK", help="The network's name or nw_... ID."),
    yes: bool = yes_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Delete a private network with its devices and registration keys.

    Its devices lose their connections at once. In a terminal, type the
    network's name to confirm; without one, pass --yes.
    """
    as_json = render.use_json(json_output)
    net = context(profile, account)
    found = resolve_network(net, network)
    name = str(found.get("name") or found["ref"])
    if not yes and not as_json:
        output.warn(
            f"Deleting {name} removes its {found.get('device_count', 0)} devices and its "
            "registration keys."
        )
    confirm_typed_name(name, action="delete private network", yes=yes)
    net.client.delete(network_path(found["ref"]))
    if as_json:
        render.print_json(found)
        return
    output.success(f"Deleted private network {name} ({found['ref']}).")


# The network commands, in the order `rvs net --help` lists them; `rvs net`
# registers them at its top level.
COMMANDS = (
    ("create", network_create),
    ("list", network_list),
    ("get", network_get),
    ("set", network_set),
    ("delete", network_delete),
)
