"""`rvs code webhook`: webhooks, their secrets, and their deliveries."""

import json
from typing import Any

import pytest
from code_support import CODE_META, REPO_REF, CodeEnv, error, git_repository, page, validate_output


BASE = f"/v0/code/repositories/{REPO_REF}"
SECRET = "whsec_generated_secret_value"


def hook(number: int = 1, **overrides: Any) -> dict[str, Any]:
    item = {
        "number": number,
        "url": f"https://ci.example.test/hooks/{number}",
        "url_host": "ci.example.test",
        "events": ["push", "pull_request"],
        "active": True,
        "disabled_reason": None,
        "consecutive_failures": 0,
        "last_delivery_at": "2026-12-17T10:00:00Z",
        "last_outcome": "success",
        "payload_version": 1,
        "secret_set": True,
        "created_at": "2026-12-01T10:00:00Z",
        "updated_at": "2026-12-01T10:00:00Z",
    }
    item.update(overrides)
    return item


def delivery(identifier: str = "wd_1", **overrides: Any) -> dict[str, Any]:
    item = {
        "id": identifier,
        "event": "pull_request",
        "action": "opened",
        "kind": "event",
        "redelivery_of": None,
        "state": "succeeded",
        "attempts": 1,
        "next_attempt_at": None,
        "created_at": "2026-12-17T10:00:00Z",
        "finished_at": "2026-12-17T10:00:01Z",
        "response_status": 200,
        "error_class": None,
        "duration_ms": 120,
    }
    item.update(overrides)
    return item


@pytest.fixture(autouse=True)
def _fixed_now(monkeypatch) -> None:
    from datetime import UTC, datetime

    from rvs.code import discussion

    monkeypatch.setattr(discussion, "_now", lambda: datetime(2026, 12, 17, 12, 0, tzinfo=UTC))


def resolved(env: CodeEnv) -> None:
    env.resolve("acme/widget", repository=git_repository())


# ── list ─────────────────────────────────────────────────────────────────────


def test_list_prints_a_table(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/webhooks",
        params={"limit": 30},
        json=page([hook(1), hook(2, active=False, last_outcome=None, last_delivery_at=None)]),
    )

    result = code_env.invoke("webhook", "list", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    rows = result.stdout.splitlines()
    first = next(row for row in rows if "hooks/1" in row)
    assert "push, pull_request" in first and "yes" in first
    assert "success about 2 hours ago" in first
    assert " no" in next(row for row in rows if "hooks/2" in row)


def test_list_json_and_empty(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/webhooks", params={"limit": 5}, json=page([hook()]))
    result = code_env.invoke(
        "webhook", "list", "-R", "acme/widget", "-L", "5", "--json", "id,urlHost"
    )
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == [{"id": 1, "urlHost": "ci.example.test"}]

    resolved(code_env)
    code_env.add("GET", f"{BASE}/webhooks", params={"limit": 30}, json=page([hook()]))
    result = code_env.invoke("webhook", "list", "-R", "acme/widget", root_json=True)
    assert result.exit_code == 0, result.stderr
    validate_output(result.stdout, "webhook", array=True)

    resolved(code_env)
    code_env.add("GET", f"{BASE}/webhooks", params={"limit": 30}, json=page([]))
    result = code_env.invoke("webhook", "list", "-R", "acme/widget")
    assert result.exit_code == 0
    assert "No webhooks in acme/widget." in result.stderr


def test_api_tokens_get_a_hint(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/webhooks",
        params={"limit": 30},
        status=403,
        json=error("DeveloperSessionRequired", "This route needs a developer session"),
    )

    result = code_env.invoke("webhook", "list", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "DeveloperSessionRequired"
    assert "rvs auth login" in envelope["hint"]


def test_other_refusals_keep_their_code(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/webhooks",
        params={"limit": 30},
        status=403,
        json=error("Forbidden", "Not authorized"),
    )

    result = code_env.invoke("webhook", "list", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "PermissionDenied"
    assert envelope["hint"] is None


def test_webhooks_need_the_server_feature(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    result = code_env.invoke("webhook", "list", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "FeatureNotEnabled"


# ── create ───────────────────────────────────────────────────────────────────


def test_create_prints_the_generated_secret_once(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/webhooks",
        status=201,
        match_json={
            "url": "https://ci.example.test/hooks/1",
            "events": ["push", "pull_request", "issues"],
            "active": True,
            "generate_secret": True,
        },
        json={"webhook": hook(), "secret": SECRET},
    )

    result = code_env.invoke(
        "webhook", "create", "-R", "acme/widget", "--url", "https://ci.example.test/hooks/1",
        "-e", "push,pull_request", "--events", "issues",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert "Created webhook 1 for https://ci.example.test/hooks/1" in result.stdout
    assert result.stdout.count(SECRET) == 1
    assert f"Secret: {SECRET}" in result.stdout
    assert "Copy the secret now" in result.stderr


def test_create_json_carries_the_secret(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("POST", f"{BASE}/webhooks", status=201, json={"webhook": hook(), "secret": SECRET})

    result = code_env.invoke(
        "webhook", "create", "-R", "acme/widget", "--url", "https://x.test", "-e", "*",
        root_json=True,
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    data = validate_output(result.stdout, "webhook-with-secret")
    assert data["secret"] == SECRET
    assert data["id"] == 1


def test_create_reads_the_secret_from_stdin(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/webhooks",
        status=201,
        match_json={
            "url": "https://x.test",
            "events": ["push"],
            "active": False,
            "secret": "my secret",
        },
        json={"webhook": hook(active=False), "secret": None},
    )

    result = code_env.invoke(
        "webhook", "create", "-R", "acme/widget", "--url", "https://x.test", "-e", "push",
        "--inactive", "--secret-stdin", "--json", "id,active,secret",
        input="my secret\n",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == {"id": 1, "active": False, "secret": None}
    assert "my secret" not in result.stderr


def test_create_prompts_for_a_hidden_secret_in_a_terminal(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.interactive()
    code_env.add(
        "POST",
        f"{BASE}/webhooks",
        status=201,
        match_json={"url": "https://x.test", "events": ["push"], "active": True, "secret": "typed"},
        json={"webhook": hook(), "secret": None},
    )

    result = code_env.invoke(
        "webhook", "create", "-R", "acme/widget", "--url", "https://x.test", "-e", "push",
        "--secret-stdin", input="typed\n",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert "Secret:" in result.stderr
    assert "typed" not in result.stdout + result.stderr
    assert "Copy the secret now" not in result.stderr


@pytest.mark.parametrize(
    ("args", "stdin", "message"),
    [
        (["--url", "https://x.test", "-e", " , "], None, "Pass at least one event"),
        (["--url", "https://x.test", "-e", "push", "--secret-stdin"], "\n", "is empty"),
    ],
)
def test_create_usage_errors(
    code_env: CodeEnv, args: list[str], stdin: str | None, message: str
) -> None:
    result = code_env.invoke("webhook", "create", *args, input=stdin)

    assert result.exit_code == 2
    assert message in result.stderr


def test_create_needs_url_and_events(code_env: CodeEnv) -> None:
    assert code_env.invoke("webhook", "create", "-e", "push").exit_code == 2
    assert code_env.invoke("webhook", "create", "--url", "https://x.test").exit_code == 2


def test_create_passes_a_refused_address(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/webhooks",
        status=422,
        json=error("ValidationFailed", "The webhook URL must be a public https address"),
    )

    result = code_env.invoke(
        "webhook", "create", "-R", "acme/widget", "--url", "http://10.0.0.1", "-e", "push"
    )

    assert result.exit_code == 1
    assert "public https address" in result.stderr


# ── edit ─────────────────────────────────────────────────────────────────────


def test_edit_rotates_the_secret(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "PATCH",
        f"{BASE}/webhooks/3",
        match_json={"active": True, "generate_secret": True},
        json={"webhook": hook(3), "secret": SECRET},
    )

    result = code_env.invoke(
        "webhook", "edit", "3", "-R", "acme/widget", "--active", "--rotate-secret"
    )

    assert result.exit_code == 0, result.stderr
    assert "Updated webhook 3" in result.stdout
    assert f"Secret: {SECRET}" in result.stdout


def test_edit_changes_url_and_events_without_a_secret(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "PATCH",
        f"{BASE}/webhooks/3",
        match_json={"url": "https://y.test", "events": ["release"], "active": False},
        json={"webhook": hook(3, url=None), "secret": None},
    )

    result = code_env.invoke(
        "webhook", "edit", "3", "-R", "acme/widget", "--url", "https://y.test", "-e", "release",
        "--inactive",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert "Updated webhook 3 for ci.example.test" in result.stdout
    assert "Secret" not in result.stdout + result.stderr


def test_edit_replaces_the_secret_from_stdin(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "PATCH",
        f"{BASE}/webhooks/3",
        match_json={"secret": "new"},
        json={"webhook": hook(3), "secret": None},
    )

    result = code_env.invoke(
        "webhook", "edit", "3", "-R", "acme/widget", "--secret-stdin", root_json=True, input="new"
    )

    assert result.exit_code == 0, result.stderr
    assert validate_output(result.stdout, "webhook-with-secret")["secret"] is None


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["3", "--secret-stdin", "--rotate-secret"], "either --secret-stdin or --rotate-secret"),
        (["3"], "Pass at least one change"),
    ],
)
def test_edit_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("webhook", "edit", *args)

    assert result.exit_code == 2
    assert message in result.stderr


def test_edit_of_a_missing_webhook(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "PATCH", f"{BASE}/webhooks/9", status=404, json=error("NotFound", "Webhook not found")
    )

    result = code_env.invoke(
        "webhook", "edit", "9", "-R", "acme/widget", "--inactive", root_json=True
    )

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "NotFound"


# ── delete ───────────────────────────────────────────────────────────────────


def test_delete_confirms(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/webhooks/1", json=hook())
    refused = code_env.invoke("webhook", "delete", "1", "-R", "acme/widget")
    assert refused.exit_code == 2

    code_env.interactive()
    resolved(code_env)
    code_env.add("GET", f"{BASE}/webhooks/1", json=hook())
    code_env.add("DELETE", f"{BASE}/webhooks/1", status=204)
    result = code_env.invoke("webhook", "delete", "1", "-R", "acme/widget", input="y\n")

    assert result.exit_code == 0, result.stderr
    assert "Delete webhook 1 (https://ci.example.test/hooks/1) in acme/widget?" in result.stderr
    assert "Deleted webhook 1 from acme/widget" in result.stdout


def test_delete_with_yes_and_declined(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/webhooks/1", json=hook(url=None))
    code_env.add("DELETE", f"{BASE}/webhooks/1", status=204)
    result = code_env.invoke("webhook", "delete", "1", "-R", "acme/widget", "--yes")
    assert result.exit_code == 0, result.stderr

    code_env.interactive()
    resolved(code_env)
    code_env.add("GET", f"{BASE}/webhooks/1", json=hook())
    result = code_env.invoke("webhook", "delete", "1", "-R", "acme/widget", input="n\n")
    assert result.exit_code == 1
    assert not code_env.requests("DELETE")[1:]


# ── ping, deliveries, redeliver ──────────────────────────────────────────────


def test_ping(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/webhooks/1/ping",
        status=202,
        json=delivery("wd_9", event="ping", action=None, state="pending", finished_at=None),
    )
    result = code_env.invoke("webhook", "ping", "1", "-R", "acme/widget")
    assert result.exit_code == 0, result.stderr
    assert "Queued ping delivery wd_9 for webhook 1" in result.stdout

    resolved(code_env)
    code_env.add("POST", f"{BASE}/webhooks/1/ping", status=202, json=delivery("wd_9"))
    result = code_env.invoke("webhook", "ping", "1", "-R", "acme/widget", root_json=True)
    assert result.exit_code == 0, result.stderr
    assert validate_output(result.stdout, "webhook-delivery")["status"] == "SUCCEEDED"


def test_deliveries_table(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/webhooks/1/deliveries",
        params={"limit": 30},
        json=page(
            [
                delivery("wd_2", state="failed", attempts=3, response_status=None,
                         error_class="timeout", finished_at=None, created_at="2026-12-17T11:00:00Z"),
                delivery("wd_1", event="push", action=None),
            ]
        ),
    )  # fmt: skip

    result = code_env.invoke("webhook", "deliveries", "1", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    rows = result.stdout.splitlines()
    failed = next(row for row in rows if "wd_2" in row)
    assert "pull_request.opened" in failed and "failed" in failed and "timeout" in failed
    assert "about 1 hour ago" in failed
    succeeded = next(row for row in rows if "wd_1" in row)
    assert "push" in succeeded and "200" in succeeded


def test_deliveries_json_and_empty(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET", f"{BASE}/webhooks/1/deliveries", params={"limit": 30}, json=page([delivery()])
    )
    result = code_env.invoke("webhook", "deliveries", "1", "-R", "acme/widget", root_json=True)
    assert result.exit_code == 0, result.stderr
    validate_output(result.stdout, "webhook-delivery", array=True)

    resolved(code_env)
    code_env.add("GET", f"{BASE}/webhooks/1/deliveries", params={"limit": 30}, json=page([]))
    result = code_env.invoke("webhook", "deliveries", "1", "-R", "acme/widget")
    assert result.exit_code == 0
    assert "Webhook 1 has no deliveries." in result.stderr


def test_redeliver(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/webhooks/1/deliveries/wd_1/redeliver",
        status=202,
        json=delivery("wd_3", redelivery_of="wd_1", state="pending"),
    )
    result = code_env.invoke("webhook", "redeliver", "1", "wd_1", "-R", "acme/widget")
    assert result.exit_code == 0, result.stderr
    assert "Queued delivery wd_3, repeating wd_1" in result.stdout

    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/webhooks/1/deliveries/wd_1/redeliver",
        status=409,
        json=error("Conflict", "The webhook is disabled"),
    )
    result = code_env.invoke(
        "webhook", "redeliver", "1", "wd_1", "-R", "acme/widget", root_json=True
    )
    assert result.exit_code == 1
    assert json.loads(result.stderr)["message"] == "The webhook is disabled"
