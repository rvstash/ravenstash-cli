"""`rvs net create|list|get|set|delete`: manage private networks.

These commands create, list, show, change, and delete networks. They sit at the
top of `rvs net`, in no group of their own (:data:`COMMANDS`). Creating,
changing, and deleting a network needs a Network Admin of the network's
namespace; reading one needs a role in it.
"""

from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..code.cli import confirm_typed_name, yes_option
from ..identity import COMMAND
from . import render
from .context import (
    account_not_found,
    account_option,
    context,
    json_option,
    list_networks,
    network_path,
    networks_path,
    profile_option,
    resolve_namespace,
    resolve_network,
    write,
)
from .errors import UsageError, net_command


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


def _settings(
    device_approval: bool | None, key_expiry_days: int | None, ipv4_pool: list[str] | None
) -> dict[str, Any]:
    """The body fields of a create or change: ``settings`` holds only the settings given,
    in the shape the network answers; the IPv4 pool stays beside it."""
    body: dict[str, Any] = {}
    settings: dict[str, Any] = {}
    if device_approval is not None:
        settings["device_approval"] = device_approval
    if key_expiry_days is not None:
        settings["key_expiry_days"] = key_expiry_days
    if settings:
        body["settings"] = settings
    if ipv4_pool:
        body["ipv4_pool"] = ipv4_pool
    return body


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
        output.note(f"No private networks. Create one with `{COMMAND} net create NAME`.")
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
        ...,
        metavar="NAME",
        help="Lowercase letters, digits, and single hyphens, starting with a letter.",
    ),
    namespace: str | None = typer.Option(
        None,
        "--namespace",
        metavar="NAMESPACE",
        help="Namespace (name or in_... ID) the network belongs to. Default: the account's default.",
    ),
    device_approval: bool | None = _device_approval_option(),
    key_expiry_days: int | None = _key_expiry_option(),
    ipv4_pool: list[str] | None = _ipv4_pool_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Create a private network.

    Device approval is on by default for organizations and off for personal
    accounts. Without --key-expiry-days, device keys last Ravenstash's default.
    """
    as_json = render.use_json(json_output)
    net = context(profile, account)
    target = resolve_namespace(net, namespace)
    payload: dict[str, Any] = {"name": name, "namespace_ref": target["ref"]}
    payload.update(_settings(device_approval, key_expiry_days, ipv4_pool))
    # The namespace's account acts; without one known, the server takes the
    # namespace's owner (a CLI sign-in) or the token's own account.
    account_ref = (target.get("account") or {}).get("ref") or net.account_ref
    params = {"account_ref": account_ref} if account_ref else None
    try:
        created = write(net, "POST", networks_path(), payload, params=params)
    except ApiError as exc:
        if exc.status_code != 404 or not account_ref:
            raise
        raise account_not_found(exc, account_ref) from None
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
    ipv4_pool: list[str] | None = _ipv4_pool_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Change a private network's name or settings."""
    payload = _settings(device_approval, key_expiry_days, ipv4_pool)
    if new_name is not None:
        payload["name"] = new_name
    if not payload:
        raise UsageError(
            "Nothing to change: pass --name, --device-approval or --no-device-approval, "
            "--key-expiry-days, or --ipv4-pool."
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
