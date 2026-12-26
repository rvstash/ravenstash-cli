"""`rvs code webhook ... --namespace`: the webhooks of a namespace."""

import json
from typing import Any

import pytest
from code_support import CODE_META, NAMESPACE_REF, ORG_REF, CodeEnv, error, namespace, page
from code_support import validate_output as validate
from code_webhook_support import SECRET, delivery, hook


NAMESPACES = "/v0/platform/namespaces"
BASE = f"/v0/code/namespaces/{NAMESPACE_REF}"
GLOBAL_REF = "gn_abcdefgh"


@pytest.fixture(autouse=True)
def _fixed_now(monkeypatch) -> None:
    from datetime import UTC, datetime

    from rvs.code import discussion

    monkeypatch.setattr(discussion, "_now", lambda: datetime(2026, 12, 17, 12, 0, tzinfo=UTC))


def namespaces(
    env: CodeEnv, *items: dict[str, Any], account_ref: str | None = None, realm: str = "all"
) -> None:
    params: dict[str, Any] = {"realm": realm, "limit": 100}
    if account_ref:
        params["account_ref"] = account_ref
    env.add("GET", NAMESPACES, params=params, json=page(list(items) or [namespace()]))


def ns_delivery(identifier: str = "wd_1", **overrides: Any) -> dict[str, Any]:
    return delivery(identifier, **{"repository_ref": "cr_23456789", **overrides})


# ── Selecting the namespace ──────────────────────────────────────────────────


def test_list_by_name(code_env: CodeEnv) -> None:
    namespaces(code_env)
    code_env.add("GET", f"{BASE}/webhooks", params={"limit": 30}, json=page([hook(1)]))

    result = code_env.invoke("webhook", "list", "--namespace", "ACME")

    assert result.exit_code == 0, result.output
    assert "https://ci.example.test/hooks/1" in result.stdout


def test_a_reference_needs_no_lookup(code_env: CodeEnv) -> None:
    code_env.add(
        "GET", f"/v0/code/namespaces/{GLOBAL_REF}/webhooks", params={"limit": 30}, json=page([])
    )

    result = code_env.invoke("webhook", "list", "--namespace", GLOBAL_REF)

    assert result.exit_code == 0, result.output
    assert f"No webhooks in namespace {GLOBAL_REF}." in result.stderr
    assert code_env.requests("GET", NAMESPACES) == []


def test_an_internal_namespace_wins_over_a_global_name(code_env: CodeEnv) -> None:
    both = (namespace("acme", ref=GLOBAL_REF, realm="global"), namespace("acme"))
    namespaces(code_env, *both)
    code_env.add("GET", f"{BASE}/webhooks", params={"limit": 30}, json=page([]))
    namespaces(code_env, *both, realm="global")
    code_env.add(
        "GET", f"/v0/code/namespaces/{GLOBAL_REF}/webhooks", params={"limit": 30}, json=page([])
    )

    bare = code_env.invoke("webhook", "list", "--namespace", "acme")
    named = code_env.invoke("webhook", "list", "--namespace", "global:acme")

    assert "No webhooks in namespace acme." in bare.stderr
    assert "No webhooks in namespace global:acme." in named.stderr


def test_the_selected_account_narrows_the_lookup(code_env: CodeEnv) -> None:
    namespaces(code_env, namespace(), account_ref=ORG_REF, realm="internal")
    code_env.add("GET", f"{BASE}/webhooks", params={"limit": 30}, json=page([]))

    result = code_env.invoke(
        "webhook", "list", "--namespace", "internal:acme", "--account", ORG_REF
    )

    assert result.exit_code == 0, result.output


def test_an_unknown_namespace_is_not_found(code_env: CodeEnv) -> None:
    namespaces(code_env)

    result = code_env.invoke("webhook", "list", "--namespace", "nope")

    assert result.exit_code == 1
    assert "No namespace nope you can use." in result.stderr
    assert "in_... or gn_... reference" in result.stderr


def test_a_name_in_several_accounts_is_ambiguous(code_env: CodeEnv) -> None:
    namespaces(
        code_env,
        namespace(),
        namespace("acme", ref="in_bcdefghi", account_ref="ac_456789ab", account_handle="other"),
    )

    result = code_env.invoke("webhook", "list", "--namespace", "acme")

    assert result.exit_code == 1
    assert "exists in several of your accounts: acme, other" in result.stderr


@pytest.mark.parametrize("value", ["acme/widget", "global:", "internal:"])
def test_an_invalid_namespace_value_is_a_usage_error(code_env: CodeEnv, value: str) -> None:
    result = code_env.invoke("webhook", "list", "--namespace", value)

    assert result.exit_code == 2
    assert "for --namespace" in result.stderr
    assert code_env.requests() == []


def test_repo_and_namespace_exclude_each_other(code_env: CodeEnv) -> None:
    result = code_env.invoke("webhook", "list", "-R", "acme/widget", "--namespace", "acme")

    assert result.exit_code == 2
    assert "Pass either --repo or --namespace, not both." in result.stderr
    assert code_env.requests() == []


def test_namespace_webhooks_need_the_webhooks_feature(code_env: CodeEnv) -> None:
    features = [name for name in CODE_META["features"] if name != "webhooks"]
    code_env.write_profile(code_meta={**CODE_META, "features": features})

    result = code_env.invoke("webhook", "list", "--namespace", NAMESPACE_REF)

    assert result.exit_code == 1
    assert code_env.requests() == []


# ── create / edit / delete ───────────────────────────────────────────────────


def test_create_prints_the_generated_secret_once(code_env: CodeEnv) -> None:
    namespaces(code_env)
    code_env.add(
        "POST",
        f"{BASE}/webhooks",
        match_json={
            "url": "https://ci.example.test/hooks/1",
            "events": ["*"],
            "active": True,
            "generate_secret": True,
        },
        status=201,
        json={"webhook": hook(1, events=["*"]), "secret": SECRET},
    )

    result = code_env.invoke(
        "webhook",
        "create",
        "--namespace",
        "acme",
        "--url",
        "https://ci.example.test/hooks/1",
        "-e",
        "*",
    )

    assert result.exit_code == 0, result.output
    assert f"Secret: {SECRET}" in result.stdout
    assert "Copy the secret now" in result.stderr


def test_create_at_the_limit_explains_it(code_env: CodeEnv) -> None:
    code_env.add(
        "POST",
        f"{BASE}/webhooks",
        status=422,
        json=error(
            "ValidationFailed",
            "Too many webhooks.",
            details={"errors": [{"type": "webhook_limit", "loc": ["body"], "msg": "limit"}]},
        ),
    )

    result = code_env.invoke(
        "webhook",
        "create",
        "--namespace",
        NAMESPACE_REF,
        "--url",
        "https://x.example.test",
        "-e",
        "push",
    )

    assert result.exit_code == 1
    assert f"Delete a webhook namespace {NAMESPACE_REF} no longer needs first" in result.stderr


@pytest.mark.parametrize(
    ("status", "kind", "hint"),
    [
        (403, "DeveloperSessionRequired", "auth login` session"),
        (403, "Forbidden", "Only the namespace's Admins manage its webhooks."),
        (409, "Conflict", "The namespace is being deleted."),
    ],
)
def test_refusals_are_explained(code_env: CodeEnv, status: int, kind: str, hint: str) -> None:
    code_env.add("PATCH", f"{BASE}/webhooks/1", status=status, json=error(kind, "Refused"))

    result = code_env.invoke("webhook", "edit", "1", "--inactive", "--namespace", NAMESPACE_REF)

    assert result.exit_code == 1
    assert hint in result.stderr


def test_edit_and_delete(code_env: CodeEnv) -> None:
    code_env.add(
        "PATCH",
        f"{BASE}/webhooks/1",
        match_json={"active": False},
        json={"webhook": hook(1, active=False), "secret": None},
    )
    code_env.add("GET", f"{BASE}/webhooks/1", json=hook(1))
    code_env.add("DELETE", f"{BASE}/webhooks/1", status=204)

    edited = code_env.invoke("webhook", "edit", "1", "--inactive", "--namespace", NAMESPACE_REF)
    deleted = code_env.invoke("webhook", "delete", "1", "--yes", "--namespace", NAMESPACE_REF)

    assert edited.exit_code == 0, edited.output
    assert "Updated webhook 1" in edited.stderr + edited.stdout
    assert deleted.exit_code == 0, deleted.output
    assert f"Deleted webhook 1 from namespace {NAMESPACE_REF}" in deleted.stderr + deleted.stdout


# ── deliveries ───────────────────────────────────────────────────────────────


def test_deliveries_name_the_git_repository(code_env: CodeEnv, terminal) -> None:
    code_env.add(
        "GET",
        f"{BASE}/webhooks/1/deliveries",
        params={"limit": 30},
        json=page(
            [
                ns_delivery("wd_1"),
                ns_delivery("wd_2", kind="ping", event="ping", action=None, repository_ref=None),
            ]
        ),
    )

    result = code_env.invoke("webhook", "deliveries", "1", "--namespace", NAMESPACE_REF)

    assert result.exit_code == 0, result.output
    assert "REPOSITORY" in result.stdout
    assert "cr_23456789" in result.stdout


def test_deliveries_json_has_the_repository_ref(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        f"{BASE}/webhooks/1/deliveries",
        params={"limit": 30},
        json=page([ns_delivery()]),
    )
    every = (
        "action,attempts,createdAt,deliveredAt,durationMs,errorClass,event,id,kind,"
        "nextAttemptAt,redeliveryOf,repositoryRef,responseStatus,status"
    )

    result = code_env.invoke(
        "webhook", "deliveries", "1", "--namespace", NAMESPACE_REF, "--json", every
    )
    repo = code_env.invoke(
        "webhook", "deliveries", "1", "-R", "acme/widget", "--json", "repositoryRef"
    )

    assert result.exit_code == 0, result.output
    (item,) = validate(result.stdout, "namespace-webhook-delivery", array=True)
    assert item["repositoryRef"] == "cr_23456789"
    assert repo.exit_code == 2
    assert 'Unknown JSON field: "repositoryRef"' in repo.stderr


def test_ping_and_redeliver(code_env: CodeEnv) -> None:
    code_env.add(
        "POST",
        f"{BASE}/webhooks/1/ping",
        status=202,
        json=ns_delivery("wd_9", kind="ping", repository_ref=None),
    )
    code_env.add(
        "POST",
        f"{BASE}/webhooks/1/deliveries/wd_1/redeliver",
        status=202,
        json=ns_delivery("wd_10", kind="redelivery", redelivery_of="wd_1"),
    )

    ping = code_env.invoke("webhook", "ping", "1", "--namespace", NAMESPACE_REF, root_json=True)
    again = code_env.invoke("webhook", "redeliver", "1", "wd_1", "--namespace", NAMESPACE_REF)

    assert ping.exit_code == 0, ping.output
    assert json.loads(ping.stdout)["repositoryRef"] is None
    assert again.exit_code == 0, again.output
    assert "Queued delivery wd_10, repeating wd_1" in again.stderr + again.stdout


def test_a_redelivery_of_a_departed_repository_is_explained(code_env: CodeEnv) -> None:
    code_env.add(
        "POST",
        f"{BASE}/webhooks/1/deliveries/wd_1/redeliver",
        status=409,
        json=error("Conflict", "Cannot redeliver."),
    )

    result = code_env.invoke("webhook", "redeliver", "1", "wd_1", "--namespace", NAMESPACE_REF)

    assert result.exit_code == 1
    assert "has left the namespace or was deleted" in result.stderr
