"""`rvs mesh network`, `device`, and `key`: the Mesh routes of the Ravenstash API."""

import ast
import json
import re
from pathlib import Path

import pytest
from mesh_support import (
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
from rvs.mesh import context as mesh_context
from rvs.mesh.key import tag


NETWORKS = "/v0/mesh/networks"
NETWORK = f"{NETWORKS}/{NETWORK_REF}"
DEVICES = f"{NETWORK}/devices"
KEYS = f"{NETWORK}/registration-keys"


def _namespace(name: str = "acme", *, ref: str = NAMESPACE_REF, **overrides):
    item = {
        "account": {"handle": "acme", "ref": ORG_REF, "type": "organization"},
        "is_default": True,
        "name": name,
        "realm": "internal",
        "ref": ref,
    }
    item.update(overrides)
    return item


def _envelope(result) -> dict:
    return json.loads(result.stderr.strip().splitlines()[-1])


# ── Paths and references ─────────────────────────────────────────────────────


def test_mesh_paths_live_below_the_mesh_product() -> None:
    assert api.mesh_path("networks") == "/v0/mesh/networks"
    assert mesh_context.network_path(NETWORK_REF, "devices", "a/b") == (
        f"/v0/mesh/networks/{NETWORK_REF}/devices/a%2Fb"
    )
    with pytest.raises(ValueError, match="mesh_path"):
        api.mesh_path("mesh/networks")


def _docstring(node: ast.AST) -> ast.Constant | None:
    """The docstring node of a module, class, or function, if it has one."""
    if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        return None
    first = node.body[0] if node.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
        return first.value
    return None


def test_mesh_names_the_cli_command_through_the_identity() -> None:
    # Mesh ships in the insiders channel, whose command is not `rvs`: every message
    # and help text that names the command takes it from rvs.identity.COMMAND.
    # Docstrings of helpers may say rvs; a command's docstring is its help, so it
    # must not name the command.
    named = re.compile(r"\brvs\b(?![-.])")
    root = Path(__file__).resolve().parents[1] / "rvs" / "mesh"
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


def test_network_list_prints_a_table(mesh_env) -> None:
    mesh_env.add(
        "GET",
        NETWORKS,
        params={"limit": 100},
        json=page([network(), network("lab", ref=OTHER_NETWORK_REF)]),
    )

    result = mesh_env.invoke("network", "list")

    assert result.exit_code == 0, result.output
    assert "corp" in result.stdout and "lab" in result.stdout
    assert NETWORK_REF in result.stdout
    # Without a chosen account, the server's default account of the sign-in.
    assert mesh_env.requests("GET", NETWORKS)[0].url.query == b"limit=100"


def test_network_list_json_prints_the_server_objects(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))

    result = mesh_env.invoke("network", "list", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [network()]


def test_root_json_works_like_the_option(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([]))

    result = mesh_env.invoke("network", "list", root_json=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []


def test_network_list_sends_the_chosen_account(mesh_env, monkeypatch) -> None:
    monkeypatch.setenv("RVS_ACCOUNT_REF", ORG_REF)
    mesh_env.add("GET", NETWORKS, params={"account_ref": ORG_REF, "limit": 100}, json=page([]))

    result = mesh_env.invoke("network", "list")

    assert result.exit_code == 0, result.output
    assert "No Mesh networks" in result.stderr


def test_account_option_takes_an_account_reference(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"account_ref": ORG_REF, "limit": 100}, json=page([]))

    result = mesh_env.invoke("network", "list", "--account", ORG_REF)

    assert result.exit_code == 0, result.output


def test_a_token_acts_for_its_own_account(mesh_env, monkeypatch) -> None:
    monkeypatch.setenv("RVS_ACCOUNT_REF", ORG_REF)
    monkeypatch.setattr(mesh_context.control, "credential_source", lambda: "token")
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([]))

    result = mesh_env.invoke("network", "list")

    assert result.exit_code == 0, result.output
    assert mesh_env.requests("GET", NETWORKS)[0].url.query == b"limit=100"


def test_network_get_by_name_uses_the_listing(mesh_env) -> None:
    mesh_env.add(
        "GET",
        NETWORKS,
        params={"limit": 100},
        json=page([network(), network("lab", ref=OTHER_NETWORK_REF)]),
    )

    result = mesh_env.invoke("network", "get", "LAB", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ref"] == OTHER_NETWORK_REF


def test_network_get_by_reference_reads_it(mesh_env) -> None:
    mesh_env.add("GET", NETWORK, json=network())

    result = mesh_env.invoke("network", "get", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "Device approval" in result.stdout
    assert "corp-23456789" in result.stdout
    # The network embeds its account and namespace.
    assert f"acme ({ORG_REF})" in result.stdout
    assert f"acme ({NAMESPACE_REF})" in result.stdout
    assert not mesh_env.requests("GET", NETWORKS)


def test_device_get_shows_the_owner_and_key_expiry(mesh_env) -> None:
    owner = {"type": "user", "principal_id": "u-2", "handle": None, "display_label": "Grace"}
    mesh_env.add(
        "GET",
        f"{NETWORK}/devices/{DEVICE_REF}",
        json=device(owner=owner, key_expires_at="2027-07-01T10:00:00Z", future_field=1),
    )

    result = mesh_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    # A person without a handle shows their display label; unknown fields are ignored.
    assert "Grace" in result.stdout
    assert "2027-07-01" in result.stdout


def test_network_get_defaults_to_the_only_network(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))

    result = mesh_env.invoke("network", "get", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["name"] == "corp"


def test_no_network_says_how_to_create_one(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([]))

    result = mesh_env.invoke("network", "get", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "NotFound"
    assert "rvs mesh network create" in envelope["hint"]


def test_unknown_network_name_is_not_found(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))

    result = mesh_env.invoke("network", "get", "nope")

    assert result.exit_code == 1
    assert "No Mesh network nope" in result.stderr


def test_several_networks_without_a_terminal_are_a_usage_error(mesh_env) -> None:
    mesh_env.interactive(False)
    mesh_env.add(
        "GET",
        NETWORKS,
        params={"limit": 100},
        json=page([network(), network("lab", ref=OTHER_NETWORK_REF)]),
    )

    result = mesh_env.invoke("network", "get", root_json=True)

    assert result.exit_code == 2
    envelope = _envelope(result)
    assert envelope["code"] == "AmbiguousNetwork"
    assert envelope["details"] == {"matches": [NETWORK_REF, OTHER_NETWORK_REF]}


def test_several_networks_in_a_terminal_ask_which(mesh_env) -> None:
    mesh_env.interactive(True)
    mesh_env.add(
        "GET",
        NETWORKS,
        params={"limit": 100},
        json=page([network(), network("lab", ref=OTHER_NETWORK_REF)]),
    )

    result = mesh_env.invoke("network", "get", input="2\n")

    assert result.exit_code == 0, result.output
    assert f"lab ({OTHER_NETWORK_REF})" in result.stderr
    assert OTHER_NETWORK_REF in result.stdout


def test_network_create_uses_the_default_namespace(mesh_env) -> None:
    mesh_env.add(
        "GET",
        "/v0/platform/namespaces",
        any_params=True,
        json=page([_namespace("other", ref="in_bcdefghi", is_default=False), _namespace()]),
    )
    mesh_env.add("POST", NETWORKS, params={"account_ref": ORG_REF}, status=201, json=network())

    result = mesh_env.invoke(
        "network",
        "create",
        "corp",
        "--no-device-approval",
        "--key-expiry-days",
        "30",
        "--ipv4-pool",
        "100.100.0.0/16",
        "--ipv4-pool",
        "100.101.0.0/16",
    )

    assert result.exit_code == 0, result.output
    assert mesh_env.requests("GET", "/v0/platform/namespaces")[0].url.params["account_ref"] == (
        PERSONAL_REF
    )
    # The namespace's account acts, named in the query, never in the body.
    assert mesh_env.write_json("POST", NETWORKS) == {
        "name": "corp",
        "namespace_ref": NAMESPACE_REF,
        "settings": {"device_approval": False, "key_expiry_days": 30},
        "ipv4_pool": ["100.100.0.0/16", "100.101.0.0/16"],
    }
    assert "Created Mesh network corp" in result.stdout
    assert "rvs mesh up" in result.stderr


def test_network_create_takes_a_namespace_by_name(mesh_env) -> None:
    mesh_env.add(
        "GET",
        "/v0/platform/namespaces",
        any_params=True,
        json=page(
            [
                _namespace("other", ref="in_bcdefghi", is_default=False),
                _namespace(),
                _namespace("other", ref="gn_bcdefghi", realm="global"),
            ]
        ),
    )
    mesh_env.add("POST", NETWORKS, any_params=True, status=201, json=network())

    result = mesh_env.invoke("network", "create", "corp", "--namespace", "other", "--json")

    assert result.exit_code == 0, result.output
    assert mesh_env.write_json("POST", NETWORKS)["namespace_ref"] == "in_bcdefghi"
    assert json.loads(result.stdout) == network()


def test_network_create_without_beta_access_says_so(mesh_env) -> None:
    mesh_env.add("GET", "/v0/platform/namespaces", any_params=True, json=page([_namespace()]))
    mesh_env.add(
        "POST",
        NETWORKS,
        any_params=True,
        status=403,
        json=error(
            "MeshBetaAccessRequired",
            "Mesh is not turned on for this account. Contact support@ravenstash.com.",
            {"capability": "mesh.beta_access", "reason": "mesh_beta_access_required"},
        ),
    )

    result = mesh_env.invoke("network", "create", "corp", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "MeshBetaAccessRequired"
    assert envelope["message"].startswith("Mesh is not turned on")
    assert envelope["http_status"] == 403
    assert envelope["details"] == {
        "capability": "mesh.beta_access",
        "reason": "mesh_beta_access_required",
    }
    assert "private beta" in envelope["hint"]


def test_beta_refusal_reads_plainly_in_a_terminal(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    mesh_env.add(
        "POST",
        f"{NETWORK}/registration-keys",
        status=403,
        json=error("MeshBetaAccessRequired", "Mesh is not turned on for this account."),
    )

    result = mesh_env.invoke("key", "create")

    assert result.exit_code == 1
    assert "Error: Mesh is not turned on for this account." in result.stderr
    assert "private beta" in result.stderr


def test_revoked_beta_access_says_access_was_turned_off(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    mesh_env.add(
        "POST",
        f"{NETWORK}/registration-keys",
        status=403,
        json=error(
            "MeshBetaAccessRequired",
            "Mesh access is turned off for this account. Existing devices keep working, but "
            "nothing can join or change. Contact support@ravenstash.com.",
            {"capability": "mesh.beta_access", "reason": "mesh_beta_access_revoked"},
        ),
    )

    result = mesh_env.invoke("key", "create", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "MeshBetaAccessRequired"
    assert envelope["message"].startswith("Mesh access is turned off")
    assert "private beta" not in envelope["hint"]
    assert "on again" in envelope["hint"]


@pytest.mark.parametrize("reason", ["billing_suspended", "operator_block", "decision_missing"])
def test_a_beta_refusal_for_another_reason_names_it(mesh_env, reason) -> None:
    # The account is held, or Mesh has no decision for it: not a missing invitation.
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    mesh_env.add(
        "POST",
        f"{NETWORK}/registration-keys",
        status=403,
        json=error(
            "MeshBetaAccessRequired",
            "Mesh is not available for this account.",
            {"capability": "mesh.beta_access", "reason": reason},
        ),
    )

    result = mesh_env.invoke("key", "create", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "MeshBetaAccessRequired"
    assert envelope["message"] == "Mesh is not available for this account."
    assert f"({reason})" in envelope["hint"]
    assert "private beta" not in envelope["hint"]


def test_an_untagged_key_from_an_automation_says_what_to_pass(mesh_env) -> None:
    mesh_env.add(
        "POST",
        KEYS,
        status=403,
        json=error("PersonRequired", "Only a person can do this (a workload cannot)."),
    )

    result = mesh_env.invoke("key", "create", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "PersonRequired"
    assert "--tag" in envelope["hint"]


def test_an_untagged_key_from_an_enroll_token_says_to_pass_tags(mesh_env) -> None:
    refusal = error("AdminRequired", "Only a Mesh Admin of the network can do this.")
    mesh_env.add("POST", KEYS, status=403, json=refusal)

    result = mesh_env.invoke("key", "create", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "AdminRequired"
    assert envelope["message"] == "Only a Mesh Admin of the network can do this."
    assert "role enroll" in envelope["hint"]
    assert "--tag" in envelope["hint"]


def test_a_tagged_key_refused_to_a_member_keeps_the_server_message(mesh_env) -> None:
    refusal = error("AdminRequired", "Only a Mesh Admin of the network can do this.")
    mesh_env.add("POST", KEYS, status=403, json=refusal)

    result = mesh_env.invoke(
        "key", "create", "--network", NETWORK_REF, "--tag", "ci", root_json=True
    )

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "AdminRequired"
    assert "role enroll" not in (envelope.get("hint") or "")


def test_a_tag_the_credential_may_not_apply_names_tag_owners(mesh_env) -> None:
    refusal = error("TagNotOwned", "You may not apply these tags.")
    mesh_env.add("POST", KEYS, status=403, json=refusal)

    result = mesh_env.invoke(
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
        (["network", "create", "corp", "--key-expiry-days", "366"], "1<=x<=365"),
        (["network", "set", NETWORK_REF, "--key-expiry-days", "0"], "1<=x<=365"),
    ],
)
def test_day_counts_outside_the_server_range_are_usage_errors(mesh_env, arguments, option) -> None:
    result = mesh_env.invoke(*arguments)

    assert result.exit_code == 2
    assert option in result.stderr
    assert not mesh_env.requests()


def test_limit_refusal_names_the_limit(mesh_env) -> None:
    mesh_env.add("GET", "/v0/platform/namespaces", any_params=True, json=page([_namespace()]))
    mesh_env.add(
        "POST",
        NETWORKS,
        any_params=True,
        status=409,
        json=error(
            "LimitExceeded",
            "A Mesh limit was reached.",
            {"limit": "networks_per_customer", "maximum": 5},
        ),
    )

    result = mesh_env.invoke("network", "create", "corp", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "LimitExceeded"
    assert envelope["message"] == "A Mesh limit was reached (networks per customer: at most 5)."


def test_validation_errors_name_the_fields_and_the_fix(mesh_env) -> None:
    mesh_env.add("GET", "/v0/platform/namespaces", any_params=True, json=page([_namespace()]))
    mesh_env.add(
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

    result = mesh_env.invoke("network", "create", "Corp")

    assert result.exit_code == 1
    assert "The request is not valid (name: string_pattern_mismatch)." in result.stderr
    assert "--account" in result.stderr


def test_an_expired_sign_in_says_to_log_in(mesh_env) -> None:
    mesh_env.add(
        "GET",
        NETWORKS,
        params={"limit": 100},
        status=401,
        json=error("Unauthorized", "The credential is not valid."),
    )

    result = mesh_env.invoke("network", "list", root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "NotSignedIn"


def test_network_set_needs_a_change(mesh_env) -> None:
    result = mesh_env.invoke("network", "set", NETWORK_REF)

    assert result.exit_code == 2
    assert "Nothing to change" in result.stderr
    assert not mesh_env.requests()


def test_network_set_sends_only_the_changes(mesh_env) -> None:
    mesh_env.add("PATCH", NETWORK, json=network("office"))

    result = mesh_env.invoke("network", "set", NETWORK_REF, "--name", "office", "--device-approval")

    assert result.exit_code == 0, result.output
    assert mesh_env.write_json("PATCH", NETWORK) == {
        "name": "office",
        "settings": {"device_approval": True},
    }
    assert "Changed Mesh network office" in result.stdout


def test_a_pool_that_leaves_out_a_device_says_what_to_pass(mesh_env) -> None:
    mesh_env.add(
        "PATCH",
        NETWORK,
        status=422,
        json=error(
            "AddressInvalid",
            "The address is not available in this network.",
            {"reason": "pool_excludes_devices"},
        ),
    )

    result = mesh_env.invoke(
        "network", "set", NETWORK_REF, "--ipv4-pool", "100.112.0.0/16", root_json=True
    )

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "AddressInvalid"
    assert envelope["message"] == "The address is not available in this network."
    assert "--ipv4-pool" in envelope["hint"]


def test_network_delete_needs_yes_without_a_terminal(mesh_env) -> None:
    mesh_env.interactive(False)
    mesh_env.add("GET", NETWORK, json=network())

    result = mesh_env.invoke("network", "delete", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "ConfirmationRequired"
    assert not mesh_env.requests("DELETE")


def test_network_delete_asks_for_the_name(mesh_env) -> None:
    mesh_env.interactive(True)
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    mesh_env.add("DELETE", NETWORK, status=204)

    result = mesh_env.invoke("network", "delete", "corp", input="corp\n")

    assert result.exit_code == 0, result.output
    assert "removes its 2 devices" in result.stderr
    assert f"Deleted Mesh network corp ({NETWORK_REF})" in result.stdout


def test_network_delete_with_yes_prints_the_deleted_network(mesh_env) -> None:
    mesh_env.add("GET", NETWORK, json=network())
    mesh_env.add("DELETE", NETWORK, status=204)

    result = mesh_env.invoke("network", "delete", NETWORK_REF, "--yes", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == network()


# ── Devices ──────────────────────────────────────────────────────────────────


def _two_devices() -> list[dict]:
    return [
        device(),
        device("build-box", ref=OTHER_DEVICE_REF, ipv4="100.64.1.3", tags=["tag:ci"], owner=None),
    ]


def test_device_list_prints_owners_tags_and_status(mesh_env) -> None:
    mesh_env.add("GET", DEVICES, params={"limit": 100}, json=page(_two_devices(), "page-2"))
    mesh_env.add(
        "GET",
        DEVICES,
        params={"limit": 100, "cursor": "page-2"},
        json=page(
            [
                device("new", ref="md_cdefghij2345", approved=False, ipv4="100.64.1.4"),
                device("gateway", ref="md_defghijk2345", connected=True, online=True),
                # Connected, but its last report is too old to count as online.
                device("stale", ref="md_efghijkm2345", connected=True),
            ]
        ),
    )

    result = mesh_env.invoke("device", "list", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "laptop" in result.stdout and "ada" in result.stdout
    assert "tag:ci" in result.stdout
    assert "needs approval" in result.stdout
    lines = result.stdout.splitlines()
    assert any("gateway" in line and "online" in line and "now" in line for line in lines)
    assert any("stale" in line and "offline" in line for line in lines)
    # A network reference needs no lookup.
    assert not mesh_env.requests("GET", NETWORKS)


def test_device_get_by_name_or_address(mesh_env) -> None:
    mesh_env.add("GET", DEVICES, params={"limit": 100}, json=page(_two_devices()), reusable=True)

    by_name = mesh_env.invoke("device", "get", "build-box", "--network", NETWORK_REF, "--json")
    by_address = mesh_env.invoke("device", "get", "100.64.1.2", "--network", NETWORK_REF, "--json")

    assert json.loads(by_name.stdout)["ref"] == OTHER_DEVICE_REF
    assert json.loads(by_address.stdout)["ref"] == DEVICE_REF


@pytest.mark.parametrize(
    "address", ["fd7a:115c:a1e0:ab12::2", "FD7A:115C:A1E0:AB12::2", "fd7a:115c:a1e0:ab12:0:0:0:2"]
)
def test_device_get_by_ipv6_address_in_any_spelling(mesh_env, address) -> None:
    mesh_env.add("GET", DEVICES, params={"limit": 100}, json=page([device()]))

    result = mesh_env.invoke("device", "get", address, "--network", NETWORK_REF, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ref"] == DEVICE_REF


def test_device_get_by_reference_reads_it(mesh_env) -> None:
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=device())

    result = mesh_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert "Client version" in result.stdout
    assert "laptop.corp-23456789.mesh.example" in result.stdout
    assert NETWORK_REF in result.stdout


def test_unknown_device_is_not_found(mesh_env) -> None:
    mesh_env.add("GET", DEVICES, params={"limit": 100}, json=page(_two_devices()))

    result = mesh_env.invoke("device", "get", "nope", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert "rvs mesh device list" in result.stderr


def test_device_rename(mesh_env) -> None:
    mesh_env.add("GET", DEVICES, params={"limit": 100}, json=page(_two_devices()))
    mesh_env.add("PATCH", f"{DEVICES}/{DEVICE_REF}", json=device("work-laptop"))

    result = mesh_env.invoke("device", "rename", "laptop", "work-laptop", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert mesh_env.write_json("PATCH", f"{DEVICES}/{DEVICE_REF}") == {"given_name": "work-laptop"}
    assert "Renamed device laptop to work-laptop" in result.stdout


def test_device_approve(mesh_env) -> None:
    mesh_env.add("POST", f"{DEVICES}/{DEVICE_REF}/approve", json=device())

    result = mesh_env.invoke("device", "approve", DEVICE_REF, "--network", NETWORK_REF, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["approved"] is True
    # The answer names the device: an md_... ID is not read first.
    assert not mesh_env.requests("GET")


def test_device_approve_by_a_user_is_refused(mesh_env) -> None:
    mesh_env.add(
        "POST",
        f"{DEVICES}/{DEVICE_REF}/approve",
        status=403,
        json=error("AdminRequired", "Only a Mesh Admin of this network can make this change."),
    )

    result = mesh_env.invoke(
        "device", "approve", DEVICE_REF, "--network", NETWORK_REF, root_json=True
    )

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "AdminRequired"


def test_device_expire_and_remove_confirm(mesh_env) -> None:
    mesh_env.interactive(False)
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=device(), reusable=True)
    mesh_env.add("POST", f"{DEVICES}/{DEVICE_REF}/expire", json=device(expired=True))
    mesh_env.add("DELETE", f"{DEVICES}/{DEVICE_REF}", status=204)

    refused = mesh_env.invoke("device", "remove", DEVICE_REF, "--network", NETWORK_REF)
    expired = mesh_env.invoke("device", "expire", DEVICE_REF, "--network", NETWORK_REF, "--yes")
    removed = mesh_env.invoke(
        "device", "remove", DEVICE_REF, "--network", NETWORK_REF, "--yes", "--json"
    )

    assert refused.exit_code == 1
    assert "--yes" in refused.stderr
    assert expired.exit_code == 0, expired.output
    assert "Expired the key of device laptop" in expired.stdout
    assert removed.exit_code == 0, removed.output
    assert json.loads(removed.stdout)["ref"] == DEVICE_REF
    assert len(mesh_env.requests("DELETE")) == 1
    # Removing reads the device it prints; expiring with --yes asks nothing, so reads nothing.
    assert len(mesh_env.requests("GET")) == 2


# ── Registration keys ────────────────────────────────────────────────────────


def test_key_list(mesh_env) -> None:
    mesh_env.add("GET", KEYS, params={"limit": 100}, json=page([registration_key()]))

    result = mesh_env.invoke("key", "list", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert KEY_REF in result.stdout and "ci runners" in result.stdout


def test_key_create_prints_only_the_secret_on_stdout(mesh_env) -> None:
    mesh_env.add(
        "POST",
        KEYS,
        status=201,
        json={"key": registration_key(), "secret": SECRET},
    )

    result = mesh_env.invoke(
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
    # Mesh revokes the key with the sign-in that created it; the note says so.
    assert "stops working when this sign-in ends" in " ".join(result.stderr.split())
    assert "its access is saved again" in " ".join(result.stderr.split())
    # Without a control server in the answer, the command names none.
    assert "rvs-mesh up --auth-key=file:KEY_FILE" in result.stderr
    assert "--login-server" not in result.stderr
    assert mesh_env.write_json("POST", KEYS) == {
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
        ("https://control.mesh.example", " --login-server=https://control.mesh.example"),
        ("https://x/path", ""),
    ],
)
def test_key_create_shows_the_join_command_with_its_control_server(
    mesh_env, control_url, shown
) -> None:
    created = {"key": registration_key(), "secret": SECRET, "control_url": control_url}
    mesh_env.add("POST", KEYS, status=201, json=created)

    result = mesh_env.invoke("key", "create", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{SECRET}\n"
    command = "sudo rvs-mesh up --auth-key=file:KEY_FILE" + shown
    assert command in " ".join(result.stderr.split())
    if not shown:
        # A malformed control server is left out; the key exists already.
        assert "--login-server" not in result.stderr


def test_key_create_json_prints_the_key_and_its_secret(mesh_env) -> None:
    created = {"key": registration_key(), "secret": SECRET}
    mesh_env.add("POST", KEYS, status=201, json=created)

    result = mesh_env.invoke("key", "create", "--network", NETWORK_REF, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == created


def test_key_revoke_takes_a_key_reference(mesh_env) -> None:
    result = mesh_env.invoke("key", "revoke", "ci runners", "--network", NETWORK_REF)

    assert result.exit_code == 2
    assert "mk_" in result.stderr
    assert not mesh_env.requests()


def test_key_revoke(mesh_env) -> None:
    mesh_env.add("GET", f"{KEYS}/{KEY_REF}", json=registration_key())
    mesh_env.add("DELETE", f"{KEYS}/{KEY_REF}", status=204)

    result = mesh_env.invoke("key", "revoke", KEY_REF, "--network", NETWORK_REF, "--yes")

    assert result.exit_code == 0, result.output
    assert f"Revoked registration key {KEY_REF} (ci runners)" in result.stdout
    # One read of the key, not the listing.
    assert not mesh_env.requests("GET", KEYS)


def test_key_revoke_json_prints_the_revoked_key(mesh_env) -> None:
    revoked = registration_key(state="revoked", revoked_at="2026-12-04T10:00:00Z")
    mesh_env.add("GET", f"{KEYS}/{KEY_REF}", json=registration_key())
    mesh_env.add("DELETE", f"{KEYS}/{KEY_REF}", status=204)
    mesh_env.add("GET", f"{KEYS}/{KEY_REF}", json=revoked)

    result = mesh_env.invoke("key", "revoke", KEY_REF, "--network", NETWORK_REF, "--yes", "--json")

    assert result.exit_code == 0, result.output
    # A revoked key stays readable: the output is the key as the server now shows it.
    assert json.loads(result.stdout) == revoked


def test_an_already_revoked_key_is_left_alone(mesh_env) -> None:
    mesh_env.add(
        "GET",
        f"{KEYS}/{KEY_REF}",
        json=registration_key(state="revoked", revoked_at="2026-12-04T10:00:00Z"),
    )

    result = mesh_env.invoke("key", "revoke", KEY_REF, "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert f"Registration key {KEY_REF} (ci runners) is already revoked." in result.stderr
    assert not mesh_env.requests("DELETE")


def test_unknown_key_is_not_found(mesh_env) -> None:
    mesh_env.add("GET", f"{KEYS}/{KEY_REF}", status=404, json=error("NotFound", "Not found."))

    result = mesh_env.invoke("key", "revoke", KEY_REF, "--network", NETWORK_REF, "--yes")

    assert result.exit_code == 1
    assert f"No registration key {KEY_REF}" in result.stderr
    assert not mesh_env.requests("DELETE")


def test_an_unexpected_listing_is_an_invalid_response(mesh_env) -> None:
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json={"networks": []})

    result = mesh_env.invoke("network", "list", root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "InvalidResponse"
