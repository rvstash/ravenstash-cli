"""`rvs mesh dns`: a network's Mesh DNS settings, and `rvs-mesh dns status`."""

import json
import os

import pytest
from mesh_support import NETWORK_REF, error, network, page
from rvs.mesh.dns import parse_record, parse_route


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX programs")
NETWORKS = "/v0/mesh/networks"
DNS = f"{NETWORKS}/{NETWORK_REF}/dns"


def dns_settings(**overrides):
    """A network's Mesh DNS settings as Mesh answers them."""
    item = {
        "network_ref": NETWORK_REF,
        "version": 4,
        "label": "amber-falcon",
        "domain": "amber-falcon.mesh.example",
        "label_changeable": True,
        "label_changed_at": None,
        "enabled": True,
        "override_local_dns": False,
        "resolvers": [],
        "routes": [],
        "search_domains": [],
        "extra_records": [],
        "updated_at": "2026-12-18T10:00:00Z",
    }
    item.update(overrides)
    return item


def _envelope(result) -> dict:
    return json.loads(result.stderr.strip().splitlines()[-1])


# ── Parsing ──────────────────────────────────────────────────────────────────


def test_routes_and_records_parse() -> None:
    assert parse_route(" corp.example = 10.0.0.53, [fd00::53]:5353 ,") == {
        "domain": "corp.example",
        "resolvers": ["10.0.0.53", "[fd00::53]:5353"],
    }
    assert parse_route("lab=https://9.9.9.9/dns-query?x=1")["resolvers"] == [
        "https://9.9.9.9/dns-query?x=1"
    ]
    assert parse_record("db=100.64.0.9") == {"name": "db", "type": "A", "value": "100.64.0.9"}
    assert parse_record("db = fd00::9") == {"name": "db", "type": "AAAA", "value": "fd00::9"}


# ── get ──────────────────────────────────────────────────────────────────────


def test_get_shows_the_settings_routes_and_records(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    mesh_env.add(
        "GET",
        DNS,
        json=dns_settings(
            resolvers=["9.9.9.9"],
            routes=[{"domain": "corp.example", "resolvers": ["100.64.0.2:5353"]}],
            search_domains=["corp.example"],
            extra_records=[{"name": "db", "type": "A", "value": "100.64.0.9"}],
        ),
    )

    result = mesh_env.invoke("dns", "get")

    assert result.exit_code == 0, result.output
    for text in (
        "amber-falcon",
        "change it once",
        "DEVICE.amber-falcon.mesh.example",
        "9.9.9.9 (fallbacks)",
        "corp.example",
        "100.64.0.2:5353",
        "db.amber-falcon.mesh.example",
        "100.64.0.9",
    ):
        assert text in result.stdout, text


def test_get_prints_the_servers_object_as_json(mesh_env) -> None:
    settings = dns_settings(
        enabled=False, label_changeable=False, label_changed_at="2026-12-10T00:00:00Z"
    )
    mesh_env.add("GET", DNS, json=settings)

    result = mesh_env.invoke("dns", "get", "--network", NETWORK_REF, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == settings
    # A network reference needs no lookup.
    assert not mesh_env.requests("GET", NETWORKS)


def test_get_says_when_mesh_dns_is_off_and_the_label_changed(mesh_env) -> None:
    mesh_env.add(
        "GET",
        DNS,
        json=dns_settings(
            enabled=False,
            override_local_dns=True,
            resolvers=["1.1.1.1"],
            label_changeable=False,
            label_changed_at="2026-12-10T00:00:00Z",
        ),
    )

    result = mesh_env.invoke("dns", "get", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "off (devices get no Mesh DNS settings)" in result.stdout
    assert "changed 2026-12-10" in result.stdout
    assert "1.1.1.1" in result.stdout and "fallbacks" not in result.stdout


def test_get_without_resolvers_keeps_each_devices_own(mesh_env) -> None:
    mesh_env.add("GET", DNS, json=dns_settings(label_changeable=False))

    result = mesh_env.invoke("dns", "get", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "none (each device's own)" in result.stdout
    assert "change it once" not in result.stdout


# ── labels ───────────────────────────────────────────────────────────────────


def test_labels_lists_free_labels(mesh_env) -> None:
    mesh_env.add(
        "GET", f"{DNS}/label-suggestions", json={"labels": ["quiet-harbor", "azure-otter"]}
    )

    result = mesh_env.invoke("dns", "labels", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "quiet-harbor" in result.stdout and "azure-otter" in result.stdout
    assert "rvs mesh dns set --label" in result.stderr


def test_labels_as_json_and_when_none_are_free(mesh_env) -> None:
    mesh_env.add("GET", f"{DNS}/label-suggestions", json={"labels": ["quiet-harbor"]})
    result = mesh_env.invoke("dns", "labels", "--network", NETWORK_REF, root_json=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"labels": ["quiet-harbor"]}

    mesh_env.add("GET", f"{DNS}/label-suggestions", json={"labels": []})
    result = mesh_env.invoke("dns", "labels", "--network", NETWORK_REF)
    assert result.exit_code == 0, result.output
    assert "No free labels" in result.stderr


# ── set ──────────────────────────────────────────────────────────────────────


def test_set_sends_only_what_changes(mesh_env) -> None:
    changed = dns_settings(override_local_dns=True, resolvers=["9.9.9.9", "1.1.1.1"], version=5)
    mesh_env.add("GET", DNS, json=dns_settings())
    mesh_env.add("PATCH", DNS, json=changed)

    result = mesh_env.invoke(
        "dns",
        "set",
        "--network",
        NETWORK_REF,
        "--enable",
        "--override-local-dns",
        "--resolver",
        "9.9.9.9",
        "--resolver",
        "1.1.1.1",
        "--route",
        "corp.example=100.64.0.2:5353,10.0.0.53",
        "--search-domain",
        "corp.example",
        "--record",
        "db=100.64.0.9",
        "--record",
        "db=fdd2:10c2:5cbe:1::9",
        "--label",
        "quiet-harbor",
    )

    assert result.exit_code == 0, result.output
    assert mesh_env.write_json("PATCH", DNS) == {
        "expected_version": 4,
        "label": "quiet-harbor",
        "enabled": True,
        "override_local_dns": True,
        "resolvers": ["9.9.9.9", "1.1.1.1"],
        "routes": [{"domain": "corp.example", "resolvers": ["100.64.0.2:5353", "10.0.0.53"]}],
        "search_domains": ["corp.example"],
        "extra_records": [
            {"name": "db", "type": "A", "value": "100.64.0.9"},
            {"name": "db", "type": "AAAA", "value": "fdd2:10c2:5cbe:1::9"},
        ],
    }
    assert f"Changed the Mesh DNS settings of {NETWORK_REF}" in result.stdout


def test_set_clears_lists_and_turns_mesh_dns_off(mesh_env) -> None:
    mesh_env.add("GET", DNS, json=dns_settings(version=9))
    mesh_env.add("PATCH", DNS, json=dns_settings(enabled=False, version=10))

    result = mesh_env.invoke(
        "dns",
        "set",
        "--network",
        NETWORK_REF,
        "--disable",
        "--no-override-local-dns",
        "--clear-resolvers",
        "--clear-routes",
        "--clear-search-domains",
        "--clear-records",
        "--json",
    )

    assert result.exit_code == 0, result.output
    assert mesh_env.write_json("PATCH", DNS) == {
        "expected_version": 9,
        "enabled": False,
        "override_local_dns": False,
        "resolvers": [],
        "routes": [],
        "search_domains": [],
        "extra_records": [],
    }
    assert json.loads(result.stdout)["enabled"] is False


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ((), "Nothing to change"),
        (("--resolver", "9.9.9.9", "--clear-resolvers"), "either --resolver or --clear-resolvers"),
        (("--record", "db=1.2.3.4", "--clear-records"), "either --record or --clear-records"),
        (("--route", "corp.example"), "DOMAIN=RESOLVER"),
        (("--route", "=10.0.0.53"), "DOMAIN=RESOLVER"),
        (("--route", "corp.example=,"), "DOMAIN=RESOLVER"),
        (("--record", "db"), "NAME=ADDRESS"),
        (("--record", "=1.2.3.4"), "NAME=ADDRESS"),
    ],
)
def test_set_usage_errors_send_nothing(mesh_env, arguments, message) -> None:
    result = mesh_env.invoke("dns", "set", "--network", NETWORK_REF, *arguments)

    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert not mesh_env.requests()


# ── Refusals ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("details", "shown", "hint"),
    [
        (
            {"errors": [{"location": ["body", "resolvers", 0], "type": "dns_resolver"}]},
            "resolvers.0: dns_resolver",
            "https:// URL whose host",
        ),
        (
            {
                "errors": [
                    {"location": ["body", "routes", 0, "domain"], "type": "dns_reserved_domain"}
                ]
            },
            "routes.0.domain: dns_reserved_domain",
            "reverse zones",
        ),
        (
            {"errors": [{"location": ["body", "extra_records", 0], "type": "dns_record_value"}]},
            "extra_records.0: dns_record_value",
            "NAME=ADDRESS",
        ),
        ({"reason": "dns_override_without_resolvers"}, "not valid", "--override-local-dns"),
        ({"reason": "dns_duplicate_route"}, "not valid", "--route domain once"),
    ],
)
def test_dns_validation_errors_get_a_hint(mesh_env, details, shown, hint) -> None:
    mesh_env.add("GET", DNS, json=dns_settings())
    mesh_env.add(
        "PATCH",
        DNS,
        status=422,
        json=error("ValidationFailed", "The request is not valid.", details),
    )

    result = mesh_env.invoke("dns", "set", "--network", NETWORK_REF, "--resolver", "x")

    assert result.exit_code == 1
    assert shown in result.stderr
    assert hint in result.stderr


@pytest.mark.parametrize(
    ("code", "details", "hint"),
    [
        ("NameConflict", {"reason": "dns_label"}, "rvs mesh dns labels"),
        ("NameConflict", {"reason": "device_name"}, "rename one of them"),
        ("DnsLabelAlreadyChanged", None, "changes only once"),
    ],
)
def test_label_and_name_conflicts_get_a_hint(mesh_env, code, details, hint) -> None:
    mesh_env.add("GET", DNS, json=dns_settings())
    mesh_env.add("PATCH", DNS, status=409, json=error(code, "Refused by Mesh.", details))

    result = mesh_env.invoke(
        "dns", "set", "--network", NETWORK_REF, "--label", "quiet-harbor", root_json=True
    )

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == code
    assert envelope["message"] == "Refused by Mesh."
    assert hint in envelope["hint"]


def test_other_name_conflicts_keep_the_server_answer(mesh_env) -> None:
    mesh_env.add("GET", DNS, json=dns_settings())
    mesh_env.add(
        "PATCH", DNS, status=409, json=error("NameConflict", "The name is already in use.")
    )

    result = mesh_env.invoke("dns", "set", "--network", NETWORK_REF, "--disable", root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "NameConflict"


def test_a_change_made_meanwhile_is_refused_with_a_hint(mesh_env) -> None:
    mesh_env.add("GET", DNS, json=dns_settings(version=7))
    mesh_env.add(
        "PATCH",
        DNS,
        status=409,
        json=error("DnsVersionConflict", "The DNS settings changed since you read them."),
    )

    result = mesh_env.invoke("dns", "set", "--network", NETWORK_REF, "--disable", root_json=True)

    assert result.exit_code == 1
    assert mesh_env.write_json("PATCH", DNS) == {"expected_version": 7, "enabled": False}
    envelope = _envelope(result)
    assert envelope["code"] == "DnsVersionConflict"
    assert "rvs mesh dns get" in envelope["hint"]


def test_settings_without_a_version_are_an_invalid_response(mesh_env) -> None:
    settings = dns_settings()
    del settings["version"]
    mesh_env.add("GET", DNS, json=settings)

    result = mesh_env.invoke("dns", "set", "--network", NETWORK_REF, "--disable", root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "InvalidResponse"
    assert not mesh_env.requests("PATCH")


# ── status ───────────────────────────────────────────────────────────────────


@POSIX
def test_status_runs_rvs_mesh_dns_status_with_every_argument(mesh_env) -> None:
    mesh_env.fake_client(exit_code=4)

    result = mesh_env.invoke("dns", "status", "--all", "--json", "--help")

    assert result.exit_code == 4
    assert mesh_env.runs() == [{"arguments": ["dns", "status", "--all", "--json", "--help"]}]
    assert not mesh_env.requests()


def test_status_needs_rvs_mesh(mesh_env) -> None:
    mesh_env.no_client()

    result = mesh_env.invoke("dns", "status")

    assert result.exit_code == 1
    assert "rvs-mesh is not installed" in result.stderr


def test_the_dns_group_lists_its_commands(mesh_env) -> None:
    result = mesh_env.invoke("dns", "--help")

    assert result.exit_code == 0
    for name in ("get", "set", "labels", "status"):
        assert f" {name} " in result.stdout
