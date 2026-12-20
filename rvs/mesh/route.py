"""`rvs mesh route`: a Mesh network's subnet routes and exit nodes.

A device offers the networks behind it as subnet routes (``rvs-mesh set
--advertise-routes=10.1.0.0/24``) and offers to send other devices' internet
traffic as an exit node (``--advertise-exit-node``). A route carries traffic
only while its device advertises it and it is approved, by a Mesh Admin or by
the policy's ``autoApprovers``; the access policy decides who may use it. When
several devices advertise one route, one serves it and the others stand by.

``list`` shows the routes and exit nodes of the devices you see: every device
for Mesh Admins, your own otherwise. ``approve`` and ``revoke`` change one
device's approvals (Mesh Admins). An approval may come before the device
advertises the route. Revoking an advertised route keeps the policy from
approving it again until the device stops advertising it.
"""

import ipaddress
from typing import Any

import typer

from .. import output
from ..code.cli import CodeTyper
from ..identity import COMMAND
from . import render
from .context import (
    account_option,
    context,
    json_option,
    label,
    list_all,
    network_option,
    network_path,
    profile_option,
    resolve_device,
    resolve_network,
    write,
)
from .errors import UsageError, mesh_command


app = CodeTyper(
    name="route", help="Approve and revoke a Mesh network's subnet routes and exit nodes."
)

EXIT_NODE = "the exit node"
EXIT_NODE_HINT = "--exit-node stands for both exit routes, 0.0.0.0/0 and ::/0."


def _device_argument() -> Any:
    return typer.Argument(
        ..., metavar="DEVICE", help="The device's name, md_... ID, or Mesh IPv4 or IPv6 address."
    )


def _routes_argument() -> Any:
    return typer.Argument(
        None,
        metavar="[ROUTE]...",
        help="Subnet routes as CIDR prefixes, such as 10.1.0.0/24 or fd00:1::/64.",
        show_default=False,
    )


def _exit_node_option(verb: str) -> Any:
    return typer.Option(
        False, "--exit-node", help=f"{verb} the device as an exit node (0.0.0.0/0 and ::/0)."
    )


def parse_route(value: str) -> str:
    """A subnet route as its canonical CIDR prefix; a usage error for anything else."""
    text = value.strip()
    try:
        # A route has a prefix length and no IPv6 zone.
        prefix = (
            ipaddress.ip_network(text, strict=False) if "/" in text and "%" not in text else None
        )
    except ValueError:
        prefix = None
    if prefix is None:
        hint = "For example: 10.1.0.0/24"
        if "%" not in text:
            try:
                address = ipaddress.ip_address(text)
            except ValueError:
                pass
            else:
                hint = f"For this one address, pass {address}/{address.max_prefixlen}."
        raise UsageError(f"ROUTE takes a CIDR prefix, not {value!r}.", hint=hint)
    if prefix.prefixlen == 0:
        raise UsageError(f"{text} is an exit route; pass --exit-node instead.", hint=EXIT_NODE_HINT)
    try:
        ipaddress.ip_network(text, strict=True)
    except ValueError:
        raise UsageError(
            f"{text} is not a network prefix: its host bits are set.", hint=f"Pass {prefix}."
        ) from None
    return str(prefix)


def _listing(parts: list[str], conjunction: str = "and") -> str:
    """``a``, ``a and b``, or ``a, b, and c``."""
    if len(parts) <= 2:
        return f" {conjunction} ".join(parts)
    return f"{', '.join(parts[:-1])}, {conjunction} {parts[-1]}"


def _notes(device: dict[str, Any], prefixes: list[str], exit_node: bool, *, approve: bool) -> None:
    """Say which of the changed routes carry no traffic yet, or stay blocked for the policy."""
    routes = {item.get("prefix"): item for item in device.get("routes") or []}
    changed = [routes.get(prefix) or {} for prefix in prefixes]
    if exit_node:
        changed.append(device.get("exit_node") or {})
    names = [*prefixes, *([EXIT_NODE] if exit_node else [])]
    name = device.get("given_name") or device.get("ref")
    if approve:
        waiting = [
            what
            for what, item in zip(names, changed, strict=True)
            if item.get("approved") and not item.get("advertised")
        ]
        if waiting:
            output.note(
                f"{name} does not advertise {_listing(waiting, 'or')} yet; an approved route "
                "carries traffic once the device advertises it."
            )
        return
    blocked = [
        what
        for what, item in zip(names, changed, strict=True)
        if item.get("advertised") and item.get("auto_approval_blocked")
    ]
    if blocked:
        them = "it" if len(blocked) == 1 else "them"
        output.note(
            f"{name} still advertises {_listing(blocked)}: the policy's autoApprovers do not "
            f"approve {them} again until the device stops advertising {them}."
        )


def _change(
    device: str,
    routes: list[str] | None,
    exit_node: bool,
    network: str | None,
    account: str | None,
    profile: str | None,
    json_output: bool,
    *,
    approve: bool,
) -> None:
    verb = "approve" if approve else "revoke"
    prefixes = list(dict.fromkeys(parse_route(item) for item in routes or []))
    if not prefixes and not exit_node:
        raise UsageError(
            f"Nothing to {verb}: pass a ROUTE, --exit-node, or both.",
            hint=f"For example: {COMMAND} mesh route {verb} {device} 10.1.0.0/24",
        )
    as_json = render.use_json(json_output)
    mesh = context(profile, account)
    network_ref = resolve_network(mesh, network, fetch=False)["ref"]
    found = resolve_device(mesh, network_ref, device)
    changed = write(
        mesh,
        "POST",
        network_path(network_ref, "devices", found["ref"], "routes", verb),
        {"routes": prefixes, "exit_node": exit_node},
    )
    if as_json:
        render.print_json(changed)
        return
    what = _listing([*prefixes, *([EXIT_NODE] if exit_node else [])])
    output.success(f"{'Approved' if approve else 'Revoked'} {what} on device {label(changed)}.")
    _notes(changed, prefixes, exit_node, approve=approve)
    render.device_route_table(changed)


@app.command("list")
@mesh_command
def route_list(
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """List a network's subnet routes and exit nodes: every device's for Mesh Admins."""
    as_json = render.use_json(json_output)
    mesh = context(profile, account)
    network_ref = resolve_network(mesh, network, fetch=False)["ref"]
    items = list_all(mesh, network_path(network_ref, "routes"))
    if as_json:
        render.print_json(items)
        return
    exit_nodes = [item for item in items if item.get("kind") == "exit_node"]
    routes = [item for item in items if item.get("kind") == "subnet_route"]
    if not routes and not exit_nodes:
        output.note(
            "No subnet routes or exit nodes. A device advertises them with "
            "`rvs-mesh set --advertise-routes=CIDR[,CIDR]` or `--advertise-exit-node`."
        )
        return
    if routes:
        render.route_table(routes)
    if exit_nodes:
        render.exit_node_table(exit_nodes)


@app.command("approve")
@mesh_command
def route_approve(
    device: str = _device_argument(),
    routes: list[str] | None = _routes_argument(),
    exit_node: bool = _exit_node_option("Approve"),
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Approve a device's subnet routes or exit node (Mesh Admins).

    A route carries traffic while the device advertises it and it is approved;
    you may approve it before the device advertises it.
    """
    _change(device, routes, exit_node, network, account, profile, json_output, approve=True)


@app.command("revoke")
@mesh_command
def route_revoke(
    device: str = _device_argument(),
    routes: list[str] | None = _routes_argument(),
    exit_node: bool = _exit_node_option("Revoke"),
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Revoke a device's subnet routes or exit node (Mesh Admins).

    While the device still advertises a revoked route, the policy's
    autoApprovers do not approve it again.
    """
    _change(device, routes, exit_node, network, account, profile, json_output, approve=False)


__all__ = ["app", "parse_route"]
