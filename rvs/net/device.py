"""`rvs net device`: list, show, rename, set, approve, expire, and remove devices.

Network Admins see and manage every device of a network; other people see and
manage their own. Approving a device needs a Network Admin.
"""

from typing import Any

import typer

from .. import output
from ..code.cli import CodeTyper, confirm, yes_option
from ..identity import COMMAND
from . import render
from .context import (
    Context,
    account_option,
    context,
    json_option,
    label,
    list_devices,
    network_option,
    network_path,
    profile_option,
    resolve_device,
    resolve_network,
    write,
)
from .dns import require_feature, require_https_certificates
from .errors import UsageError, net_command


# The feature of Private Networks (``GET /v0/net/meta``) behind --subdomains.
DEVICE_SUBDOMAINS = "device_subdomains"

app = CodeTyper(name="device", help="Manage the devices of a private network.")


def device_argument() -> Any:
    return typer.Argument(
        ...,
        metavar="DEVICE",
        help="The device's name, nd_... ID, or IPv4 or IPv6 address in the network.",
    )


def _target(
    network: str | None,
    device: str,
    account: str | None,
    profile: str | None,
    *,
    fetch: bool = True,
) -> tuple[Any, str, dict[str, Any]]:
    """The context, network, and device of a command; ``fetch=False`` as for resolve_device."""
    net = context(profile, account)
    network_ref = resolve_network(net, network, fetch=False)["ref"]
    return net, network_ref, resolve_device(net, network_ref, device, fetch=fetch)


def _done(device: dict[str, Any], message: str, *, as_json: bool) -> None:
    if as_json:
        render.print_json(device)
        return
    output.success(message)


@app.command("list")
@net_command
def device_list(
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """List a network's devices: every one for Network Admins, your own otherwise."""
    as_json = render.use_json(json_output)
    net = context(profile, account)
    devices = list_devices(net, resolve_network(net, network, fetch=False)["ref"])
    if as_json:
        render.print_json(devices)
        return
    if not devices:
        output.note(f"No devices. Join this one with `{COMMAND} net up`.")
        return
    render.device_table(devices)


@app.command("get")
@net_command
def device_get(
    device: str = device_argument(),
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Show a device: its owner, addresses, status, and key expiry."""
    as_json = render.use_json(json_output)
    _, _, found = _target(network, device, account, profile)
    if as_json:
        render.print_json(found)
        return
    render.device_view(found)


def _change_https_name(
    net: Context,
    network_ref: str,
    found: dict[str, Any],
    new_name: str,
    *,
    yes: bool,
    as_json: bool,
) -> None:
    """Say what another name in a device's certificates does, ask, and change it."""
    require_https_certificates(net)
    if new_name != found.get("https_name"):
        output.note(
            "What the device serves over HTTPS stops, until you run "
            f"`{COMMAND} net serve` on it again. The new name becomes public with its first "
            "certificate, for good."
        )
        if new_name == found.get("given_name"):
            output.note("It is also the device's own name.")
        confirm(f"Change the HTTPS name of {label(found)}?", yes=yes, what="Changing an HTTPS name")
    changed = write(
        net, "PATCH", network_path(network_ref, "devices", found["ref"]), {"https_name": new_name}
    )
    _done(
        changed,
        f"The HTTPS name of {changed.get('given_name')} is {changed.get('https_dns_name')} "
        f"({changed.get('ref')}).",
        as_json=as_json,
    )


@app.command("rename")
@net_command
def device_rename(
    device: str = device_argument(),
    new_name: str = typer.Argument(
        ...,
        metavar="NEW-NAME",
        help="Lowercase letters, digits, and hyphens; unique in the network.",
    ),
    https: bool = typer.Option(
        False,
        "--https",
        help="Change the device's HTTPS name instead, the public name in its certificates.",
    ),
    yes: bool = yes_option("Skip the question of --https."),
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Rename a device; its name in the network changes for every peer.

    With --https, change its second name, the one its HTTPS certificates are for.
    """
    as_json = render.use_json(json_output)
    net, network_ref, found = _target(network, device, account, profile)
    if https:
        _change_https_name(net, network_ref, found, new_name, yes=yes, as_json=as_json)
        return
    changed = write(
        net, "PATCH", network_path(network_ref, "devices", found["ref"]), {"given_name": new_name}
    )
    _done(
        changed,
        f"Renamed device {found.get('given_name')} to {changed.get('given_name')} "
        f"({changed.get('ref')}).",
        as_json=as_json,
    )


@app.command("set")
@net_command
def device_set(
    device: str = device_argument(),
    subdomains: bool | None = typer.Option(
        None,
        "--subdomains/--no-subdomains",
        help="Whether every name below the device's, such as app.DEVICE, leads to it too.",
        show_default=False,
    ),
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Change a device's settings."""
    if subdomains is None:
        raise UsageError("Nothing to change: pass --subdomains or --no-subdomains.")
    as_json = render.use_json(json_output)
    net, network_ref, found = _target(network, device, account, profile, fetch=False)
    require_feature(net, DEVICE_SUBDOMAINS, "subdomains of a device")
    changed = write(
        net, "PATCH", network_path(network_ref, "devices", found["ref"]), {"subdomains": subdomains}
    )
    state = "lead" if changed.get("subdomains") else "no longer lead"
    _done(
        changed,
        f"Names below {changed.get('dns_name')} {state} to {label(changed)}.",
        as_json=as_json,
    )


@app.command("approve")
@net_command
def device_approve(
    device: str = device_argument(),
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Approve a device that waits for a Network Admin, so it can connect."""
    as_json = render.use_json(json_output)
    # The answer names the device: an nd_... ID needs no read first.
    net, network_ref, found = _target(network, device, account, profile, fetch=False)
    approved = write(net, "POST", network_path(network_ref, "devices", found["ref"], "approve"))
    _done(approved, f"Approved device {label(approved)}.", as_json=as_json)


@app.command("expire")
@net_command
def device_expire(
    device: str = device_argument(),
    network: str | None = network_option(),
    yes: bool = yes_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Expire a device's key now: it disconnects until it signs in again."""
    as_json = render.use_json(json_output)
    # Only the question names the device as it was; the answer names it afterwards.
    net, network_ref, found = _target(network, device, account, profile, fetch=not yes)
    confirm(
        f"Expire the key of device {label(found)}? It disconnects until it signs in again.",
        yes=yes,
        what="Expiring a device key",
    )
    expired = write(net, "POST", network_path(network_ref, "devices", found["ref"], "expire"))
    _done(expired, f"Expired the key of device {label(expired)}.", as_json=as_json)


@app.command("remove")
@net_command
def device_remove(
    device: str = device_argument(),
    network: str | None = network_option(),
    yes: bool = yes_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Remove a device from the network; it must register again to come back."""
    as_json = render.use_json(json_output)
    net, network_ref, found = _target(network, device, account, profile)
    confirm(f"Remove device {label(found)}?", yes=yes, what="Removing a device")
    net.client.delete(network_path(network_ref, "devices", found["ref"]))
    _done(found, f"Removed device {label(found)}.", as_json=as_json)
