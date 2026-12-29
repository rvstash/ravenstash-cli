"""The secrets management API plumbing: paths, request IDs, and the client retry contract."""

import json
import re
from typing import TYPE_CHECKING

import httpx2 as httpx
import pytest
from rvs import client as client_mod
from rvs.api import api_url, is_secrets_path, secrets_path
from rvs.client import (
    MAX_REQUEST_BODY_BYTES,
    ApiClient,
    ApiError,
    RequestTooLargeError,
    encode_json_body,
    new_request_id,
)
from rvs.secrets.api import SecretsApi, current_credential, new_idempotency_key
from secrets_fakes import (
    API,
    AUTOMATION_TOKEN,
    ORG_PAT,
    PERSONAL_PAT,
    PROJECT_REF,
    SESSION_TOKEN,
    api_error,
    signed_in,
    write_profile,
)


if TYPE_CHECKING:
    from secrets_fakes import FakeSecretsApi


REQUEST_ID = re.compile(
    r"^rvs-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
# The narrower grammar the API enforces for secrets management request IDs.
SECRETS_REQUEST_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{16,128}$")


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(client_mod.time, "sleep", recorded.append)
    return recorded


@pytest.fixture
def token(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    return fake_api


def _client() -> ApiClient:
    return ApiClient(API, PERSONAL_PAT)


def _ids(fake: FakeSecretsApi) -> list[str]:
    return [request.headers["X-Request-Id"] for request in fake.secrets_requests()]


# ── paths ─────────────────────────────────────────────────────────────────────


def test_secrets_paths_encode_every_segment() -> None:
    assert secrets_path("projects") == "/v0/secrets/projects"
    assert secrets_path("projects", "resolve") == "/v0/secrets/projects/resolve"
    assert secrets_path("projects", PROJECT_REF, "environments") == (
        f"/v0/secrets/projects/{PROJECT_REF}/environments"
    )
    # A reference can never add a path level.
    assert secrets_path("change-sets", "sc_a/b") == "/v0/secrets/change-sets/sc_a%2Fb"
    assert api_url(API, secrets_path("bundle")) == f"{API}/v0/secrets/bundle"
    assert is_secrets_path(secrets_path("listing"))
    assert not is_secrets_path("/v0/artifacts/repositories")


@pytest.mark.parametrize("segments", [(), ("",), ("..",), ("projects", ".")])
def test_secrets_paths_refuse_missing_or_dot_segments(segments: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="path"):
        secrets_path(*segments)


def test_relative_paths_cannot_name_the_secrets_group() -> None:
    from rvs.api import platform_path

    with pytest.raises(ValueError, match="secrets_path"):
        platform_path("secrets/projects")


def test_request_ids_and_idempotency_keys_fit_the_server_grammars() -> None:
    for _ in range(20):
        request_id = new_request_id()
        assert len(request_id) == 40
        assert REQUEST_ID.fullmatch(request_id)
        assert SECRETS_REQUEST_ID.fullmatch(request_id)
        assert IDEMPOTENCY_KEY.fullmatch(new_idempotency_key())


# ── one request ID per logical request ────────────────────────────────────────


def test_every_request_carries_a_request_id_and_the_bearer(token: FakeSecretsApi) -> None:
    _client().post(secrets_path("projects", "resolve"), json={"project": "x"}, idempotent=True)
    _client().get(secrets_path("projects"))

    first, second = token.secrets_requests()
    assert first.headers["Authorization"] == f"Bearer {PERSONAL_PAT}"
    assert REQUEST_ID.fullmatch(first.headers["X-Request-Id"])
    assert first.headers["X-Request-Id"] != second.headers["X-Request-Id"]
    assert first.headers["Content-Type"] == "application/json"
    assert json.loads(first.content) == {"project": "x"}


def test_other_groups_also_send_a_request_id(token: FakeSecretsApi) -> None:
    token.replies = [httpx.Response(200, json={"items": [], "next_cursor": None})]

    _client().get("/v0/platform/accounts")

    assert REQUEST_ID.fullmatch(token.requests[0].headers["X-Request-Id"])


# ── the retry contract ────────────────────────────────────────────────────────


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_reads_retry_temporary_statuses_with_one_request_id(
    token: FakeSecretsApi, waits: list[float], status: int
) -> None:
    token.replies = [api_error(status, "ServiceBusy"), api_error(status, "ServiceBusy")]

    _client().post(secrets_path("projects", "resolve"), json={"project": "x"}, idempotent=True)

    assert len(token.secrets_requests()) == 3
    assert len(set(_ids(token))) == 1
    assert len({request.content for request in token.secrets_requests()}) == 1
    assert len(waits) == 2
    assert all(0.5 <= wait <= 2.25 for wait in waits)


def test_reads_stop_after_three_retries(token: FakeSecretsApi, waits: list[float]) -> None:
    token.replies = [api_error(503, "ServiceUnavailable") for _ in range(5)]

    with pytest.raises(ApiError) as failure:
        _client().get(secrets_path("projects"))

    assert failure.value.status_code == 503
    assert len(token.secrets_requests()) == 4
    assert len(waits) == 3


def test_retry_after_is_honoured_up_to_ten_seconds(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    token.replies = [
        api_error(429, "RateLimited", headers={"Retry-After": "4"}),
        api_error(429, "RateLimited", headers={"Retry-After": "11"}),
    ]

    with pytest.raises(ApiError) as failure:
        _client().get(secrets_path("projects"))

    # The second Retry-After is longer than the contract allows: rvs reports it.
    assert waits == [4.0]
    assert failure.value.status_code == 429
    assert failure.value.retry_after == 11.0


def test_retries_stay_within_fifteen_seconds(
    monkeypatch, token: FakeSecretsApi, waits: list[float]
) -> None:
    clock = iter([0.0, 0.0, 9.0, 9.0, 9.0])
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: next(clock, 14.0))
    token.replies = [
        api_error(503, "ServiceBusy", headers={"Retry-After": "8"}),
        api_error(503, "ServiceBusy", headers={"Retry-After": "8"}),
    ]

    with pytest.raises(ApiError):
        _client().get(secrets_path("projects"))

    assert waits == [8.0]
    assert len(token.secrets_requests()) == 2


def test_connection_errors_are_retried_for_reads(token: FakeSecretsApi, waits: list[float]) -> None:
    token.replies = [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")]
    token.replies.append(httpx.Response(200, json={"secrets": []}))

    _client().post(secrets_path("listing"), json={"path": "/"}, idempotent=True)

    assert len(token.secrets_requests()) == 3
    assert len(set(_ids(token))) == 1
    assert len(waits) == 2


def test_connection_errors_give_up_after_three_retries(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    token.replies = [httpx.ConnectError("refused") for _ in range(4)]

    with pytest.raises(httpx.ConnectError):
        _client().get(secrets_path("projects"))

    assert len(waits) == 3


@pytest.mark.parametrize("status", [500, 400, 401, 403, 404, 409, 422])
def test_server_errors_and_other_refusals_are_never_retried(
    token: FakeSecretsApi, waits: list[float], status: int
) -> None:
    token.replies = [api_error(status, "Refused")]

    with pytest.raises(ApiError):
        _client().post(secrets_path("bundle"), json={"paths": ["/"]}, idempotent=True)

    assert len(token.secrets_requests()) == 1
    assert waits == []


def test_a_write_without_an_idempotency_key_is_never_resent(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    token.replies = [api_error(503, "ServiceBusy"), httpx.ConnectError("refused")]

    with pytest.raises(ApiError):
        _client().post(secrets_path("change-sets"), json={"items": []})
    with pytest.raises(httpx.ConnectError):
        _client().post(secrets_path("change-sets"), json={"items": []})

    assert len(token.secrets_requests()) == 2
    assert waits == []


def test_a_write_with_an_idempotency_key_reuses_it_on_every_retry(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    token.replies = [httpx.ReadTimeout("slow"), api_error(502, "BadGateway")]
    token.replies.append(httpx.Response(200, json={"change_set": "sc_23456789"}))
    api = SecretsApi(_client())

    api.change_set({"idempotency_key": new_idempotency_key(), "dry_run": False, "items": []})

    bodies = token.bodies()
    assert len(bodies) == 3
    assert len({body["idempotency_key"] for body in bodies}) == 1
    assert len(set(_ids(token))) == 1


def test_after_an_unknown_outcome_only_a_write_with_a_key_is_resent(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    api = SecretsApi(_client())
    body = {"dry_run": False, "items": []}
    token.replies = [
        api_error(500, "OutcomeUnknown"),
        httpx.Response(200, json={"change_set": "sc_23456789"}),
    ]

    api.change_set({**body, "idempotency_key": new_idempotency_key()})

    first, second = token.bodies()
    assert first == second
    assert len(waits) == 1

    for code, extra in (
        ("OutcomeUnknown", {}),
        ("InternalError", {"idempotency_key": new_idempotency_key()}),
    ):
        token.replies = [api_error(500, code)]
        with pytest.raises(ApiError) as failure:
            api.change_set({**body, **extra})
        assert failure.value.status_code == 500
    assert len(token.secrets_requests()) == 4
    assert len(waits) == 1


def _projection_pending(headers: dict[str, str] | None = None) -> httpx.Response:
    return api_error(
        503, "ServiceUnavailable", headers=headers, reason="platform_projection_pending"
    )


def test_projection_pending_is_retried_once_even_for_a_plain_write(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    pending = _projection_pending({"Retry-After": "5"})
    token.replies = [pending, httpx.Response(201, json={"ok": True})]

    _client().post(secrets_path("change-sets"), json={"items": []})

    # Retry-After is capped at two seconds for this one retry.
    assert waits == [2.0]
    assert len(token.secrets_requests()) == 2
    assert len(set(_ids(token))) == 1
    assert len({request.content for request in token.secrets_requests()}) == 1


def test_projection_pending_waits_one_second_without_retry_after_and_only_once(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    token.replies = [_projection_pending(), _projection_pending()]

    with pytest.raises(ApiError) as failure:
        _client().post(secrets_path("change-sets"), json={"items": []})

    assert waits == [1.0]
    assert failure.value.code == "ServiceUnavailable"
    assert len(token.secrets_requests()) == 2


def test_a_409_named_projection_pending_is_final_on_secrets_routes(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    token.replies = [api_error(409, "PlatformProjectionPending")]

    with pytest.raises(ApiError):
        _client().post(secrets_path("change-sets"), json={"items": []})

    assert waits == []
    assert len(token.secrets_requests()) == 1


def test_beta_access_refusals_are_never_retried(token: FakeSecretsApi, waits: list[float]) -> None:
    token.replies = [api_error(403, "SecretsBetaAccessRequired", capability="secrets.beta_access")]

    with pytest.raises(ApiError):
        _client().post(secrets_path("bundle"), json={}, idempotent=True)

    assert len(token.secrets_requests()) == 1
    assert waits == []


def test_bodies_over_one_mebibyte_are_refused_before_sending(token: FakeSecretsApi) -> None:
    filler = "x" * (MAX_REQUEST_BODY_BYTES - len(encode_json_body({"v": ""})))
    token.replies = [httpx.Response(200, json={"ok": True})]
    _client().post(secrets_path("change-sets"), json={"v": filler})

    with pytest.raises(RequestTooLargeError) as failure:
        _client().post(secrets_path("change-sets"), json={"v": filler + "y"})

    assert failure.value.size == MAX_REQUEST_BODY_BYTES + 1
    assert failure.value.error_fields()["code"] == "RequestTooLarge"
    assert "1 MiB" in str(failure.value)
    assert len(token.secrets_requests()) == 1


def test_json_bodies_are_compact_utf8(token: FakeSecretsApi) -> None:
    token.replies = [httpx.Response(200, json={"ok": True})]
    _client().post(secrets_path("listing"), json={"path": "/é"}, idempotent=True)

    assert token.secrets_requests()[0].content == '{"path":"/é"}'.encode()


# ── credentials ───────────────────────────────────────────────────────────────


def test_a_device_session_refreshes_once_and_keeps_the_request_id(
    monkeypatch, fake_api: FakeSecretsApi, waits: list[float]
) -> None:
    write_profile()
    refreshes = signed_in(monkeypatch, refreshed_token="fresh-access-token")
    fake_api.replies = [api_error(401, "InvalidCredential"), api_error(401, "InvalidCredential")]

    with pytest.raises(ApiError) as failure:
        ApiClient.from_profile().post(secrets_path("bundle"), json={}, idempotent=True)

    assert failure.value.status_code == 401
    assert refreshes == ["default"]
    first, second = fake_api.secrets_requests()
    assert first.headers["Authorization"] == f"Bearer {SESSION_TOKEN}"
    assert second.headers["Authorization"] == "Bearer fresh-access-token"
    assert first.headers["X-Request-Id"] == second.headers["X-Request-Id"]


def test_a_token_is_never_refreshed(token: FakeSecretsApi, waits: list[float]) -> None:
    token.replies = [api_error(401, "InvalidCredential")]

    with pytest.raises(ApiError):
        ApiClient.from_profile().get(secrets_path("projects"))

    assert len(token.secrets_requests()) == 1


def test_errors_capture_the_request_id_from_the_body_or_the_header(
    token: FakeSecretsApi,
) -> None:
    token.replies = [
        api_error(404, "NotFound", request_id="rvs-from-body"),
        httpx.Response(418, text="teapot", headers={"X-Request-Id": "rvs-from-header"}),
    ]

    with pytest.raises(ApiError) as from_body:
        _client().get(secrets_path("projects"))
    with pytest.raises(ApiError) as from_header:
        _client().get(secrets_path("projects"))

    assert from_body.value.request_id == "rvs-from-body"
    assert from_body.value.error_fields()["request_id"] == "rvs-from-body"
    assert from_header.value.request_id == "rvs-from-header"


def test_an_error_without_a_request_id_reports_the_one_rvs_sent(token: FakeSecretsApi) -> None:
    token.replies = [httpx.Response(500, text="<html>gateway</html>")]

    with pytest.raises(ApiError) as raised:
        _client().get(secrets_path("projects"))

    (sent,) = _ids(token)
    assert raised.value.request_id == sent
    assert raised.value.unreadable
    assert raised.value.error_fields() == {"http_status": 500, "request_id": sent}


def test_an_api_error_document_is_readable(token: FakeSecretsApi) -> None:
    token.replies = [api_error(404, "NotFound")]

    with pytest.raises(ApiError) as raised:
        _client().get(secrets_path("projects"))

    assert not raised.value.unreadable


@pytest.mark.parametrize(
    ("variables", "source", "kind"),
    [
        ({"RVS_TOKEN": PERSONAL_PAT}, "token", "personal_pat"),
        ({"RVS_TOKEN": ORG_PAT}, "token", "org_pat"),
        ({"RVS_TOKEN": AUTOMATION_TOKEN}, "token", "organization_workload"),
        ({"RVS_TOKEN": "something-else"}, "token", None),
        ({"RVS_WORKLOAD": "wk_23456789"}, "oidc", None),
        ({}, "session", "cli_session"),
    ],
)
def test_the_credential_kind_comes_from_the_source(
    monkeypatch, secrets_home, variables: dict[str, str], source: str, kind: str | None
) -> None:
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    credential = current_credential()

    assert (credential.source, credential.kind, credential.profile) == (source, kind, "default")
    assert credential.automation is (source != "session")


# ── the routes ────────────────────────────────────────────────────────────────


def _reply_ok(fake: FakeSecretsApi, count: int) -> None:
    fake.replies = [httpx.Response(200, json={"ok": True}) for _ in range(count)]


def test_every_route_sends_refs_in_the_url_and_names_in_the_body(
    token: FakeSecretsApi,
) -> None:
    _reply_ok(token, 15)
    token.replies[4] = httpx.Response(200, json={"items": [], "next_cursor": None})
    api = SecretsApi(_client(), account_ref="ac_acme2345")

    api.projects_page(namespace_ref="in_abcdefgh", limit=10, cursor="c1")
    api.resolve("platform/payments-api")
    api.create_project(namespace="platform", name="payments-api", description="Payments")
    api.create_environment(PROJECT_REF, slug="qa", tier="staging", position=4)
    api.listing({"project": PROJECT_REF, "path": "/api"})
    api.describe({"key": "DB_HOST"})
    api.bundle({"paths": ["/"], "client": {"name": "rvs", "action": "run"}})
    api.versions({"key": "DB_HOST"})
    api.version_value({"key": "DB_HOST", "version": 2})
    api.change_set({"dry_run": True, "items": []})
    api.change_sets_page(project_ref=PROJECT_REF, environment_ref="se_4nhx8r2w")
    api.change_set_show("sc_23456789")
    api.revert("sc_23456789", {"dry_run": True})
    api.meta()
    api.revisions(PROJECT_REF, ["se_4nhx8r2w"])

    routes = [(request.method, request.url.path) for request in token.secrets_requests()]
    assert routes == [
        ("GET", "/v0/secrets/projects"),
        ("POST", "/v0/secrets/projects/resolve"),
        ("POST", "/v0/secrets/projects"),
        ("POST", f"/v0/secrets/projects/{PROJECT_REF}/environments"),
        ("POST", "/v0/secrets/listing"),
        ("POST", "/v0/secrets/describe"),
        ("POST", "/v0/secrets/bundle"),
        ("POST", "/v0/secrets/versions"),
        ("POST", "/v0/secrets/versions/value"),
        ("POST", "/v0/secrets/change-sets"),
        ("GET", "/v0/secrets/change-sets"),
        ("GET", "/v0/secrets/change-sets/sc_23456789"),
        ("POST", "/v0/secrets/change-sets/sc_23456789/revert"),
        ("GET", "/v0/secrets/meta"),
        ("POST", "/v0/secrets/revisions"),
    ]
    # The acting account travels in the query only, never in a body.
    for body in token.bodies():
        assert body is None or "account_ref" not in body
    assert token.bodies()[-1] == {
        "targets": [{"project": PROJECT_REF, "environments": ["se_4nhx8r2w"]}]
    }
    for request in token.secrets_requests():
        assert dict(request.url.params)["account_ref"] == "ac_acme2345"
        target = request.url.raw_path.decode()
        for planted in ("payments-api", "DB_HOST", "/api", "platform"):
            assert planted not in target
    first = dict(token.secrets_requests()[0].url.params)
    assert first == {
        "namespace_ref": "in_abcdefgh",
        "limit": "10",
        "cursor": "c1",
        "account_ref": "ac_acme2345",
    }


def test_both_creates_send_one_generated_key_and_retry_under_the_contract(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    token.replies = [
        httpx.ReadTimeout("slow"),
        httpx.Response(201, json={"project": {"ref": PROJECT_REF}}),
        api_error(503, "ServiceBusy"),
        httpx.Response(201, json={"environment": {"ref": "se_4nhx8r2w"}}),
    ]
    api = SecretsApi(_client())

    api.create_project(namespace="platform", name="payments-api")
    api.create_environment(PROJECT_REF, slug="qa", tier="staging")

    bodies = token.bodies()
    assert bodies[0] == bodies[1]
    assert IDEMPOTENCY_KEY.fullmatch(bodies[0]["idempotency_key"])
    assert bodies[2] == bodies[3]
    assert bodies[2]["name"] == "qa"
    assert bodies[0]["idempotency_key"] != bodies[2]["idempotency_key"]


def test_a_change_set_without_a_key_or_dry_run_is_not_resent(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    token.replies = [api_error(503, "ServiceBusy")]

    with pytest.raises(ApiError):
        SecretsApi(_client()).change_set({"items": []})

    assert len(token.secrets_requests()) == 1


def test_project_lists_follow_cursors_up_to_the_limit(token: FakeSecretsApi) -> None:
    item = {"project": {"ref": PROJECT_REF}, "environments": []}
    token.replies = [
        httpx.Response(200, json={"items": [item, item], "next_cursor": "c1"}),
        httpx.Response(200, json={"items": [item, item], "next_cursor": "c2"}),
    ]

    items = SecretsApi(_client()).projects(max_items=3)

    assert len(items) == 3
    limits = [dict(request.url.params)["limit"] for request in token.secrets_requests()]
    assert limits == ["3", "1"]


def test_project_lists_stop_on_a_repeated_cursor_or_the_last_page(token: FakeSecretsApi) -> None:
    item = {"project": {"ref": PROJECT_REF}, "environments": []}
    token.replies = [
        httpx.Response(200, json={"items": [item], "next_cursor": "c1"}),
        httpx.Response(200, json={"items": [item], "next_cursor": "c1"}),
        httpx.Response(200, json={"items": [item], "next_cursor": None}),
    ]
    api = SecretsApi(_client())

    assert len(api.projects()) == 2
    assert len(api.projects()) == 1


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, json=[1, 2]),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"items": "nope"}),
        httpx.Response(200, json={"items": [], "next_cursor": 7}),
    ],
)
def test_invalid_responses_are_refused(token: FakeSecretsApi, reply: httpx.Response) -> None:
    from rvs.secrets.errors import SecretsError

    token.replies = [reply]

    with pytest.raises(SecretsError) as failure:
        SecretsApi(_client()).projects()

    assert failure.value.code == "InvalidResponse"


@pytest.mark.parametrize("value", ["a\x00b", "\ud800", "x\udfff"])
def test_a_bundle_value_that_is_not_text_is_refused(value: str) -> None:
    from rvs.secrets.api import parse_bundle
    from rvs.secrets.errors import SecretsError

    payload = {"items": [{"key": "A", "value": value, "path": "/"}]}

    with pytest.raises(SecretsError) as failure:
        parse_bundle(payload)

    assert failure.value.code == "InvalidResponse"


# ── paged reads ───────────────────────────────────────────────────────────────


def _bundle_page(keys: list[str], cursor: str | None, revision: int = 7) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "not_modified": False,
            "project": {"ref": PROJECT_REF, "name": "payments-api"},
            "environment": {"ref": "se_4nhx8r2w", "slug": "dev"},
            "environments": [],
            "revision": {"se_4nhx8r2w": revision},
            "etag": f"b2-page{len(keys)}",
            "count": len(keys),
            "next_cursor": cursor,
            "items": [
                {"key": key, "value": "v", "path": "/", "kind": "literal", "version": 1}
                for key in keys
            ],
            "a_field_from_a_later_release": {"kept": False},
        },
    )


def _selection():
    from rvs.secrets.selection import Selection

    return Selection(
        project=PROJECT_REF,
        environment="se_4nhx8r2w",
        environment_source="flag",
        paths=("/",),
        path_source="flag",
    )


def test_a_bundle_read_follows_every_page_and_names_the_client(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    token.replies = [_bundle_page(["A", "B"], "p2"), _bundle_page(["C"], None)]

    bundle = SecretsApi(_client()).read_bundle(_selection(), action="export", recursive=False)

    assert [entry.key for entry in bundle.entries] == ["A", "B", "C"]
    assert bundle.etag == "b2-page2"
    bodies = token.bodies()
    assert [body.get("cursor") for body in bodies] == [None, "p2"]
    assert all(body["client"] == {"name": "rvs", "action": "export"} for body in bodies)
    assert all("shape" not in body and "client_action" not in body for body in bodies)


def test_a_bundle_read_starts_again_after_snapshot_changed(
    token: FakeSecretsApi, waits: list[float]
) -> None:
    token.replies = [
        _bundle_page(["A"], "p2"),
        api_error(409, "SnapshotChanged", revision={"se_4nhx8r2w": 8}),
        _bundle_page(["A2"], "p2", revision=8),
        _bundle_page(["B2"], None, revision=8),
    ]

    bundle = SecretsApi(_client()).read_bundle(_selection(), action="run", recursive=True)

    # A 409 is final for the request; the whole read starts again from the first page.
    assert [entry.key for entry in bundle.entries] == ["A2", "B2"]
    assert bundle.revision == {"se_4nhx8r2w": 8}
    assert [body.get("cursor") for body in token.bodies()] == [None, "p2", None, "p2"]
    assert waits == []


def test_a_bundle_read_gives_up_after_three_snapshot_changes(token: FakeSecretsApi) -> None:
    changed = api_error(409, "SnapshotChanged", revision={"se_4nhx8r2w": 8})
    token.replies = [item for _ in range(4) for item in (_bundle_page(["A"], "p2"), changed)]

    with pytest.raises(ApiError) as failure:
        SecretsApi(_client()).read_bundle(_selection(), action="run", recursive=False)

    assert failure.value.code == "SnapshotChanged"
    assert len(token.secrets_requests()) == 8


@pytest.mark.parametrize(
    "second",
    [
        _bundle_page(["B"], None, revision=9),
        _bundle_page(["B"], "p2"),
        httpx.Response(200, json={"not_modified": True, "etag": "b2-x", "revision": {}}),
    ],
)
def test_a_later_bundle_page_must_match_the_first(
    token: FakeSecretsApi, second: httpx.Response
) -> None:
    from rvs.secrets.errors import SecretsError

    token.replies = [_bundle_page(["A"], "p2"), second]

    with pytest.raises(SecretsError) as failure:
        SecretsApi(_client()).read_bundle(_selection(), action="run", recursive=False)

    assert failure.value.code == "InvalidResponse"


def test_a_bundle_read_with_a_matching_etag_is_not_modified(token: FakeSecretsApi) -> None:
    token.replies = [
        httpx.Response(
            200,
            json={"not_modified": True, "etag": "b2-same", "revision": {"se_4nhx8r2w": 7}},
        )
    ]

    bundle = SecretsApi(_client()).read_bundle(
        _selection(), action="run", recursive=False, if_none_match="b2-same"
    )

    assert bundle.not_modified and bundle.entries == ()
    assert bundle.revision == {"se_4nhx8r2w": 7}
    assert token.bodies()[0]["if_none_match"] == "b2-same"


def _listing_page(keys: list[str], cursor: str | None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "environment": {"ref": "se_4nhx8r2w", "slug": "dev"},
            "path": "/",
            "folder": {"ref": "sf_root2345", "path": "/"},
            "revision": {"se_4nhx8r2w": 7},
            "folders": [{"ref": "sf_a2345678", "path": "/api", "name": "api"}],
            "includes": [],
            "items": [{"key": key} for key in keys],
            "next_cursor": cursor,
        },
    )


def test_a_listing_follows_every_page_and_restarts_after_snapshot_changed(
    token: FakeSecretsApi,
) -> None:
    token.replies = [
        _listing_page(["A"], "l2"),
        api_error(409, "SnapshotChanged", revision={"se_4nhx8r2w": 8}),
        _listing_page(["A"], "l2"),
        _listing_page(["B"], None),
    ]

    answer = SecretsApi(_client()).listing({"project": PROJECT_REF, "path": "/"})

    assert [item["key"] for item in answer["items"]] == ["A", "B"]
    assert answer["folders"] == [{"ref": "sf_a2345678", "path": "/api", "name": "api"}]
    assert [body.get("cursor") for body in token.bodies()] == [None, "l2", None, "l2"]


def test_a_listing_that_repeats_a_cursor_is_refused(token: FakeSecretsApi) -> None:
    from rvs.secrets.errors import SecretsError

    token.replies = [_listing_page(["A"], "l2"), _listing_page(["B"], "l2")]

    with pytest.raises(SecretsError) as failure:
        SecretsApi(_client()).listing({"project": PROJECT_REF, "path": "/"})

    assert failure.value.code == "InvalidResponse"


def test_meta_is_read_once_and_lists_the_features(token: FakeSecretsApi) -> None:
    token.meta_replies = [
        httpx.Response(
            200, json={"features": ["composition", 7, "later"], "limits": {"bundle_entries": 5000}}
        )
    ]
    api = SecretsApi(_client())

    assert api.features() == {"composition", "later"}
    assert api.features() == {"composition", "later"}
    assert len(token.secrets_requests()) == 1


def test_meta_without_features_offers_none(token: FakeSecretsApi) -> None:
    token.meta_replies = [httpx.Response(200, json={"limits": {}})]

    assert SecretsApi(_client()).features() == frozenset()
