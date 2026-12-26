"""CI federation: a CI job's OIDC token is exchanged for an in-memory workload session."""

import base64
import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

import httpx2 as httpx
import pytest
from rvs import config as cfg_mod
from rvs import entrypoint
from rvs.account import commands as account_cmd
from rvs.artifacts import targets
from rvs.auth import control, credentials
from rvs.cli import app
from rvs.client import ApiClient, ApiError
from rvs.subprocesses import child_environment
from typer.testing import CliRunner


if TYPE_CHECKING:
    from pathlib import Path


runner = CliRunner()
API = "https://api.example.test"
OTHER_API = "https://api.other.example.test"
GITHUB_HOST = "token.actions.example.test"
GITHUB_URL = f"https://{GITHUB_HOST}/_apis/token?api-version=2.0"
GITHUB_REQUEST = "github-request-secret"
WORKLOAD = "wk_23456789"
ACCOUNT = {"ref": "ac_acme2345", "handle": "acme", "type": "organization"}
SESSIONS = [f"rvs_wis{letter * 43}" for letter in "ABCDEFGH"]
ACCOUNT_TOKEN = "rvs_oat" + "A" * 43
NATIVE_TOKEN = "rvs_slt" + "A" * 43
REPOSITORY = {
    "ref": "ar_xyzabcde",
    "name": "packages",
    "account": ACCOUNT,
    "namespace": {"ref": "in_abcdefgh", "name": "platform", "realm": "internal"},
    "formats": [{"format": "pypi"}],
}
FEDERATION_VARIABLES = (
    "RVS_TOKEN",
    "RVS_AUTH",
    "RVS_WORKLOAD",
    "RVS_OIDC_TOKEN",
    "RVS_OIDC_AUDIENCE",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "GITHUB_ACTIONS",
    "GITHUB_SERVER_URL",
    "GITLAB_CI",
    "TF_BUILD",
    "BUILDKITE",
    "CIRCLECI",
    "BITBUCKET_BUILD_NUMBER",
    "RVS_PROFILE",
    "RVS_ACCOUNT_REF",
    "RVS_SESSION_ID",
    "RVS_API_URL",
    "RVS_REPOSITORY_DOMAIN",
    "RVS_ENV_FILE",
    "RVS_WRAPPED_TOOL",
)


def assertion(audience: str = API, **claims: object) -> str:
    def encode(value: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{encode({'alg': 'RS256'})}.{encode({'aud': audience, **claims})}.signature"


def error(status: int, code: str, message: str = "refused", **details: object) -> httpx.Response:
    body = {
        "error": {"code": code, "message": message, "details": details or None},
        "request_id": "req_123",
    }
    return httpx.Response(status, json=body)


def refusal(
    status: int,
    code: str,
    message: str = "refused",
    *,
    reason: str | None = None,
    denial_ref: str | None = None,
    retry_after: int | None = None,
) -> httpx.Response:
    """A workload exchange error as the API sends it: every `details` key, null when unused."""
    response = error(
        status, code, message, reason=reason, denial_ref=denial_ref, retry_after=retry_after
    )
    if retry_after is not None:
        response.headers["Retry-After"] = str(retry_after)
    return response


class FakeRavenstash:
    """A Ravenstash API and a GitHub token service behind one mock transport."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.exchange_replies: list[httpx.Response] = []
        self.github_replies: list[httpx.Response | Exception] = []
        self.api_replies: list[httpx.Response] = []
        self.issued = 0
        self.horizon = datetime.now(UTC) + timedelta(hours=1)
        self.registry_endpoints: dict | None = None

    # ── requests by kind ──────────────────────────────────────────────────────

    def exchanges(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == "/v0/platform/auth/workload/exchange"]

    def github(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == GITHUB_HOST]

    def api(self) -> list[httpx.Request]:
        return [r for r in self.requests if r not in self.exchanges() and r not in self.github()]

    # ── replies ───────────────────────────────────────────────────────────────

    def session_payload(self, host: str) -> dict:
        session = SESSIONS[self.issued]
        self.issued += 1
        now = datetime.now(UTC)
        payload = {
            "session": session,
            "expires_in": 900,
            "expires_at": (now + timedelta(minutes=15)).isoformat(),
            "authorization_expires_at": self.horizon.isoformat(),
            "account": ACCOUNT,
            "workload": {"ref": WORKLOAD, "name": "release", "scenario": "organization_workload"},
            "trust": {"ref": "ft_23456789", "provider": "github_actions", "access_ceiling": "read"},
            "registry_endpoints": self.registry_endpoints or {},
        }
        del host
        return payload

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == GITHUB_HOST:
            reply = self.github_replies.pop(0) if self.github_replies else None
            if isinstance(reply, Exception):
                raise reply
            if reply is not None:
                return reply
            audience = parse_qs(request.url.query.decode())["audience"][0]
            return httpx.Response(200, json={"value": assertion(audience, run_id="1")})
        if request.url.path == "/v0/platform/auth/workload/exchange":
            assert "Authorization" not in request.headers
            if self.exchange_replies:
                return self.exchange_replies.pop(0)
            return httpx.Response(200, json=self.session_payload(request.url.host))
        if self.api_replies:
            return self.api_replies.pop(0)
        path = request.url.path
        if path == "/v0/platform/me":
            return httpx.Response(200, json=self.identity())
        if path == "/v0/artifacts/repositories/resolve":
            return httpx.Response(200, json=REPOSITORY)
        if path == f"/v0/artifacts/repositories/{REPOSITORY['ref']}/mint-token":
            requested = json.loads(request.content)["duration_seconds"]
            remaining = int((self.horizon - datetime.now(UTC)).total_seconds())
            return httpx.Response(
                200,
                json={
                    "access_token": NATIVE_TOKEN,
                    "token_type": "Bearer",
                    # The server clamps to the workload's authorization horizon.
                    "expires_in": min(requested, remaining),
                    "account_ref": ACCOUNT["ref"],
                    "target": {"repository_ref": REPOSITORY["ref"]},
                    "formats": ["pypi"],
                    "operations": ["read"],
                    "native_path": "/in/ar_xyzabcde",
                },
            )
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    @staticmethod
    def identity() -> dict:
        return {
            "principal_type": "automation",
            "user": None,
            "email": None,
            "personal_account": None,
            "credential": {
                "scenario": "organization_workload",
                "account": ACCOUNT,
                "federation": {
                    "workload_ref": WORKLOAD,
                    "workload_name": "release",
                    "trust_ref": "ft_23456789",
                    "provider": "github_actions",
                    "access_ceiling": "read",
                    "authorization_expires_at": "2026-12-11T12:00:00+00:00",
                },
            },
        }


@pytest.fixture
def home(monkeypatch, tmp_path: Path) -> Path:
    """A fresh CI runner: an empty HOME and temporary directory, no saved profile."""
    for name in FEDERATION_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    config_dir = tmp_path / "home" / ".rvs"
    for home in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(home, str(tmp_path / "home"))
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_dir / "config.toml")
    monkeypatch.setattr(cfg_mod, "PROFILE_ENV_FILE", config_dir / "profiles.env")
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("RVS_API_URL", API)
    return tmp_path


@pytest.fixture
def server(monkeypatch, home: Path) -> FakeRavenstash:
    fake = FakeRavenstash()
    transport = httpx.MockTransport(lambda request: fake.handler(request))
    real_client = httpx.Client

    def client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs.pop("transport", None)
        return real_client(*args, transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setattr(control.time, "sleep", lambda _seconds: None)
    return fake


@pytest.fixture
def oidc(monkeypatch, server: FakeRavenstash) -> FakeRavenstash:
    """A job that names its workload and receives its token from the CI provider."""
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion())
    return server


@pytest.fixture
def github(monkeypatch, server: FakeRavenstash) -> FakeRavenstash:
    """A GitHub Actions job with `id-token: write`."""
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", GITHUB_URL)
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", GITHUB_REQUEST)
    return server


def _stderr_json(result: Any) -> dict:
    lines = [line for line in result.stderr.splitlines() if line.startswith("{")]
    return json.loads(lines[-1])


def _main(monkeypatch, *arguments: str) -> int:
    """Run the real entry point, which turns federation errors into exit codes."""
    monkeypatch.setattr("sys.argv", ["rvs", *arguments])
    with pytest.raises(SystemExit) as exited:
        entrypoint.main()
    return int(exited.value.code or 0)


# ── source selection ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("auth", "token", "workload", "expected"),
    [
        (None, ACCOUNT_TOKEN, None, "token"),
        (None, None, WORKLOAD, "oidc"),
        (None, ACCOUNT_TOKEN, WORKLOAD, "Both RVS_TOKEN and RVS_WORKLOAD are set"),
        (None, "", WORKLOAD, "RVS_TOKEN is set but empty"),
        (None, None, None, "session"),
        # An empty RVS_TOKEN is still a token without RVS_AUTH=oidc; it fails validation.
        (None, "", None, "token"),
        ("token", ACCOUNT_TOKEN, None, "token"),
        ("token", None, None, "RVS_TOKEN is empty"),
        ("token", "", WORKLOAD, "RVS_TOKEN is empty"),
        ("token", ACCOUNT_TOKEN, WORKLOAD, "RVS_WORKLOAD is also set"),
        ("oidc", None, WORKLOAD, "oidc"),
        ("oidc", "", WORKLOAD, "oidc"),
        ("oidc", ACCOUNT_TOKEN, WORKLOAD, "remove RVS_TOKEN"),
        ("oidc", ACCOUNT_TOKEN, None, "remove RVS_TOKEN"),
        ("oidc", None, None, "RVS_WORKLOAD is required"),
        ("oidc", "", None, "RVS_WORKLOAD is required"),
        ("OIDC", None, WORKLOAD, "oidc"),
        # Kubernetes sign-in is workload federation with the pod's token file.
        ("kubernetes", None, WORKLOAD, "oidc"),
        ("Kubernetes", "", WORKLOAD, "oidc"),
        ("kubernetes", ACCOUNT_TOKEN, WORKLOAD, "(RVS_AUTH=kubernetes); remove RVS_TOKEN"),
        ("kubernetes", None, None, "RVS_WORKLOAD is required"),
        ("kubernetes", None, "wk_not-a-ref", "RVS_WORKLOAD must be a workload reference"),
        ("session", None, None, "RVS_AUTH must be `token`, `oidc`, or `kubernetes`"),
        ("bogus", ACCOUNT_TOKEN, None, "RVS_AUTH must be `token`, `oidc`, or `kubernetes`"),
        (None, None, "wk_not-a-ref", "RVS_WORKLOAD must be a workload reference"),
        ("oidc", None, "WK_23456789", "RVS_WORKLOAD must be a workload reference"),
    ],
)
def test_every_row_of_the_resolution_table(
    monkeypatch, home, auth, token, workload, expected
) -> None:
    for name, value in (("RVS_AUTH", auth), ("RVS_TOKEN", token), ("RVS_WORKLOAD", workload)):
        if value is not None:
            monkeypatch.setenv(name, value)
    if expected in {"token", "oidc", "session"}:
        assert control.credential_source() == expected
        return
    with pytest.raises(control.FederationError) as raised:
        control.credential_source()
    assert expected in str(raised.value)
    assert raised.value.exit_code == control.FEDERATION_CONFIG_EXIT_CODE == 78
    assert raised.value.code == "FederationConfigInvalid"


def test_an_empty_rvs_auth_counts_as_unset(monkeypatch, home) -> None:
    monkeypatch.setenv("RVS_AUTH", "")
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    assert control.credential_source() == "oidc"


def test_a_pinned_source_never_uses_a_stored_session(monkeypatch, home) -> None:
    monkeypatch.setenv("RVS_AUTH", "token")
    with pytest.raises(control.FederationError):
        credentials.get_token("default")


def test_an_invalid_token_still_fails_closed_without_rvs_auth(monkeypatch, home) -> None:
    monkeypatch.setenv("RVS_TOKEN", "")
    result = runner.invoke(app, ["auth", "whoami"])
    assert result.exit_code == 1
    assert "RVS_TOKEN must contain" in result.stderr


def test_a_conflict_is_reported_by_the_first_command_that_needs_a_credential(
    monkeypatch, server
) -> None:
    monkeypatch.setenv("RVS_TOKEN", ACCOUNT_TOKEN)
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)

    assert runner.invoke(app, ["--version"]).exit_code == 0
    assert runner.invoke(app, ["profile", "list"]).exit_code == 0
    assert runner.invoke(app, ["art", "--help"]).exit_code == 0
    assert _main(monkeypatch, "auth", "whoami") == 78
    assert server.requests == []


# ── the assertion ─────────────────────────────────────────────────────────────


def test_github_actions_token_is_requested_for_the_api_origin(github) -> None:
    session = control.workload_session()

    request = github.github()[0]
    assert request.headers["Authorization"] == f"bearer {GITHUB_REQUEST}"
    assert parse_qs(request.url.query.decode()) == {
        "api-version": ["2.0"],
        "audience": [API],
    }
    assert b"audience=https%3A%2F%2Fapi.example.test" in request.url.query
    exchange = json.loads(github.exchanges()[0].content)
    assert exchange["workload"] == WORKLOAD
    assert control.unverified_claims(exchange["assertion"])["aud"] == API
    assert session.assertion_source == "github_actions"
    assert session.audience == API


def test_the_audience_override_is_url_encoded(monkeypatch, github) -> None:
    monkeypatch.setenv("RVS_OIDC_AUDIENCE", "https://aud.example.test/a b?x=1&y")
    control.workload_session()
    request = github.github()[0]
    assert b"audience=https%3A%2F%2Faud.example.test%2Fa%20b%3Fx%3D1%26y" in request.url.query


def test_a_request_url_without_a_query_gets_one(monkeypatch, github) -> None:
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", f"https://{GITHUB_HOST}/token")
    control.workload_session()
    assert github.github()[0].url.query == b"audience=https%3A%2F%2Fapi.example.test"


def test_rvs_oidc_token_wins_over_the_github_request(monkeypatch, github) -> None:
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion(run_id="env"))
    session = control.workload_session()
    assert github.github() == []
    assert session.assertion_source == "RVS_OIDC_TOKEN"
    exchanged = json.loads(github.exchanges()[0].content)["assertion"]
    assert control.unverified_claims(exchanged)["run_id"] == "env"


@pytest.mark.parametrize(
    ("environment", "message"),
    [
        ({"GITHUB_ACTIONS": "true"}, "Add `permissions: id-token: write` to this job"),
        (
            {"GITHUB_ACTIONS": "true", "ACTIONS_ID_TOKEN_REQUEST_URL": GITHUB_URL},
            "pull requests from forks never get one",
        ),
        (
            {"GITLAB_CI": "true"},
            f"Add an `id_tokens:` block named RVS_OIDC_TOKEN with `aud: {API}`",
        ),
        (
            {"TF_BUILD": "True"},
            "set RVS_OIDC_TOKEN to it and RVS_OIDC_AUDIENCE to api://AzureADTokenExchange",
        ),
        (
            {"BUILDKITE": "true"},
            f"`buildkite-agent oidc request-token --audience {API}`",
        ),
        (
            {"CIRCLECI": "true"},
            f"""`circleci run oidc get --claims '{{"aud": "{API}"}}'`""",
        ),
        (
            {"BITBUCKET_BUILD_NUMBER": "7"},
            f"Add an `oidc:` block with `audiences: [{API}]` to this step",
        ),
        # A CI runner inside Kubernetes gets its CI service's fix, not the pod's.
        (
            {"BUILDKITE": "true", "KUBERNETES_SERVICE_HOST": "10.0.0.1"},
            "buildkite-agent oidc request-token",
        ),
        ({}, "Set RVS_OIDC_TOKEN to the OIDC token"),
        ({"RVS_OIDC_TOKEN": "  "}, "Set RVS_OIDC_TOKEN"),
    ],
)
def test_a_missing_token_fails_before_any_network_call(
    monkeypatch, server, environment, message
) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["auth", "ci", "check"])

    assert result.exit_code == 78
    assert message in " ".join(result.stderr.split())
    assert server.requests == []


def test_a_refused_github_request_names_the_missing_permission(github) -> None:
    github.github_replies = [httpx.Response(403, json={"message": "forbidden"})]
    with pytest.raises(control.FederationError) as raised:
        control.workload_session()
    assert "id-token: write" in str(raised.value)
    assert raised.value.exit_code == 78
    assert len(github.github()) == 1
    assert github.exchanges() == []


@pytest.mark.parametrize(
    ("server_url", "service"),
    [
        (None, "GitHub Actions"),
        ("https://github.com", "GitHub Actions"),
        # A server of a company, and an address that only looks like one of ours.
        ("https://git.example.test", "GitHub Actions"),
        ("https://git.rvsta.sh.example.test", "GitHub Actions"),
        ("https://git.rvsta.sh", "Ravenstash CI"),
        ("https://git.ravenstash.com/", "Ravenstash CI"),
    ],
)
def test_messages_name_the_service_that_runs_the_job(
    monkeypatch, github, server_url, service
) -> None:
    other = {"GitHub Actions": "Ravenstash CI", "Ravenstash CI": "GitHub Actions"}[service]
    if server_url is not None:
        monkeypatch.setenv("GITHUB_SERVER_URL", server_url)

    def failure(*replies: httpx.Response | Exception) -> str:
        github.github_replies = list(replies)
        with pytest.raises(control.FederationError) as raised:
            control.workload_session()
        return str(raised.value)

    messages = [
        failure(httpx.Response(403)),
        failure(httpx.Response(200, json={"value": ""})),
        failure(*[httpx.Response(503)] * 3),
    ]
    status = runner.invoke(app, ["auth", "status"])
    assert status.exit_code == 0
    messages.append(status.output)
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", f"http://{GITHUB_HOST}/_apis/token")
    messages.append(failure())
    for message in messages:
        assert service in message
        assert other not in message


def test_a_saved_profile_names_its_own_git_host_as_ravenstash_ci(monkeypatch, github) -> None:
    cfg_mod.CONFIG_DIR.mkdir(parents=True)
    cfg_mod.CONFIG_FILE.write_text(
        '[profiles.other.code.git_hosts]\ninternal = "https://git.other.example.test"\n'
    )
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://git.other.example.test")
    assert control.github_job_service() == "Ravenstash CI"


def test_a_refused_github_request_says_what_the_service_said(github) -> None:
    said = "This job asked\ntoo often: \x1b[31m9 times."
    github.github_replies = [
        httpx.Response(429, json={"message": said}),
        httpx.Response(403, json={"message": "x" * 400}),
        httpx.Response(403, json=["no message"]),
    ]
    messages = []
    for _ in range(3):
        with pytest.raises(control.FederationError) as raised:
            control.workload_session()
        messages.append(str(raised.value))
    assert "(HTTP 429: This job asked too often: \ufffd[31m9 times)." in messages[0]
    # The job has the permission, or it would not have got this answer.
    assert "id-token: write" not in messages[0]
    assert "xxx…)" in messages[1] and len(messages[1]) < 420
    assert "(HTTP 403). Check that the job has `permissions: id-token: write`" in messages[2]


def test_github_server_errors_are_retried_twice(github) -> None:
    github.github_replies = [httpx.Response(502), httpx.Response(503)]
    control.workload_session()
    assert len(github.github()) == 3


def test_github_outage_is_temporary(github) -> None:
    github.github_replies = [httpx.Response(500), httpx.ConnectError("down"), httpx.Response(503)]
    with pytest.raises(control.FederationError) as raised:
        control.workload_session()
    assert len(github.github()) == 3
    assert raised.value.exit_code == control.FEDERATION_TEMPORARY_EXIT_CODE == 75
    assert raised.value.retryable
    assert "HTTP 503" in str(raised.value)


def test_github_timeouts_are_retried_then_reported(github) -> None:
    github.github_replies = [httpx.ReadTimeout("slow")] * 3
    with pytest.raises(control.FederationError) as raised:
        control.workload_session()
    assert "timed out" in str(raised.value)
    assert len(github.github()) == 3


def test_an_unreadable_github_reply_is_temporary(github) -> None:
    github.github_replies = [httpx.Response(200, json={"count": 1})]
    with pytest.raises(control.FederationError) as raised:
        control.workload_session()
    assert raised.value.exit_code == 75


def test_github_request_uses_a_ten_second_timeout(monkeypatch, github) -> None:
    timeouts: list[object] = []
    patched = httpx.Client

    def client(*args: Any, **kwargs: Any) -> httpx.Client:
        timeouts.append(kwargs.get("timeout"))
        return patched(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    control.workload_session()
    assert timeouts[0] == 10.0


def test_unverified_claims_never_raise() -> None:
    assert control.unverified_claims("not-a-jwt") == {}
    assert control.unverified_claims("a.!!!.c") == {}
    assert control.unverified_claims("a." + base64.urlsafe_b64encode(b"[1]").decode() + ".c") == {}


# ── the exchange ──────────────────────────────────────────────────────────────


def test_commands_without_a_credential_never_exchange(oidc) -> None:
    assert runner.invoke(app, ["--version"]).exit_code == 0
    assert runner.invoke(app, ["profile", "list"]).exit_code == 0
    status = runner.invoke(app, ["--json", "auth", "status"])
    assert status.exit_code == 0, status.output
    values = json.loads(status.stdout)["values"]
    assert values["session_state"] == "ci_federation"
    assert values["workload"] == WORKLOAD
    assert values["assertion_source"] == "RVS_OIDC_TOKEN"
    assert values["audience"] == API
    assert oidc.requests == []


def test_one_exchange_serves_every_call_of_the_process(oidc) -> None:
    for _ in range(3):
        ApiClient.from_profile().get("/v0/platform/me")
    account_cmd.acting_account_ref()

    assert len(oidc.exchanges()) == 1
    assert [r.headers["Authorization"] for r in oidc.api()] == [f"Bearer {SESSIONS[0]}"] * 3


def test_an_expired_session_is_exchanged_again_once(github) -> None:
    github.api_replies = [error(401, "WorkloadSessionExpired", "expired")]
    client = ApiClient.from_profile()

    assert client.get("/v0/platform/me").json()["principal_type"] == "automation"

    assert len(github.exchanges()) == 2
    # Each exchange gets a fresh GitHub token.
    assert len(github.github()) == 2
    assert [r.headers["Authorization"] for r in github.api()] == [
        f"Bearer {SESSIONS[0]}",
        f"Bearer {SESSIONS[1]}",
    ]
    # A client created later uses the replacement without another exchange.
    ApiClient.from_profile().get("/v0/platform/me")
    assert len(github.exchanges()) == 2


def test_a_second_expiry_is_fatal(oidc) -> None:
    oidc.api_replies = [error(401, "WorkloadSessionExpired")] * 2
    with pytest.raises(ApiError) as raised:
        ApiClient.from_profile().get("/v0/platform/me")
    assert raised.value.status_code == 401
    assert len(oidc.exchanges()) == 2
    # The same RVS_OIDC_TOKEN is exchanged again.
    assert oidc.exchanges()[0].content == oidc.exchanges()[1].content


def test_a_stale_session_is_exchanged_again_once(oidc) -> None:
    """The workload's access changed after the session was checked: a new exchange has it."""
    oidc.api_replies = [error(401, "CredentialStale", "Your access changed.")]

    assert ApiClient.from_profile().get("/v0/platform/me").json()["principal_type"] == "automation"

    assert len(oidc.exchanges()) == 2
    assert [r.headers["Authorization"] for r in oidc.api()] == [
        f"Bearer {SESSIONS[0]}",
        f"Bearer {SESSIONS[1]}",
    ]


def test_a_second_stale_answer_is_final(oidc) -> None:
    oidc.api_replies = [error(401, "CredentialStale")] * 2
    with pytest.raises(ApiError) as raised:
        ApiClient.from_profile().get("/v0/platform/me")
    assert (raised.value.status_code, raised.value.code) == (401, "CredentialStale")
    assert len(oidc.exchanges()) == 2


def test_one_logical_request_exchanges_again_at_most_once(oidc) -> None:
    """A read retried after a 503 does not exchange a second time for the same request."""
    oidc.api_replies = [
        error(401, "CredentialStale"),
        error(503, "ServiceBusy"),
        error(401, "WorkloadSessionExpired"),
    ]
    with pytest.raises(ApiError) as raised:
        ApiClient.from_profile().get("/v0/platform/me")
    assert raised.value.code == "WorkloadSessionExpired"
    assert len(oidc.exchanges()) == 2
    assert len(oidc.api()) == 3


def test_a_stale_token_is_not_refreshed(monkeypatch, server) -> None:
    """An access token cannot be exchanged: CredentialStale reaches the caller at once."""
    monkeypatch.setenv("RVS_TOKEN", ACCOUNT_TOKEN)
    server.api_replies = [error(401, "CredentialStale")]
    with pytest.raises(ApiError):
        ApiClient.from_profile().get("/v0/platform/me")
    assert server.exchanges() == []
    assert len(server.api()) == 1


def test_another_401_is_not_exchanged_again(oidc) -> None:
    oidc.api_replies = [error(401, "Unauthorized")]
    with pytest.raises(ApiError):
        ApiClient.from_profile().post("/v0/platform/me")
    assert len(oidc.exchanges()) == 1


def test_a_session_near_its_end_is_replaced_before_use(oidc) -> None:
    first = control.workload_session()
    key = (API, WORKLOAD)
    control._sessions[key] = control.WorkloadSession(
        **{
            **{name: getattr(first, name) for name in first.__dataclass_fields__},
            "expires_at": datetime.now(UTC) + timedelta(seconds=10),
            "local_expires_at": datetime.now(UTC) + timedelta(seconds=10),
        }
    )
    assert control.workload_session().session == SESSIONS[1]


def test_expiry_follows_the_granted_lifetime_not_the_runner_clock(oidc) -> None:
    """A runner clock 20 minutes fast must not turn every call into an exchange."""
    payload = oidc.session_payload(API)
    payload["expires_at"] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    oidc.exchange_replies = [httpx.Response(200, json=payload)]

    first = control.workload_session()
    assert control.workload_session().session == first.session
    assert len(oidc.exchanges()) == 1


def test_a_github_request_url_that_is_not_https_is_refused(monkeypatch, github) -> None:
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", f"http://{GITHUB_HOST}/_apis/token")
    with pytest.raises(control.FederationError) as raised:
        control.workload_session()
    assert raised.value.code == "OidcTokenRequestFailed"
    assert GITHUB_REQUEST not in str(raised.value)
    assert github.github() == [] and github.exchanges() == []


@pytest.mark.parametrize(
    ("reply", "exit_code", "message"),
    [
        (
            refusal(401, "WorkloadAssertionInvalid", reason="expired"),
            78,
            "outside its validity period",
        ),
        (
            refusal(401, "WorkloadAssertionInvalid", reason="signature"),
            78,
            "refused this job's OIDC token (signature)",
        ),
        (
            refusal(403, "WorkloadTrustDenied", denial_ref="dn_23456789"),
            78,
            f"No trust rule of workload {WORKLOAD} matches this job (denial dn_23456789)",
        ),
        (
            refusal(401, "WorkloadAssertionInvalid", reason="signing_key_unknown"),
            78,
            "its issuer signed it with a key that the issuer's registered key set does not contain",
        ),
        (refusal(403, "WorkloadUnavailable"), 78, "disabled, revoked, or deleted"),
        (
            refusal(403, "WorkloadUnavailable", reason="cluster_disabled"),
            78,
            f"Workload {WORKLOAD} cannot sign in: the Kubernetes cluster its trust names is disabled",
        ),
        (
            refusal(403, "WorkloadUnavailable", reason="issuer_disabled"),
            78,
            f"Workload {WORKLOAD} cannot sign in: the CI issuer its trust names is disabled",
        ),
        (refusal(404, "WorkloadNotFound"), 78, f"Workload {WORKLOAD} was not found at {API}"),
        (
            error(
                422,
                "ValidationFailed",
                "The workload exchange request is invalid",
                errors=[{"location": ["body", "assertion"], "message": "too long", "type": "x"}],
            ),
            78,
            "Ravenstash said: The workload exchange request is invalid (too long)",
        ),
        (refusal(503, "WorkloadIssuerUnavailable"), 75, "signing keys are unavailable"),
        (refusal(503, "WorkloadExchangeDisabled"), 75, "CI federation is turned off"),
        (refusal(429, "RateLimited"), 75, "Too many CI exchanges"),
        (httpx.Response(429), 75, "Too many CI exchanges"),
        (httpx.Response(500, text="oops"), 75, "The CI exchange failed: HTTP 500"),
        (
            error(503, "PlatformUnavailable", "Ravenstash is unavailable"),
            75,
            "HTTP 503 PlatformUnavailable. Ravenstash said: Ravenstash is unavailable",
        ),
        (
            error(503, "CentralUnavailable", "Central is unavailable"),
            75,
            "HTTP 503 CentralUnavailable. Ravenstash said: Central is unavailable",
        ),
        (
            error(502, "SomethingNew", "Down for maintenance"),
            75,
            "HTTP 502 SomethingNew. Ravenstash said: Down for maintenance",
        ),
        (error(409, "Conflict"), 1, "HTTP 409 Conflict"),
    ],
)
def test_every_error_code_maps_to_a_message_and_exit_code(oidc, reply, exit_code, message) -> None:
    oidc.exchange_replies = [reply] * 3
    result = runner.invoke(app, ["auth", "ci", "check"])
    assert result.exit_code == exit_code
    assert message in " ".join(result.stderr.split())


def test_validation_errors_reach_the_json_details(oidc) -> None:
    oidc.exchange_replies = [
        error(
            422,
            "ValidationFailed",
            "invalid",
            errors=[{"location": ["body"], "message": "too long"}],
        )
    ]
    with pytest.raises(control.FederationError) as raised:
        control.workload_session()
    assert raised.value.details["errors"] == ["too long"]


def test_the_entry_point_maps_errors_of_any_command(monkeypatch, oidc) -> None:
    oidc.exchange_replies = [refusal(403, "WorkloadTrustDenied", denial_ref="dn_23456789")]
    assert _main(monkeypatch, "art", "token", "mint", "--target", "platform/packages") == 78


def test_a_token_for_another_audience_is_never_sent(monkeypatch, oidc) -> None:
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion("https://elsewhere.example.test"))

    result = runner.invoke(app, ["auth", "ci", "check", "--json"])

    assert result.exit_code == 78
    assert oidc.exchanges() == []
    failure = _stderr_json(result)
    assert failure["code"] == "OidcAudienceMismatch"
    assert failure["details"] == {
        "reason": "audience_mismatch",
        "expected_audience": API,
        "received_audience": "https://elsewhere.example.test",
    }
    assert "rvs did not send this job's OIDC token" in failure["message"]
    assert "The token's audience is https://elsewhere.example.test" in failure["message"]
    assert f"rvs expects {API}" in failure["message"]


def test_a_profile_with_another_api_never_receives_the_token(oidc) -> None:
    """A shared runner HOME whose profile names another host cannot collect the token."""
    cfg_mod.save(cfg_mod.RvsConfig(profiles={"two": cfg_mod.ProfileConfig(api_url=OTHER_API)}))

    with pytest.raises(control.FederationError) as raised:
        ApiClient.from_profile("two").get("/v0/platform/me")

    assert raised.value.code == "OidcAudienceMismatch"
    assert oidc.requests == []


def test_a_token_with_several_audiences_is_sent_when_one_matches(monkeypatch, oidc) -> None:
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion(["https://vault.example.test", API]))  # type: ignore[arg-type]
    assert control.workload_session().session == SESSIONS[0]
    assert len(oidc.exchanges()) == 1


def test_an_unreadable_token_is_never_sent(monkeypatch, oidc) -> None:
    monkeypatch.setenv("RVS_OIDC_TOKEN", "not-a-jwt")
    with pytest.raises(control.FederationError) as raised:
        control.workload_session()
    assert raised.value.code == "OidcAudienceMismatch"
    assert raised.value.details["received_audience"] == "unknown"
    assert oidc.exchanges() == []


def test_a_server_audience_mismatch_shows_both_audiences(oidc) -> None:
    oidc.exchange_replies = [refusal(401, "WorkloadAssertionInvalid", reason="audience_mismatch")]

    result = runner.invoke(app, ["auth", "ci", "check", "--json"])

    assert result.exit_code == 78
    failure = _stderr_json(result)
    assert failure["code"] == "WorkloadAssertionInvalid"
    assert failure["details"] == {
        "reason": "audience_mismatch",
        "expected_audience": API,
        "received_audience": API,
    }
    assert "Ravenstash refused this job's OIDC token" in failure["message"]


def test_a_trust_denial_json_error_carries_the_denial_reference(oidc) -> None:
    oidc.exchange_replies = [refusal(403, "WorkloadTrustDenied", denial_ref="dn_23456789")]

    result = runner.invoke(app, ["auth", "ci", "check", "--json"])

    assert result.exit_code == 78
    assert result.stdout == ""
    assert _stderr_json(result) == {
        "level": "error",
        "message": _stderr_json(result)["message"],
        "code": "WorkloadTrustDenied",
        "http_status": 403,
        "details": {"denial_ref": "dn_23456789"},
        "request_id": "req_123",
        "retryable": False,
    }


def test_rate_limits_honour_retry_after_within_the_budget(monkeypatch, oidc) -> None:
    waits: list[float] = []
    monkeypatch.setattr(control.time, "sleep", waits.append)
    limited = refusal(429, "RateLimited")
    limited.headers["Retry-After"] = "2"
    oidc.exchange_replies = [limited]

    control.workload_session()

    assert waits == [2.0]
    assert len(oidc.exchanges()) == 2


def test_a_retry_after_beyond_the_budget_is_reported(monkeypatch, oidc) -> None:
    waits: list[float] = []
    monkeypatch.setattr(control.time, "sleep", waits.append)
    limited = refusal(429, "RateLimited")
    limited.headers["Retry-After"] = "45"
    oidc.exchange_replies = [limited]

    with pytest.raises(control.FederationError) as raised:
        control.workload_session()

    assert waits == []
    assert "Retry after 45 seconds" in str(raised.value)
    assert raised.value.details["retry_after"] == 45.0


def test_a_retry_after_in_the_details_is_reported_without_the_header(monkeypatch, oidc) -> None:
    monkeypatch.setattr(control.time, "sleep", lambda _seconds: None)
    oidc.exchange_replies = [refusal(429, "RateLimited", retry_after=45)]
    oidc.exchange_replies[0].headers.pop("Retry-After")
    oidc.exchange_replies *= 3

    result = runner.invoke(app, ["auth", "ci", "check", "--json"])

    assert result.exit_code == 75
    failure = _stderr_json(result)
    assert failure["code"] == "RateLimited"
    assert failure["details"] == {"retry_after": 45.0}
    assert failure["retryable"] is True
    assert "Retry after 45 seconds" in failure["message"]


def test_connection_failures_are_retried_then_temporary(monkeypatch, oidc) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(oidc, "handler", refuse)
    with pytest.raises(control.FederationError) as raised:
        control.workload_session()
    assert raised.value.exit_code == 75
    assert raised.value.code == "WorkloadExchangeUnreachable"


@pytest.mark.parametrize(
    "payload",
    [
        {"session": "rvs_oat" + "A" * 43},
        {"workload": {"ref": "wk_99999999", "name": "x", "scenario": "organization_workload"}},
        {"expires_at": "2026-12-11T12:00:00"},
        {"account": {"ref": "ac_acme2345"}},
    ],
)
def test_an_invalid_exchange_response_is_refused(oidc, payload) -> None:
    oidc.exchange_replies = [httpx.Response(200, json={**oidc.session_payload(API), **payload})]
    with pytest.raises(control.FederationError) as raised:
        control.workload_session()
    assert raised.value.code == "WorkloadExchangeInvalidResponse"
    assert "rvs_" not in str(raised.value)


def test_ci_check_prints_the_exchange_without_secrets(oidc) -> None:
    result = runner.invoke(app, ["auth", "ci", "check", "--json"])

    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert summary["account"] == {"ref": ACCOUNT["ref"], "kind": "organization", "handle": "acme"}
    assert summary["workload"] == {
        "ref": WORKLOAD,
        "name": "release",
        "scenario": "organization_workload",
    }
    assert summary["trust"] == {
        "ref": "ft_23456789",
        "provider": "github_actions",
        "access_ceiling": "read",
    }
    assert summary["audience"] == API
    assert summary["assertion_source"] == "RVS_OIDC_TOKEN"
    assert datetime.fromisoformat(summary["expires_at"]).tzinfo is not None
    assert datetime.fromisoformat(summary["authorization_expires_at"]).tzinfo is not None
    assert "rvs_wis" not in result.output
    assert os.environ["RVS_OIDC_TOKEN"] not in result.output
    assert len(oidc.exchanges()) == 1


def test_ci_check_accepts_the_root_json_option_and_a_legacy_kind(oidc) -> None:
    payload = oidc.session_payload(API)
    payload["account"] = {"ref": ACCOUNT["ref"], "handle": "acme", "kind": "organization"}
    oidc.exchange_replies = [httpx.Response(200, json=payload)]
    result = runner.invoke(app, ["--json", "auth", "ci", "check"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["account"]["kind"] == "organization"


def test_ci_check_in_text_shows_the_trust(oidc) -> None:
    result = runner.invoke(app, ["auth", "ci", "check"])
    assert result.exit_code == 0, result.output
    assert "org:acme (ac_acme2345)" in result.stdout
    assert "read" in result.stdout
    assert "rvs_wis" not in result.output


def test_ci_check_needs_ci_federation(monkeypatch, server) -> None:
    monkeypatch.setenv("RVS_TOKEN", ACCOUNT_TOKEN)
    result = runner.invoke(app, ["auth", "ci", "check", "--json"])
    assert result.exit_code == 78
    assert _stderr_json(result)["code"] == "FederationConfigInvalid"


def test_status_and_doctor_check_show_the_trust(oidc) -> None:
    status = runner.invoke(app, ["--json", "auth", "status", "--check"])
    assert status.exit_code == 0, status.output
    values = json.loads(status.stdout)["values"]
    assert values["check"]["trust"]["ref"] == "ft_23456789"
    assert values["Authenticated"] == "yes"
    # The keys token and session states emit are there too.
    assert values["Credential source"] == "CI federation (RVS_WORKLOAD)"
    assert values["Credential store"] == "not used (CI federation)"
    assert values["credential_source"] == "ci_federation"

    text = runner.invoke(app, ["auth", "status", "--check"])
    assert "ft_23456789" in text.stdout
    assert "org:acme (ac_acme2345)" in text.stdout

    doctor = runner.invoke(app, ["auth", "storage", "doctor", "--check"])
    assert doctor.exit_code == 0, doctor.output
    assert "CI federation (RVS_WORKLOAD)" in doctor.stdout
    assert "ft_23456789" in doctor.stdout
    assert "rvs_wis" not in status.output + text.output + doctor.output


def test_status_reports_a_missing_token_with_the_config_exit_code(monkeypatch, server) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    status = runner.invoke(app, ["auth", "status"])
    assert status.exit_code == 78
    assert "none available" in status.stdout
    assert "id-token: write" in status.stderr
    doctor = runner.invoke(app, ["auth", "storage", "doctor"])
    assert doctor.exit_code == 78


def test_status_check_reports_a_refused_exchange(oidc) -> None:
    oidc.exchange_replies = [refusal(404, "WorkloadNotFound")]
    result = runner.invoke(app, ["auth", "status", "--check"])
    assert result.exit_code == 78
    assert "Authenticated" in result.stdout
    assert "was not found" in result.stderr


def test_status_and_doctor_report_a_conflict(monkeypatch, server) -> None:
    monkeypatch.setenv("RVS_AUTH", "oidc")
    for command in (["auth", "status"], ["auth", "storage", "doctor"]):
        result = runner.invoke(app, command)
        assert result.exit_code == 78
        assert "RVS_WORKLOAD is required" in result.stderr


def test_whoami_shows_the_workload_as_the_actor(oidc) -> None:
    result = runner.invoke(app, ["auth", "whoami"])
    assert result.exit_code == 0, result.output
    assert "Authenticated CI workload" in result.stdout
    assert "organization CI workload release (wk_23456789) for org:acme" in result.stdout
    assert "ft_23456789" in result.stdout
    assert "github_actions" in result.stdout


def test_personal_workloads_have_their_own_label() -> None:
    identity = FakeRavenstash.identity()
    identity["credential"]["scenario"] = "personal_workload"
    identity["credential"]["account"] = {"ref": "ac_ada23456", "handle": "ada", "type": "personal"}
    assert account_cmd.identity_display(identity, with_token_account=True) == (
        "personal CI workload release (wk_23456789) for user:ada"
    )
    identity["credential"]["federation"] = None
    assert account_cmd.identity_display(identity) == "personal CI workload"


# ── registry endpoints, persistence, and origins ─────────────────────────────


def test_exchange_registry_endpoints_apply_to_this_process_only(oidc) -> None:
    endpoints = {
        kind: {
            "read_base_url": f"https://{kind}.registry.example.test",
            "push_base_url": f"https://push.{kind}.registry.example.test",
            "mirror_base_url": f"https://mirror.{kind}.registry.example.test",
            "registry_base_url": None,
        }
        for kind in ("pypi", "npm", "maven")
    } | {
        "oci": {
            "read_base_url": None,
            "push_base_url": None,
            "mirror_base_url": None,
            "registry_base_url": "https://oci.registry.example.test",
        }
    }
    oidc.registry_endpoints = endpoints
    before = cfg_mod.load().active_profile().native_registries

    control.workload_session()

    profile = cfg_mod.load().active_profile()
    assert profile.native_registries.pypi.read_base_url == "https://pypi.registry.example.test"
    assert profile.native_registries.oci_registry_base_url == "https://oci.registry.example.test"
    assert before.pypi.read_base_url != profile.native_registries.pypi.read_base_url
    cfg_mod.set_profile_metadata("default", account_ref=ACCOUNT["ref"])
    saved = cfg_mod.CONFIG_FILE.read_text(encoding="utf-8")
    assert "registry.example.test" not in saved


def test_unusable_registry_endpoints_are_ignored(oidc) -> None:
    oidc.registry_endpoints = {"pypi": {"read_base_url": "not a url"}}
    before = cfg_mod.load().active_profile().native_registries
    control.workload_session()
    assert cfg_mod.load().active_profile().native_registries == before


def test_nothing_is_written_anywhere(monkeypatch, home, oidc, memory_keyring) -> None:
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion(run_id="secret-run"))
    secret_assertion = os.environ["RVS_OIDC_TOKEN"]
    session_file = home / "home" / ".rvs" / "sessions"

    for command in (
        ["auth", "ci", "check", "--json"],
        ["auth", "whoami"],
        ["auth", "status", "--check"],
        ["art", "token", "mint", "--target", "platform/packages"],
        ["status"],
    ):
        result = runner.invoke(app, command)
        assert "rvs_wis" not in result.output

    assert memory_keyring.values == {}
    written = [path for path in home.rglob("*") if path.is_file()]
    for path in written:
        text = path.read_bytes()
        assert b"rvs_wis" not in text, path
        assert secret_assertion.encode() not in text, path
    assert not session_file.exists() or not any(session_file.iterdir())


def test_a_session_is_never_sent_to_another_api_origin(monkeypatch, github) -> None:
    oidc = github  # GitHub mints a token for each API origin's audience.
    cfg_mod.save(
        cfg_mod.RvsConfig(
            profiles={
                "one": cfg_mod.ProfileConfig(api_url=API),
                "two": cfg_mod.ProfileConfig(api_url=OTHER_API),
            }
        )
    )

    ApiClient.from_profile("one").get("/v0/platform/me")
    ApiClient.from_profile("two").get("/v0/platform/me")
    ApiClient.from_profile("one").get("/v0/platform/me")

    assert [r.url.host for r in oidc.exchanges()] == ["api.example.test", "api.other.example.test"]
    sent = [(r.url.host, r.headers["Authorization"]) for r in oidc.api()]
    assert sent == [
        ("api.example.test", f"Bearer {SESSIONS[0]}"),
        ("api.other.example.test", f"Bearer {SESSIONS[1]}"),
        ("api.example.test", f"Bearer {SESSIONS[0]}"),
    ]


# ── automation semantics ──────────────────────────────────────────────────────


def test_ci_federation_is_automation(oidc) -> None:
    assert targets.interactive_session() is False
    assert targets.token_scope_hint("pypi") == (
        f" Check that the grants of workload {WORKLOAD} include this repository and the pypi "
        "format."
    )
    assert account_cmd.has_account_token()
    # The account comes from the exchange, not from the identity endpoint.
    assert account_cmd.acting_account_ref() == ACCOUNT["ref"]
    assert oidc.api() == []


def test_rvs_account_ref_must_name_the_workload_account(monkeypatch, oidc) -> None:
    monkeypatch.setenv("RVS_ACCOUNT_REF", ACCOUNT["ref"])
    assert account_cmd.acting_account_ref() == ACCOUNT["ref"]
    monkeypatch.setenv("RVS_ACCOUNT_REF", "ac_ada23456")
    with pytest.raises(SystemExit):
        account_cmd.acting_account_ref()
    result = runner.invoke(app, ["art", "endpoint", "--target", "platform/packages"])
    assert result.exit_code == 1
    assert f"workload {WORKLOAD} (RVS_WORKLOAD) acts only for org:acme" in result.stderr
    assert "use a workload for that account" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        ["auth", "login"],
        ["auth", "logout"],
        ["auth", "logout", "--all"],
        ["account", "switch", "org:acme"],
    ],
)
def test_commands_for_a_person_refuse_ci_federation(oidc, command) -> None:
    result = runner.invoke(app, command)
    assert result.exit_code == 1
    assert "CI" in result.stderr
    assert "RVS_WORKLOAD" in result.stderr
    assert oidc.requests == []


def test_token_mint_returns_a_registry_token_within_the_horizon(oidc) -> None:
    oidc.horizon = datetime.now(UTC) + timedelta(minutes=30)

    result = runner.invoke(
        app, ["--json", "art", "token", "mint", "--target", "platform/packages", "--duration", "4h"]
    )

    assert result.exit_code == 0, result.output
    minted = json.loads(result.stdout)
    assert minted["access_token"] == NATIVE_TOKEN
    assert minted["expires_in"] <= 30 * 60
    mint = next(r for r in oidc.api() if r.url.path.endswith("/mint-token"))
    assert mint.headers["Authorization"] == f"Bearer {SESSIONS[0]}"
    assert json.loads(mint.content)["duration_seconds"] == 4 * 3600

    plain = runner.invoke(app, ["art", "token", "mint", "--target", "platform/packages"])
    assert plain.stdout == f"{NATIVE_TOKEN}\n"


def test_wrapped_children_never_inherit_federation_secrets(monkeypatch, oidc) -> None:
    monkeypatch.setenv("RVS_TOKEN", ACCOUNT_TOKEN)
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", GITHUB_URL)
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", GITHUB_REQUEST)
    env = child_environment({"RVS_NATIVE_TOKEN": NATIVE_TOKEN})
    for name in control.CHILD_EXCLUDED_VARIABLES:
        assert name not in env
    assert env["RVS_NATIVE_TOKEN"] == NATIVE_TOKEN
    # Non-secret selections stay, so a nested rvs explains what is missing.
    assert env["RVS_WORKLOAD"] == WORKLOAD
    assert env["RVS_WRAPPED_TOOL"] == "1"


def test_an_rvs_inside_a_wrapped_tool_says_why_it_has_no_token(monkeypatch, server) -> None:
    """An npm script that calls `rvs pip install` in a job with `id-token: write`."""
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RVS_WRAPPED_TOOL", "1")
    with pytest.raises(control.FederationError) as raised:
        control.workload_session()
    assert raised.value.code == "OidcTokenMissing"
    assert "runs inside a tool that rvs started" in str(raised.value)
    assert "id-token" not in str(raised.value)


def test_a_token_job_inside_a_wrapped_tool_says_why_it_has_no_token(monkeypatch, home) -> None:
    monkeypatch.setenv("RVS_AUTH", "token")
    monkeypatch.setenv("RVS_WRAPPED_TOOL", "1")
    with pytest.raises(control.FederationError) as raised:
        control.credential_source()
    assert "runs inside a tool that rvs started" in str(raised.value)


def test_an_empty_token_beside_a_workload_names_the_undefined_secret(monkeypatch, home) -> None:
    monkeypatch.setenv("RVS_TOKEN", "")
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    with pytest.raises(control.FederationError) as raised:
        control.credential_source()
    assert raised.value.code == "FederationConfigInvalid"
    assert "RVS_TOKEN is set but empty" in str(raised.value)


def test_federation_errors_carry_json_fields() -> None:
    failure = control.FederationError(
        "x", code="c", exit_code=75, http_status=503, details={"reason": None, "denial_ref": "dn"}
    )
    assert failure.error_fields() == {
        "code": "c",
        "http_status": 503,
        "details": {"denial_ref": "dn"},
        "retryable": True,
    }
    assert control.FederationError("y", code="d").error_fields() == {
        "code": "d",
        "retryable": False,
    }


def test_the_session_never_appears_in_its_repr(oidc) -> None:
    session = control.workload_session()
    assert "rvs_wis" not in repr(session)
    assert "rvs_wis" not in json.dumps(session.summary())


def test_the_agent_session_probe_reports_ci_federation(oidc) -> None:
    from rvs.integrations import session

    assert session.probe() == session.SessionProbe("ci_federation")
    assert oidc.requests == []


# ── Kubernetes: the pod's projected service-account token ────────────────────

CLUSTER_ISSUER = "https://oidc.cluster.example.test/id/cluster-1"


TOKEN_ISSUED_AT = int(datetime.now(UTC).timestamp())


def kubernetes_token(
    audience: str = API,
    *,
    kid: str = "key-1",
    namespace: str = "build",
    account: str = "release",
    lifetime: int | None = 3600,
    issuer: str = CLUSTER_ISSUER,
    serial: str = "1",
) -> str:
    """A projected token's shape; the fake never verifies it. *serial* tells rotations apart."""

    def encode(value: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    # One issue time for the whole module: two calls must build the same token.
    now = TOKEN_ISSUED_AT
    claims: dict[str, object] = {
        "aud": [audience],
        "iss": issuer,
        "sub": f"system:serviceaccount:{namespace}:{account}",
        "iat": now,
        "kubernetes.io": {
            "namespace": namespace,
            "serviceaccount": {"name": account, "uid": "4f1c2a7e-0000-4000-8000-00000000000a"},
        },
        "jti": serial,
    }
    if lifetime is not None:
        claims["exp"] = now + lifetime
    return f"{encode({'alg': 'RS256', 'kid': kid})}.{encode(claims)}.c2lnbmF0dXJl{serial}"


def legacy_token() -> str:
    """A secret-based service-account token: the legacy issuer, no audience, no expiry."""

    def encode(value: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    claims = {
        "iss": control.LEGACY_SERVICE_ACCOUNT_ISSUER,
        "sub": "system:serviceaccount:build:release",
        "kubernetes.io/serviceaccount/namespace": "build",
    }
    return f"{encode({'alg': 'RS256', 'kid': 'key-1'})}.{encode(claims)}.c2lnbmF0dXJl"


def _exchanged_assertions(fake: FakeRavenstash) -> list[str]:
    return [json.loads(request.content)["assertion"] for request in fake.exchanges()]


@pytest.fixture
def token_file(monkeypatch, server: FakeRavenstash, tmp_path: Path) -> Path:
    """A pod pinned to Kubernetes sign-in, its projected token mounted where the variable says."""
    path = tmp_path / "projected" / "token"
    path.parent.mkdir()
    path.write_text(kubernetes_token(), encoding="ascii")
    monkeypatch.setenv("RVS_AUTH", "kubernetes")
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("RVS_KUBERNETES_TOKEN_FILE", str(path))
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.43.0.1")
    return path


def test_the_pod_token_is_read_from_its_file_and_exchanged(server, token_file) -> None:
    result = runner.invoke(app, ["auth", "ci", "check", "--json"])

    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert summary["assertion_source"] == "kubernetes"
    assert summary["audience"] == API
    assert _exchanged_assertions(server) == [token_file.read_text()]
    assert token_file.read_text() not in result.output
    assert "rvs_wis" not in result.output


def test_the_token_file_is_read_again_for_every_exchange(server, token_file) -> None:
    """The kubelet rotates the file; a re-exchange sends the token it holds now."""
    first = control.workload_session()
    token_file.write_text(kubernetes_token(serial="2"), encoding="ascii")
    control._sessions[(API, WORKLOAD)] = control.WorkloadSession(
        **{
            **{name: getattr(first, name) for name in first.__dataclass_fields__},
            "local_expires_at": datetime.now(UTC) + timedelta(seconds=10),
        }
    )

    assert control.workload_session().session == SESSIONS[1]
    assert _exchanged_assertions(server) == [kubernetes_token(), kubernetes_token(serial="2")]


def test_a_long_lived_client_re_exchanges_before_the_session_expires(server, token_file) -> None:
    """A watch keeps one client; its next request gets a new session, never a 401 first."""
    payload = server.session_payload(API)
    payload["expires_in"] = 20
    server.exchange_replies = [httpx.Response(200, json=payload)]
    client = ApiClient.from_profile()
    token_file.write_text(kubernetes_token(serial="2"), encoding="ascii")

    client.get("/v0/platform/me")
    client.get("/v0/platform/me")

    assert _exchanged_assertions(server) == [kubernetes_token(), kubernetes_token(serial="2")]
    assert [r.headers["Authorization"] for r in server.api()] == [
        f"Bearer {SESSIONS[1]}",
        f"Bearer {SESSIONS[1]}",
    ]


def test_an_expired_session_reads_the_rotated_file(server, token_file) -> None:
    server.api_replies = [error(401, "WorkloadSessionExpired", "expired")]
    client = ApiClient.from_profile()
    token_file.write_text(kubernetes_token(serial="2"), encoding="ascii")

    client.get("/v0/platform/me")

    assert _exchanged_assertions(server) == [kubernetes_token(), kubernetes_token(serial="2")]


def test_a_stale_session_reads_the_rotated_file(server, token_file) -> None:
    server.api_replies = [error(401, "CredentialStale")]
    client = ApiClient.from_profile()
    token_file.write_text(kubernetes_token(serial="2"), encoding="ascii")

    client.get("/v0/platform/me")

    assert _exchanged_assertions(server) == [kubernetes_token(), kubernetes_token(serial="2")]
    assert server.api()[-1].headers["Authorization"] == f"Bearer {SESSIONS[1]}"


def test_the_variable_overrides_the_default_path(monkeypatch, server, token_file, tmp_path) -> None:
    default = tmp_path / "default-token"
    default.write_text(kubernetes_token(serial="default"), encoding="ascii")
    monkeypatch.setattr(control, "DEFAULT_KUBERNETES_TOKEN_FILE", str(default))

    control.workload_session()

    assert _exchanged_assertions(server) == [token_file.read_text()]


def test_the_default_path_is_used_without_the_variable(monkeypatch, server, tmp_path) -> None:
    default = tmp_path / "default-token"
    default.write_text(f"{kubernetes_token()}\n", encoding="ascii")
    monkeypatch.setattr(control, "DEFAULT_KUBERNETES_TOKEN_FILE", str(default))
    monkeypatch.setenv("RVS_AUTH", "kubernetes")
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)

    control.workload_session()

    # The trailing newline a mounted file may have is not part of the token.
    assert _exchanged_assertions(server) == [kubernetes_token()]


def test_a_workload_and_a_readable_default_file_select_kubernetes(
    monkeypatch, server, tmp_path
) -> None:
    default = tmp_path / "default-token"
    default.write_text(kubernetes_token(), encoding="ascii")
    monkeypatch.setattr(control, "DEFAULT_KUBERNETES_TOKEN_FILE", str(default))
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)

    assert control.credential_source() == "oidc"
    assert control.assertion_source() == "kubernetes"
    control.workload_session()
    assert _exchanged_assertions(server) == [kubernetes_token()]


def test_the_variable_alone_selects_the_kubernetes_file(monkeypatch, server, token_file) -> None:
    monkeypatch.delenv("RVS_AUTH")
    assert control.assertion_source() == "kubernetes"


def test_a_ci_provider_token_comes_before_an_unpinned_token_file(
    monkeypatch, server, token_file
) -> None:
    monkeypatch.delenv("RVS_AUTH")
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion())
    assert control.assertion_source() == "RVS_OIDC_TOKEN"
    # Pinned, only the file counts.
    monkeypatch.setenv("RVS_AUTH", "kubernetes")
    assert control.assertion_source() == "kubernetes"


def test_a_workload_without_a_token_file_or_ci_token_is_not_kubernetes(monkeypatch, home) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    assert control.assertion_source() is None


def test_a_missing_token_file_is_explained_before_any_network_call(server, token_file) -> None:
    token_file.unlink()

    result = runner.invoke(app, ["auth", "ci", "check", "--json"])

    assert result.exit_code == 78
    failure = _stderr_json(result)
    assert failure["code"] == "KubernetesTokenMissing"
    assert failure["details"] == {"token_file": str(token_file)}
    assert f"there is none at {token_file}" in failure["message"]
    assert f"`audience: {API}`" in failure["message"]
    assert "RVS_KUBERNETES_TOKEN_FILE" in failure["message"]
    assert server.requests == []


def test_a_pod_without_any_token_is_told_to_mount_one(monkeypatch, server) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.43.0.1")

    with pytest.raises(control.FederationError) as raised:
        control.workload_session()

    assert raised.value.code == "KubernetesTokenMissing"
    assert f"there is none at {control.DEFAULT_KUBERNETES_TOKEN_FILE}" in str(raised.value)
    assert server.requests == []


def test_a_directory_instead_of_the_token_file_is_unreadable(
    monkeypatch, server, token_file
) -> None:
    monkeypatch.setenv("RVS_KUBERNETES_TOKEN_FILE", str(token_file.parent))

    with pytest.raises(control.FederationError) as raised:
        control.workload_session()

    assert raised.value.code == "KubernetesTokenUnreadable"
    assert raised.value.exit_code == 78
    assert f"at {token_file.parent} (" in str(raised.value)
    assert server.requests == []


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs file permissions")
def test_a_token_file_without_read_access_is_unreadable(server, token_file) -> None:
    token_file.chmod(0)
    try:
        with pytest.raises(control.FederationError) as raised:
            control.workload_session()
    finally:
        token_file.chmod(0o600)

    assert raised.value.code == "KubernetesTokenUnreadable"
    assert "(permission denied)" in str(raised.value)
    assert "defaultMode" in str(raised.value)
    assert server.requests == []


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("", "is empty"),
        ("\n", "is empty"),
        ("not a token", "is not a service-account token"),
        # Shaped like a token, but its payload is not a JSON object.
        ("a.b.c", "is not a service-account token"),
        ("a" * 20_000, "is not a service-account token"),
    ],
)
def test_a_file_that_holds_no_token_is_refused(server, token_file, content, problem) -> None:
    token_file.write_text(content, encoding="ascii")

    with pytest.raises(control.FederationError) as raised:
        control.workload_session()

    assert raised.value.code == "KubernetesTokenInvalid"
    assert problem in str(raised.value)
    assert server.requests == []


def test_a_legacy_token_is_refused_and_never_sent(server, token_file) -> None:
    token_file.write_text(legacy_token(), encoding="ascii")

    result = runner.invoke(app, ["auth", "ci", "check", "--json"])

    assert result.exit_code == 78
    failure = _stderr_json(result)
    assert failure["code"] == "KubernetesTokenLegacy"
    assert "never expires" in failure["message"]
    assert "projected" in failure["message"]
    assert legacy_token() not in result.output
    assert server.requests == []


def test_a_pod_token_for_another_audience_is_never_sent(server, token_file) -> None:
    token_file.write_text(kubernetes_token("https://kubernetes.default.svc"), encoding="ascii")

    result = runner.invoke(app, ["auth", "ci", "check", "--json"])

    assert result.exit_code == 78
    failure = _stderr_json(result)
    assert failure["code"] == "OidcAudienceMismatch"
    assert failure["details"]["received_audience"] == "https://kubernetes.default.svc"
    assert "rvs did not send this pod's service-account token" in failure["message"]
    assert f"Set the `audience` of the projected token volume to {API}" in failure["message"]
    assert server.requests == []


@pytest.mark.parametrize(
    ("reply", "exit_code", "message", "details"),
    [
        (
            refusal(401, "WorkloadAssertionInvalid", reason="signing_key_unknown"),
            78,
            "set does not contain, as after a key rotation. Its key ID is key-1. An "
            "administrator of the account can check the cluster's keys in Ravenstash and "
            "replace them with the cluster's current key set (`kubectl get --raw "
            "/openid/v1/jwks`).",
            {"reason": "signing_key_unknown", "key_id": "key-1"},
        ),
        (
            refusal(403, "WorkloadUnavailable", reason="cluster_disabled"),
            78,
            f"Workload {WORKLOAD} cannot sign in: the Kubernetes cluster its trust names is "
            "disabled. An administrator of the account can enable it again",
            {"reason": "cluster_disabled"},
        ),
        (
            refusal(401, "WorkloadAssertionInvalid", reason="audience_mismatch"),
            78,
            "Ravenstash refused this pod's service-account token: its audience does not match "
            f"the workload's trust (audience_mismatch). The token's audience is {API}; rvs "
            f"expects {API}. Set the `audience` of the projected token volume to {API}.",
            {"reason": "audience_mismatch", "expected_audience": API, "received_audience": API},
        ),
        (
            refusal(401, "WorkloadAssertionInvalid", reason="expired"),
            78,
            "a file mounted with `subPath` never receives the new token",
            {"reason": "expired"},
        ),
        (
            refusal(401, "WorkloadAssertionInvalid", reason="not_yet_valid"),
            78,
            "Check the clocks of the cluster's nodes and control plane",
            {"reason": "not_yet_valid"},
        ),
        (
            refusal(401, "WorkloadAssertionInvalid", reason="lifetime"),
            78,
            "Set the projected volume's `expirationSeconds` to 3600 (at most 86400)",
            {"reason": "lifetime"},
        ),
        (
            # A legacy token's issuer, or a cluster no trust of the workload names.
            refusal(401, "WorkloadAssertionInvalid", reason="issuer_not_trusted"),
            78,
            f"names a cluster with the token's issuer, {CLUSTER_ISSUER}. Check RVS_WORKLOAD",
            {"reason": "issuer_not_trusted"},
        ),
        (
            refusal(401, "WorkloadAssertionInvalid", reason="malformed"),
            78,
            "does not name one service account consistently",
            {"reason": "malformed"},
        ),
        (
            refusal(401, "WorkloadAssertionInvalid", reason="signature"),
            78,
            "(signature): it does not verify with the keys registered for its cluster",
            {"reason": "signature"},
        ),
        (
            refusal(401, "WorkloadAssertionInvalid", reason="algorithm"),
            78,
            "signed with RS256 or ES256 only",
            {"reason": "algorithm"},
        ),
        (
            # The wrong namespace or service account, or one recreated after its UID was pinned.
            refusal(403, "WorkloadTrustDenied", denial_ref="dn_23456789"),
            78,
            f"No trust rule of workload {WORKLOAD} matches this pod's service account release "
            "in Kubernetes namespace build (denial dn_23456789). A Kubernetes trust names one "
            "cluster, namespace, and service account exactly, and keeps the service account's "
            "UID from its first sign-in: a service account deleted and created again under the "
            "same name no longer matches until an administrator updates the trust.",
            {
                "denial_ref": "dn_23456789",
                "kubernetes_namespace": "build",
                "service_account": "release",
            },
        ),
        (
            refusal(404, "WorkloadNotFound"),
            78,
            "that the pod uses the Ravenstash API that holds the workload",
            None,
        ),
        (
            refusal(503, "WorkloadIssuerUnavailable", retry_after=60),
            75,
            "the cluster's signing keys cannot be fetched from its issuer",
            {"retry_after": 60},
        ),
        (refusal(503, "WorkloadExchangeDisabled"), 75, "Workload sign-in is turned off", None),
        (refusal(429, "RateLimited"), 75, "Too many workload exchanges", None),
    ],
)
def test_every_kubernetes_refusal_has_its_own_message(
    server, token_file, reply, exit_code, message, details
) -> None:
    # Two commands, each retrying a temporary refusal up to three times.
    server.exchange_replies = [reply] * 6

    text = runner.invoke(app, ["auth", "ci", "check"])
    as_json = runner.invoke(app, ["auth", "ci", "check", "--json"])

    assert text.exit_code == as_json.exit_code == exit_code
    assert message in " ".join(text.stderr.split())
    failure = _stderr_json(as_json)
    assert message in failure["message"]
    if details is not None:
        assert failure["details"] == details
    token = token_file.read_text()
    assert token not in text.output + as_json.output
    assert token.split(".")[2] not in text.output + as_json.output


def test_refusals_of_a_token_without_readable_claims_still_explain(server, token_file) -> None:
    """No key ID in an unreadable header, no service account without `kubernetes.io`."""
    claims = control.unverified_claims(kubernetes_token())
    del claims["kubernetes.io"]
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    token_file.write_text(f"bm90LWpzb24.{payload}.c2lnbmF0dXJl", encoding="ascii")
    server.exchange_replies = [
        refusal(401, "WorkloadAssertionInvalid", reason="signing_key_unknown"),
        refusal(403, "WorkloadTrustDenied", denial_ref="dn_23456789"),
        refusal(401, "WorkloadAssertionInvalid", reason="brand_new"),
    ]
    failures = []
    for _ in range(3):
        with pytest.raises(control.FederationError) as raised:
            control.workload_session()
        failures.append(raised.value)

    unknown_key, denied, other = failures
    assert "Its key ID" not in str(unknown_key)
    assert unknown_key.details == {"reason": "signing_key_unknown"}
    assert "matches this pod's service account (denial dn_23456789)" in str(denied)
    assert denied.details == {"denial_ref": "dn_23456789"}
    assert str(other) == (
        "Ravenstash refused this pod's service-account token (brand_new). Ravenstash said: refused"
    )


def test_children_never_inherit_the_token_or_its_file(monkeypatch, server, token_file) -> None:
    control.workload_session()

    env = child_environment()

    assert "RVS_KUBERNETES_TOKEN_FILE" not in env
    assert not any(token_file.read_text() in value for value in env.values())
    # The pin and the workload stay, so a nested rvs explains why it does not sign in.
    assert (env["RVS_AUTH"], env["RVS_WORKLOAD"], env["RVS_WRAPPED_TOOL"]) == (
        "kubernetes",
        WORKLOAD,
        "1",
    )


def test_an_rvs_inside_a_wrapped_tool_never_reads_the_pod_token(
    monkeypatch, server, token_file
) -> None:
    monkeypatch.setenv("RVS_WRAPPED_TOOL", "1")

    with pytest.raises(control.FederationError) as raised:
        control.workload_session()

    assert raised.value.code == "KubernetesTokenMissing"
    assert "Run this rvs command directly in the container" in str(raised.value)
    assert server.requests == []


def test_a_wrapped_rvs_in_a_pod_without_the_variable_names_the_container(
    monkeypatch, server
) -> None:
    """The child lost RVS_KUBERNETES_TOKEN_FILE, and the default path holds nothing."""
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.43.0.1")
    monkeypatch.setenv("RVS_WRAPPED_TOOL", "1")

    with pytest.raises(control.FederationError) as raised:
        control.workload_session()

    assert raised.value.code == "KubernetesTokenMissing"
    assert "Run this rvs command directly in the container" in str(raised.value)
    assert server.requests == []


def test_a_ci_job_in_a_pod_keeps_the_ci_advice(monkeypatch, server) -> None:
    """A CI runner in a cluster: the job's own OIDC token is what is missing."""
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.43.0.1")
    monkeypatch.setenv("GITLAB_CI", "true")

    with pytest.raises(control.FederationError) as raised:
        control.workload_session()

    assert raised.value.code == "OidcTokenMissing"
    assert "id_tokens:" in str(raised.value)


def test_status_names_the_token_file_without_exchanging(server, token_file) -> None:
    status = runner.invoke(app, ["--json", "auth", "status"])

    assert status.exit_code == 0, status.output
    values = json.loads(status.stdout)["values"]
    assert values["Credential source"] == "Kubernetes workload sign-in (RVS_WORKLOAD)"
    assert values["OIDC token"] == f"Kubernetes service-account token ({token_file})"
    assert (values["assertion_source"], values["token_file"]) == ("kubernetes", str(token_file))
    assert server.requests == []
    assert token_file.read_text() not in status.output


def test_status_reports_a_missing_token_file(server, token_file) -> None:
    token_file.unlink()

    status = runner.invoke(app, ["auth", "status"])

    assert status.exit_code == 78
    assert "KubernetesTokenMissing" not in status.stdout
    assert f"there is none at {token_file}" in " ".join(status.stderr.split())
    assert server.requests == []


def test_ci_check_in_text_names_kubernetes(server, token_file) -> None:
    result = runner.invoke(app, ["auth", "ci", "check"])

    assert result.exit_code == 0, result.output
    assert "Kubernetes workload sign-in" in result.stdout
    assert f"Kubernetes service-account token ({token_file})" in " ".join(result.stdout.split())
