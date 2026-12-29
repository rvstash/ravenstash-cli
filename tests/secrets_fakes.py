"""An in-process fake of the secrets management API for `rvs secrets` tests.

Requests go through a real ``httpx2.Client`` with a mock transport, so headers,
query strings, and body bytes are exactly what rvs sends. Like the service, the
fake refuses a body field or a query parameter its route does not define, so a
test fails when rvs drifts from the contract.
"""

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx2 as httpx
import pytest
from rvs import config as cfg_mod
from rvs import output
from rvs.account import commands as account_cmd
from rvs.auth import control
from rvs.secrets import trust


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


API = "https://api.example.test"
PERSONAL_PAT = "rvs_ust" + "A" * 43
ORG_PAT = "rvs_uot" + "B" * 42 + "A"
AUTOMATION_TOKEN = "rvs_oat" + "C" * 42 + "A"
SESSION_TOKEN = "session-access-token"
ACCOUNT = {"ref": "ac_acme2345", "handle": "acme", "type": "organization"}
OTHER_ACCOUNT_REF = "ac_bcde2345"
WORKLOAD = "wk_23456789"
# The last character of a token ends on whole bytes (canonical base64).
WORKLOAD_SESSIONS = [f"rvs_wis{letter * 42}A" for letter in "ABCDEF"]
PROJECT_REF = "sp_k7qf2m9d"
DEV_REF = "se_4nhx8r2w"
STAGING_REF = "se_6pjt3v5c"
PROD_REF = "se_8rkw2n4z"
NAMESPACE = {"ref": "in_abcdefgh", "name": "platform"}
PERMISSION_CODE = "K7QF-2M9D"
# The routes that read or change values, which a protected environment can ask about.
VALUE_ROUTES = {"bundle", "versions/value", "change-sets"}

ENVIRONMENT_VARIABLES = (
    "RVS_TOKEN",
    "RVS_AUTH",
    "RVS_WORKLOAD",
    "RVS_OIDC_TOKEN",
    "RVS_OIDC_AUDIENCE",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "RVS_PROFILE",
    "RVS_ACCOUNT_REF",
    "RVS_SESSION_ID",
    "RVS_API_URL",
    "RVS_REPOSITORY_DOMAIN",
    "RVS_ENV_FILE",
    "RVS_SECRETS_TRUST_LINK",
    "RVS_HOME",
)


def environment(
    ref: str, slug: str, tier: str, *, protected: bool = False, cli_access: str = "ask"
) -> dict[str, Any]:
    return {
        "ref": ref,
        "slug": slug,
        "name": slug.title(),
        "tier": tier,
        "protected": protected,
        "cli_access": cli_access,
        "confirmation_window_seconds": 3600,
        "position": 1,
        "revision": 3,
    }


# Body fields and query parameters of each route, as the service defines them.
_SELECTION = {"project", "environment", "environment_source"}
_ADDRESS = {"path", "key", "secret_id", "folder_ref"}
BODY_FIELDS: dict[str, set[str]] = {
    "/v0/secrets/projects/resolve": {"project"},
    "/v0/secrets/projects": {"namespace", "name", "description", "idempotency_key"},
    "environments": {"slug", "name", "tier", "position", "idempotency_key"},
    "/v0/secrets/listing": _SELECTION
    | {
        "path",
        "folder_ref",
        "recursive",
        "include_deleted",
        "includes",
        "comments",
        "limit",
        "cursor",
    },
    "/v0/secrets/describe": _SELECTION | _ADDRESS | {"includes"},
    "/v0/secrets/bundle": _SELECTION
    | {
        "paths",
        "folder_refs",
        "recursive",
        "includes",
        "expand",
        "keys",
        "client",
        "cursor",
        "if_none_match",
    },
    "/v0/secrets/versions": _SELECTION | _ADDRESS | {"limit", "cursor"},
    "/v0/secrets/versions/value": _SELECTION | _ADDRESS | {"version", "expand"},
    "/v0/secrets/change-sets": _SELECTION
    | {"items", "dry_run", "idempotency_key", "expected_revision", "message", "client"},
    "revert": {"dry_run", "idempotency_key", "message", "client"},
    "/v0/secrets/revisions": {"targets"},
}
QUERY_PARAMETERS: dict[str, set[str]] = {
    "GET /v0/secrets/projects": {"namespace_ref", "cursor", "limit", "account_ref"},
    "GET /v0/secrets/change-sets": {
        "project_ref",
        "environment_ref",
        "after_revision",
        "cursor",
        "limit",
        "account_ref",
    },
}
CLIENT_NAME_RE = r"^[a-z][a-z0-9_.-]{0,31}$"
IDEMPOTENCY_KEY_RE = r"^[A-Za-z0-9._:-]{16,128}$"
# Internal item results to the outcomes the service answers (past tense).
OUTCOMES = {
    "create": "created",
    "update": "updated",
    "unchanged": "unchanged",
    "rename": "renamed",
    "delete": "deleted",
    "restore": "restored",
    "rollback": "rolled_back",
    "create_folder": "folder_created",
    "rename_folder": "folder_renamed",
    "delete_folder": "folder_deleted",
    "add_include": "include_added",
    "remove_include": "include_removed",
    "move_include": "include_moved",
}


def contract_refusal(request: httpx.Request) -> httpx.Response | None:
    """422 for a body field or query parameter the route does not define, as the service."""
    import re

    path = request.url.path
    route = "environments" if path.endswith("/environments") else path
    route = "revert" if path.endswith("/revert") else route
    allowed_query = QUERY_PARAMETERS.get(f"{request.method} {path}", {"account_ref"})
    for name in request.url.params:
        if name not in allowed_query:
            return api_error(422, "ValidationFailed", reason="unknown_query_parameter")
    if request.method not in {"POST", "PATCH"} or route not in BODY_FIELDS:
        return None
    body = json.loads(request.content)
    extra = sorted(set(body) - BODY_FIELDS[route])
    if extra:
        errors = [
            {"location": ["body", name], "message": "Extra inputs are not permitted", "type": "x"}
            for name in extra
        ]
        return api_error(422, "ValidationFailed", errors=errors)
    client = body.get("client")
    if client is not None:
        assert set(client) <= {"name", "action"}, client
        assert re.fullmatch(CLIENT_NAME_RE, client["name"]), client
        assert client.get("action") is None or re.fullmatch(CLIENT_NAME_RE, client["action"])
    key = body.get("idempotency_key")
    assert key is None or re.fullmatch(IDEMPOTENCY_KEY_RE, key), key
    return None


def public_item(item: dict[str, Any]) -> dict[str, Any]:
    """A change-set item as the service answers it, from the fake's internal result."""
    result = item["result"]
    shown = {
        name: item[name]
        for name in (
            "ordinal",
            "op",
            "path",
            "key",
            "new_key",
            "new_name",
            "before_version",
            "after_version",
            "before_kind",
            "after_kind",
        )
        if item.get(name) is not None
    }
    shown["outcome"] = OUTCOMES.get(result, "rejected")
    if "source" in item:
        shown["include"] = {
            name: item[name]
            for name in (
                "source",
                "position",
                "before_position",
                "keys_visible",
                "keys_visible_count",
                "keys_winner_changed",
                "keys_winner_changed_count",
                "keys_removed",
                "keys_removed_count",
            )
            if item.get(name) is not None
        }
    if "folders" in item or "secrets" in item:
        shown["counts"] = {"folders": item.get("folders", 0), "secrets": item.get("secrets", 0)}
    if shown["outcome"] == "rejected":
        problem: dict[str, Any] = {
            "code": item.get("code")
            or {"case_conflict": "KeyCaseConflict", "missing": "NotFound"}.get(
                result, "ValidationFailed"
            )
        }
        if result == "missing":
            problem["reason"] = "item_target_missing"
        for name in ("reason", "type", "stored_key", "name", "limit", "used", "targets", "cycle"):
            if item.get(name) is not None:
                problem[name] = item[name]
        for name in ("links", "environment_refs", "dependents", "dependents_count"):
            if item.get(name) is not None:
                problem[name] = item[name]
        shown["problem"] = problem
    return shown


def public_change_set(request: httpx.Request, reply: httpx.Response) -> httpx.Response:
    """A queued change-set answer in the service's shape.

    Tests may write its items with the fake's internal ``result`` names and its
    ``revision``; they are sent as ``outcome`` items and ``base_revision``.
    """
    path = request.url.path
    if request.method != "POST" or not (
        path == "/v0/secrets/change-sets" or path.endswith("/revert")
    ):
        return reply
    try:
        payload = reply.json()
    except ValueError:
        return reply
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not any(
        isinstance(item, dict) and "result" in item for item in items
    ):
        return reply
    payload["items"] = [
        public_item(item) if isinstance(item, dict) and "result" in item else item for item in items
    ]
    if "base_revision" not in payload:
        payload["base_revision"] = payload.pop("revision", 0)
    kept = {
        name: value
        for name, value in reply.headers.items()
        if name.lower() not in {"content-length", "content-type"}
    }
    return httpx.Response(reply.status_code, headers=kept, json=payload)


ENVIRONMENTS = [
    environment(DEV_REF, "dev", "development"),
    environment(STAGING_REF, "staging", "staging"),
    environment(PROD_REF, "prod", "production", protected=True, cli_access="block"),
]


def project() -> dict[str, Any]:
    return {
        "ref": PROJECT_REF,
        "name": "payments-api",
        "description": None,
        "namespace": dict(NAMESPACE),
        "state": "live",
        "account": dict(ACCOUNT),
        "web_url": f"https://app.example.test/secrets/{PROJECT_REF}",
    }


def resolved(credential_kind: str = "personal_pat") -> dict[str, Any]:
    answer: dict[str, Any] = {
        "project": project(),
        "environments": [
            {
                "environment": {
                    **item,
                    "web_url": f"https://app.example.test/secrets/{PROJECT_REF}/{item['ref']}",
                },
                "access": {
                    "metadata_read": True,
                    "value_read": not item["protected"],
                    "value_write": not item["protected"],
                    "blocked_for_session": item["cli_access"] == "block",
                    "credential_expiry_ok": None,
                },
            }
            for item in ENVIRONMENTS
        ],
        "caller": {
            "credential_kind": credential_kind,
            "project_manage": True,
            "access_manage": False,
            "audit_read": False,
        },
    }
    return answer


def with_former_names(answer: Any) -> Any:
    """*answer* as servers wrote it before environments were called protected."""
    former = {
        "protected": "restricted",
        "crosses_protection": "crosses_restriction",
        "references_cross_protection": "references_cross_restriction",
    }
    if isinstance(answer, list):
        return [with_former_names(item) for item in answer]
    if not isinstance(answer, dict):
        return answer
    return {
        former.get(name, name): with_former_names(value)
        for name, value in answer.items()
        if name not in {"cli_access", "confirmation_window_seconds"}
    }


def api_error(
    status: int,
    code: str,
    message: str = "refused",
    *,
    request_id: str = "rvs-request",
    headers: dict[str, str] | None = None,
    **details: object,
) -> httpx.Response:
    """An error as the Ravenstash API relays it: ``{"error": {...}, "request_id"}``."""
    body = {
        "error": {"code": code, "message": message, "details": details or None},
        "request_id": request_id,
    }
    return httpx.Response(status, json=body, headers=headers)


def stderr_json(result: Any) -> dict:
    """The last JSON line a command wrote to standard error: its error under --json."""
    return json.loads([line for line in result.stderr.splitlines() if line.startswith("{")][-1])


def stdout_json(result: Any) -> dict:
    """The one JSON line a command wrote to standard output."""
    lines = result.stdout.splitlines()
    assert len(lines) == 1, result.stdout
    return json.loads(lines[0])


def assertion(audience: str = API) -> str:
    """An unsigned OIDC token shape; the fake never verifies it."""

    def encode(value: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{encode({'alg': 'RS256'})}.{encode({'aud': audience})}.signature"


def bundle_answer(
    entries: list[tuple[str, str, str]],
    body: dict[str, Any],
    *,
    page_size: int | None = None,
    revision: int = 7,
) -> dict[str, Any]:
    """A bundle page as the service answers it, filtered by ``keys`` ignoring case.

    With *page_size*, entries come in pages; a cursor names the next page's start.
    """
    assert body.get("client", {}).get("name") == "rvs", body.get("client")
    assert (body.get("paths") is None) != (body.get("folder_refs") is None)
    wanted = body.get("keys")
    if wanted is not None:
        folded = {key.lower() for key in wanted}
        entries = [entry for entry in entries if entry[0].lower() in folded]
    start = int(str(body["cursor"]).removeprefix("bc-")) if body.get("cursor") else 0
    end = len(entries) if page_size is None else min(len(entries), start + page_size)
    dev = ENVIRONMENTS[0]
    etag = f"b2-{revision:04d}{start:04d}abcdefghijklmnopqrstuvwx"
    return {
        "not_modified": False,
        "project": {"ref": PROJECT_REF, "name": "payments-api", "namespace": dict(NAMESPACE)},
        "environment": {
            "ref": dev["ref"],
            "slug": dev["slug"],
            "name": dev["name"],
            "tier": dev["tier"],
            "protected": dev["protected"],
            "cli_access": dev["cli_access"],
            "confirmation_window_seconds": dev["confirmation_window_seconds"],
        },
        "environments": [],
        "revision": {dev["ref"]: revision},
        "etag": etag,
        "count": end - start,
        "next_cursor": f"bc-{end}" if end < len(entries) else None,
        "items": [
            {
                "key": key,
                "value": value,
                "path": path,
                "kind": "literal",
                "version": 1,
                "origin": "own",
            }
            for key, value, path in entries[start:end]
        ],
    }


class FakeSecretsApi:
    """Answers the secrets management routes rvs uses, and records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.replies: list[httpx.Response | Exception] = []
        # Answers for GET /meta, which otherwise follows composition_enabled.
        self.meta_replies: list[httpx.Response | Exception] = []
        self.projects = [{"project": project(), "environments": list(ENVIRONMENTS)}]
        self.credential_kind = "personal_pat"
        self.accounts = [
            {"ref": ACCOUNT["ref"], "handle": "acme", "type": "organization"},
            {"ref": "ac_23456789", "handle": "alice", "type": "personal"},
        ]
        # Bundle entries as (key, value, path); `describe` and old versions.
        self.entries: list[tuple[str, str, str]] = []
        self.secret: dict[str, Any] | None = None
        self.versions: dict[int, str] = {}
        # Change sets: stored secrets by (path, folded key), each a list of
        # versions (``None`` is a deletion), and the environment revision.
        self.stored: dict[tuple[str, str], dict[str, Any]] = {}
        self.revision = 7
        self.value_read = True
        self.applied: dict[str, dict[str, Any]] = {}
        self.change_sets: list[dict[str, Any]] = []
        self.details: dict[str, dict[str, Any]] = {}
        self.revert_conflict: list[int] | None = None
        self.history: list[dict[str, Any]] | None = None
        # Drop the connection after this many applied writes; run after dry runs.
        self.fail_after_apply = 0
        self.on_dry_run: Callable[[], None] | None = None
        # Listing rows, and the contents of folders as (folders, secrets) counts.
        self.listed_folders: list[dict[str, Any]] = []
        self.listed_secrets: list[dict[str, Any]] = []
        self.folder_contents: dict[str, tuple[int, int]] = {}
        self.folders_changed: list[dict[str, Any]] = []
        self.created: list[dict[str, Any]] = []
        # Templates and includes: whether `/meta` lists the composition feature,
        # the kind of each stored secret by (path, folded key), the includes of
        # each folder as (environment, path) sources in order, and the includes
        # a listing reports.
        self.composition_enabled: bool | None = True
        self.kinds: dict[tuple[str, str], str] = {}
        self.includes: dict[str, list[tuple[str, str]]] = {}
        self.listed_includes: list[dict[str, Any]] = []
        # When set, the revision of dev that `resolve` and `/revisions` list and a
        # bundle read reports.
        self.dev_revision: int | None = None
        # Page sizes of bundle reads and listings (``None``: one page), and the
        # number of later pages that answer SnapshotChanged.
        self.bundle_page_size: int | None = None
        self.listing_page_size: int | None = None
        self.snapshot_changes = 0
        self.poll_after_seconds = 0
        # While set, reading or changing values answers 403 CliPermissionRequired
        # with these details. The status route gives the statuses in turn, the last
        # one again and again; ``allowed`` lets values through.
        self.permission: dict[str, Any] | None = None
        self.permission_statuses: list[str | httpx.Response | Exception] = ["pending"]
        self.permission_polls = 0
        # Answer like a server that does not know the current field names yet.
        self.former_names = False

    def secrets_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.startswith("/v0/secrets/")]

    def bodies(self) -> list[Any]:
        return [json.loads(r.content) if r.content else None for r in self.secrets_requests()]

    def handler(self, request: httpx.Request) -> httpx.Response:
        reply = self._answer(request)
        if self.former_names and reply.is_success:
            return httpx.Response(reply.status_code, json=with_former_names(reply.json()))
        return reply

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v0/platform/auth/workload/exchange":
            return self._exchange()
        if request.method == "GET" and path.startswith("/v0/platform/auth/cli-permissions/"):
            return self._permission_status(path.rsplit("/", 1)[-1])
        if self.permission is not None and path.removeprefix("/v0/secrets/") in VALUE_ROUTES:
            return api_error(
                403, "CliPermissionRequired", "The environment is protected.", **self.permission
            )
        if request.method == "GET" and path == "/v0/secrets/meta" and not self.meta_replies:
            # Served from composition_enabled; queued replies are for the requests after it.
            features = ["composition"] if self.composition_enabled else []
            return httpx.Response(
                200, json={"features": features, "limits": {"bundle_entries": 5000}}
            )
        queue = self.meta_replies if path == "/v0/secrets/meta" else self.replies
        if queue:
            reply = queue.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return public_change_set(request, reply)
        if path.startswith("/v0/secrets/") and (refusal := contract_refusal(request)):
            return refusal
        if request.method == "GET" and path == "/v0/secrets/projects":
            return httpx.Response(200, json={"items": self.projects, "next_cursor": None})
        if request.method == "POST" and path == "/v0/secrets/projects/resolve":
            answer = resolved(self.credential_kind)
            if self.dev_revision is not None:
                answer["environments"][0]["environment"]["revision"] = self.dev_revision
            return httpx.Response(200, json=answer)
        if request.method == "POST" and path == "/v0/secrets/revisions":
            return self._revisions(json.loads(request.content))
        if request.method == "POST" and path == "/v0/secrets/projects":
            return self._create_project(json.loads(request.content))
        if request.method == "POST" and path.endswith("/environments"):
            return self._create_environment(path.split("/")[-2], json.loads(request.content))
        if request.method == "POST" and path == "/v0/secrets/listing":
            return self._listing(json.loads(request.content))
        if request.method == "GET" and path == "/v0/platform/accounts":
            return httpx.Response(200, json={"items": self.accounts, "next_cursor": None})
        if request.method == "POST" and path == "/v0/secrets/bundle":
            return self._bundle(json.loads(request.content))
        if request.method == "POST" and path == "/v0/secrets/describe":
            if self.secret is None:
                return api_error(404, "NotFound", "Not found.")
            return httpx.Response(200, json={"secret": self.secret})
        if request.method == "POST" and path == "/v0/secrets/versions/value":
            body = json.loads(request.content)
            value = self.versions.get(body.get("version"))
            if value is None:
                return api_error(404, "NotFound", "Not found.")
            return httpx.Response(
                200,
                json={
                    "secret_id": "0193d0e2-7b6a-7c3e-9f00-000000000001",
                    "key": body["key"],
                    "path": body["path"],
                    "version": body["version"],
                    "kind": "literal",
                    "value": value,
                    "expanded": False,
                },
            )
        if request.method == "POST" and path == "/v0/secrets/change-sets":
            return self._change_set(json.loads(request.content))
        if request.method == "POST" and path == "/v0/secrets/versions":
            return self._versions(json.loads(request.content))
        if request.method == "GET" and path == "/v0/secrets/change-sets":
            return httpx.Response(200, json={"items": self.change_sets, "next_cursor": None})
        if request.method == "GET" and path.startswith("/v0/secrets/change-sets/"):
            found = self.details.get(path.rsplit("/", 1)[-1])
            if found is None:
                return api_error(404, "NotFound", "Not found.")
            return httpx.Response(200, json=found)
        if request.method == "POST" and path.endswith("/revert"):
            return self._revert(path.split("/")[-2], json.loads(request.content))
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    # ── permission in the browser ─────────────────────────────────────────────

    def ask_permission(self, *statuses: str | httpx.Response | Exception, **details: Any) -> None:
        """Refuse values until the status route answers ``allowed``."""
        self.permission = {
            "permission_code": PERMISSION_CODE,
            "permission_url": f"https://app.example.test/allow/{PERMISSION_CODE}",
            "expires_at": "2026-12-23T14:42:00Z",
            "poll_interval_seconds": 2,
            "window_seconds": 3600,
            "environment_refs": [DEV_REF],
            "actions": ["read"],
            **details,
        }
        self.permission_statuses = list(statuses)

    def _permission_status(self, code: str) -> httpx.Response:
        assert self.permission is not None and code == self.permission["permission_code"]
        self.permission_polls += 1
        found = self.permission_statuses[0]
        if len(self.permission_statuses) > 1:
            self.permission_statuses.pop(0)
        if isinstance(found, Exception):
            raise found
        if isinstance(found, httpx.Response):
            return found
        expires_at = self.permission["expires_at"]
        if found == "allowed":
            self.permission = None
        return httpx.Response(
            200,
            json={
                "code": code,
                "status": found,
                "expires_at": expires_at,
                "allowed_until": "2026-12-23T15:32:00Z" if found == "allowed" else None,
            },
        )

    # ── change sets ───────────────────────────────────────────────────────────

    def store(self, key: str, *values: str | None, path: str = "/") -> None:
        """Store *key* with one version per value; ``None`` is a deletion."""
        self.stored[(path, key.lower())] = {"key": key, "versions": list(values)}

    def current(self, key: str, path: str = "/") -> str | None:
        found = self.stored.get((path, key.lower()))
        return found["versions"][-1] if found else None

    def change_set_bodies(self) -> list[dict[str, Any]]:
        return [
            json.loads(r.content)
            for r in self.secrets_requests()
            if r.url.path == "/v0/secrets/change-sets"
        ]

    def _change_set(self, body: dict[str, Any]) -> httpx.Response:
        dry_run = body.get("dry_run") is True
        key = body.get("idempotency_key")
        if not dry_run:
            assert isinstance(key, str) and len(key) == 36, "an apply needs an idempotency key"
            if key in self.applied:
                # A replay: the first status and body, with replayed true.
                return httpx.Response(201, json={**self.applied[key], "replayed": True})
        else:
            assert "idempotency_key" not in body
        assert body.get("client", {}).get("name") == "rvs", body.get("client")
        expected = body.get("expected_revision")
        if expected is not None and expected != self.revision:
            return api_error(
                409,
                "RevisionConflict",
                reason="revision_mismatch",
                current_revision=self.revision,
            )
        results = [self._item(ordinal, item, dry_run) for ordinal, item in enumerate(body["items"])]
        for found in results:
            if isinstance(found, httpx.Response):
                return found
        items = [found for found in results if isinstance(found, dict)]
        answer: dict[str, Any] = {
            "change_set": None,
            "dry_run": dry_run,
            "replayed": False,
            "base_revision": self.revision,
            "items": [public_item(item) for item in items],
        }
        if dry_run:
            if self.on_dry_run is not None:
                self.on_dry_run()
            return httpx.Response(200, json=answer)
        if all(item["result"] == "unchanged" for item in items):
            return httpx.Response(200, json=answer)
        for ordinal, item in enumerate(body["items"]):
            self._apply(item, items[ordinal])
        self.revision += 1
        answer["change_set"] = {
            "ref": f"sc_{'abcdefgh'[len(self.applied) % 8]}2345678",
            "environment": {"ref": DEV_REF, "slug": "dev"},
            "resulting_revision": self.revision,
            "created_at": "2026-12-11T10:00:00Z",
        }
        self.applied[key] = answer
        if self.fail_after_apply:
            self.fail_after_apply -= 1
            raise httpx.ReadError("connection reset after the write")
        return httpx.Response(201, json=answer)

    # ── values ────────────────────────────────────────────────────────────────

    def _bundle(self, body: dict[str, Any]) -> httpx.Response:
        revision = self.dev_revision if self.dev_revision is not None else 7
        if body.get("cursor") and self.snapshot_changes:
            self.snapshot_changes -= 1
            return api_error(409, "SnapshotChanged", revision={DEV_REF: revision})
        answer = bundle_answer(
            self.entries, body, page_size=self.bundle_page_size, revision=revision
        )
        if body.get("if_none_match") == answer["etag"]:
            return httpx.Response(
                200,
                json={"not_modified": True, "etag": answer["etag"], "revision": answer["revision"]},
            )
        return httpx.Response(200, json=answer)

    def _revisions(self, body: dict[str, Any]) -> httpx.Response:
        items = []
        for target in body["targets"]:
            if target["project"] not in {PROJECT_REF, "payments-api", "platform/payments-api"}:
                continue
            wanted = target.get("environments")
            environments = []
            for item in ENVIRONMENTS:
                if wanted is not None and not {item["ref"], item["slug"]} & set(wanted):
                    continue
                revision = item["revision"]
                if item["ref"] == DEV_REF and self.dev_revision is not None:
                    revision = self.dev_revision
                environments.append(
                    {"ref": item["ref"], "slug": item["slug"], "revision": revision}
                )
            items.append(
                {
                    "project": {"ref": PROJECT_REF, "name": "payments-api"},
                    "environments": environments,
                }
            )
        return httpx.Response(
            200, json={"items": items, "poll_after_seconds": self.poll_after_seconds}
        )

    def _folder_item(self, base: dict[str, Any], item: dict[str, Any], dry_run: bool) -> Any:
        path = item["path"]
        if item["op"] == "folder.create":
            return {**base, "result": "create_folder"}
        if item["op"] == "folder.rename":
            return {**base, "result": "rename_folder"}
        folders, secrets = self.folder_contents.get(path, (0, 0))
        if (folders or secrets) and not item.get("recursive"):
            if not dry_run:
                return api_error(409, "FolderNotEmpty", "The folder is not empty.")
            return {**base, "result": "conflict", "code": "FolderNotEmpty"}
        return {**base, "result": "delete_folder", "folders": folders, "secrets": secrets}

    def _include_item(self, base: dict[str, Any], item: dict[str, Any], dry_run: bool) -> Any:
        """``include.*``: refused with ``IncludeInvalid`` and its reason, as the service does."""
        found = self.includes.setdefault(item["path"], [])
        source = (item["source"]["environment"], item["source"].get("path", "/"))
        base = {**base, "source": {"environment_ref": DEV_REF, "path": source[1]}}

        def invalid(reason: str) -> Any:
            if not dry_run:
                return api_error(422, "IncludeInvalid", ordinals=[base["ordinal"]], reason=reason)
            return {
                **base,
                "result": "invalid",
                "type": "include",
                "code": "IncludeInvalid",
                "reason": reason,
            }

        if item["op"] == "include.add":
            if source[1] == item["path"] and source[0] in {"dev", DEV_REF}:
                return invalid("self")
            if source in found:
                return invalid("duplicate_source")
            position = item.get("position") or len(found) + 1
            if not 1 <= position <= len(found) + 1:
                return invalid("position_out_of_range")
            return {**base, "result": "add_include", "position": position}
        if source not in found:
            return invalid("not_included")
        before = found.index(source) + 1
        if item["op"] == "include.remove":
            return {**base, "result": "remove_include", "before_position": before}
        if not 1 <= item["position"] <= len(found):
            return invalid("position_out_of_range")
        return {
            **base,
            "result": "move_include",
            "position": item["position"],
            "before_position": before,
        }

    def _item(self, ordinal: int, item: dict[str, Any], dry_run: bool) -> Any:
        if item["op"].startswith("include."):
            base = {"ordinal": ordinal, "op": item["op"], "path": item["path"], "key": None}
            return self._include_item(base, item, dry_run)
        if item["op"].startswith("folder."):
            base = {"ordinal": ordinal, "op": item["op"], "path": item["path"], "key": None}
            return self._folder_item(base, item, dry_run)
        op, path, key = item["op"], item["path"], item.get("key")
        found = self.stored.get((path, str(key).lower()))
        live = found is not None and found["versions"][-1] is not None
        base = {"ordinal": ordinal, "op": op, "path": path, "key": key}
        versions = found["versions"] if found else []
        if op == "secret.set":
            stored_kind = self.kinds.get((path, str(key).lower()), "literal") if live else None
            new_kind = item.get("kind", "literal") if "value" in item else stored_kind
            base = {**base, "before_kind": stored_kind, "after_kind": new_kind}
            if live and found["key"] != key and not item.get("allow_case_mismatch"):
                if not dry_run:
                    return api_error(
                        409,
                        "KeyCaseConflict",
                        conflicts=[{"key": key, "stored_key": found["key"], "path": path}],
                    )
                return {**base, "result": "case_conflict", "stored_key": found["key"]}
            if not live:
                return {
                    **base,
                    "exists": False,
                    "result": "create",
                    "before_version": len(versions) or None,
                    "after_version": len(versions) + 1,
                }
            stored_key = found["key"]
            if self.value_read and item.get("value", versions[-1]) == versions[-1]:
                if "comment" not in item:
                    return {
                        **base,
                        "key": stored_key,
                        "exists": True,
                        "result": "unchanged",
                        "before_version": len(versions),
                        "after_version": None,
                    }
            return {
                **base,
                "key": stored_key,
                "exists": True,
                "result": "update",
                "before_version": len(versions),
                "after_version": len(versions) + 1,
            }
        if op == "secret.delete":
            if not live:
                if not dry_run:
                    return api_error(404, "NotFound", "Not found.", keys=[key])
                return {**base, "result": "missing"}
            return {
                **base,
                "key": found["key"],
                "result": "delete",
                "before_version": len(versions),
                "after_version": len(versions) + 1,
            }
        if op == "secret.rollback":
            target = item["to_version"]
            if found is None or not 1 <= target <= len(versions):
                if not dry_run:
                    return api_error(404, "NotFound", "Not found.", keys=[key])
                return {**base, "result": "missing"}
            tombstone = versions[target - 1] is None
            return {
                **base,
                "key": found["key"],
                "result": "delete" if tombstone else "rollback",
                "before_version": len(versions),
                "after_version": len(versions) + 1,
            }
        raise AssertionError(f"unexpected op {op}")

    def _apply(self, item: dict[str, Any], result: dict[str, Any]) -> None:
        if result["result"] == "unchanged":
            return
        if item["op"].startswith("folder."):
            self.folders_changed.append(item)
            return
        if item["op"].startswith("include."):
            found = self.includes.setdefault(item["path"], [])
            source = (item["source"]["environment"], item["source"].get("path", "/"))
            if source in found:
                found.remove(source)
            if item["op"] != "include.remove":
                found.insert(result["position"] - 1, source)
            return
        if item["op"] == "secret.set" and result.get("after_kind"):
            self.kinds[(item["path"], item["key"].lower())] = result["after_kind"]
        path, key = item["path"], item["key"]
        found = self.stored.setdefault((path, key.lower()), {"key": key, "versions": []})
        versions = found["versions"]
        if item["op"] == "secret.set":
            versions.append(item.get("value", versions[-1] if versions else ""))
        elif item["op"] == "secret.delete":
            versions.append(None)
        else:
            versions.append(versions[item["to_version"] - 1])

    def _versions(self, body: dict[str, Any]) -> httpx.Response:
        if self.history is not None:
            return httpx.Response(200, json={"items": self.history, "next_cursor": None})
        found = self.stored.get((body["path"], body["key"].lower()))
        if found is None:
            return api_error(404, "NotFound", "Not found.")
        versions = [
            {
                "version": number,
                "action": "created" if number == 1 else "deleted" if value is None else "updated",
                "kind": None if value is None else "literal",
                "fields_written": [] if value is None else ["value"],
                "change_set_ref": "sc_b2345678",
                "actor": {"type": "user", "ref": "us_23456789", "label": "alice"},
                "credential_kind": "cli_session",
                "created_at": "2026-12-10T09:30:00Z",
            }
            for number, value in enumerate(found["versions"], start=1)
        ]
        versions.reverse()
        return httpx.Response(
            200, json={"items": versions[: body.get("limit", 50)], "next_cursor": None}
        )

    def _revert(self, ref: str, body: dict[str, Any]) -> httpx.Response:
        detail = self.details.get(ref)
        if detail is None:
            return api_error(404, "NotFound", "Not found.")
        if self.revert_conflict is not None:
            return api_error(409, "RevertConflict", ordinals=self.revert_conflict)
        dry_run = body.get("dry_run") is True
        assert dry_run or len(body.get("idempotency_key", "")) == 36
        assert body.get("client") == {"name": "rvs", "action": "revert"}, body.get("client")
        items = [
            {
                "ordinal": item["ordinal"],
                "op": item["op"],
                "path": item["path"],
                "key": item["key"],
                "outcome": "rolled_back",
                "before_version": item["after_version"],
                "after_version": (item["after_version"] or 0) + 1,
            }
            for item in detail["items"]
        ]
        answer: dict[str, Any] = {
            "change_set": None,
            "dry_run": dry_run,
            "replayed": False,
            "base_revision": self.revision,
            "items": items,
        }
        if not dry_run:
            self.revision += 1
            answer["change_set"] = {
                "ref": "sc_z2345678",
                "environment": {"ref": DEV_REF, "slug": "dev"},
                "resulting_revision": self.revision,
                "created_at": "2026-12-11T10:00:00Z",
            }
        return httpx.Response(201 if not dry_run else 200, json=answer)

    # ── projects, environments, listings ──────────────────────────────────────

    def _create_project(self, body: dict[str, Any]) -> httpx.Response:
        assert isinstance(body.get("idempotency_key"), str) and len(body["idempotency_key"]) == 36
        self.created.append(body)
        answer = resolved(self.credential_kind)
        answer["project"]["name"] = body["name"]
        for entry in answer["environments"]:
            protected = entry["environment"]["protected"]
            entry["access"]["value_read"] = entry["access"]["value_write"] = not protected
        answer["replayed"] = False
        return httpx.Response(201, json=answer)

    def _create_environment(self, project_ref: str, body: dict[str, Any]) -> httpx.Response:
        assert project_ref == PROJECT_REF
        assert isinstance(body.get("idempotency_key"), str) and len(body["idempotency_key"]) == 36
        self.created.append(body)
        created = environment(
            "se_q2345678", body["slug"], body["tier"], protected=body["tier"] == "production"
        )
        created["name"] = body["name"]
        return httpx.Response(201, json={"environment": created, "replayed": False})

    def _listing(self, body: dict[str, Any]) -> httpx.Response:
        if body["path"] != "/" and not any(
            folder["path"] == body["path"] for folder in self.listed_folders
        ):
            return api_error(404, "NotFound", "Not found.")
        if body.get("cursor") and self.snapshot_changes:
            self.snapshot_changes -= 1
            return api_error(409, "SnapshotChanged", revision={DEV_REF: self.revision})
        dev = ENVIRONMENTS[0]
        # Comments' first lines come only when asked for, as the service sends them.
        secrets = [
            {
                name: value
                for name, value in secret.items()
                if name != "comment_first_line" or body.get("comments") == "first_line"
            }
            for secret in self.listed_secrets
        ]
        start = int(str(body["cursor"]).removeprefix("lc-")) if body.get("cursor") else 0
        size = self.listing_page_size
        end = len(secrets) if size is None else min(len(secrets), start + size)
        return httpx.Response(
            200,
            json={
                "environment": dict(dev),
                "path": body["path"],
                "folder": {"ref": "sf_root2345", "path": body["path"]},
                "revision": {DEV_REF: self.revision},
                "folders": self.listed_folders,
                "items": secrets[start:end],
                "next_cursor": f"lc-{end}" if end < len(secrets) else None,
                "includes": [] if body.get("includes") is False else self.listed_includes,
            },
        )

    def exchanges(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == "/v0/platform/auth/workload/exchange"]

    def _exchange(self) -> httpx.Response:
        now = datetime.now(UTC)
        return httpx.Response(
            200,
            json={
                "session": WORKLOAD_SESSIONS[len(self.exchanges()) - 1],
                "expires_in": 900,
                "expires_at": (now + timedelta(minutes=15)).isoformat(),
                "authorization_expires_at": (now + timedelta(hours=1)).isoformat(),
                "account": {"ref": ACCOUNT["ref"], "handle": "acme", "type": "organization"},
                "workload": {
                    "ref": WORKLOAD,
                    "name": "deploy",
                    "scenario": "organization_workload",
                },
                "trust": {
                    "ref": "ft_23456789",
                    "provider": "github_actions",
                    "access_ceiling": "read",
                },
                "registry_endpoints": {},
            },
        )


@pytest.fixture
def secrets_home(monkeypatch, tmp_path: Path) -> Path:
    """An empty HOME, rvs home, and working directory; no credential variables."""
    for name in ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    rvs_home = home / ".rvs"
    rvs_home.mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RVS_HOME", str(rvs_home))
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", rvs_home)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", rvs_home / "config.toml")
    monkeypatch.setattr(cfg_mod, "PROFILE_ENV_FILE", rvs_home / "profiles.env")
    monkeypatch.setenv("RVS_API_URL", API)
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()
    monkeypatch.chdir(work)
    output.set_json(False)
    trust.reset_process_state()
    control.reset_process_state()
    account_cmd._identities.clear()
    yield work
    output.set_json(False)
    control.reset_process_state()


@pytest.fixture
def fake_api(monkeypatch, secrets_home: Path) -> FakeSecretsApi:
    fake = FakeSecretsApi()
    transport = httpx.MockTransport(fake.handler)
    real_client = httpx.Client

    def client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs.pop("transport", None)
        return real_client(*args, transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    return fake


def write_profile(account_ref: str | None = "ac_23456789", handle: str = "alice") -> None:
    """Save a signed-in profile whose acting account is *account_ref*."""
    lines = [
        "schema_version = 1",
        'default_profile = "default"',
        "",
        "[profiles.default]",
        f'api_url = "{API}"',
    ]
    if account_ref:
        lines += [
            f'account_ref = "{account_ref}"',
            f'active_account_ref = "{account_ref}"',
            "",
            f"[profiles.default.accounts.{account_ref}]",
            'account_type = "personal"',
            f'account_handle = "{handle}"',
        ]
    cfg_mod.CONFIG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def signed_in(monkeypatch, *, refreshed_token: str | None = None) -> list[str]:
    """Use a stored device session; return the log of session refreshes."""
    from rvs import client as client_mod

    refreshes: list[str] = []
    monkeypatch.setattr(client_mod.auth_mod, "credential_origin_error", lambda _profile: None)
    monkeypatch.setattr(client_mod.auth_mod, "credential_needs_refresh", lambda _profile: False)
    monkeypatch.setattr(
        client_mod.auth_mod, "get_token", lambda _profile, refresh=True: SESSION_TOKEN
    )

    def refresh(profile: str, **_kwargs: Any) -> str | None:
        refreshes.append(profile)
        return refreshed_token

    monkeypatch.setattr(client_mod.auth_mod, "refresh_expiring_credential", refresh)
    return refreshes
