"""`rvs net dns`: a network's Private Networks DNS settings, and `rvs-net dns status`."""

import json
import os

import pytest
from net_support import DEVICE_REF, NETWORK_REF, device, error, network, page
from rvs.net.dns import parse_record, parse_route


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX programs")
NETWORKS = "/v0/net/networks"
DNS = f"{NETWORKS}/{NETWORK_REF}/dns"
META = "/v0/net/meta"


def dns_settings(**overrides):
    """A network's Private Networks DNS settings as Private Networks answers them."""
    item = {
        "network_ref": NETWORK_REF,
        "revision": 4,
        "label": "amber-falcon",
        "domain": "amber-falcon.net.example",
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
    # Not a device's name: the server says what is wrong with it.
    assert parse_record("db=100.64.0") == {"name": "db", "type": "A", "value": "100.64.0"}
    assert parse_record("wiki = laptop") == {"name": "wiki", "device": "laptop"}
    assert parse_record("wiki=42") == {"name": "wiki", "device": "42"}


# ── get ──────────────────────────────────────────────────────────────────────


def test_get_shows_the_settings_routes_and_records(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    net_env.add(
        "GET",
        DNS,
        json=dns_settings(
            resolvers=["9.9.9.9"],
            routes=[{"domain": "corp.example", "resolvers": ["100.64.0.2:5353"]}],
            search_domains=["corp.example"],
            extra_records=[{"name": "db", "type": "A", "value": "100.64.0.9"}],
        ),
    )

    result = net_env.invoke("dns", "get")

    assert result.exit_code == 0, result.output
    for text in (
        "amber-falcon",
        "change it once",
        "DEVICE.amber-falcon.net.example",
        "9.9.9.9 (fallbacks)",
        "corp.example",
        "100.64.0.2:5353",
        "db.amber-falcon.net.example",
        "100.64.0.9",
    ):
        assert text in result.stdout, text


def test_get_prints_the_servers_object_as_json(net_env) -> None:
    settings = dns_settings(
        enabled=False, label_changeable=False, label_changed_at="2026-12-10T00:00:00Z"
    )
    net_env.add("GET", DNS, json=settings)

    result = net_env.invoke("dns", "get", "--network", NETWORK_REF, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == settings
    # A network reference needs no lookup.
    assert not net_env.requests("GET", NETWORKS)


def test_get_says_when_net_dns_is_off_and_the_label_changed(net_env) -> None:
    net_env.add(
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

    result = net_env.invoke("dns", "get", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "off (devices get no Private Networks DNS settings)" in result.stdout
    assert "changed 2026-12-10" in result.stdout
    assert "1.1.1.1" in result.stdout and "fallbacks" not in result.stdout


def test_get_without_resolvers_keeps_each_devices_own(net_env) -> None:
    net_env.add("GET", DNS, json=dns_settings(label_changeable=False))

    result = net_env.invoke("dns", "get", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "none (each device's own)" in result.stdout
    assert "change it once" not in result.stdout


@pytest.mark.parametrize(
    ("fields", "shown"),
    [
        ({"https_certificates": True, "https_certificates_available": True}, "on"),
        ({"https_certificates": False, "https_certificates_available": True}, "off"),
        (
            {"https_certificates": False, "https_certificates_available": False},
            "off (not available yet)",
        ),
        (
            {"https_certificates": True, "https_certificates_available": False},
            "on (this server gives out none now)",
        ),
        (
            {
                "https_certificates": True,
                "https_certificates_available": True,
                "enabled": False,
            },
            "on (needs Private Networks DNS)",
        ),
    ],
)
def test_get_says_whether_https_certificates_are_on(net_env, fields, shown) -> None:
    net_env.add("GET", DNS, json=dns_settings(**fields))

    result = net_env.invoke("dns", "get", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    (line,) = [line for line in result.stdout.splitlines() if "HTTPS certificates" in line]
    assert line.split("HTTPS certificates")[1].strip() == shown


def test_get_from_a_server_without_https_certificates_says_nothing_about_them(net_env) -> None:
    net_env.add("GET", DNS, json=dns_settings())

    result = net_env.invoke("dns", "get", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "HTTPS" not in result.output


# ── labels ───────────────────────────────────────────────────────────────────


def test_labels_lists_free_labels(net_env) -> None:
    net_env.add("GET", f"{DNS}/label-suggestions", json={"labels": ["quiet-harbor", "azure-otter"]})

    result = net_env.invoke("dns", "labels", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "quiet-harbor" in result.stdout and "azure-otter" in result.stdout
    assert "rvs net dns set --label" in result.stderr


def test_labels_as_json_and_when_none_are_free(net_env) -> None:
    net_env.add("GET", f"{DNS}/label-suggestions", json={"labels": ["quiet-harbor"]})
    result = net_env.invoke("dns", "labels", "--network", NETWORK_REF, root_json=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"labels": ["quiet-harbor"]}

    net_env.add("GET", f"{DNS}/label-suggestions", json={"labels": []})
    result = net_env.invoke("dns", "labels", "--network", NETWORK_REF)
    assert result.exit_code == 0, result.output
    assert "No free labels" in result.stderr


# ── set ──────────────────────────────────────────────────────────────────────


def test_set_sends_only_what_changes(net_env) -> None:
    changed = dns_settings(override_local_dns=True, resolvers=["9.9.9.9", "1.1.1.1"], revision=5)
    net_env.add("GET", DNS, json=dns_settings())
    net_env.add("PATCH", DNS, json=changed)

    result = net_env.invoke(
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
    assert net_env.write_json("PATCH", DNS) == {
        "expected_revision": 4,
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
    assert f"Changed the Private Networks DNS settings of {NETWORK_REF}" in result.stdout


def test_set_a_record_that_follows_a_device(net_env) -> None:
    follows = {"type": "A", "device_ref": DEVICE_REF}
    changed = dns_settings(
        revision=5,
        extra_records=[
            {"name": "wiki", "value": "100.64.0.2", "device_name": "laptop", **follows},
            {"name": "old", "value": "", "device_name": None, **follows},
        ],
    )
    net_env.add("GET", META, json={"features": ["networks", "device_records"]})
    net_env.add(
        "GET", f"{NETWORKS}/{NETWORK_REF}/devices", params={"limit": 100}, json=page([device()])
    )
    net_env.add("GET", DNS, json=dns_settings())
    net_env.add("PATCH", DNS, json=changed)

    result = net_env.invoke(
        "dns", "set", "--network", NETWORK_REF,
        "--record", "wiki=laptop", "--record", "db=100.64.0.9", "--record", "shop=laptop",
    )  # fmt: skip

    assert result.exit_code == 0, result.output
    assert net_env.write_json("PATCH", DNS)["extra_records"] == [
        {"name": "wiki", "device_ref": DEVICE_REF},
        {"name": "db", "type": "A", "value": "100.64.0.9"},
        {"name": "shop", "device_ref": DEVICE_REF},
    ]
    assert len(net_env.requests("GET", f"{NETWORKS}/{NETWORK_REF}/devices")) == 1
    assert "100.64.0.2 (laptop)" in result.stdout
    assert "its device was removed" in result.stdout


def test_a_record_of_a_device_needs_a_server_that_offers_it(net_env) -> None:
    net_env.add("GET", META, json={"features": ["networks"]})

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--record", "wiki=laptop")

    assert result.exit_code == 1
    assert "DNS records that follow a device" in " ".join((result.stdout + result.stderr).split())
    assert not net_env.requests("PATCH")


def test_set_clears_lists_and_turns_net_dns_off(net_env) -> None:
    net_env.add("GET", DNS, json=dns_settings(revision=9))
    net_env.add("PATCH", DNS, json=dns_settings(enabled=False, revision=10))

    result = net_env.invoke(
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
    assert net_env.write_json("PATCH", DNS) == {
        "expected_revision": 9,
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
def test_set_usage_errors_send_nothing(net_env, arguments, message) -> None:
    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, *arguments)

    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert not net_env.requests()


# ── set --https ──────────────────────────────────────────────────────────────


def _https(
    net_env, *, on: bool, available: bool = True, meta=True, role: str | None = "admin", **fields
) -> None:
    """A server that offers HTTPS certificates, and the network's stored choice.

    Without *meta* its features are not read, without *role* not the caller's role.
    """
    if meta:
        net_env.add("GET", META, json={"features": ["networks", "https_certificates"]})
    if role is not None:
        net_env.add("GET", f"{NETWORKS}/{NETWORK_REF}", json=network(role=role))
    net_env.add(
        "GET",
        DNS,
        json=dns_settings(https_certificates=on, https_certificates_available=available, **fields),
    )


def _https_changed(net_env, *, on: bool, **fields) -> None:
    net_env.add(
        "PATCH",
        DNS,
        json=dns_settings(
            https_certificates=on, https_certificates_available=True, revision=5, **fields
        ),
    )


PUBLIC_NAMES = (
    "Names become public.",
    "public logs, for good",
    "calm-otter.amber-falcon.net.example",
    "not the device's own name",
    "rvs net device rename DEVICE NEW-NAME --https",
    "does not remove a name from the logs",
)


STOPS = (
    "What `rvs net serve` shows over HTTPS in this network stops at once.",
    "programs that use certificate files go on until the certificate ends",
)


def _said(result) -> str:
    return " ".join(result.stderr.split())


def test_set_https_says_that_names_become_public_and_asks(net_env) -> None:
    net_env.interactive()
    _https(net_env, on=False)
    _https_changed(net_env, on=True)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--https", input="y\n")

    assert result.exit_code == 0, result.output
    for text in PUBLIC_NAMES:
        assert text in _said(result), text
    assert "Turn on HTTPS certificates?" in result.stderr
    # Only the choice itself: every other setting stays as it is.
    assert net_env.write_json("PATCH", DNS) == {"expected_revision": 4, "https_certificates": True}


def test_set_https_with_yes_still_says_that_names_become_public(net_env) -> None:
    _https(net_env, on=False)
    _https_changed(net_env, on=True)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--https", "--yes")

    assert result.exit_code == 0, result.output
    for text in PUBLIC_NAMES:
        assert text in _said(result), text
    assert "Turn on HTTPS certificates?" not in result.stderr
    assert net_env.write_json("PATCH", DNS) == {"expected_revision": 4, "https_certificates": True}


def test_set_https_names_the_label_that_the_same_command_sets(net_env) -> None:
    _https(net_env, on=False)
    _https_changed(net_env, on=True)

    result = net_env.invoke(
        "dns", "set", "--network", NETWORK_REF, "--https", "--label", "quiet-harbor", "--yes"
    )

    assert result.exit_code == 0, result.output
    assert "calm-otter.quiet-harbor.net.example" in _said(result)


def test_set_no_https_says_what_stops_and_asks(net_env) -> None:
    net_env.interactive()
    _https(net_env, on=True)
    _https_changed(net_env, on=False)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--no-https", input="y\n")

    assert result.exit_code == 0, result.output
    for text in STOPS:
        assert text in _said(result), text
    assert "Turn off HTTPS certificates?" in result.stderr
    assert "Names become public" not in result.stderr
    assert net_env.write_json("PATCH", DNS) == {"expected_revision": 4, "https_certificates": False}


@pytest.mark.parametrize(("option", "stored"), [("--https", False), ("--no-https", True)])
def test_a_no_changes_nothing_not_even_the_other_options(net_env, option, stored) -> None:
    net_env.interactive()
    _https(net_env, on=stored)

    result = net_env.invoke(
        "dns", "set", "--network", NETWORK_REF, option, "--disable", input="n\n"
    )

    assert result.exit_code == 1
    assert not net_env.requests("PATCH")


@pytest.mark.parametrize(("option", "stored"), [("--https", False), ("--no-https", True)])
def test_https_without_a_terminal_needs_yes(net_env, option, stored) -> None:
    _https(net_env, on=stored)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, option, root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "ConfirmationRequired"
    assert "--yes" in _envelope(result)["message"]
    assert not net_env.requests("PATCH")


@pytest.mark.parametrize(("option", "stored"), [("--https", True), ("--no-https", False)])
def test_https_that_is_already_so_asks_nothing(net_env, option, stored) -> None:
    _https(net_env, on=stored, role=None)
    _https_changed(net_env, on=stored)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, option)

    assert result.exit_code == 0, result.output
    assert "Names become public" not in result.stderr
    assert "stops at once" not in result.stderr


@pytest.mark.parametrize(("typed", "written"), [("y\n", 1), ("n\n", 0)])
def test_a_new_label_asks_while_https_certificates_are_on(net_env, typed, written) -> None:
    net_env.interactive()
    _https(net_env, on=True, meta=False)
    if written:
        _https_changed(net_env, on=True, label="calm-otter")

    result = net_env.invoke(
        "dns", "set", "--network", NETWORK_REF, "--label", "calm-otter", input=typed
    )

    assert result.exit_code == (0 if written else 1), result.output
    assert "The label is part of every certificate's name." in _said(result)
    assert "run it again on each device" in _said(result)
    assert "Change the label?" in result.stderr
    assert len(net_env.requests("PATCH")) == written


@pytest.mark.parametrize("fields", [{"on": False}, {"on": True, "enabled": False}])
def test_a_new_label_asks_nothing_when_nothing_is_served_over_https(net_env, fields) -> None:
    _https(net_env, meta=False, role=None, **fields)
    _https_changed(net_env, label="calm-otter", **fields)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--label", "calm-otter")

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("meta", [{"features": ["networks"]}, {}])
@pytest.mark.parametrize("option", ["--https", "--no-https"])
def test_a_server_without_https_certificates_is_sent_nothing(net_env, option, meta) -> None:
    net_env.add("GET", META, json=meta)

    result = net_env.invoke(
        "dns", "set", "--network", NETWORK_REF, option, "--disable", "--yes", root_json=True
    )

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "FeatureNotEnabled"
    assert "does not offer HTTPS certificates" in envelope["message"]
    assert not net_env.requests("PATCH")


def test_other_changes_do_not_ask_the_server_for_its_features(net_env) -> None:
    net_env.add("GET", DNS, json=dns_settings())
    net_env.add("PATCH", DNS, json=dns_settings(enabled=False, revision=5))

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--disable")

    assert result.exit_code == 0, result.output
    assert not net_env.requests("GET", META)
    assert "https_certificates" not in net_env.write_json("PATCH", DNS)


@pytest.mark.parametrize(("typed", "written"), [("y\n", 1), ("n\n", 0)])
def test_turning_dns_off_asks_too_while_https_certificates_are_on(net_env, typed, written) -> None:
    net_env.interactive()
    _https(net_env, on=True, meta=False)
    if written:
        _https_changed(net_env, on=True, enabled=False)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--disable", input=typed)

    assert "HTTPS certificates need Private Networks DNS." in _said(result)
    for text in STOPS:
        assert text in _said(result), text
    assert "Turn off Private Networks DNS?" in result.stderr
    assert len(net_env.requests("PATCH")) == written
    if written:
        assert net_env.write_json("PATCH", DNS) == {"expected_revision": 4, "enabled": False}


def test_turning_dns_and_https_off_together_asks_once(net_env) -> None:
    net_env.interactive()
    _https(net_env, on=True)
    _https_changed(net_env, on=False, enabled=False)

    result = net_env.invoke(
        "dns", "set", "--network", NETWORK_REF, "--disable", "--no-https", input="y\n"
    )

    assert result.exit_code == 0, result.output
    assert "Turn off HTTPS certificates?" in result.stderr
    assert "Turn off Private Networks DNS?" not in result.stderr


@pytest.mark.parametrize("fields", [{"on": False}, {"on": True, "enabled": False}])
def test_turning_dns_off_asks_nothing_when_nothing_is_served_over_https(net_env, fields) -> None:
    _https(net_env, **fields, meta=False, role=None)
    _https_changed(net_env, on=fields["on"], enabled=False)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--disable")

    assert result.exit_code == 0, result.output
    assert "stops at once" not in result.stderr


@pytest.mark.parametrize("named", [NETWORK_REF, "corp"])
@pytest.mark.parametrize(
    ("option", "stored"), [("--https", False), ("--no-https", True), ("--disable", True)]
)
def test_only_a_network_admin_is_asked(net_env, option, stored, named) -> None:
    net_env.interactive()
    by_ref = named == NETWORK_REF
    _https(net_env, on=stored, meta=option != "--disable", role="user" if by_ref else None)
    if not by_ref:
        net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network(role="user")]))

    result = net_env.invoke("dns", "set", "--network", named, option, input="y\n")

    assert result.exit_code == 1
    assert "Only a Network Admin of the network can do this." in _said(result)
    assert "Names become public" not in result.stderr
    assert "stops at once" not in result.stderr
    assert not net_env.requests("PATCH")


def test_https_that_the_server_does_not_give_out_yet_is_not_asked_about(net_env) -> None:
    net_env.interactive()
    _https(net_env, on=False, available=False, role=None)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--https", input="y\n")

    assert result.exit_code == 1
    assert "HTTPS certificates are not available on this server yet." in _said(result)
    assert "Names become public" not in result.stderr
    assert not net_env.requests("PATCH")


def test_https_turns_off_on_a_server_that_gives_out_none_any_more(net_env) -> None:
    _https(net_env, on=True, available=False)
    _https_changed(net_env, on=False)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--no-https", "--yes")

    assert result.exit_code == 0, result.output
    assert net_env.write_json("PATCH", DNS) == {"expected_revision": 4, "https_certificates": False}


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
        # A route under the network's own domain.
        ({"reason": "dns_reserved_domain"}, "not valid", "answers its own domain"),
    ],
)
def test_dns_validation_errors_get_a_hint(net_env, details, shown, hint) -> None:
    net_env.add("GET", DNS, json=dns_settings())
    net_env.add(
        "PATCH",
        DNS,
        status=422,
        json=error("ValidationFailed", "The request is not valid.", details),
    )

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--resolver", "x")

    assert result.exit_code == 1
    assert shown in result.stderr
    assert hint in result.stderr


@pytest.mark.parametrize(
    ("code", "details", "hint"),
    [
        ("NameConflict", {"reason": "dns_label"}, "rvs net dns labels"),
        ("NameConflict", {"reason": "device_name"}, "rename one of them"),
        ("DnsLabelAlreadyChanged", None, "changes only once"),
    ],
)
def test_label_and_name_conflicts_get_a_hint(net_env, code, details, hint) -> None:
    net_env.add("GET", DNS, json=dns_settings())
    net_env.add("PATCH", DNS, status=409, json=error(code, "Refused by Private Networks.", details))

    result = net_env.invoke(
        "dns", "set", "--network", NETWORK_REF, "--label", "quiet-harbor", root_json=True
    )

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == code
    assert envelope["message"] == "Refused by Private Networks."
    assert hint in envelope["hint"]


def test_other_name_conflicts_keep_the_server_answer(net_env) -> None:
    net_env.add("GET", DNS, json=dns_settings())
    net_env.add("PATCH", DNS, status=409, json=error("NameConflict", "The name is already in use."))

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--disable", root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "NameConflict"


def test_a_change_made_meanwhile_is_refused_with_a_hint(net_env) -> None:
    net_env.add("GET", DNS, json=dns_settings(revision=7))
    net_env.add(
        "PATCH",
        DNS,
        status=409,
        json=error("RevisionConflict", "This changed since you read it.", {"current_revision": 8}),
    )

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--disable", root_json=True)

    assert result.exit_code == 1
    assert net_env.write_json("PATCH", DNS) == {"expected_revision": 7, "enabled": False}
    envelope = _envelope(result)
    assert envelope["code"] == "RevisionConflict"
    assert "rvs net dns get" in envelope["hint"]


def test_settings_without_a_revision_are_an_invalid_response(net_env) -> None:
    settings = dns_settings()
    del settings["revision"]
    net_env.add("GET", DNS, json=settings)

    result = net_env.invoke("dns", "set", "--network", NETWORK_REF, "--disable", root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "InvalidResponse"
    assert not net_env.requests("PATCH")


# ── status ───────────────────────────────────────────────────────────────────


@POSIX
def test_status_runs_rvs_net_dns_status_with_every_argument(net_env) -> None:
    net_env.fake_client(exit_code=4)

    result = net_env.invoke("dns", "status", "--all", "--json", "--help")

    assert result.exit_code == 4
    assert net_env.runs() == [{"arguments": ["dns", "status", "--all", "--json", "--help"]}]
    assert not net_env.requests()


def test_status_needs_rvs_net(net_env) -> None:
    net_env.no_client()

    result = net_env.invoke("dns", "status")

    assert result.exit_code == 1
    assert "rvs-net is not installed" in result.stderr


def test_the_dns_group_lists_its_commands(net_env) -> None:
    result = net_env.invoke("dns", "--help")

    assert result.exit_code == 0
    for name in ("get", "set", "labels", "status"):
        assert f" {name} " in result.stdout
