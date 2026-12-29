"""`rvs net dns`: a network's Private Networks DNS settings, and this device's DNS.

Private Networks names devices ``DEVICE.LABEL.<network domain>``, where the
network's label is two random words that a Network Admin may change once. ``get``
shows a network's Private Networks DNS settings and ``set`` changes them through
the Ravenstash API: any role in the network reads them, Network Admins change
them. ``set`` reads the settings first and
sends the revision it read, so the server refuses the change
(``RevisionConflict``) when someone changed them in between. With ``--https`` or
``--no-https`` it also checks that the server offers HTTPS certificates, says what
the change means, and asks a Network Admin; so does ``--disable`` while HTTPS
certificates are on, which need Private Networks DNS, and ``--label``, which is part of
every certificate's name. A ``--record`` leads to an address or follows a device.
``labels`` lists free labels for the one label
change. ``status`` runs ``rvs-net dns status`` with every argument unchanged and
needs no sign-in.
"""

import re
from typing import Any

import typer

from .. import output
from ..code.cli import CodeTyper, confirm, yes_option
from ..identity import COMMAND
from . import client_program, render
from .context import (
    Context,
    account_option,
    context,
    json_option,
    label,
    net_path,
    network_option,
    network_path,
    profile_option,
    resolve_device,
    resolve_network,
    write,
)
from .errors import (
    ADMIN_REQUIRED,
    FEATURE_NOT_ENABLED,
    HTTPS_CERTIFICATES_UNAVAILABLE,
    CodeError,
    UsageError,
    net_command,
)


# The feature of Private Networks (``GET /v0/net/meta``) behind --https and --no-https.
HTTPS_CERTIFICATES = "https_certificates"
# The feature behind a --record that follows a device.
DEVICE_RECORDS = "device_records"

# What cannot be a device's name or nd_... ID, and is an address, valid or not.
_ADDRESS_RE = re.compile(r".*:.*|[0-9.]*\.[0-9.]*")

app = CodeTyper(
    name="dns",
    help="Manage a private network's DNS: names, resolvers, split DNS, and extra records.",
)


def dns_path(network_ref: str, *parts: str) -> str:
    return network_path(network_ref, "dns", *parts)


def parse_route(value: str) -> dict[str, Any]:
    """``DOMAIN=RESOLVER[,RESOLVER...]`` as a Private Networks split DNS route."""
    domain, separator, resolvers = value.partition("=")
    addresses = [item.strip() for item in resolvers.split(",") if item.strip()]
    if not separator or not domain.strip() or not addresses:
        raise UsageError(
            f"--route takes DOMAIN=RESOLVER[,RESOLVER...], not {value!r}.",
            hint="For example: --route corp.example=10.0.0.53,10.0.0.54",
        )
    return {"domain": domain.strip(), "resolvers": addresses}


def parse_record(value: str) -> dict[str, str]:
    """``NAME=ADDRESS`` as an extra record: A for an IPv4 address, AAAA for IPv6.

    ``NAME=DEVICE`` gives ``{"name": ..., "device": ...}``: ``resolve_records`` finds
    that device.
    """
    name, separator, target = value.partition("=")
    name, target = name.strip(), target.strip()
    if not separator or not name or not target:
        raise UsageError(
            f"--record takes NAME=ADDRESS or NAME=DEVICE, not {value!r}.",
            hint="For example: --record db=100.112.0.9, or --record wiki=homeserver",
        )
    if not _ADDRESS_RE.fullmatch(target):
        return {"name": name, "device": target}
    return {"name": name, "type": "AAAA" if ":" in target else "A", "value": target}


def resolve_records(
    net: Context, network_ref: str, records: list[dict[str, str]]
) -> list[dict[str, str]]:
    """The records with the devices they follow, by their ``nd_...`` IDs."""
    if not any("device" in record for record in records):
        return records
    require_feature(net, DEVICE_RECORDS, "DNS records that follow a device")
    found: dict[str, str] = {}
    for record in records:
        device = record.get("device")
        if device is not None and device not in found:
            found[device] = resolve_device(net, network_ref, device, fetch=False)["ref"]
    return [
        {"name": record["name"], "device_ref": found[record["device"]]}
        if "device" in record
        else record
        for record in records
    ]


def _list_change(
    name: str, values: list[Any] | None, clear: bool, payload: dict[str, Any], key: str
) -> None:
    if values and clear:
        raise UsageError(f"Pass either --{name} or --clear-{name}s, not both.")
    if clear:
        payload[key] = []
    elif values:
        payload[key] = values


def require_feature(net: Context, feature: str, what: str) -> None:
    """Stop with ``FeatureNotEnabled`` when the server does not know *feature*."""
    meta = net.client.get(net_path("meta")).json()
    features = meta.get("features") if isinstance(meta, dict) else None
    if not isinstance(features, list) or feature not in features:
        raise CodeError(
            f"This Ravenstash server does not offer {what} for private networks. "
            "Nothing was changed.",
            code=FEATURE_NOT_ENABLED,
            details={"feature": feature},
        )


def require_https_certificates(net: Context) -> None:
    require_feature(net, HTTPS_CERTIFICATES, "HTTPS certificates")


def require_network_admin(net: Context, network: dict[str, Any]) -> None:
    """Stop with ``AdminRequired``, as the server would, before a question that leads there."""
    if "role" not in network:  # named by its nw_... reference
        network = net.client.get(network_path(network["ref"])).json()
    if network.get("role", "admin") != "admin":
        raise CodeError("Only a Network Admin of the network can do this.", code=ADMIN_REQUIRED)


def _confirm_label_change(net: Context, network: dict[str, Any], *, yes: bool) -> None:
    require_network_admin(net, network)
    output.note(
        "The label is part of every certificate's name. What "
        f"`{COMMAND} net serve` shows over HTTPS in this network stops at once: run "
        "it again on each device that serves something. The new label becomes public with the first new certificate."
    )
    confirm("Change the label?", yes=yes, what="Changing the label with HTTPS certificates on")


def confirm_https_change(
    net: Context,
    network: dict[str, Any],
    settings: dict[str, Any],
    payload: dict[str, Any],
    *,
    yes: bool,
) -> None:
    """Say what *payload* does to the network's HTTPS certificates, then ask; no change, no question.

    A server that gives out no certificates yet refuses to turn them on, so
    nobody is asked about names that would not become public.
    """
    stored = bool(settings.get("https_certificates"))
    chosen = payload.get("https_certificates", stored)
    dns_off = stored and settings.get("enabled") is True and payload.get("enabled") is False
    new_label = payload.get("label")
    if chosen == stored and not dns_off:
        if stored and settings.get("enabled") and new_label not in (None, settings.get("label")):
            _confirm_label_change(net, network, yes=yes)
        return
    if stored:
        require_network_admin(net, network)
        what = "HTTPS certificates" if not chosen else "Private Networks DNS"
        output.note(
            ("HTTPS certificates need Private Networks DNS. " if chosen else "")
            + f"What `{COMMAND} net serve` shows over HTTPS in this network stops at once. "
            "Certificates are not taken back: programs that use certificate files go on until the "
            "certificate ends, after four months at the latest, and cannot renew it."
        )
        confirm(f"Turn off {what}?", yes=yes, what=f"Turning off {what}")
        return
    if settings.get("https_certificates_available") is False:
        raise CodeError(
            "HTTPS certificates are not available on this server yet.",
            code=HTTPS_CERTIFICATES_UNAVAILABLE,
        )
    require_network_admin(net, network)
    label_now, _, parent = str(settings.get("domain")).partition(".")
    output.note(
        "Names become public. Every HTTPS certificate is listed in public logs, for good. The "
        "list shows this network's label and a second name of the device, such as "
        f"calm-otter.{new_label or label_now}.{parent}. It shows no address, and not the device's "
        "own name. Each device gets two random words as its second name; change them with "
        f"`{COMMAND} net device rename DEVICE NEW-NAME --https`. Turning this off later does not "
        "remove a name from the logs."
    )
    confirm("Turn on HTTPS certificates?", yes=yes, what="Turning on HTTPS certificates")


@app.command("get")
@net_command
def dns_get(
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Show a network's Private Networks DNS settings."""
    as_json = render.use_json(json_output)
    net = context(profile, account)
    target = resolve_network(net, network, fetch=False)
    settings = net.client.get(dns_path(target["ref"])).json()
    if as_json:
        render.print_json(settings)
        return
    render.dns_view(settings)


@app.command("labels")
@net_command
def dns_labels(
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """List free labels a Network Admin may give the network, once."""
    as_json = render.use_json(json_output)
    net = context(profile, account)
    target = resolve_network(net, network, fetch=False)
    offered = net.client.get(dns_path(target["ref"], "label-suggestions")).json()
    if as_json:
        render.print_json(offered)
        return
    labels = offered.get("labels") if isinstance(offered, dict) else None
    if not labels:
        output.note("No free labels right now; try again.")
        return
    render.label_list(labels)
    output.note(f"Change the label once with `{COMMAND} net dns set --label LABEL`.")


@app.command("set")
@net_command
def dns_set(
    network: str | None = network_option(),
    enabled: bool | None = typer.Option(
        None,
        "--enable/--disable",
        help=(
            "Turn Private Networks DNS on or off. Off, devices get no Private Networks DNS "
            "settings and no HTTPS certificates; the settings are kept."
        ),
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
        metavar="NAME=ADDRESS|DEVICE",
        help=(
            "Extra record NAME.LABEL.<network domain>, for an IPv4 or IPv6 address, or for a "
            "device, which it then follows. Repeat; replaces the list."
        ),
    ),
    clear_records: bool = typer.Option(False, "--clear-records", help="Remove every record."),
    new_label: str | None = typer.Option(
        None,
        "--label",
        metavar="LABEL",
        help=f"New network label, from `{COMMAND} net dns labels`. A network's label changes once.",
    ),
    https: bool | None = typer.Option(
        None,
        "--https/--no-https",
        help=(
            "Whether devices can get an HTTPS certificate, for a second name of their own. "
            "Each such name and the network's label become public, for good."
        ),
        show_default=False,
    ),
    yes: bool = yes_option("Skip the question of --https, --no-https, --disable, and --label."),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Change a network's Private Networks DNS settings (Network Admins).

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
    if https is not None:
        payload["https_certificates"] = https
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
            "--route, --search-domain, --record, a --clear-... option, --label, --https, or "
            "--no-https."
        )
    as_json = render.use_json(json_output)
    net = context(profile, account)
    target = resolve_network(net, network, fetch=False)
    if https is not None:
        require_https_certificates(net)
    if records:
        payload["extra_records"] = resolve_records(net, target["ref"], payload["extra_records"])
    current = net.client.get(dns_path(target["ref"])).json()
    revision = current.get("revision") if isinstance(current, dict) else None
    if not isinstance(revision, int) or isinstance(revision, bool):
        raise ValueError("the Private Networks DNS settings have no revision")
    payload["expected_revision"] = revision
    confirm_https_change(net, target, current, payload, yes=yes)
    changed = write(net, "PATCH", dns_path(target["ref"]), payload)
    if as_json:
        render.print_json(changed)
        return
    output.success(f"Changed the Private Networks DNS settings of {label(target)}.")
    render.dns_view(changed)


@app.command(
    "status",
    cls=client_program.ForwardCommand,
    context_settings={"help_option_names": []},
    add_help_option=False,
)
@net_command
def dns_status(ctx: typer.Context) -> None:
    """Show this device's DNS: Private Networks names, resolvers, split DNS, and search domains.

    Runs `rvs-net dns status` with the same arguments, such as --all or --json.
    """
    client_program.run(
        client_program.client_program(), ["dns", "status", *client_program.forwarded(ctx)]
    )


__all__ = ["app", "dns_path", "parse_record", "parse_route"]
