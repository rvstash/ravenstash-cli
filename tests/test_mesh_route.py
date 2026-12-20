"""`rvs mesh route`: a network's subnet routes and exit nodes, and their approvals."""

import json

import pytest
from mesh_support import (
    DEVICE_REF,
    NETWORK_REF,
    OTHER_DEVICE_REF,
    device,
    error,
    network,
    page,
)
from rvs.mesh.route import parse_route


NETWORKS = "/v0/mesh/networks"
NETWORK = f"{NETWORKS}/{NETWORK_REF}"
ROUTES = f"{NETWORK}/routes"
DEVICES = f"{NETWORK}/devices"
APPROVE = f"{DEVICES}/{DEVICE_REF}/routes/approve"
REVOKE = f"{DEVICES}/{DEVICE_REF}/routes/revoke"


def approval(
    by_type: str = "user", *, policy_version: int | None = None, by_name: str | None = None
) -> dict:
    # Who approved is one person object; the server never names an operator, which
    # the "support-jo" fixture checks `rvs` would not show either.
    return {
        "approved_at": "2026-12-18T10:00:00Z",
        "by": {
            "type": by_type,
            "principal_id": None if by_type in {"policy", "operator"} else "someone",
            "handle": by_name,
            "display_label": None,
        },
        "policy_version": policy_version,
    }


def route(
    prefix: str = "10.1.0.0/24",
    *,
    advertised: bool = True,
    approved: bool = True,
    primary: bool = True,
    blocked: bool = False,
    by: dict | None = None,
) -> dict:
    """A device's subnet route as Mesh answers it."""
    return {
        "prefix": prefix,
        "advertised": advertised,
        "approved": approved,
        "primary": primary,
        "approval": (by or approval()) if approved else None,
        "auto_approval_blocked": blocked,
    }


def exit_node(
    *, advertised: bool = False, approved: bool = False, blocked: bool = False, by=None
) -> dict:
    return {
        "advertised": advertised,
        "approved": approved,
        "approval": (by or approval()) if approved else None,
        "auto_approval_blocked": blocked,
    }


def on(item: dict, name: str = "laptop", ref: str = DEVICE_REF, connected: bool = True) -> dict:
    """An item of the network's routes collection: a route or exit node, with its device."""
    kind = "subnet_route" if "prefix" in item else "exit_node"
    return {
        "kind": kind,
        "device_ref": ref,
        "device_name": name,
        "device_online": connected,
        "prefix": None,
        "primary": False,
        **item,
    }


def routed_device(**overrides) -> dict:
    """A device with the route fields of Mesh's answer."""
    fields = {
        "routes": [],
        "exit_node": exit_node(),
        "peer_relay": False,
        "exit_node_in_use_ref": None,
        "exit_node_in_use_name": None,
        "connected": True,
        "online": True,
    }
    fields.update(overrides)
    return device(**fields)


def _envelope(result) -> dict:
    return json.loads(result.stderr.strip().splitlines()[-1])


# ── Parsing ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("10.1.0.0/24", "10.1.0.0/24"),
        (" 192.168.1.7/32 ", "192.168.1.7/32"),
        ("FD00:1::/64", "fd00:1::/64"),
    ],
)
def test_routes_parse_as_canonical_prefixes(value, expected) -> None:
    assert parse_route(value) == expected


# ── list ─────────────────────────────────────────────────────────────────────


def test_list_shows_routes_and_exit_nodes(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    mesh_env.add(
        "GET",
        ROUTES,
        params={"limit": 100},
        json=page(
            [
                on(
                    exit_node(
                        advertised=True,
                        approved=True,
                        by=approval("policy", policy_version=3),
                    ),
                    "exit-box",
                    "md_y",
                ),
                on(
                    exit_node(advertised=True, approved=True, by=approval(by_name="ada")),
                    "far-exit",
                    "md_z",
                    connected=False,
                ),
                on(route("10.1.0.0/24", by=approval(by_name="ada"))),
                on(route("10.1.0.0/24", primary=False), "router-2", OTHER_DEVICE_REF),
            ],
            "next",
        ),
    )
    mesh_env.add(
        "GET",
        ROUTES,
        params={"limit": 100, "cursor": "next"},
        json=page(
            [
                on(route("10.2.0.0/24", primary=False, by=approval("credential")), "nas", "md_x"),
                on(
                    route(
                        "10.3.0.0/24",
                        primary=False,
                        by=approval("operator", by_name="support-jo"),
                    ),
                    "nas",
                    "md_x",
                    connected=False,
                ),
                on(route("10.4.0.0/24", approved=False)),
                on(route("10.5.0.0/24", approved=False, blocked=True)),
                on(route("10.6.0.0/24", advertised=False, by=approval("system"))),
            ]
        ),
    )

    result = mesh_env.invoke("route", "list")

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()

    def row(*cells: str) -> str:
        found = [line for line in lines if all(cell in line for cell in cells)]
        assert found, cells
        return found[0]

    assert "Subnet routes" in result.stdout and "Exit nodes" in result.stdout
    assert "yes" in row("10.1.0.0/24", "laptop") and "ada (person)" in row("10.1.0.0/24", "laptop")
    assert "standby" in row("10.1.0.0/24", "router-2") and "person" in row("router-2")
    assert "automation" in row("10.2.0.0/24")
    assert "no (offline)" in row("10.3.0.0/24")
    # An operator's approval never names the operator, even if a name were sent.
    assert "Ravenstash support" in row("10.3.0.0/24")
    assert "support-jo" not in result.stdout
    assert "revoked" not in row("10.4.0.0/24")
    assert "revoked" in row("10.5.0.0/24")
    assert "Mesh" in row("10.6.0.0/24")
    assert "policy v3" in row("exit-box") and "yes" in row("exit-box")
    assert "no (offline)" in row("far-exit") and "ada (person)" in row("far-exit")


def test_list_prints_the_servers_items_as_json(mesh_env) -> None:
    items = [on(exit_node(advertised=True), connected=False), on(route())]
    mesh_env.add("GET", ROUTES, params={"limit": 100}, json=page(items))

    result = mesh_env.invoke("route", "list", "--network", NETWORK_REF, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == items
    # A network reference needs no lookup.
    assert not mesh_env.requests("GET", NETWORKS)


def test_list_without_routes_says_how_a_device_offers_them(mesh_env) -> None:
    mesh_env.add("GET", ROUTES, params={"limit": 100}, json=page([]))

    result = mesh_env.invoke("route", "list", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "No subnet routes or exit nodes" in result.stderr
    assert "--advertise-routes" in result.stderr


def test_list_with_only_exit_nodes_or_only_routes(mesh_env) -> None:
    mesh_env.add(
        "GET",
        ROUTES,
        params={"limit": 100},
        json=page(
            [
                on(
                    exit_node(advertised=True, approved=True, by=approval("policy")),
                    connected=False,
                )
            ]
        ),
    )
    only_exit = mesh_env.invoke("route", "list", "--network", NETWORK_REF)
    mesh_env.add("GET", ROUTES, params={"limit": 100}, json=page([on(route())]))
    only_routes = mesh_env.invoke("route", "list", "--network", NETWORK_REF)

    assert only_exit.exit_code == 0, only_exit.output
    assert "Subnet routes" not in only_exit.stdout
    assert "no (offline)" in only_exit.stdout and "policy" in only_exit.stdout
    assert only_routes.exit_code == 0, only_routes.output
    assert "Exit nodes" not in only_routes.stdout


def test_an_unexpected_listing_is_an_invalid_response(mesh_env) -> None:
    mesh_env.add("GET", ROUTES, params={"limit": 100}, json=[])

    result = mesh_env.invoke("route", "list", "--network", NETWORK_REF)

    assert result.exit_code == 1


# ── approve ──────────────────────────────────────────────────────────────────


def test_approve_sends_canonical_routes_and_the_exit_node(mesh_env) -> None:
    mesh_env.add("GET", DEVICES, params={"limit": 100}, json=page([routed_device()]))
    mesh_env.add(
        "POST",
        APPROVE,
        json=routed_device(
            routes=[route("10.1.0.0/24"), route("fd00:1::/64", advertised=False)],
            exit_node=exit_node(advertised=False, approved=True),
        ),
    )

    result = mesh_env.invoke(
        "route",
        "approve",
        "laptop",
        "10.1.0.0/24",
        "FD00:1::/64",
        "10.1.0.0/24",
        "--exit-node",
        "--network",
        NETWORK_REF,
    )

    assert result.exit_code == 0, result.output
    assert mesh_env.write_json("POST", APPROVE) == {
        "routes": ["10.1.0.0/24", "fd00:1::/64"],
        "exit_node": True,
    }
    assert (
        f"Approved 10.1.0.0/24, fd00:1::/64, and the exit node on device laptop ({DEVICE_REF})"
        in result.stdout
    )
    assert "laptop does not advertise fd00:1::/64 or the exit node yet" in result.stderr
    assert "exit node" in result.stdout and "approved, not advertised" not in result.stdout


def test_approve_only_the_exit_node_prints_the_device(mesh_env) -> None:
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=routed_device())
    mesh_env.add(
        "POST",
        APPROVE,
        json=routed_device(exit_node=exit_node(advertised=True, approved=True)),
    )

    result = mesh_env.invoke(
        "route", "approve", DEVICE_REF, "--exit-node", "--network", NETWORK_REF, "--json"
    )

    assert result.exit_code == 0, result.output
    assert mesh_env.write_json("POST", APPROVE) == {"routes": [], "exit_node": True}
    assert json.loads(result.stdout)["exit_node"]["approved"] is True


def test_approve_of_an_advertised_route_prints_the_device_routes(mesh_env) -> None:
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=routed_device())
    mesh_env.add("POST", APPROVE, json=routed_device(routes=[route("192.168.1.0/24")]))

    result = mesh_env.invoke(
        "route", "approve", DEVICE_REF, "192.168.1.0/24", "--network", NETWORK_REF
    )

    assert result.exit_code == 0, result.output
    assert f"Approved 192.168.1.0/24 on device laptop ({DEVICE_REF})" in result.stdout
    assert "SERVING" in result.stdout and "person" in result.stdout
    assert "does not advertise" not in result.stderr


def test_approve_by_a_user_is_refused(mesh_env) -> None:
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=routed_device())
    mesh_env.add(
        "POST",
        APPROVE,
        status=403,
        json=error("AdminRequired", "Only a Mesh Admin of this network can make this change."),
    )

    result = mesh_env.invoke(
        "route", "approve", DEVICE_REF, "10.1.0.0/24", "--network", NETWORK_REF, root_json=True
    )

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "AdminRequired"


@pytest.mark.parametrize(
    ("arguments", "message", "hint"),
    [
        ((), "Nothing to approve", "rvs mesh route approve laptop 10.1.0.0/24"),
        (("0.0.0.0/0",), "0.0.0.0/0 is an exit route; pass --exit-node", "::/0"),
        (("::/0", "--exit-node"), "::/0 is an exit route", "--exit-node stands for"),
        (("10.1.0.5/24",), "host bits are set", "Pass 10.1.0.0/24."),
        (("10.1.0.5",), "takes a CIDR prefix", "pass 10.1.0.5/32"),
        (("fd00::5",), "takes a CIDR prefix", "pass fd00::5/128"),
        (("fe80::1%eth0/64",), "takes a CIDR prefix", "For example: 10.1.0.0/24"),
        (("corp.example/24",), "takes a CIDR prefix", "For example: 10.1.0.0/24"),
    ],
)
def test_approve_usage_errors_send_nothing(mesh_env, arguments, message, hint) -> None:
    result = mesh_env.invoke("route", "approve", "laptop", *arguments, "--network", NETWORK_REF)

    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert hint in result.stderr
    assert not mesh_env.requests()


# ── revoke ───────────────────────────────────────────────────────────────────


def test_revoke_says_when_the_policy_stays_blocked(mesh_env) -> None:
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=routed_device())
    mesh_env.add(
        "POST",
        REVOKE,
        json=routed_device(
            routes=[route("10.1.0.0/24", approved=False, primary=False, blocked=True)],
            exit_node=exit_node(advertised=True, blocked=True),
        ),
    )

    result = mesh_env.invoke(
        "route",
        "revoke",
        DEVICE_REF,
        "10.1.0.0/24",
        "10.9.0.0/24",
        "--exit-node",
        "--network",
        NETWORK_REF,
    )

    assert result.exit_code == 0, result.output
    assert mesh_env.write_json("POST", REVOKE) == {
        "routes": ["10.1.0.0/24", "10.9.0.0/24"],
        "exit_node": True,
    }
    assert "Revoked 10.1.0.0/24, 10.9.0.0/24, and the exit node on device laptop" in result.stdout
    assert "laptop still advertises 10.1.0.0/24 and the exit node" in result.stderr
    assert "do not approve them again" in result.stderr
    assert "revoked" in result.stdout


def test_revoke_of_one_route_names_it(mesh_env) -> None:
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=routed_device())
    mesh_env.add(
        "POST",
        REVOKE,
        json=routed_device(routes=[route(approved=False, primary=False, blocked=True)]),
    )

    result = mesh_env.invoke("route", "revoke", DEVICE_REF, "10.1.0.0/24", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "do not approve it again until the device stops advertising it" in result.stderr


def test_revoke_of_an_unadvertised_route_prints_no_table(mesh_env) -> None:
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=routed_device())
    mesh_env.add("POST", REVOKE, json=routed_device())

    result = mesh_env.invoke("route", "revoke", DEVICE_REF, "10.1.0.0/24", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "Revoked 10.1.0.0/24 on device laptop" in result.stdout
    assert "ADVERTISED" not in result.stdout
    assert "still advertises" not in result.stderr


def test_revoke_needs_something_to_revoke(mesh_env) -> None:
    result = mesh_env.invoke("route", "revoke", "laptop", "--network", NETWORK_REF)

    assert result.exit_code == 2
    assert "Nothing to revoke" in result.stderr
    assert not mesh_env.requests()


# ── Refusals ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "body", "code", "shown"),
    [
        (
            422,
            error(
                "RouteNotAllowed",
                "This route cannot be approved in this network.",
                {"reason": "mesh_addresses"},
            ),
            "RouteNotAllowed",
            "Mesh's own addresses",
        ),
        (
            409,
            error(
                "LimitExceeded",
                "A Mesh limit was reached.",
                {"limit": "routes_per_device", "maximum": 256},
            ),
            "LimitExceeded",
            "routes per device: at most 256",
        ),
        (
            422,
            error(
                "ValidationError",
                "The request is not valid.",
                {"errors": [{"loc": ["body", "routes", 0], "type": "route"}]},
            ),
            "ValidationError",
            "CIDR prefix without host bits",
        ),
        (
            422,
            error(
                "ValidationError",
                "The request is not valid.",
                {"errors": [{"loc": ["body"], "type": "routes_empty"}]},
            ),
            "ValidationError",
            "Pass a ROUTE or --exit-node.",
        ),
    ],
)
def test_route_refusals_keep_the_code_and_get_a_hint(mesh_env, status, body, code, shown) -> None:
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=routed_device())
    mesh_env.add("POST", APPROVE, status=status, json=body)

    result = mesh_env.invoke(
        "route", "approve", DEVICE_REF, "100.64.0.0/24", "--network", NETWORK_REF
    )

    assert result.exit_code == 1
    assert shown in result.stderr

    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=routed_device())
    mesh_env.add("POST", APPROVE, status=status, json=body)
    as_json = mesh_env.invoke(
        "route", "approve", DEVICE_REF, "100.64.0.0/24", "--network", NETWORK_REF, root_json=True
    )
    assert _envelope(as_json)["code"] == code


def test_other_route_refusals_keep_the_server_answer(mesh_env) -> None:
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=routed_device())
    mesh_env.add(
        "POST",
        APPROVE,
        status=422,
        json=error("RouteNotAllowed", "This route cannot be approved in this network."),
    )

    result = mesh_env.invoke(
        "route", "approve", DEVICE_REF, "10.1.0.0/24", "--network", NETWORK_REF, root_json=True
    )

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "RouteNotAllowed"
    assert "hint" not in envelope or envelope["hint"] is None


# ── Devices ──────────────────────────────────────────────────────────────────


def test_device_get_shows_routes_exit_node_and_peer_relay(mesh_env) -> None:
    mesh_env.add(
        "GET",
        f"{DEVICES}/{DEVICE_REF}",
        json=routed_device(
            routes=[
                route("10.1.0.0/24", by=approval(by_name="ada")),
                route("10.2.0.0/24", primary=False),
                route("10.3.0.0/24", approved=False),
                route("10.4.0.0/24", approved=False, blocked=True),
                route("10.5.0.0/24", advertised=False),
            ],
            exit_node=exit_node(
                advertised=True, approved=True, by=approval("operator", by_name="support-jo")
            ),
            peer_relay=True,
            exit_node_in_use_ref=OTHER_DEVICE_REF,
            exit_node_in_use_name="gateway",
        ),
    )

    result = mesh_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    shown = " ".join(result.stdout.split())
    for text in (
        "10.1.0.0/24 (serving; approved by ada)",
        "10.2.0.0/24 (standby; approved by person)",
        "10.3.0.0/24 (needs approval)",
        "10.4.0.0/24 (revoked)",
        "10.5.0.0/24 (approved, not advertised; approved by person)",
        f"Uses exit node gateway ({OTHER_DEVICE_REF})",
        "Exit node serving; approved by Ravenstash support",
    ):
        assert text in shown, text
    assert "support-jo" not in shown
    assert any("Exit node" in line and "serving" in line for line in result.stdout.splitlines())
    assert any("Peer relay" in line and "on" in line for line in result.stdout.splitlines())


def test_device_get_of_an_offline_device_without_routes(mesh_env) -> None:
    mesh_env.add(
        "GET",
        f"{DEVICES}/{DEVICE_REF}",
        json=routed_device(
            connected=True,
            online=False,
            routes=[route("10.1.0.0/24", primary=False)],
            exit_node=exit_node(),
        ),
    )

    result = mesh_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "10.1.0.0/24 (offline; approved by person)" in " ".join(result.stdout.split())
    lines = result.stdout.splitlines()
    assert any("Exit node" in line and line.rstrip().endswith("no") for line in lines)
    assert any("Uses exit node" in line and "none" in line for line in lines)


def test_the_route_group_lists_its_commands(mesh_env) -> None:
    result = mesh_env.invoke("route", "--help")

    assert result.exit_code == 0
    for name in ("list", "approve", "revoke"):
        assert f" {name} " in result.stdout
