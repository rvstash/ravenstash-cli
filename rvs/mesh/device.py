"""`rvs mesh device`: list, show, rename, approve, expire, and remove devices.

Mesh Admins see and manage every device of a network; other people see and
manage their own. Approving a device needs a Mesh Admin.
"""

from typing import Any

import typer

from .. import output
from ..code.cli import CodeTyper, confirm, yes_option
from ..identity import COMMAND
from . import render
from .context import (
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
from .errors import mesh_command


app = CodeTyper(name="device", help="Manage the devices of a Mesh network.")


def device_argument() -> Any:
    return typer.Argument(
        ..., metavar="DEVICE", help="The device's name, md_... ID, or Mesh IPv4 or IPv6 address."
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
    mesh = context(profile, account)
    network_ref = resolve_network(mesh, network, fetch=False)["ref"]
    return mesh, network_ref, resolve_device(mesh, network_ref, device, fetch=fetch)


def _done(device: dict[str, Any], message: str, *, as_json: bool) -> None:
    if as_json:
        render.print_json(device)
        return
    output.success(message)


@app.command("list")
@mesh_command
def device_list(
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """List a network's devices: every one for Mesh Admins, your own otherwise."""
    as_json = render.use_json(json_output)
    mesh = context(profile, account)
    devices = list_devices(mesh, resolve_network(mesh, network, fetch=False)["ref"])
    if as_json:
        render.print_json(devices)
        return
    if not devices:
        output.note(f"No devices. Join this one with `{COMMAND} mesh up`.")
        return
    render.device_table(devices)


@app.command("get")
@mesh_command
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


@app.command("rename")
@mesh_command
def device_rename(
    device: str = device_argument(),
    new_name: str = typer.Argument(
        ...,
        metavar="NEW-NAME",
        help="Lowercase letters, digits, and hyphens; unique in the network.",
    ),
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Rename a device; its name in the network changes for every peer."""
    as_json = render.use_json(json_output)
    mesh, network_ref, found = _target(network, device, account, profile)
    changed = write(
        mesh, "PATCH", network_path(network_ref, "devices", found["ref"]), {"given_name": new_name}
    )
    _done(
        changed,
        f"Renamed device {found.get('given_name')} to {changed.get('given_name')} "
        f"({changed.get('ref')}).",
        as_json=as_json,
    )


@app.command("approve")
@mesh_command
def device_approve(
    device: str = device_argument(),
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Approve a device that waits for a Mesh Admin, so it can connect."""
    as_json = render.use_json(json_output)
    # The answer names the device: an md_... ID needs no read first.
    mesh, network_ref, found = _target(network, device, account, profile, fetch=False)
    approved = write(mesh, "POST", network_path(network_ref, "devices", found["ref"], "approve"))
    _done(approved, f"Approved device {label(approved)}.", as_json=as_json)


@app.command("expire")
@mesh_command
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
    mesh, network_ref, found = _target(network, device, account, profile, fetch=not yes)
    confirm(
        f"Expire the key of device {label(found)}? It disconnects until it signs in again.",
        yes=yes,
        what="Expiring a device key",
    )
    expired = write(mesh, "POST", network_path(network_ref, "devices", found["ref"], "expire"))
    _done(expired, f"Expired the key of device {label(expired)}.", as_json=as_json)


@app.command("remove")
@mesh_command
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
    mesh, network_ref, found = _target(network, device, account, profile)
    confirm(f"Remove device {label(found)}?", yes=yes, what="Removing a device")
    mesh.client.delete(network_path(network_ref, "devices", found["ref"]))
    _done(found, f"Removed device {label(found)}.", as_json=as_json)
