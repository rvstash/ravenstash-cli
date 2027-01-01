"""Plan-limit errors, `rvs art usage`, and the usage request used by native hints."""

import json
import threading
import time
from typing import TYPE_CHECKING, Any

import httpx2 as httpx
import pytest
from rvs import config as cfg_mod
from rvs import output
from rvs.artifacts import usage as usage_mod
from rvs.cli import app
from rvs.client import ApiClient, ApiError
from typer.testing import CliRunner


if TYPE_CHECKING:
    from pathlib import Path


runner = CliRunner()
BILLING_URL = "https://app.example.test/billing?customer_id=cu_23456789"
READ_LIMIT_MESSAGE = (
    "This account has used its monthly artifact read allowance. Downloads and installs "
    f"resume on 2027-01-01 00:00 UTC. To continue now, choose a paid plan: {BILLING_URL}"
)


def _usage(
    *,
    used: int = 1200,
    allowance: int | None = 5000,
    reads_reached: bool = False,
    hard_limit: bool | None = True,
    available: bool = True,
    used_bytes: int = 612_400_000,
    limit_bytes: int | None = 1_000_000_000,
    storage_reached: bool = False,
    billing_url: str | None = BILLING_URL,
) -> dict[str, Any]:
    return {
        "account_ref": "ac_23456789",
        "storage": {
            "used_bytes": used_bytes,
            "limit_bytes": limit_bytes,
            "limit_reached": storage_reached,
        },
        "artifact_reads": {
            "available": available,
            "used": used if available else 0,
            "allowance": allowance,
            "hard_limit": hard_limit,
            "limit_reached": reads_reached,
            "period_start_at": "2026-12-01T00:00:00Z" if available else None,
            "reset_at": "2027-01-01T00:00:00Z" if available else None,
        },
        "billing_url": billing_url,
    }


class _Response:
    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def json(self) -> Any:
        return self.payload


class _FakeApi:
    def __init__(self, payload: Any = None, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[tuple[str, Any]] = []

    def get(self, path: str, params: dict | None = None) -> _Response:
        self.calls.append((path, params))
        if self.error is not None:
            raise self.error
        return _Response(self.payload)


@pytest.fixture
def fake_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _FakeApi:
    output.set_json(False)
    config_dir = tmp_path / ".rvs"
    config_dir.mkdir()
    config_file = config_dir / "config.toml"
    config_file.write_text(
        """
schema_version = 1
default_profile = "default"

[profiles.default]
api_url = "https://api.example.test"
account_ref = "ac_23456789"
active_account_ref = "ac_23456789"

[profiles.default.accounts.ac_23456789]
account_type = "personal"
account_handle = "alice"
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_file)
    monkeypatch.setattr(cfg_mod, "PROFILE_ENV_FILE", config_dir / "profiles.env")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RVS_ENV_FILE", raising=False)
    monkeypatch.delenv("RVS_TOKEN", raising=False)
    fake = _FakeApi(_usage())
    monkeypatch.setattr(ApiClient, "from_profile", staticmethod(lambda profile=None: fake))
    return fake


def _flat(text: str) -> str:
    return " ".join(text.split())


# ── error rendering ──────────────────────────────────────────────────────────


def test_plan_refusals_show_the_server_message_once_with_the_code() -> None:
    error = ApiError(
        403,
        {
            "code": "ArtifactReadLimitExceeded",
            "message": READ_LIMIT_MESSAGE,
            "reset_at": "2027-01-01T00:00:00Z",
            "billing_url": BILLING_URL,
        },
    )

    assert str(error) == f"{READ_LIMIT_MESSAGE} (ArtifactReadLimitExceeded)"
    assert "HTTP 403" not in str(error)


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        (
            {"reset_at": "2027-01-01T00:00:00Z"},
            "This account has used its monthly artifact read allowance. Downloads and "
            "installs resume on 2027-01-01 00:00 UTC. (ArtifactReadLimitExceeded)",
        ),
        (
            {"code": "StorageQuotaExceeded", "limit_bytes": 1_000_000_000},
            "This account has reached its 1.0 GB storage limit. (StorageQuotaExceeded)",
        ),
        (
            {"code": "RepositoryLimitReached"},
            "This account's plan does not include more repositories. (RepositoryLimitReached)",
        ),
        (
            {
                "code": "FeatureNotAvailable",
                "capability": "artifacts.private_mirror.custom.use",
                "reason": "plan_required",
            },
            "This feature is not included in this account's plan "
            "(artifacts.private_mirror.custom.use). (FeatureNotAvailable)",
        ),
        (
            {"code": "FeatureNotAvailable", "reason": "suspended", "billing_url": BILLING_URL},
            "This feature is not available for this account (suspended). "
            f"Billing: {BILLING_URL} (FeatureNotAvailable)",
        ),
    ],
)
def test_plan_refusals_from_older_servers_are_explained_locally(
    detail: dict[str, Any], expected: str
) -> None:
    code = detail.get("code", "ArtifactReadLimitExceeded")
    # Older servers repeat the code as the message.
    error = ApiError(403, {"code": code, "message": code, **detail})

    assert str(error) == expected


def test_a_message_that_only_repeats_the_code_is_not_echoed() -> None:
    error = ApiError(
        403, {"code": "Forbidden", "message": "Forbidden", "reason": "membership_required"}
    )

    assert str(error) == "HTTP 403 Forbidden (reason: membership_required)"
    assert str(ApiError(404, {"code": "NotFound"})) == "HTTP 404 NotFound"


def test_json_error_fields_carry_the_code_and_public_details() -> None:
    error = ApiError(
        403,
        {
            "code": "FeatureNotAvailable",
            "message": "Custom private mirrors are not included in this account's plan.",
            "capability": "artifacts.private_mirror.custom.use",
            "reason": "plan_required",
            "billing_url": BILLING_URL,
            "access_version": 7,
            "capability_policy_version": 3,
            "subscription_version": 9,
        },
    )

    assert error.error_fields() == {
        "http_status": 403,
        "code": "FeatureNotAvailable",
        "details": {
            "capability": "artifacts.private_mirror.custom.use",
            "reason": "plan_required",
            "billing_url": BILLING_URL,
        },
    }
    assert ApiError(503, "unavailable").error_fields() == {"http_status": 503}


def test_json_command_errors_include_the_code_and_details(fake_api: _FakeApi) -> None:
    fake_api.error = ApiError(
        403,
        {
            "code": "StorageQuotaExceeded",
            "message": "This account has reached its 1 GB storage limit.",
            "limit_bytes": 1_000_000_000,
            "billing_url": BILLING_URL,
        },
    )

    result = runner.invoke(app, ["--json", "art", "usage"])

    assert result.exit_code == 1
    error = json.loads(result.stderr)
    assert error == {
        "level": "error",
        "message": "This account has reached its 1 GB storage limit. (StorageQuotaExceeded)",
        "http_status": 403,
        "code": "StorageQuotaExceeded",
        "details": {"limit_bytes": 1_000_000_000, "billing_url": BILLING_URL},
    }


def test_text_command_errors_show_the_plan_message(fake_api: _FakeApi) -> None:
    fake_api.error = ApiError(
        403,
        {
            "code": "ArtifactReadLimitExceeded",
            "message": READ_LIMIT_MESSAGE,
            "billing_url": BILLING_URL,
        },
    )

    result = runner.invoke(app, ["art", "usage"])

    assert result.exit_code == 1
    assert _flat(result.stderr) == f"Error: {READ_LIMIT_MESSAGE} (ArtifactReadLimitExceeded)"


# ── formatting ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0 B"),
        (999, "999 B"),
        (1000, "1.0 kB"),
        (9_999, "9.9 kB"),
        (612_400_000, "612 MB"),
        (999_999_999, "999 MB"),
        (1_000_000_000, "1.0 GB"),
        (1_150_000_000, "1.1 GB"),
        (1_999_999_999, "1.9 GB"),
        (12_345_000_000, "12 GB"),
        (2_500_000_000_000, "2.5 TB"),
        (1_234_000_000_000_000_000, "1,234 PB"),
    ],
)
def test_sizes_use_decimal_units_rounded_down(size: int, expected: str) -> None:
    assert output.decimal_bytes(size) == expected


def test_timestamps_are_shown_in_utc() -> None:
    assert output.utc_time("2027-01-01T07:30:00+07:00") == "2027-01-01 00:30 UTC"
    assert output.utc_time("not a time") is None
    assert output.utc_time(None) is None


# ── rvs art usage ────────────────────────────────────────────────────────────


def test_usage_shows_reads_storage_and_the_private_mirror_note(fake_api: _FakeApi) -> None:
    result = runner.invoke(app, ["art", "usage"])

    assert result.exit_code == 0, result.output
    assert fake_api.calls == [("/v0/artifacts/usage", {"account_ref": "ac_23456789"})]
    text = _flat(result.stdout)
    assert "Account user:alice" in text
    assert "Artifact reads 1,200 of 5,000 this period (hard limit)" in text
    assert "Reads reset 2027-01-01 00:00 UTC" in text
    assert "Storage 612 MB of 1.0 GB" in text
    assert "Packages in private mirrors count toward storage." in text
    assert BILLING_URL not in text
    assert "paid plan" not in text


def test_usage_shows_the_billing_link_when_a_limit_is_reached(fake_api: _FakeApi) -> None:
    fake_api.payload = _usage(
        used=5000, reads_reached=True, used_bytes=1_020_000_000, storage_reached=True
    )

    result = runner.invoke(app, ["art", "usage"])

    assert result.exit_code == 0, result.output
    text = _flat(result.stdout)
    assert "5,000 of 5,000 this period (hard limit, limit reached)" in text
    assert "Storage 1.0 GB of 1.0 GB (limit reached)" in text
    assert (
        "This account has used its monthly artifact read allowance; downloads and installs "
        "resume on 2027-01-01 00:00 UTC."
    ) in text
    assert "Free space by clearing a private mirror or deleting packages." in text
    assert text.count(BILLING_URL) == 1
    assert text.endswith(f"To continue now, choose a paid plan: {BILLING_URL}")


def test_usage_without_limits_or_read_counts(fake_api: _FakeApi) -> None:
    fake_api.payload = _usage(available=False, allowance=None, hard_limit=None, limit_bytes=None)

    result = runner.invoke(app, ["art", "usage"])

    assert result.exit_code == 0, result.output
    text = _flat(result.stdout)
    assert "Artifact reads not available right now" in text
    assert "Reads reset" not in text
    assert "Storage 612 MB" in text
    assert "count toward storage" not in text
    assert "unlimited" not in text.lower()


def test_usage_without_an_allowance_shows_only_the_count(fake_api: _FakeApi) -> None:
    fake_api.payload = _usage(allowance=None, hard_limit=None)

    result = runner.invoke(app, ["art", "usage"])

    assert result.exit_code == 0, result.output
    assert "Artifact reads 1,200 this period" in _flat(result.stdout)


def test_usage_json_returns_the_summary(fake_api: _FakeApi) -> None:
    fake_api.payload = _usage(reads_reached=True, used=5000)

    result = runner.invoke(app, ["--json", "art", "usage"])

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document == {
        "title": "Usage",
        "values": {"account": "user:alice", **_usage(reads_reached=True, used=5000)},
    }


@pytest.mark.parametrize("json_mode", [False, True])
def test_usage_explains_who_may_read_it(fake_api: _FakeApi, json_mode: bool) -> None:
    # Organization members use the account but may not read its plan usage.
    fake_api.error = ApiError(403, {"code": "Forbidden", "message": "Forbidden"})

    result = runner.invoke(app, [*(["--json"] if json_mode else []), "art", "usage"])

    assert result.exit_code == 1
    expected = (
        "HTTP 403 Forbidden: only personal accounts and organization owners and "
        "administrators can read usage."
    )
    if json_mode:
        assert json.loads(result.stderr) == {
            "level": "error",
            "message": expected,
            "http_status": 403,
            "code": "Forbidden",
        }
    else:
        assert _flat(result.stderr) == f"Error: {expected}"


def test_usage_rejects_an_invalid_summary(fake_api: _FakeApi) -> None:
    fake_api.payload = {"storage": None}

    result = runner.invoke(app, ["art", "usage"])

    assert result.exit_code == 1
    assert "invalid usage summary" in result.stderr


# ── the hint after a failed native run ───────────────────────────────────────


@pytest.mark.parametrize(
    ("payload", "publishing", "expected"),
    [
        (_usage(), False, None),
        (_usage(reads_reached=True), False, "resume on 2027-01-01 00:00 UTC"),
        (_usage(reads_reached=True, hard_limit=False), False, None),
        (_usage(reads_reached=True, available=False), False, None),
        (_usage(storage_reached=True), False, None),
        (_usage(storage_reached=True), True, "reached its storage limit"),
        (_usage(storage_reached=True, reads_reached=True), True, "reached its storage limit"),
        (_usage(reads_reached=True, billing_url=None), False, "Run `rvs art usage`"),
    ],
)
def test_limit_hint_names_only_a_reached_limit(
    payload: dict[str, Any], publishing: bool, expected: str | None
) -> None:
    hint = usage_mod.limit_hint(payload, publishing=publishing)

    if expected is None:
        assert hint is None
    else:
        assert hint is not None
        assert expected in hint


class _FakeHttpClient:
    requests: list[dict[str, Any]]
    response: Any

    def __init__(self, **kwargs: Any) -> None:
        del kwargs

    def __enter__(self) -> _FakeHttpClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def close(self) -> None:
        return None

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        type(self).requests.append({"method": method, "url": url, **kwargs})
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _hint_client(monkeypatch: pytest.MonkeyPatch, response: Any) -> type[_FakeHttpClient]:
    client = type("_Client", (_FakeHttpClient,), {"requests": [], "response": response})
    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setattr(
        ApiClient,
        "from_profile",
        staticmethod(lambda profile=None: ApiClient("https://api.example.test", "token")),
    )
    return client


def _usage_response(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        json=payload,
        headers={"X-API-Version": "v0"},
        request=httpx.Request("GET", "https://api.example.test/v0/artifacts/usage"),
    )


def test_hint_reads_usage_once_with_a_short_timeout(monkeypatch, capsys) -> None:
    output.set_json(False)
    client = _hint_client(monkeypatch, _usage_response(_usage(reads_reached=True)))

    usage_mod.print_limit_hint("default", "ac_23456789", publishing=False)

    assert len(client.requests) == 1
    request = client.requests[0]
    assert request["method"] == "GET"
    assert request["url"].endswith("/v0/artifacts/usage")
    assert request["params"] == {"account_ref": "ac_23456789"}
    assert request["timeout"] == usage_mod.HINT_TIMEOUT_SECONDS
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "downloads and installs resume on 2027-01-01 00:00 UTC" in _flat(captured.err)
    assert BILLING_URL in _flat(captured.err)


@pytest.mark.parametrize(
    "response",
    [
        httpx.ConnectTimeout("timed out"),
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("refused"),
    ],
)
def test_hint_is_silent_and_does_not_retry_when_the_request_fails(
    monkeypatch, capsys, response
) -> None:
    client = _hint_client(monkeypatch, response)

    usage_mod.print_limit_hint("default", "ac_23456789", publishing=False)

    assert len(client.requests) == 1
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "response",
    [
        _usage_response({"code": "NotFound", "message": "Not found"}, status=404),
        _usage_response({"error": {"code": "RateLimited", "message": "Slow"}}, status=429),
        _usage_response(["not", "a", "summary"]),
        _usage_response(_usage()),
    ],
)
def test_hint_is_silent_for_errors_and_unreached_limits(monkeypatch, capsys, response) -> None:
    client = _hint_client(monkeypatch, response)

    usage_mod.print_limit_hint("default", "ac_23456789", publishing=True)

    assert len(client.requests) == 1
    assert capsys.readouterr().err == ""


def test_hint_is_silent_when_no_session_is_available(monkeypatch, capsys) -> None:
    def no_session(profile=None):
        output.fatal("No token for profile 'default'.")

    monkeypatch.setattr(ApiClient, "from_profile", staticmethod(no_session))

    usage_mod.print_limit_hint("default", "ac_23456789", publishing=False)

    assert capsys.readouterr().err == ""


def test_hint_gives_up_after_its_timeout(monkeypatch, capsys) -> None:
    # A stalled name lookup or credential store is not bounded by the HTTP timeout.
    release = threading.Event()

    def stalled(profile=None):
        release.wait(5)
        raise RuntimeError("released")

    monkeypatch.setattr(ApiClient, "from_profile", staticmethod(stalled))
    monkeypatch.setattr(usage_mod, "HINT_TIMEOUT_SECONDS", 0.05)

    started = time.monotonic()
    usage_mod.print_limit_hint("default", "ac_23456789", publishing=False)
    elapsed = time.monotonic() - started
    release.set()

    assert elapsed < 1
    assert capsys.readouterr().err == ""


def test_hint_never_refreshes_an_expired_session(monkeypatch) -> None:
    client = ApiClient("https://api.example.test", "token", refresh_before_request=True)
    monkeypatch.setattr(
        client, "_request", lambda *args, **kwargs: pytest.fail("no request expected")
    )

    with pytest.raises(ApiError) as raised:
        client.get_once("/v0/artifacts/usage", timeout=1)

    assert raised.value.status_code == 401


# ── storage split: private content and private mirrors ─────────────────────────


def _split_usage(*, counted: bool, storage_reached: bool = False) -> dict[str, Any]:
    usage = _usage(used_bytes=1_000_000_000 if storage_reached else 312_000_000)
    usage["storage"].update(
        {
            "private_bytes": 1_000_000_000 if storage_reached else 312_000_000,
            "private_mirror_bytes": 2_100_000_000,
            "private_mirror_counted": counted,
            "limit_reached": storage_reached,
        }
    )
    return usage


def test_usage_shows_the_total_and_puts_the_limit_on_private_content_when_cache_is_free(
    fake_api: _FakeApi,
) -> None:
    fake_api.payload = _split_usage(counted=False)

    result = runner.invoke(app, ["art", "usage"])

    assert result.exit_code == 0, result.output
    text = _flat(result.stdout)
    assert "Storage 2.4 GB Private" in text
    assert "Private packages and images 312 MB of 1.0 GB" in text
    assert "Private mirrors 2.1 GB (not counted)" in text
    assert "count toward storage." not in text
    assert text.count("of 1.0 GB") == 1


def test_usage_shows_the_total_against_the_limit_when_private_mirrors_count(
    fake_api: _FakeApi,
) -> None:
    fake_api.payload = _split_usage(counted=True)
    fake_api.payload["storage"]["used_bytes"] = 2_412_000_000
    fake_api.payload["storage"]["limit_bytes"] = 50_000_000_000

    result = runner.invoke(app, ["art", "usage"])

    assert result.exit_code == 0, result.output
    text = _flat(result.stdout)
    assert "Storage 2.4 GB of 50 GB" in text
    assert "Private packages and images 312 MB Private mirrors" in text
    assert "Private mirrors 2.1 GB" in text
    assert "counted)" not in text
    assert "Packages in private mirrors count toward storage." in text


def test_usage_total_falls_back_to_the_counted_figure_without_a_full_split(
    fake_api: _FakeApi,
) -> None:
    fake_api.payload = _split_usage(counted=False)
    del fake_api.payload["storage"]["private_mirror_bytes"]

    result = runner.invoke(app, ["art", "usage"])

    text = _flat(result.stdout)
    assert "Storage 312 MB Private" in text
    assert "Private packages and images 312 MB of 1.0 GB" in text
    assert "Private mirrors" not in text


def test_usage_private_line_shows_what_the_limit_measures(fake_api: _FakeApi) -> None:
    # A private mirror the plan still counts is part of used_bytes but not of
    # private_bytes; the limit line must agree with limit_reached.
    fake_api.payload = _split_usage(counted=False, storage_reached=True)
    fake_api.payload["storage"]["private_bytes"] = 600_000_000

    result = runner.invoke(app, ["art", "usage"])

    text = _flat(result.stdout)
    assert "Storage 2.7 GB Private" in text
    assert "Private packages and images 1.0 GB of 1.0 GB (limit reached)" in text


def test_usage_split_without_a_limit_shows_values_only(fake_api: _FakeApi) -> None:
    fake_api.payload = _split_usage(counted=True)
    fake_api.payload["storage"].update({"used_bytes": 2_412_000_000, "limit_bytes": None})

    result = runner.invoke(app, ["art", "usage"])

    text = _flat(result.stdout)
    assert "Storage 2.4 GB Private" in text
    assert "Private packages and images 312 MB Private mirrors" in text
    assert " of " not in text.split("Storage", 1)[1]
    assert "count toward storage" not in text


def test_usage_with_nothing_stored(fake_api: _FakeApi) -> None:
    fake_api.payload = _split_usage(counted=False)
    fake_api.payload["storage"].update(
        {"used_bytes": 0, "private_bytes": 0, "private_mirror_bytes": 0}
    )

    result = runner.invoke(app, ["art", "usage"])

    text = _flat(result.stdout)
    assert "Storage 0 B Private" in text
    assert "Private packages and images 0 B of 1.0 GB" in text
    assert "Private mirrors 0 B (not counted)" in text


def test_usage_json_returns_the_split_unchanged(fake_api: _FakeApi) -> None:
    fake_api.payload = _split_usage(counted=False)

    result = runner.invoke(app, ["--json", "art", "usage"])

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document == {
        "title": "Usage",
        "values": {"account": "user:alice", **_split_usage(counted=False)},
    }


def test_usage_from_older_servers_has_no_breakdown(fake_api: _FakeApi) -> None:
    result = runner.invoke(app, ["art", "usage"])

    text = _flat(result.stdout)
    assert "Private packages" not in text
    assert "Private mirrors " not in text
    assert "Packages in private mirrors count toward storage." in text


def test_full_storage_without_counted_private_mirrors_names_private_content(
    fake_api: _FakeApi,
) -> None:
    fake_api.payload = _split_usage(counted=False, storage_reached=True)

    result = runner.invoke(app, ["art", "usage"])
    hint = usage_mod.limit_hint(fake_api.payload, publishing=True)

    text = _flat(result.stdout)
    assert "Storage 3.1 GB Private" in text
    assert "Private packages and images 1.0 GB of 1.0 GB (limit reached)" in text
    expected = (
        "This account has reached its storage limit for private packages and images. "
        "Free space by deleting packages or images"
    )
    assert f"{expected}." in text
    assert "private mirror" not in text.replace("Private mirrors 2.1 GB", "").lower()
    assert hint == f"{expected}, or choose a paid plan: {BILLING_URL}"


def test_full_storage_with_counted_private_mirrors_keeps_the_private_mirror_wording() -> None:
    hint = usage_mod.limit_hint(_split_usage(counted=True, storage_reached=True), publishing=True)

    assert hint is not None
    assert "packages in private mirrors count toward it" in hint
    assert "clearing a private mirror" in hint
