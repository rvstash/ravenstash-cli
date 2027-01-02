"""How `rvs net` prints networks, devices, registration keys, DNS settings, and routes.

With ``--json`` (or root ``rvs --json``) a command prints the server's objects
unchanged: one object, or a list for a listing. Otherwise it prints tables and
``key value`` views; values from the server are plain text.
"""

import json
import sys
from typing import Any

from .. import output


def use_json(flag: bool) -> bool:
    """Turn JSON output on for this command when *flag* is set; whether it is on."""
    if flag:
        output.set_json(True)
    return output.is_json()


def print_json(data: Any) -> None:
    """Print JSON on stdout: indented in a terminal, one line otherwise."""
    indent = 2 if getattr(sys.stdout, "isatty", lambda: False)() else None
    output.console.print(
        json.dumps(data, indent=indent, default=str, ensure_ascii=False),
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _when(value: Any, never: str = "") -> str:
    return output.utc_time(value) or never


def _on_off(value: Any) -> str:
    return "on" if value else "off"


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def person_name(person: Any) -> str:
    """A person's name as the server gives it: their handle, else their display label.

    Every person the server names (a device's owner, a policy version's author,
    a route's approver) is one object, ``{type, principal_id, handle,
    display_label}``. Ravenstash support (``operator``) is never named.
    """
    found = _object(person)
    if found.get("type") == "operator":
        return ""
    return _text(found.get("handle") or found.get("display_label"))


def account_label(network: dict[str, Any]) -> str:
    """``handle (ac_...)`` of the account that owns a network."""
    account = _object(network.get("account"))
    handle, ref = _text(account.get("handle")), _text(account.get("ref"))
    return f"{handle} ({ref})" if handle and ref else handle or ref


# ── Networks ─────────────────────────────────────────────────────────────────


def network_table(networks: list[dict[str, Any]]) -> None:
    output.table(
        ["NAME", "ID", "ROLE", "DEVICES", "STATE", "APPROVAL", "KEY EXPIRY"],
        [
            [
                _text(item.get("name")),
                _text(item.get("ref")),
                _text(item.get("role")),
                _text(item.get("device_count")),
                _text(item.get("state")),
                _on_off((item.get("settings") or {}).get("device_approval")),
                f"{(item.get('settings') or {}).get('key_expiry_days')} days",
            ]
            for item in networks
        ],
        optional=("KEY EXPIRY", "APPROVAL", "DEVICES"),
    )


def network_view(network: dict[str, Any]) -> None:
    settings = network.get("settings") or {}
    state = _text(network.get("state"))
    if network.get("state_reason"):
        state = f"{state} ({network['state_reason']})"
    # A personal account has no members to give a role.
    organization = _object(network.get("account")).get("type") == "organization"
    members = {"Every member": _text(settings.get("member_role"))} if organization else {}
    output.kv(
        {
            "Name": _text(network.get("name")),
            "ID": _text(network.get("ref")),
            "DNS label": _text(network.get("dns_label")),
            "DNS domain": _text(network.get("dns_domain")),
            "Account": account_label(network),
            "Your role": _text(network.get("role")),
            **members,
            "State": state,
            "Device approval": _on_off(settings.get("device_approval")),
            "Key expiry": f"{settings.get('key_expiry_days')} days",
            "IPv4 pool": ", ".join(str(pool) for pool in network.get("ipv4_pool") or []),
            "IPv6 prefix": _text(network.get("ipv6_prefix")),
            "Devices": _text(network.get("device_count")),
            "Registrations": "open" if network.get("registrations_open") else "closed",
            "Created": _when(network.get("created_at")),
            "Updated": _when(network.get("updated_at")),
        }
    )


# ── Devices ──────────────────────────────────────────────────────────────────


def device_owner(device: dict[str, Any]) -> str:
    tags = device.get("tags") or []
    if tags:
        return ", ".join(str(tag) for tag in tags)
    owner = _object(device.get("owner"))
    return person_name(owner) or _text(owner.get("principal_id"))


def device_status(device: dict[str, Any]) -> str:
    if device.get("state") == "logged_out":
        return "logged out"
    if not device.get("approved"):
        return "needs approval"
    if device.get("expired"):
        return "key expired"
    # Online: connected, with a recent report (the server decides how recent).
    return "online" if device.get("online") else "offline"


def _key_expiry(device: dict[str, Any]) -> str:
    if device.get("key_expiry_disabled") or not device.get("key_expires_at"):
        return "never"
    return _when(device.get("key_expires_at"))


def device_table(devices: list[dict[str, Any]]) -> None:
    output.table(
        ["NAME", "ID", "OWNER", "OS", "IPV4", "STATUS", "LAST SEEN", "KEY EXPIRY"],
        [
            [
                _text(item.get("given_name")),
                _text(item.get("ref")),
                device_owner(item),
                _text(item.get("os")),
                _text(item.get("ipv4")),
                device_status(item),
                "now" if item.get("online") else _when(item.get("last_seen_at"), "never"),
                _key_expiry(item),
            ]
            for item in devices
        ],
        optional=("KEY EXPIRY", "OS", "LAST SEEN", "OWNER"),
    )


def device_view(device: dict[str, Any]) -> None:
    output.kv(
        {
            "Name": _text(device.get("given_name")),
            "ID": _text(device.get("ref")),
            "Network": _text(device.get("network_ref")),
            "DNS name": _text(device.get("dns_name")),
            **_https_name(device),
            **({"Subdomains": _on_off(device["subdomains"])} if "subdomains" in device else {}),
            "Host name": _text(device.get("host_name")),
            "Owner": device_owner(device),
            "OS": _text(device.get("os")),
            "Client version": _text(device.get("client_version")),
            "IPv4": _text(device.get("ipv4")),
            "IPv6": _text(device.get("ipv6")),
            "Status": device_status(device),
            "Approved": "yes" if device.get("approved") else "no",
            "Ephemeral": "yes" if device.get("ephemeral") else "no",
            "Key expiry": _key_expiry(device),
            "Last seen": "now" if device.get("online") else _when(device.get("last_seen_at")),
            "Added": _when(device.get("created_at")),
            **_device_routes(device),
            **_device_certificates(device),
        }
    )


def _https_name(device: dict[str, Any]) -> dict[str, str]:
    """The full name a device gets HTTPS certificates for, once it has one."""
    name = _text(device.get("https_dns_name"))
    return {"HTTPS name": name} if name else {}


def _device_routes(device: dict[str, Any]) -> dict[str, str]:
    """A device's subnet routes, exit node, peer relay, and SSH server, when the server sends them."""
    connected = bool(device.get("online"))
    pairs: dict[str, str] = {}
    if "routes" in device:
        pairs["Subnet routes"] = ", ".join(
            f"{_text(route.get('prefix'))} ({_with_approver(route, connected)})"
            for route in device.get("routes") or []
        )
    exit_node = device.get("exit_node")
    if isinstance(exit_node, dict):
        pairs["Exit node"] = _with_approver(exit_node, connected)
    if "exit_node_in_use_ref" in device:
        pairs["Uses exit node"] = exit_node_in_use(device)
    if "peer_relay" in device:
        pairs["Peer relay"] = _on_off(device.get("peer_relay"))
    if "ssh_server" in device:
        pairs["SSH server"] = _on_off(device.get("ssh_server"))
    return pairs


def _device_certificates(device: dict[str, Any]) -> dict[str, str]:
    """The names a device asked HTTPS certificates for; nothing when it never asked.

    "Asked", not "issued": the certificate goes from its issuer to the device,
    past Ravenstash.
    """
    names = []
    for item in device.get("certificate_names") or []:
        first, last = _when(item.get("first_requested_at")), _when(item.get("last_requested_at"))
        dates = f"asked {first}" if first == last else f"first asked {first}, last asked {last}"
        names.append(f"{_text(item.get('name'))} ({dates})")
    return {"Certificates": "; ".join(names)} if names else {}


def exit_node_in_use(device: dict[str, Any]) -> str:
    """``name (nd_...)`` of the exit node *device* uses, or ``none``."""
    ref = _text(device.get("exit_node_in_use_ref"))
    if not ref:
        return "none"
    name = _text(device.get("exit_node_in_use_name"))
    return f"{name} ({ref})" if name else ref


# ── Registration keys ────────────────────────────────────────────────────────


def _yes_no(value: Any) -> str:
    return "yes" if value else "no"


_KEY_COLUMNS = [
    "ID",
    "DESCRIPTION",
    "OPTIONS",
    "TAGS",
    "USES",
    "STATE",
    "EXPIRES",
]


def _key_options(key: dict[str, Any]) -> str:
    options = ["reusable" if key.get("reusable") else "one use"]
    if key.get("ephemeral"):
        options.append("ephemeral")
    if key.get("pre_approved"):
        options.append("pre-approved")
    return ", ".join(options)


def key_table(keys: list[dict[str, Any]]) -> None:
    output.table(
        _KEY_COLUMNS,
        [
            [
                _text(item.get("ref")),
                _text(item.get("description")),
                _key_options(item),
                ", ".join(str(tag) for tag in item.get("tags") or []),
                _text(item.get("uses")),
                _text(item.get("state")),
                _when(item.get("expires_at")),
            ]
            for item in keys
        ],
        optional=("USES", "TAGS", "OPTIONS"),
    )


def key_summary(key: dict[str, Any]) -> list[str]:
    """One line per property of a new registration key, for standard error."""
    tags = ", ".join(str(tag) for tag in key.get("tags") or []) or "none (owned by you)"
    return [
        f"ID: {key.get('ref')}",
        f"Reusable: {_yes_no(key.get('reusable'))}",
        f"Ephemeral: {_yes_no(key.get('ephemeral'))}",
        f"Pre-approved: {_yes_no(key.get('pre_approved'))}",
        f"Tags: {tags}",
        f"Expires: {_when(key.get('expires_at'))}",
    ]


# ── DNS ──────────────────────────────────────────────────────────────────────


def _dns_label(settings: dict[str, Any]) -> str:
    text = _text(settings.get("label"))
    if settings.get("label_changeable"):
        return f"{text} (a Network Admin may change it once)"
    changed = _when(settings.get("label_changed_at"))
    return f"{text} (changed {changed})" if changed else text


def _https_certificates(settings: dict[str, Any]) -> dict[str, str]:
    """Whether devices can get HTTPS certificates; nothing from a server without them."""
    if "https_certificates" not in settings:
        return {}
    chosen = bool(settings.get("https_certificates"))
    if settings.get("https_certificates_available") is False:
        text = "on (this server gives out none now)" if chosen else "off (not available yet)"
    elif chosen and not settings.get("enabled"):
        text = "on (needs Private Networks DNS)"
    else:
        text = _on_off(chosen)
    return {"HTTPS certificates": text}


def dns_view(settings: dict[str, Any]) -> None:
    """A network's Private Networks DNS settings, then its split DNS routes and extra records."""
    enabled = bool(settings.get("enabled"))
    resolvers = [str(item) for item in settings.get("resolvers") or []]
    if not resolvers:
        resolver_text = "none (each device's own)"
    elif settings.get("override_local_dns"):
        resolver_text = ", ".join(resolvers)
    else:
        resolver_text = f"{', '.join(resolvers)} (fallbacks)"
    output.kv(
        {
            "Network": _text(settings.get("network_ref")),
            "Private Networks DNS": (
                "on" if enabled else "off (devices get no Private Networks DNS settings)"
            ),
            "Label": _dns_label(settings),
            "Device names": f"DEVICE.{_text(settings.get('domain'))}",
            **_https_certificates(settings),
            "Override local DNS": _on_off(settings.get("override_local_dns")),
            "Resolvers": resolver_text,
            "Search domains": ", ".join(str(item) for item in settings.get("search_domains") or []),
            "Updated": _when(settings.get("updated_at")),
            "Revision": _text(settings.get("revision")),
        }
    )
    routes = settings.get("routes") or []
    if routes:
        output.table(
            ["SPLIT DNS DOMAIN", "RESOLVERS"],
            [
                [
                    _text(route.get("domain")),
                    ", ".join(str(item) for item in route.get("resolvers") or []),
                ]
                for route in routes
            ],
        )
    records = settings.get("extra_records") or []
    if records:
        domain = _text(settings.get("domain"))
        output.table(
            ["RECORD", "TYPE", "VALUE"],
            [
                [
                    f"{_text(record.get('name'))}.{domain}",
                    _text(record.get("type")),
                    _record_value(record),
                ]
                for record in records
            ],
        )


def _record_value(record: dict[str, Any]) -> str:
    """A record's address, and the device it follows."""
    value = _text(record.get("value"))
    if not record.get("device_ref"):
        return value
    device = record.get("device_name")
    return f"{value} ({_text(device)})" if device else "none (its device was removed)"


def label_list(labels: list[Any]) -> None:
    output.table(["LABEL"], [[_text(item)] for item in labels])


# ── Routes ───────────────────────────────────────────────────────────────────

# Who approved a route, by the kind of approver; the policy names its version.
_APPROVERS = {
    "user": "person",
    "credential": "automation",
    "operator": "Ravenstash support",
    "system": "Private Networks",
}


def _approver_name(approval: dict[str, Any]) -> str:
    """The approver's name (``by``, a person object); never one for Ravenstash support."""
    return person_name(approval.get("by"))


def approved_by(item: dict[str, Any]) -> str:
    """Who approved a route: ``NAME (person)``, ``automation``, ``policy vN``, ...; else empty.

    The server names who approved as a person object (``by``): its ``type`` is
    the kind of approver, and a person carries their handle; an operator's
    approval is ``Ravenstash support``, with no name.
    """
    approval = item.get("approval")
    if not isinstance(approval, dict):
        return ""
    kind = _text(_object(approval.get("by")).get("type"))
    if kind == "policy":
        version = approval.get("policy_version")
        return f"policy v{version}" if isinstance(version, int) else "policy"
    what = _APPROVERS.get(kind, kind)
    name = _approver_name(approval)
    return f"{name} ({what})" if name else what


def _with_approver(item: dict[str, Any], connected: bool) -> str:
    """``serving; approved by NAME``: a route's state, then who approved it."""
    text = _route_phrase(item, connected)
    approval = item.get("approval")
    name = _approver_name(approval) if isinstance(approval, dict) else ""
    who = name or approved_by(item)
    return f"{text}; approved by {who}" if who else text


def _approved(item: dict[str, Any]) -> str:
    if item.get("approved"):
        return "yes"
    return "revoked" if item.get("auto_approval_blocked") else "no"


def _serving(item: dict[str, Any], connected: bool) -> str:
    """Whether a route carries traffic now: ``yes``, ``standby``, or why not."""
    if not (item.get("advertised") and item.get("approved")):
        return "no"
    # One device serves a subnet route; an exit node, which has no primary,
    # serves while it is online.
    exit_node = item.get("kind") == "exit_node" or "primary" not in item
    if connected if exit_node else item.get("primary"):
        return "yes"
    return "standby" if connected else "no (offline)"


def _route_phrase(item: dict[str, Any], connected: bool) -> str:
    advertised, approved = bool(item.get("advertised")), bool(item.get("approved"))
    if advertised and approved:
        return {"yes": "serving", "standby": "standby"}.get(_serving(item, connected), "offline")
    if approved:
        return "approved, not advertised"
    if advertised:
        return "revoked" if item.get("auto_approval_blocked") else "needs approval"
    return "no"


def _route_cells(item: dict[str, Any], connected: bool) -> list[str]:
    return [
        _yes_no(item.get("advertised")),
        _approved(item),
        _serving(item, connected),
        approved_by(item),
    ]


_ROUTE_COLUMNS = ["ADVERTISED", "APPROVED", "SERVING", "APPROVED BY"]


def route_table(routes: list[dict[str, Any]]) -> None:
    """A network's subnet routes, one row per device and prefix."""
    output.table(
        ["ROUTE", "DEVICE", *_ROUTE_COLUMNS],
        [
            [
                _text(item.get("prefix")),
                _text(item.get("device_name")),
                *_route_cells(item, bool(item.get("device_online"))),
            ]
            for item in routes
        ],
        title="Subnet routes",
        optional=("APPROVED BY",),
    )


def exit_node_table(exit_nodes: list[dict[str, Any]]) -> None:
    output.table(
        ["DEVICE", *_ROUTE_COLUMNS],
        [
            [
                _text(item.get("device_name")),
                *_route_cells(item, bool(item.get("device_online"))),
            ]
            for item in exit_nodes
        ],
        title="Exit nodes",
        optional=("APPROVED BY",),
    )


def device_route_table(device: dict[str, Any]) -> None:
    """One device's subnet routes, then its exit node when it has one."""
    connected = bool(device.get("online"))
    rows = [
        [_text(item.get("prefix")), *_route_cells(item, connected)]
        for item in device.get("routes") or []
    ]
    exit_node = device.get("exit_node") or {}
    if exit_node.get("advertised") or exit_node.get("approved"):
        rows.append(["exit node", *_route_cells(exit_node, connected)])
    if rows:
        output.table(["ROUTE", *_ROUTE_COLUMNS], rows, optional=("APPROVED BY",))
