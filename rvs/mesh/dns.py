"""`rvs mesh dns`: a network's Mesh DNS settings, and this device's DNS.

Mesh names devices ``DEVICE.LABEL.<Mesh domain>``, where the network's label is
two random words that a Mesh Admin may change once. ``get`` shows a network's
Mesh DNS settings and ``set`` changes them through the Ravenstash API: any Mesh
role reads them, Mesh Admins change them. ``set`` reads the settings first and
sends the version it read, so the server refuses the change
(``DnsVersionConflict``) when someone changed them in between. ``labels`` lists
free labels for the one label change. ``status`` runs ``rvs-mesh dns status``
with every argument unchanged and needs no sign-in.
"""

from typing import Any

import typer
from typer.core import TyperCommand

from .. import output
from ..code.cli import CodeTyper
from ..identity import COMMAND
from . import client_program, render
from .context import (
    account_option,
    context,
    json_option,
    label,
    network_option,
    network_path,
    profile_option,
    resolve_network,
    write,
)
from .errors import UsageError, mesh_command


app = CodeTyper(
    name="dns",
    help="Manage a Mesh network's DNS: names, resolvers, split DNS, and extra records.",
)

_FORWARDED_KEY = "rvs_mesh_dns_forwarded"


def dns_path(network_ref: str, *parts: str) -> str:
    return network_path(network_ref, "dns", *parts)


def parse_route(value: str) -> dict[str, Any]:
    """``DOMAIN=RESOLVER[,RESOLVER...]`` as a Mesh split DNS route."""
    domain, separator, resolvers = value.partition("=")
    addresses = [item.strip() for item in resolvers.split(",") if item.strip()]
    if not separator or not domain.strip() or not addresses:
        raise UsageError(
            f"--route takes DOMAIN=RESOLVER[,RESOLVER...], not {value!r}.",
            hint="For example: --route corp.example=10.0.0.53,10.0.0.54",
        )
    return {"domain": domain.strip(), "resolvers": addresses}


def parse_record(value: str) -> dict[str, str]:
    """``NAME=ADDRESS`` as an extra record: A for an IPv4 address, AAAA for IPv6."""
    name, separator, address = value.partition("=")
    name, address = name.strip(), address.strip()
    if not separator or not name or not address:
        raise UsageError(
            f"--record takes NAME=ADDRESS, not {value!r}.",
            hint="For example: --record db=100.112.0.9",
        )
    return {"name": name, "type": "AAAA" if ":" in address else "A", "value": address}


def _list_change(
    name: str, values: list[Any] | None, clear: bool, payload: dict[str, Any], key: str
) -> None:
    if values and clear:
        raise UsageError(f"Pass either --{name} or --clear-{name}s, not both.")
    if clear:
        payload[key] = []
    elif values:
        payload[key] = values


def _forwarded(ctx: typer.Context) -> list[str]:
    return list(ctx.meta.get(_FORWARDED_KEY, []))


class _ForwardCommand(TyperCommand):
    """`rvs mesh dns status`: every argument goes to ``rvs-mesh dns status``."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        ctx.meta[_FORWARDED_KEY] = list(args)
        return super().parse_args(ctx, [])


@app.command("get")
@mesh_command
def dns_get(
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Show a network's Mesh DNS settings."""
    as_json = render.use_json(json_output)
    mesh = context(profile, account)
    target = resolve_network(mesh, network, fetch=False)
    settings = mesh.client.get(dns_path(target["ref"])).json()
    if as_json:
        render.print_json(settings)
        return
    render.dns_view(settings)


@app.command("labels")
@mesh_command
def dns_labels(
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """List free labels a Mesh Admin may give the network, once."""
    as_json = render.use_json(json_output)
    mesh = context(profile, account)
    target = resolve_network(mesh, network, fetch=False)
    offered = mesh.client.get(dns_path(target["ref"], "label-suggestions")).json()
    if as_json:
        render.print_json(offered)
        return
    labels = offered.get("labels") if isinstance(offered, dict) else None
    if not labels:
        output.note("No free labels right now; try again.")
        return
    render.label_list(labels)
    output.note(f"Change the label once with `{COMMAND} mesh dns set --label LABEL`.")


@app.command("set")
@mesh_command
def dns_set(
    network: str | None = network_option(),
    enabled: bool | None = typer.Option(
        None,
        "--enable/--disable",
        help="Turn Mesh DNS on or off. Off, devices get no Mesh DNS settings; the others are kept.",
        show_default=False,
    ),
    override_local_dns: bool | None = typer.Option(
        None,
        "--override-local-dns/--no-override-local-dns",
        help=(
            "Whether the --resolver addresses replace each device's own resolvers. "
            "Without it they are only fallbacks."
        ),
        show_default=False,
    ),
    resolvers: list[str] | None = typer.Option(
        None,
        "--resolver",
        metavar="ADDRESS",
        help=(
            "Global resolver: IP, IP:PORT, [IPv6]:PORT, or an https:// URL whose host is an "
            "IP address. Repeat for several; replaces the list."
        ),
    ),
    clear_resolvers: bool = typer.Option(False, "--clear-resolvers", help="Remove every resolver."),
    routes: list[str] | None = typer.Option(
        None,
        "--route",
        metavar="DOMAIN=RESOLVER[,RESOLVER]",
        help="Split DNS: names under DOMAIN go to these resolvers. Repeat; replaces the list.",
    ),
    clear_routes: bool = typer.Option(False, "--clear-routes", help="Remove every route."),
    search_domains: list[str] | None = typer.Option(
        None,
        "--search-domain",
        metavar="DOMAIN",
        help="Extra search domain after the network's own. Repeat; replaces the list.",
    ),
    clear_search_domains: bool = typer.Option(
        False, "--clear-search-domains", help="Remove every extra search domain."
    ),
    records: list[str] | None = typer.Option(
        None,
        "--record",
        metavar="NAME=ADDRESS",
        help=(
            "Extra record NAME.LABEL.<Mesh domain>: A for an IPv4 address, AAAA for IPv6. "
            "Repeat; replaces the list."
        ),
    ),
    clear_records: bool = typer.Option(False, "--clear-records", help="Remove every record."),
    new_label: str | None = typer.Option(
        None,
        "--label",
        metavar="LABEL",
        help=f"New network label, from `{COMMAND} mesh dns labels`. A network's label changes once.",
    ),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Change a network's Mesh DNS settings (Mesh Admins).

    Each list option replaces the network's whole list; --clear-... empties it.
    Options you leave out keep their values.
    """
    payload: dict[str, Any] = {}
    if new_label is not None:
        payload["label"] = new_label
    if enabled is not None:
        payload["enabled"] = enabled
    if override_local_dns is not None:
        payload["override_local_dns"] = override_local_dns
    _list_change("resolver", resolvers, clear_resolvers, payload, "resolvers")
    _list_change(
        "route", [parse_route(item) for item in routes or []], clear_routes, payload, "routes"
    )
    _list_change("search-domain", search_domains, clear_search_domains, payload, "search_domains")
    _list_change(
        "record",
        [parse_record(item) for item in records or []],
        clear_records,
        payload,
        "extra_records",
    )
    if not payload:
        raise UsageError(
            "Nothing to change: pass --enable or --disable, --override-local-dns, --resolver, "
            "--route, --search-domain, --record, a --clear-... option, or --label."
        )
    as_json = render.use_json(json_output)
    mesh = context(profile, account)
    target = resolve_network(mesh, network, fetch=False)
    current = mesh.client.get(dns_path(target["ref"])).json()
    version = current.get("version") if isinstance(current, dict) else None
    if not isinstance(version, int) or isinstance(version, bool):
        raise ValueError("the Mesh DNS settings have no version")
    payload["expected_version"] = version
    changed = write(mesh, "PATCH", dns_path(target["ref"]), payload)
    if as_json:
        render.print_json(changed)
        return
    output.success(f"Changed the Mesh DNS settings of {label(target)}.")
    render.dns_view(changed)


@app.command(
    "status",
    cls=_ForwardCommand,
    context_settings={"help_option_names": []},
    add_help_option=False,
)
@mesh_command
def dns_status(ctx: typer.Context) -> None:
    """Show this device's DNS: Mesh names, resolvers, split DNS, and search domains.

    Runs `rvs-mesh dns status` with the same arguments, such as --all or --json.
    """
    client_program.run(client_program.client_program(), ["dns", "status", *_forwarded(ctx)])


__all__ = ["app", "dns_path", "parse_record", "parse_route"]
