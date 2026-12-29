"""`rvs net create|list|get|set|delete`, `device`, and `key`: their Ravenstash API routes."""

import ast
import json
import re
from pathlib import Path

import pytest
from code_support import runner
from net_support import (
    DEVICE_REF,
    KEY_REF,
    NAMESPACE_REF,
    NETWORK_REF,
    ORG_REF,
    OTHER_DEVICE_REF,
    OTHER_NETWORK_REF,
    PERSONAL_REF,
    SECRET,
    device,
    error,
    network,
    page,
    registration_key,
)
from rvs import api
from rvs.net import context as net_context
from rvs.net.key import tag


NETWORKS = "/v0/net/networks"
NETWORK = f"{NETWORKS}/{NETWORK_REF}"
DEVICES = f"{NETWORK}/devices"
KEYS = f"{NETWORK}/registration-keys"


def _envelope(result) -> dict:
    return json.loads(result.stderr.strip().splitlines()[-1])


# ── Paths and references ─────────────────────────────────────────────────────


def test_net_paths_live_below_the_net_product() -> None:
    assert api.net_path("networks") == "/v0/net/networks"
    assert net_context.network_path(NETWORK_REF, "devices", "a/b") == (
        f"/v0/net/networks/{NETWORK_REF}/devices/a%2Fb"
    )
    with pytest.raises(ValueError, match="net_path"):
        api.net_path("net/networks")


def _docstring(node: ast.AST) -> ast.Constant | None:
    """The docstring node of a module, class, or function, if it has one."""
    if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        return None
    first = node.body[0] if node.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
        return first.value
    return None


def test_net_names_the_cli_command_through_the_identity() -> None:
    # Private Networks ships in the insiders channel, whose command is not `rvs`: every message
    # and help text that names the command takes it from rvs.identity.COMMAND.
    # Docstrings of helpers may say rvs; a command's docstring is its help, so it
    # must not name the command.
    named = re.compile(r"\brvs\b(?![-.])")
    root = Path(__file__).resolve().parents[1] / "rvs" / "net"
    offenders = []
    for path in sorted(root.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        allowed = set()
        for node in ast.walk(tree):
            docstring = _docstring(node)
            is_command = isinstance(node, ast.FunctionDef) and bool(node.decorator_list)
            if docstring is not None and not is_command:
                allowed.add(id(docstring))
        offenders += [
            f"{path.name}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in allowed
            and named.search(node.value)
        ]

    assert offenders == []


@pytest.mark.parametrize(
    ("value", "expected"), [("ci", "tag:ci"), ("tag:ci", "tag:ci"), (" web ", "tag:web")]
)
def test_tags_get_their_prefix(value, expected) -> None:
    assert tag(value) == expected


# ── Networks ─────────────────────────────────────────────────────────────────


def test_network_list_prints_a_table(net_env) -> None:
    net_env.add(
        "GET",
        NETWORKS,
        params={"limit": 100},
        json=page([network(), network("lab", ref=OTHER_NETWORK_REF)]),
    )

    result = net_env.invoke("list")

    assert result.exit_code == 0, result.output
    assert "corp" in result.stdout and "lab" in result.stdout
    assert NETWORK_REF in result.stdout
    # Without a chosen account, the server's default account of the sign-in.
    assert net_env.requests("GET", NETWORKS)[0].url.query == b"limit=100"


def test_the_network_commands_have_no_group_of_their_own(net_env) -> None:
    result = net_env.invoke("network", "list", root_json=True)

    assert result.exit_code == 2
    envelope = _envelope(result)
    assert envelope["code"] == "UsageInvalid"
    assert "No such command 'network'" in envelope["message"]
    assert net_env.requests("GET", NETWORKS) == []


def test_rvs_network_is_a_hidden_alias_of_rvs_net(net_env) -> None:
    from rvs.cli import app

    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))

    result = runner.invoke(app, ["network", "list", "--json"])
    root_help = runner.invoke(app, ["--help"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [network()]
    assert root_help.exit_code == 0
    assert " network " not in root_help.output
    assert " net " not in root_help.output


def test_network_list_json_prints_the_server_objects(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))

    result = net_env.invoke("list", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [network()]


def test_root_json_works_like_the_option(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([]))

    result = net_env.invoke("list", root_json=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []


def test_network_list_sends_the_chosen_account(net_env, monkeypatch) -> None:
    monkeypatch.setenv("RVS_ACCOUNT_REF", ORG_REF)
    net_env.add("GET", NETWORKS, params={"account_ref": ORG_REF, "limit": 100}, json=page([]))

    result = net_env.invoke("list")

    assert result.exit_code == 0, result.output
    assert "No private networks" in result.stderr


def test_account_option_takes_an_account_reference(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"account_ref": ORG_REF, "limit": 100}, json=page([]))

    result = net_env.invoke("list", "--account", ORG_REF)

    assert result.exit_code == 0, result.output


def test_a_token_acts_for_its_own_account(net_env, monkeypatch) -> None:
    monkeypatch.setenv("RVS_ACCOUNT_REF", ORG_REF)
    monkeypatch.setattr(net_context.control, "credential_source", lambda: "token")
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([]))

    result = net_env.invoke("list")

    assert result.exit_code == 0, result.output
    assert net_env.requests("GET", NETWORKS)[0].url.query == b"limit=100"


def test_network_get_by_name_uses_the_listing(net_env) -> None:
    net_env.add(
        "GET",
        NETWORKS,
        params={"limit": 100},
        json=page([network(), network("lab", ref=OTHER_NETWORK_REF)]),
    )

    result = net_env.invoke("get", "LAB", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ref"] == OTHER_NETWORK_REF


def test_network_get_by_reference_reads_it(net_env) -> None:
    net_env.add("GET", NETWORK, json=network())

    result = net_env.invoke("get", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "Device approval" in result.stdout
    assert "corp-23456789" in result.stdout
    assert f"acme ({ORG_REF})" in result.stdout
    # A network belongs to its account: no namespace, which it carries for the API only.
    assert NAMESPACE_REF not in result.stdout
    assert not net_env.requests("GET", NETWORKS)


def test_device_get_shows_the_owner_and_key_expiry(net_env) -> None:
    owner = {"type": "user", "principal_id": "u-2", "handle": None, "display_label": "Grace"}
    net_env.add(
        "GET",
        f"{NETWORK}/devices/{DEVICE_REF}",
        json=device(owner=owner, key_expires_at="2027-07-01T10:00:00Z", future_field=1),
    )

    result = net_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    # A person without a handle shows their display label; unknown fields are ignored.
    assert "Grace" in result.stdout
    assert "2027-07-01" in result.stdout


def test_device_get_shows_the_names_it_asked_certificates_for(net_env) -> None:
    net_env.add(
        "GET",
        f"{NETWORK}/devices/{DEVICE_REF}",
        json=device(
            certificate_names=[
                {
                    "name": "laptop.corp.example",
                    "first_requested_at": "2026-12-27T10:00:00Z",
                    "last_requested_at": "2027-02-24T11:00:00Z",
                },
                {
                    "name": "old-name.corp.example",
                    "first_requested_at": "2026-12-20T09:00:00Z",
                    "last_requested_at": "2026-12-20T09:00:00Z",
                },
            ]
        ),
    )

    result = net_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    shown = " ".join(result.stdout.split())
    assert (
        "laptop.corp.example (first asked 2026-12-27 10:00 UTC, last asked 2027-02-24 11:00 UTC)"
    ) in shown
    assert "old-name.corp.example (asked 2026-12-20 09:00 UTC)" in shown


@pytest.mark.parametrize("fields", [{}, {"certificate_names": []}])
def test_device_get_without_certificates_has_no_line_for_them(net_env, fields) -> None:
    net_env.add("GET", f"{NETWORK}/devices/{DEVICE_REF}", json=device(**fields))

    result = net_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "Certificates" not in result.stdout


def test_network_get_defaults_to_the_only_network(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))

    result = net_env.invoke("get", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["name"] == "corp"


def test_no_network_says_how_to_create_one(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([]))

    result = net_env.invoke("get", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "NotFound"
    assert "rvs net up" in envelope["hint"]
    assert "rvs net create" in envelope["hint"]


def test_unknown_network_name_is_not_found(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))

    result = net_env.invoke("get", "nope")

    assert result.exit_code == 1
    assert "No private network nope" in result.stderr


def test_several_networks_without_a_terminal_are_a_usage_error(net_env) -> None:
    net_env.interactive(False)
    net_env.add(
        "GET",
        NETWORKS,
        params={"limit": 100},
        json=page([network(), network("lab", ref=OTHER_NETWORK_REF)]),
    )

    result = net_env.invoke("get", root_json=True)

    assert result.exit_code == 2
    envelope = _envelope(result)
    assert envelope["code"] == "AmbiguousNetwork"
    assert envelope["details"] == {"matches": [NETWORK_REF, OTHER_NETWORK_REF]}


def test_several_networks_in_a_terminal_ask_which(net_env) -> None:
    net_env.interactive(True)
    net_env.add(
        "GET",
        NETWORKS,
        params={"limit": 100},
        json=page([network(), network("lab", ref=OTHER_NETWORK_REF)]),
    )

    result = net_env.invoke("get", input="2\n")

    assert result.exit_code == 0, result.output
    assert f"lab ({OTHER_NETWORK_REF})" in result.stderr
    assert OTHER_NETWORK_REF in result.stdout


def test_network_create_creates_it_in_the_account(net_env) -> None:
    net_env.add("POST", NETWORKS, params={"account_ref": ORG_REF}, status=201, json=network())

    result = net_env.invoke(
        "create",
        "corp",
        "--account",
        ORG_REF,
        "--no-device-approval",
        "--key-expiry-days",
        "30",
        "--member-role",
        "None",
        "--ipv4-pool",
        "100.100.0.0/16",
        "--ipv4-pool",
        "100.101.0.0/16",
    )

    assert result.exit_code == 0, result.output
    # The account acts, named in the query, never in the body.
    assert net_env.write_json("POST", NETWORKS) == {
        "name": "corp",
        "settings": {"device_approval": False, "key_expiry_days": 30, "member_role": "none"},
        "ipv4_pool": ["100.100.0.0/16", "100.101.0.0/16"],
    }
    assert not net_env.requests("GET")
    assert "Created private network corp" in result.stdout
    assert "rvs net up" in result.stderr


def test_the_first_network_needs_no_name(net_env) -> None:
    net_env.add("POST", NETWORKS, status=201, json=network("main"))

    result = net_env.invoke("create", "--json")

    assert result.exit_code == 0, result.output
    assert net_env.write_json("POST", NETWORKS) == {"name": "main"}
    assert json.loads(result.stdout) == network("main")


@pytest.mark.parametrize(
    ("role", "shown"),
    [("user", "User"), ("admin", "Admin"), ("none", "none")],
)
def test_an_organization_network_shows_the_role_of_every_member(net_env, role, shown) -> None:
    item = network()
    item["settings"]["member_role"] = role
    net_env.add("GET", NETWORK, json=item)

    result = net_env.invoke("get", NETWORK_REF)

    assert result.exit_code == 0, result.output
    (row,) = [line for line in result.stdout.splitlines() if "Every member" in line]
    assert shown.casefold() in row.casefold()


def test_a_personal_network_has_no_members(net_env) -> None:
    account = {"ref": PERSONAL_REF, "handle": "ada", "type": "personal"}
    net_env.add("GET", NETWORK, json=network(account=account))

    result = net_env.invoke("get", NETWORK_REF)

    assert "Every member" not in result.stdout


def test_an_unknown_member_role_is_refused_before_a_request(net_env) -> None:
    result = net_env.invoke("set", NETWORK_REF, "--member-role", "owner")

    assert result.exit_code == 2
    assert "none, user, admin" in result.stderr
    assert not net_env.requests()


def test_network_create_without_beta_access_says_so(net_env) -> None:
    net_env.add(
        "POST",
        NETWORKS,
        any_params=True,
        status=403,
        json=error(
            "PrivateNetworksBetaAccessRequired",
            "Private Networks is not turned on for this account. Contact support@ravenstash.com.",
            {"capability": "net.beta_access", "reason": "net_beta_access_required"},
        ),
    )

    result = net_env.invoke("create", "corp", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "PrivateNetworksBetaAccessRequired"
    assert envelope["message"].startswith("Private Networks is not turned on")
    assert envelope["http_status"] == 403
    assert envelope["details"] == {
        "capability": "net.beta_access",
        "reason": "net_beta_access_required",
    }
    assert "private beta" in envelope["hint"]


def test_beta_refusal_reads_plainly_in_a_terminal(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    net_env.add(
        "POST",
        f"{NETWORK}/registration-keys",
        status=403,
        json=error(
            "PrivateNetworksBetaAccessRequired",
            "Private Networks is not turned on for this account.",
        ),
    )

    result = net_env.invoke("key", "create")

    assert result.exit_code == 1
    assert "Error: Private Networks is not turned on for this account." in result.stderr
    assert "private beta" in result.stderr


def test_revoked_beta_access_says_access_was_turned_off(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    net_env.add(
        "POST",
        f"{NETWORK}/registration-keys",
        status=403,
        json=error(
            "PrivateNetworksBetaAccessRequired",
            "Private Networks access is turned off for this account. Existing devices keep "
            "working, but nothing can join or change. Contact support@ravenstash.com.",
            {"capability": "net.beta_access", "reason": "net_beta_access_revoked"},
        ),
    )

    result = net_env.invoke("key", "create", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "PrivateNetworksBetaAccessRequired"
    assert envelope["message"].startswith("Private Networks access is turned off")
    assert "private beta" not in envelope["hint"]
    assert "on again" in envelope["hint"]


@pytest.mark.parametrize("reason", ["billing_suspended", "operator_block", "decision_missing"])
def test_a_beta_refusal_for_another_reason_names_it(net_env, reason) -> None:
    # The account is held, or Private Networks has no decision for it: not a missing invitation.
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    net_env.add(
        "POST",
        f"{NETWORK}/registration-keys",
        status=403,
        json=error(
            "PrivateNetworksBetaAccessRequired",
            "Private Networks is not available for this account.",
            {"capability": "net.beta_access", "reason": reason},
        ),
    )

    result = net_env.invoke("key", "create", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "PrivateNetworksBetaAccessRequired"
    assert envelope["message"] == "Private Networks is not available for this account."
    assert f"({reason})" in envelope["hint"]
    assert "private beta" not in envelope["hint"]


def test_an_untagged_key_from_an_automation_says_what_to_pass(net_env) -> None:
    net_env.add(
        "POST",
        KEYS,
        status=403,
        json=error("PersonRequired", "Only a person can do this (a workload cannot)."),
    )

    result = net_env.invoke("key", "create", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "PersonRequired"
    assert "--tag" in envelope["hint"]


def test_an_untagged_key_from_an_enroll_token_says_to_pass_tags(net_env) -> None:
    refusal = error("AdminRequired", "Only a Network Admin of the network can do this.")
    net_env.add("POST", KEYS, status=403, json=refusal)

    result = net_env.invoke("key", "create", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "AdminRequired"
    assert envelope["message"] == "Only a Network Admin of the network can do this."
    assert "role enroll" in envelope["hint"]
    assert "--tag" in envelope["hint"]


def test_a_tagged_key_refused_to_a_member_keeps_the_server_message(net_env) -> None:
    refusal = error("AdminRequired", "Only a Network Admin of the network can do this.")
    net_env.add("POST", KEYS, status=403, json=refusal)

    result = net_env.invoke(
        "key", "create", "--network", NETWORK_REF, "--tag", "ci", root_json=True
    )

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "AdminRequired"
    assert "role enroll" not in (envelope.get("hint") or "")


def test_a_tag_the_credential_may_not_apply_names_tag_owners(net_env) -> None:
    refusal = error("TagNotOwned", "You may not apply these tags.")
    net_env.add("POST", KEYS, status=403, json=refusal)

    result = net_env.invoke(
        "key", "create", "--network", NETWORK_REF, "--tag", "other", root_json=True
    )

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "TagNotOwned"
    assert "tagOwners" in envelope["hint"]
    assert "enrolls devices" in envelope["hint"]


@pytest.mark.parametrize(
    ("arguments", "option"),
    [
        (["key", "create", "--network", NETWORK_REF, "--expires-in-days", "91"], "1<=x<=90"),
        (["create", "corp", "--key-expiry-days", "366"], "1<=x<=365"),
        (["set", NETWORK_REF, "--key-expiry-days", "0"], "1<=x<=365"),
    ],
)
def test_day_counts_outside_the_server_range_are_usage_errors(net_env, arguments, option) -> None:
    result = net_env.invoke(*arguments)

    assert result.exit_code == 2
    assert option in result.stderr
    assert not net_env.requests()


def test_limit_refusal_names_the_limit(net_env) -> None:
    net_env.add(
        "POST",
        NETWORKS,
        any_params=True,
        status=409,
        json=error(
            "LimitReached",
            "A Private Networks limit was reached.",
            {"name": "networks_per_customer", "limit": 3, "used": 3},
        ),
    )

    result = net_env.invoke("create", "corp", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "LimitReached"
    assert (
        envelope["message"]
        == "A Private Networks limit was reached (networks per customer: at most 3)."
    )


def test_validation_errors_name_the_fields_and_the_fix(net_env) -> None:
    net_env.add(
        "POST",
        NETWORKS,
        any_params=True,
        status=422,
        json=error(
            "ValidationFailed",
            "The request is not valid.",
            {
                "reason": "account_required",
                "errors": [{"location": ["body", "name"], "type": "string_pattern_mismatch"}],
            },
        ),
    )

    result = net_env.invoke("create", "Corp")

    assert result.exit_code == 1
    assert "The network name is not valid." in result.stderr
    assert "lowercase letters" in result.stderr
    assert "string_pattern_mismatch" not in result.stderr
    assert "--account" in result.stderr


def test_an_expired_sign_in_says_to_log_in(net_env) -> None:
    net_env.add(
        "GET",
        NETWORKS,
        params={"limit": 100},
        status=401,
        json=error("Unauthorized", "The credential is not valid."),
    )

    result = net_env.invoke("list", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "NotSignedIn"
    assert "auth login" in envelope["hint"]


def test_network_set_needs_a_change(net_env) -> None:
    result = net_env.invoke("set", NETWORK_REF)

    assert result.exit_code == 2
    assert "Nothing to change" in result.stderr
    assert not net_env.requests()


def test_network_set_sends_only_the_changes(net_env) -> None:
    net_env.add("PATCH", NETWORK, json=network("office"))

    result = net_env.invoke("set", NETWORK_REF, "--name", "office", "--device-approval")

    assert result.exit_code == 0, result.output
    assert net_env.write_json("PATCH", NETWORK) == {
        "name": "office",
        "settings": {"device_approval": True},
    }
    assert "Changed private network office" in result.stdout


@pytest.mark.parametrize(
    ("reason", "hint"),
    [("pool_excludes_devices", "every device"), ("pool_overlaps_routes", "net route revoke")],
)
def test_a_pool_that_does_not_fit_says_what_to_pass(net_env, reason, hint) -> None:
    net_env.add(
        "PATCH",
        NETWORK,
        status=422,
        json=error(
            "AddressInvalid",
            "The address is not available in this network.",
            {"reason": reason},
        ),
    )

    result = net_env.invoke("set", NETWORK_REF, "--ipv4-pool", "100.112.0.0/16", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "AddressInvalid"
    assert envelope["message"] == "The address is not available in this network."
    assert "--ipv4-pool" in envelope["hint"]
    assert hint in envelope["hint"]


def test_network_delete_needs_yes_without_a_terminal(net_env) -> None:
    net_env.interactive(False)
    net_env.add("GET", NETWORK, json=network())

    result = net_env.invoke("delete", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "ConfirmationRequired"
    assert not net_env.requests("DELETE")


def test_network_delete_asks_for_the_name(net_env) -> None:
    net_env.interactive(True)
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    net_env.add("DELETE", NETWORK, status=204)

    result = net_env.invoke("delete", "corp", input="corp\n")

    assert result.exit_code == 0, result.output
    assert "removes its 2 devices" in result.stderr
    assert f"Deleted private network corp ({NETWORK_REF})" in result.stdout


def test_network_delete_with_yes_prints_the_deleted_network(net_env) -> None:
    net_env.add("GET", NETWORK, json=network())
    net_env.add("DELETE", NETWORK, status=204)

    result = net_env.invoke("delete", NETWORK_REF, "--yes", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == network()


# ── Devices ──────────────────────────────────────────────────────────────────


def _two_devices() -> list[dict]:
    return [
        device(),
        device("build-box", ref=OTHER_DEVICE_REF, ipv4="100.64.1.3", tags=["tag:ci"], owner=None),
    ]


def test_device_list_prints_owners_tags_and_status(net_env) -> None:
    net_env.add("GET", DEVICES, params={"limit": 100}, json=page(_two_devices(), "page-2"))
    net_env.add(
        "GET",
        DEVICES,
        params={"limit": 100, "cursor": "page-2"},
        json=page(
            [
                device("new", ref="nd_cdefghij2345", approved=False, ipv4="100.64.1.4"),
                device("gateway", ref="nd_defghijk2345", connected=True, online=True),
                # Connected, but its last report is too old to count as online.
                device("stale", ref="nd_efghijkm2345", connected=True),
            ]
        ),
    )

    result = net_env.invoke("device", "list", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "laptop" in result.stdout and "ada" in result.stdout
    assert "tag:ci" in result.stdout
    assert "needs approval" in result.stdout
    lines = result.stdout.splitlines()
    assert any("gateway" in line and "online" in line and "now" in line for line in lines)
    assert any("stale" in line and "offline" in line for line in lines)
    # A network reference needs no lookup.
    assert not net_env.requests("GET", NETWORKS)


def test_device_get_by_name_or_address(net_env) -> None:
    net_env.add("GET", DEVICES, params={"limit": 100}, json=page(_two_devices()), reusable=True)

    by_name = net_env.invoke("device", "get", "build-box", "--network", NETWORK_REF, "--json")
    by_address = net_env.invoke("device", "get", "100.64.1.2", "--network", NETWORK_REF, "--json")

    assert json.loads(by_name.stdout)["ref"] == OTHER_DEVICE_REF
    assert json.loads(by_address.stdout)["ref"] == DEVICE_REF


@pytest.mark.parametrize(
    "address", ["fd7a:115c:a1e0:ab12::2", "FD7A:115C:A1E0:AB12::2", "fd7a:115c:a1e0:ab12:0:0:0:2"]
)
def test_device_get_by_ipv6_address_in_any_spelling(net_env, address) -> None:
    net_env.add("GET", DEVICES, params={"limit": 100}, json=page([device()]))

    result = net_env.invoke("device", "get", address, "--network", NETWORK_REF, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ref"] == DEVICE_REF


def test_device_get_by_reference_reads_it(net_env) -> None:
    net_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=device())

    result = net_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "Client version" in result.stdout
    assert "laptop.corp-23456789.net.example" in result.stdout
    assert NETWORK_REF in result.stdout


def test_unknown_device_is_not_found(net_env) -> None:
    net_env.add("GET", DEVICES, params={"limit": 100}, json=page(_two_devices()))

    result = net_env.invoke("device", "get", "nope", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert "rvs net device list" in result.stderr


def test_device_rename(net_env) -> None:
    net_env.add("GET", DEVICES, params={"limit": 100}, json=page(_two_devices()))
    net_env.add("PATCH", f"{DEVICES}/{DEVICE_REF}", json=device("work-laptop"))

    result = net_env.invoke("device", "rename", "laptop", "work-laptop", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert net_env.write_json("PATCH", f"{DEVICES}/{DEVICE_REF}") == {"given_name": "work-laptop"}
    assert "Renamed device laptop to work-laptop" in result.stdout


META = "/v0/net/meta"
HTTPS_META = {"features": ["networks", "https_certificates"]}


def _https_names(name: str) -> dict:
    return {"https_name": name, "https_dns_name": f"{name}.corp-23456789.net.example"}


@pytest.mark.parametrize("answer", ["y", "n"])
def test_device_rename_https_asks_first(net_env, answer) -> None:
    net_env.interactive(True)
    before = {**device(), **_https_names("calm-otter")}
    net_env.add("GET", DEVICES, params={"limit": 100}, json=page([before]))
    net_env.add("GET", META, json=HTTPS_META)
    if answer == "y":
        net_env.add("PATCH", f"{DEVICES}/{DEVICE_REF}", json={**device(), **_https_names("shop")})

    result = net_env.invoke(
        "device",
        "rename",
        "laptop",
        "shop",
        "--https",
        "--network",
        NETWORK_REF,
        input=f"{answer}\n",
    )

    said = " ".join((result.stdout + result.stderr).split())
    assert "What the device serves over HTTPS stops" in said
    assert "own name" not in said
    if answer == "n":
        assert result.exit_code == 1
        assert not net_env.requests("PATCH")
        return
    assert result.exit_code == 0, result.output
    assert net_env.write_json("PATCH", f"{DEVICES}/{DEVICE_REF}") == {"https_name": "shop"}
    assert "The HTTPS name of laptop is shop.corp-23456789.net.example" in said


@pytest.mark.parametrize("yes", [False, True])
def test_device_rename_https_to_its_own_name(net_env, yes) -> None:
    net_env.add("GET", DEVICES, params={"limit": 100}, json=page([device()]))
    net_env.add("GET", META, json=HTTPS_META)
    if yes:
        net_env.add("PATCH", f"{DEVICES}/{DEVICE_REF}", json={**device(), **_https_names("laptop")})
    command = ["device", "rename", "laptop", "laptop", "--https", "--network", NETWORK_REF]

    result = net_env.invoke(*command, *(["--yes", "--json"] if yes else []))

    assert "It is also the device's own name." in " ".join(result.stderr.split())
    if yes:
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["https_name"] == "laptop"
    else:  # nobody to ask without a terminal
        assert result.exit_code == 1
        assert not net_env.requests("PATCH")


def test_device_rename_https_needs_a_server_that_offers_it(net_env) -> None:
    net_env.add("GET", DEVICES, params={"limit": 100}, json=page([device()]))
    net_env.add("GET", META, json={"features": ["networks"]})

    result = net_env.invoke(
        "device", "rename", "laptop", "shop", "--https", "--network", NETWORK_REF, root_json=True
    )

    assert result.exit_code == 1
    assert "FeatureNotEnabled" in result.output + result.stderr
    assert not net_env.requests("PATCH")


def test_device_get_shows_the_https_name(net_env) -> None:
    net_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json={**device(), **_https_names("calm-otter")})

    result = net_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "calm-otter.corp-23456789.net.example" in result.stdout


@pytest.mark.parametrize("on", [True, False])
def test_device_set_subdomains(net_env, on) -> None:
    net_env.add("GET", META, json={"features": ["networks", "device_subdomains"]})
    net_env.add("PATCH", f"{DEVICES}/{DEVICE_REF}", json={**device(), "subdomains": on})

    option = "--subdomains" if on else "--no-subdomains"
    result = net_env.invoke("device", "set", DEVICE_REF, option, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert net_env.write_json("PATCH", f"{DEVICES}/{DEVICE_REF}") == {"subdomains": on}
    said = " ".join(result.stdout.split())
    assert (" no longer lead to laptop" in said) is not on
    assert " lead to laptop" in said


def test_device_set_needs_an_option_and_a_server_that_offers_it(net_env) -> None:
    result = net_env.invoke("device", "set", DEVICE_REF, "--network", NETWORK_REF)
    assert result.exit_code == 2
    assert "Nothing to change" in result.output + result.stderr

    net_env.add("GET", META, json={"features": ["networks"]})
    result = net_env.invoke("device", "set", DEVICE_REF, "--subdomains", "--network", NETWORK_REF)
    assert result.exit_code == 1
    assert not net_env.requests("PATCH")


def test_device_get_shows_whether_names_below_its_own_lead_to_it(net_env) -> None:
    net_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json={**device(), "subdomains": True})

    result = net_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)

    assert any(
        line.split() == ["Subdomains", "on"]
        for line in result.stdout.replace(":", " ").splitlines()
    )


def test_device_approve(net_env) -> None:
    net_env.add("POST", f"{DEVICES}/{DEVICE_REF}/approve", json=device())

    result = net_env.invoke("device", "approve", DEVICE_REF, "--network", NETWORK_REF, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["approved"] is True
    # The answer names the device: an nd_... ID is not read first.
    assert not net_env.requests("GET")


def test_device_approve_by_a_user_is_refused(net_env) -> None:
    net_env.add(
        "POST",
        f"{DEVICES}/{DEVICE_REF}/approve",
        status=403,
        json=error("AdminRequired", "Only a Network Admin of this network can make this change."),
    )

    result = net_env.invoke(
        "device", "approve", DEVICE_REF, "--network", NETWORK_REF, root_json=True
    )

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "AdminRequired"


def test_device_expire_and_remove_confirm(net_env) -> None:
    net_env.interactive(False)
    net_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=device(), reusable=True)
    net_env.add("POST", f"{DEVICES}/{DEVICE_REF}/expire", json=device(expired=True))
    net_env.add("DELETE", f"{DEVICES}/{DEVICE_REF}", status=204)

    refused = net_env.invoke("device", "remove", DEVICE_REF, "--network", NETWORK_REF)
    expired = net_env.invoke("device", "expire", DEVICE_REF, "--network", NETWORK_REF, "--yes")
    removed = net_env.invoke(
        "device", "remove", DEVICE_REF, "--network", NETWORK_REF, "--yes", "--json"
    )

    assert refused.exit_code == 1
    assert "--yes" in refused.stderr
    assert expired.exit_code == 0, expired.output
    assert "Expired the key of device laptop" in expired.stdout
    assert removed.exit_code == 0, removed.output
    assert json.loads(removed.stdout)["ref"] == DEVICE_REF
    assert len(net_env.requests("DELETE")) == 1
    # Removing reads the device it prints; expiring with --yes asks nothing, so reads nothing.
    assert len(net_env.requests("GET")) == 2


# ── Registration keys ────────────────────────────────────────────────────────


def test_key_list(net_env) -> None:
    net_env.add("GET", KEYS, params={"limit": 100}, json=page([registration_key()]))

    result = net_env.invoke("key", "list", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert KEY_REF in result.stdout and "ci runners" in result.stdout


def test_key_create_prints_only_the_secret_on_stdout(net_env) -> None:
    net_env.add(
        "POST",
        KEYS,
        status=201,
        json={"key": registration_key(), "secret": SECRET},
    )

    result = net_env.invoke(
        "key",
        "create",
        "--network",
        NETWORK_REF,
        "--reusable",
        "--ephemeral",
        "--tag",
        "ci",
        "--tag",
        "tag:web",
        "--expires-in-days",
        "7",
        "-d",
        "ci runners",
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{SECRET}\n"
    assert SECRET not in result.stderr
    assert "shown only now" in result.stderr
    # Private Networks revokes the key with the sign-in that created it; the note says so.
    assert "stops working when this sign-in ends" in " ".join(result.stderr.split())
    assert "its access is saved again" in " ".join(result.stderr.split())
    # Without a control server in the answer, the command names none.
    assert "rvs-net up --auth-key=file:KEY_FILE" in result.stderr
    assert "--login-server" not in result.stderr
    assert net_env.write_json("POST", KEYS) == {
        "reusable": True,
        "ephemeral": True,
        "pre_approved": False,
        "tags": ["tag:ci", "tag:web"],
        "expires_in_days": 7,
        "description": "ci runners",
    }


@pytest.mark.parametrize(
    ("control_url", "shown"),
    [
        ("https://control.net.example", " --login-server=https://control.net.example"),
        ("https://x/path", ""),
    ],
)
def test_key_create_shows_the_join_command_with_its_control_server(
    net_env, control_url, shown
) -> None:
    created = {"key": registration_key(), "secret": SECRET, "control_url": control_url}
    net_env.add("POST", KEYS, status=201, json=created)

    result = net_env.invoke("key", "create", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{SECRET}\n"
    command = "sudo rvs-net up --auth-key=file:KEY_FILE" + shown
    assert command in " ".join(result.stderr.split())
    if not shown:
        # A malformed control server is left out; the key exists already.
        assert "--login-server" not in result.stderr


def test_key_create_json_prints_the_key_and_its_secret(net_env) -> None:
    created = {"key": registration_key(), "secret": SECRET}
    net_env.add("POST", KEYS, status=201, json=created)

    result = net_env.invoke("key", "create", "--network", NETWORK_REF, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == created


def test_key_revoke_takes_a_key_reference(net_env) -> None:
    result = net_env.invoke("key", "revoke", "ci runners", "--network", NETWORK_REF)

    assert result.exit_code == 2
    assert "nk_" in result.stderr
    assert not net_env.requests()


def test_key_revoke(net_env) -> None:
    net_env.add("GET", f"{KEYS}/{KEY_REF}", json=registration_key())
    net_env.add("DELETE", f"{KEYS}/{KEY_REF}", status=204)

    result = net_env.invoke("key", "revoke", KEY_REF, "--network", NETWORK_REF, "--yes")

    assert result.exit_code == 0, result.output
    assert f"Revoked registration key {KEY_REF} (ci runners)" in result.stdout
    # One read of the key, not the listing.
    assert not net_env.requests("GET", KEYS)


def test_key_revoke_json_prints_the_revoked_key(net_env) -> None:
    revoked = registration_key(state="revoked", revoked_at="2026-12-04T10:00:00Z")
    net_env.add("GET", f"{KEYS}/{KEY_REF}", json=registration_key())
    net_env.add("DELETE", f"{KEYS}/{KEY_REF}", status=204)
    net_env.add("GET", f"{KEYS}/{KEY_REF}", json=revoked)

    result = net_env.invoke("key", "revoke", KEY_REF, "--network", NETWORK_REF, "--yes", "--json")

    assert result.exit_code == 0, result.output
    # A revoked key stays readable: the output is the key as the server now shows it.
    assert json.loads(result.stdout) == revoked


def test_an_already_revoked_key_is_left_alone(net_env) -> None:
    net_env.add(
        "GET",
        f"{KEYS}/{KEY_REF}",
        json=registration_key(state="revoked", revoked_at="2026-12-04T10:00:00Z"),
    )

    result = net_env.invoke("key", "revoke", KEY_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert f"Registration key {KEY_REF} (ci runners) is already revoked." in result.stderr
    assert not net_env.requests("DELETE")


def test_unknown_key_is_not_found(net_env) -> None:
    net_env.add("GET", f"{KEYS}/{KEY_REF}", status=404, json=error("NotFound", "Not found."))

    result = net_env.invoke("key", "revoke", KEY_REF, "--network", NETWORK_REF, "--yes")

    assert result.exit_code == 1
    assert f"No registration key {KEY_REF}" in result.stderr
    assert not net_env.requests("DELETE")


def test_an_unexpected_listing_is_an_invalid_response(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"limit": 100}, json={"networks": []})

    result = net_env.invoke("list", root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "InvalidResponse"
