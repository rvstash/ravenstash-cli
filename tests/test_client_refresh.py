from typing import Any, ClassVar

import httpx2 as httpx
import pytest
from rvs import auth as auth_mod
from rvs import client as client_mod
from rvs import config as cfg_mod
from rvs.api import (
    api_path,
    api_url,
    artifacts_path,
    ci_path,
    code_path,
    collection_all,
    is_mint_token_path,
    net_path,
    platform_path,
    private_mirror_mint_token_path,
    read_collection,
    repository_mint_token_path,
    retry_after_seconds,
    route_sunset_date,
    segment,
)
from rvs.client import ApiClient, ApiError, ApiRouteRetiredError


class _FakeHttpClient:
    responses: ClassVar[list[httpx.Response | Exception]] = []
    requests: ClassVar[list[tuple[str, str, dict[str, str], dict[str, Any]]]] = []
    instances: ClassVar[list[_FakeHttpClient]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.instances.append(self)

    def __enter__(self) -> _FakeHttpClient:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        **kwargs: Any,
    ) -> httpx.Response:
        self.requests.append((method, url, headers, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_api_client_refreshes_and_retries_once(monkeypatch) -> None:
    _FakeHttpClient.instances = []
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(401, json={"detail": "expired"}),
        httpx.Response(200, json={"ok": True}),
    ]

    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr(
        auth_mod,
        "refresh_expiring_credential",
        lambda profile, **_kwargs: "new-access" if profile == "default" else None,
    )

    response = ApiClient(
        "https://api.ravenstash.com",
        "old-access",
        profile="default",
    ).get(artifacts_path("repositories"))

    assert response.json() == {"ok": True}
    assert [request[2]["Authorization"] for request in _FakeHttpClient.requests] == [
        "Bearer old-access",
        "Bearer new-access",
    ]
    assert len(_FakeHttpClient.instances) == 1


def test_a_code_request_waits_for_git_as_long_as_the_api_does(monkeypatch) -> None:
    _FakeHttpClient.instances = []
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [httpx.Response(200, json={"ok": True}) for _ in range(3)]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    client = ApiClient("https://api.ravenstash.com", "access")

    client.post(code_path("repositories/cr_23456789/pulls/7/merge"), json={})
    client.get(platform_path("accounts"))
    client.get_once(code_path("repositories/cr_23456789"), timeout=2.0)

    merge, accounts, once = [request[3]["timeout"] for request in _FakeHttpClient.requests]
    # The API answers after at most 90 seconds; only the answer takes that long.
    assert (merge.connect, merge.read, merge.write) == (30.0, 100.0, 30.0)
    assert (accounts, once) == (30.0, 2.0)


def test_a_command_s_requests_share_one_pooled_client(monkeypatch) -> None:
    _FakeHttpClient.instances = []
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [httpx.Response(200, json={"ok": True}) for _ in range(4)]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)

    first = ApiClient("https://api.ravenstash.com", "access", timeout=7.0)
    first.get(platform_path("accounts"))
    first.get_once(platform_path("accounts"), timeout=2.0)
    ApiClient("https://api.ravenstash.com", "access").post(platform_path("accounts"), json={})

    assert len(_FakeHttpClient.instances) == 1
    # Each request keeps its own timeout.
    assert [request[3]["timeout"] for request in _FakeHttpClient.requests] == [7.0, 2.0, 30.0]

    shared = _FakeHttpClient.instances[0]
    client_mod.close_http_client()
    first.get(platform_path("accounts"))

    assert getattr(shared, "closed", False)
    assert len(_FakeHttpClient.instances) == 2


def test_the_pooled_client_is_real_and_closed_at_exit() -> None:
    import os
    import subprocess
    import sys

    shared = client_mod.http_client()

    assert isinstance(shared, httpx.Client)
    assert client_mod.http_client() is shared
    client_mod.close_http_client()
    client_mod.close_http_client()
    assert shared.is_closed

    at_exit = subprocess.run(
        [
            sys.executable,
            "-c",
            "import rvs.client as c; shared = c.http_client(); close = shared.close; "
            "shared.close = lambda: (print('closed'), close())",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=dict(os.environ),
    )
    assert at_exit.stdout == "closed\n"


def test_the_pooled_client_never_sends_a_cookie_an_answer_set(monkeypatch) -> None:
    sent: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("cookie"))
        return httpx.Response(200, json={"ok": True}, headers={"set-cookie": "session=a; Path=/"})

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    # Two profiles of one API origin, as one command may use them.
    ApiClient("https://api.ravenstash.com", "first").get(platform_path("accounts"))
    ApiClient("https://api.ravenstash.com", "second").get(platform_path("accounts"))

    assert sent == [None, None]
    assert not client_mod.http_client().cookies


def test_api_client_preemptive_refresh_reuses_request_connection(monkeypatch) -> None:
    _FakeHttpClient.instances = []
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [httpx.Response(200, json={"ok": True})]
    refresh_clients: list[object] = []

    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)

    def refresh(profile: str, **kwargs: Any) -> str | None:
        assert profile == "default"
        refresh_clients.append(kwargs["http_client"])
        return "new-access"

    monkeypatch.setattr(auth_mod, "refresh_expiring_credential", refresh)

    response = ApiClient(
        "https://api.ravenstash.com",
        "old-access",
        profile="default",
        refresh_before_request=True,
    ).get(platform_path("accounts"))

    assert response.json() == {"ok": True}
    assert refresh_clients == _FakeHttpClient.instances
    assert _FakeHttpClient.requests[0][2]["Authorization"] == "Bearer new-access"


def test_api_client_retries_idempotent_get_transport_failures(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    request = httpx.Request("GET", "https://api.ravenstash.com/v0/artifacts/repositories/resolve")
    _FakeHttpClient.responses = [
        httpx.ReadTimeout("timed out", request=request),
        httpx.Response(200, json={"ok": True}),
    ]

    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", lambda _seconds: None)

    response = ApiClient("https://api.ravenstash.com", "access").get(
        artifacts_path("repositories/resolve")
    )

    assert response.json() == {"ok": True}
    assert len(_FakeHttpClient.requests) == 2


def test_api_client_does_not_retry_post_transport_failures(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    request = httpx.Request(
        "POST", "https://api.ravenstash.com/v0/artifacts/repositories/ar_xyzabcde/mint-token"
    )
    _FakeHttpClient.responses = [httpx.ReadTimeout("timed out", request=request)]

    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)

    with pytest.raises(httpx.ReadTimeout):
        ApiClient("https://api.ravenstash.com", "access").post(
            repository_mint_token_path("ar_xyzabcde"),
            json={"formats": ["pypi"], "operations": ["read"]},
        )

    assert len(_FakeHttpClient.requests) == 1


def test_api_client_without_profile_does_not_refresh(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(401, json={"detail": "expired"}),
    ]
    refresh_calls: list[str] = []

    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr(
        auth_mod,
        "refresh_expiring_credential",
        lambda profile: refresh_calls.append(profile) or "new-access",
    )

    with pytest.raises(ApiError) as exc_info:
        ApiClient(
            "https://api.ravenstash.com",
            "env-access",
            profile=None,
        ).get(artifacts_path("repositories"))

    assert exc_info.value.status_code == 401
    assert refresh_calls == []
    assert len(_FakeHttpClient.requests) == 1
    assert _FakeHttpClient.requests[0][2]["Authorization"] == "Bearer env-access"


def test_repository_target_conflict_has_an_actionable_message() -> None:
    error = ApiError(
        409,
        {
            "code": "RepositoryTargetChanged",
            "expected": {
                "namespace_name": "old-namespace",
                "namespace_realm": "internal",
                "repository_name": "old-repository",
                "namespace_ref": "in_abcdefgh",
                "repository_ref": "ar_xyzabcde",
            },
            "current": {
                "namespace_name": "new-namespace",
                "namespace_realm": "internal",
                "repository_name": "new-repository",
                "namespace_ref": "in_abcdefgh",
                "repository_ref": "ar_xyzabcde",
            },
        },
    )

    assert "no package operation was attempted" in str(error)
    assert "old-namespace/old-repository" in str(error)
    assert "new-namespace/new-repository" in str(error)
    assert "in/ar_xyzabcde" in str(error)
    assert "rvs art select" in str(error)


def test_repository_target_ambiguity_uses_public_account_references() -> None:
    error = ApiError(
        409,
        {
            "code": "RepositoryTargetAmbiguous",
            "matches": [
                {"account_ref": "ac_abcdefgh"},
                {"account_ref": "ac_23456789"},
            ],
        },
    )

    assert str(error) == (
        "Repository target is ambiguous. Choose an account with --account: ac_abcdefgh, ac_23456789."
    )


def test_api_client_from_profile_honors_rvs_profile(monkeypatch, tmp_path) -> None:
    config_dir = tmp_path / ".rvs"
    config_dir.mkdir()
    config_file = config_dir / "config.toml"
    config_file.write_text(
        """
schema_version = 1
default_profile = "default"

[profiles.default]
api_url = "https://api.default.example"

[profiles.work]
api_url = "https://api.work.example"
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_file)
    monkeypatch.setenv("RVS_PROFILE", "work")
    seen_profiles: list[str] = []
    monkeypatch.setattr(
        auth_mod,
        "get_token",
        lambda profile: seen_profiles.append(profile) or "work-token",
    )

    client = ApiClient.from_profile()

    assert client._base == "https://api.work.example"
    assert client._profile == "work"
    assert seen_profiles == ["work"]


def test_api_client_from_profile_never_refreshes_rvs_token_on_401(
    monkeypatch,
    tmp_path,
) -> None:
    config_dir = tmp_path / ".rvs"
    config_dir.mkdir()
    config_file = config_dir / "config.toml"
    config_file.write_text(
        """
schema_version = 1
default_profile = "default"

[profiles.default]
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_file)
    monkeypatch.setenv("RVS_TOKEN", "rvs_ust" + "A" * 43)
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [httpx.Response(401, json={"detail": "rejected"})]
    refresh_calls: list[str] = []
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr(
        auth_mod,
        "refresh_expiring_credential",
        lambda profile: refresh_calls.append(profile) or "local-token",
    )

    with pytest.raises(ApiError):
        ApiClient.from_profile().get(platform_path("me"))

    assert refresh_calls == []
    assert len(_FakeHttpClient.requests) == 1
    assert _FakeHttpClient.requests[0][2]["Authorization"] == "Bearer rvs_ust" + "A" * 43


def test_api_client_request_methods_pass_paths_payloads_and_params(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(200, json={"items": []}),
        httpx.Response(201, json={"created": True}),
        httpx.Response(200, json={"updated": True}),
        httpx.Response(204),
    ]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    client = ApiClient("https://api.example/", "token")

    client.get(platform_path("namespaces"), params={"account_ref": "ac_23456789"})
    client.post(artifacts_path("repositories"), json={"name": "repo"})
    client.patch(artifacts_path("repositories/ar_xyzabcde"), json={"name": "new"})
    client.delete(artifacts_path("repositories/ar_xyzabcde"))

    assert [(method, url) for method, url, _headers, _kwargs in _FakeHttpClient.requests] == [
        ("GET", "https://api.example/v0/platform/namespaces"),
        ("POST", "https://api.example/v0/artifacts/repositories"),
        ("PATCH", "https://api.example/v0/artifacts/repositories/ar_xyzabcde"),
        ("DELETE", "https://api.example/v0/artifacts/repositories/ar_xyzabcde"),
    ]
    assert _FakeHttpClient.requests[0][3]["params"] == {"account_ref": "ac_23456789"}
    assert _FakeHttpClient.requests[1][3]["json"] == {"name": "repo"}
    assert _FakeHttpClient.requests[2][3]["json"] == {"name": "new"}


def test_api_version_and_groups_are_centralized_in_path_builders() -> None:
    assert api_path("meta") == "/v0/meta"
    assert platform_path("auth/device/code") == "/v0/platform/auth/device/code"
    assert platform_path("/me") == "/v0/platform/me"
    assert artifacts_path("repositories") == "/v0/artifacts/repositories"
    assert artifacts_path("repositories/ar_xyzabcde/formats/pypi/packages") == (
        "/v0/artifacts/repositories/ar_xyzabcde/formats/pypi/packages"
    )
    assert segment("sha256:abc/def") == "sha256%3Aabc%2Fdef"
    assert segment("a@b") == "a%40b"
    assert segment("...") == "..."


def test_ci_paths_encode_each_segment_and_may_name_secrets() -> None:
    assert ci_path("repositories", "cr_23456789", "runs", 7) == (
        "/v0/ci/repositories/cr_23456789/runs/7"
    )
    assert ci_path("secrets", "TOKEN") == "/v0/ci/secrets/TOKEN"
    assert ci_path("workflows", "a/b") == "/v0/ci/workflows/a%2Fb"
    with pytest.raises(ValueError):
        ci_path()


@pytest.mark.parametrize("value", ["", ".", ".."])
def test_path_segments_refuse_values_that_url_normalization_resolves(value: str) -> None:
    # HTTP clients resolve dot segments, so these would address another route.
    with pytest.raises(ValueError, match="cannot be empty"):
        segment(value)


@pytest.mark.parametrize("builder", [api_path, platform_path, artifacts_path])
@pytest.mark.parametrize(
    "path",
    [
        "/v0/repositories",
        "v0",
        "v1/platform/me",
        "v9/meta",
        "v9beta1/meta",
        "/platform/me",
        "platform",
        "artifacts/repositories",
        "/artifacts",
    ],
)
def test_path_builders_reject_pre_versioned_or_pre_grouped_input(builder, path: str) -> None:
    with pytest.raises(ValueError, match="must not embed"):
        builder(path)


def test_grouped_path_builders_require_a_resource() -> None:
    with pytest.raises(ValueError, match="resource path is required"):
        platform_path("")
    with pytest.raises(ValueError, match="resource path is required"):
        artifacts_path("/")


@pytest.mark.parametrize(
    "path",
    ["repositories", "/repositories", "/v0/repositories", "/v0/me", "/v0/artifacts", "/v1/meta"],
)
def test_api_url_rejects_paths_not_built_by_a_group_builder(path: str) -> None:
    with pytest.raises(ValueError, match="Build Ravenstash API paths"):
        api_url("https://api.example", path)


def test_api_url_joins_built_paths() -> None:
    assert api_url("https://api.example/", api_path("meta")) == "https://api.example/v0/meta"
    assert (
        api_url("https://api.example", artifacts_path("meta"))
        == "https://api.example/v0/artifacts/meta"
    )


def test_mint_token_paths_are_the_only_native_issuance_routes() -> None:
    assert repository_mint_token_path("ar_xyzabcde") == (
        "/v0/artifacts/repositories/ar_xyzabcde/mint-token"
    )
    assert private_mirror_mint_token_path("pm_abcdefgh") == (
        "/v0/artifacts/private-mirrors/pm_abcdefgh/mint-token"
    )
    assert is_mint_token_path(repository_mint_token_path("ar_xyzabcde"))
    assert is_mint_token_path(private_mirror_mint_token_path("pm_abcdefgh"))
    assert not is_mint_token_path("/package-credentials")
    assert not is_mint_token_path("/v0/package-credentials")
    assert not is_mint_token_path(artifacts_path("repositories/ar_xyzabcde"))
    assert not is_mint_token_path(artifacts_path("repositories/ar_xyzabcde/formats/oci/mint-token"))


def test_issue_native_rejects_non_mint_paths() -> None:
    with pytest.raises(ValueError, match="mint-token"):
        ApiClient("https://api.example", "token").issue_native(
            artifacts_path("repositories"), {"operations": ["read"]}
        )


_RETIRED = {
    "error": {
        "code": "ApiRouteRetired",
        "message": "This rvs release uses a retired API route. Upgrade rvs.",
        "details": None,
    },
    "request_id": "req_1",
}


_UPGRADE = (
    "This rvs release is no longer supported by the Ravenstash API. "
    "Update rvs: run `rvs update` to check for a newer release."
)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(410, json=_RETIRED),
        httpx.Response(410, json={"error": {"code": "Gone", "message": "gone"}}),
        httpx.Response(410, text="<html>gone</html>"),
    ],
)
def test_api_client_reports_any_gone_route_as_an_unsupported_release(
    monkeypatch, response: httpx.Response
) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [response]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)

    with pytest.raises(ApiRouteRetiredError) as exc_info:
        ApiClient("https://api.example", "token").get(artifacts_path("repositories"))

    assert isinstance(exc_info.value, ApiError)
    assert exc_info.value.status_code == 410
    assert exc_info.value.code == "ApiRouteRetired"
    assert str(exc_info.value) == _UPGRADE


_DEPRECATED = {"Deprecation": "@1767225600", "Sunset": "Thu, 01 Jan 2099 00:00:00 GMT"}


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"ok": True}, headers=_DEPRECATED),
        httpx.Response(404, json={"error": {"code": "NotFound"}}, headers=_DEPRECATED),
    ],
)
def test_api_client_warns_once_on_stderr_about_a_deprecated_route(
    monkeypatch, capsys, response: httpx.Response
) -> None:
    monkeypatch.setattr(client_mod, "_deprecation_warned", False)
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [response, response]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    client = ApiClient("https://api.example", "token")

    for _ in range(2):
        try:
            client.post(artifacts_path("repositories"))
        except ApiError as exc:
            assert exc.status_code == 404

    captured = capsys.readouterr()
    assert captured.out == ""
    err = " ".join(captured.err.split())
    assert err.count("will retire") == 1
    assert (
        "This rvs release uses an API that Ravenstash will retire on 2099-01-01. "
        "Update rvs: run `rvs update` to check for a newer release." in err
    )


def test_deprecation_warning_is_json_on_stderr_in_json_mode(monkeypatch, capsys) -> None:
    from rvs import output

    monkeypatch.setattr(client_mod, "_deprecation_warned", False)
    monkeypatch.setattr(output, "_json_enabled", True)

    client_mod.check_route_lifecycle(httpx.Response(200, headers={"Deprecation": "@1"}))

    captured = capsys.readouterr()
    assert captured.out == ""
    assert '"level": "warning"' in captured.err
    assert "will retire soon" in captured.err


@pytest.mark.parametrize(
    "headers",
    [
        {"Deprecation": "not-a-date"},
        {"Deprecation": "", "Sunset": ""},
        {"Deprecation": "@1767225600", "Sunset": "sometime next year"},
        {"Deprecation": "@x", "Sunset": "Thu, 01 Jan 99999 00:00:00 GMT"},
    ],
)
def test_malformed_lifecycle_headers_still_warn_without_a_date(
    monkeypatch, capsys, headers: dict[str, str]
) -> None:
    monkeypatch.setattr(client_mod, "_deprecation_warned", False)

    client_mod.check_route_lifecycle(httpx.Response(200, headers=headers))

    assert "Ravenstash will retire soon. Update rvs:" in " ".join(capsys.readouterr().err.split())


def test_responses_without_deprecation_do_not_warn(monkeypatch, capsys) -> None:
    monkeypatch.setattr(client_mod, "_deprecation_warned", False)

    client_mod.check_route_lifecycle(
        httpx.Response(200, headers={"Sunset": "Thu, 01 Jan 2099 00:00:00 GMT"})
    )
    client_mod.check_route_lifecycle(httpx.Response(200))

    assert capsys.readouterr().err == ""
    assert client_mod._deprecation_warned is False


def test_sunset_dates_are_reported_as_utc_dates() -> None:
    assert route_sunset_date({"Sunset": "Thu, 01 Jan 2099 00:00:00 GMT"}) == "2099-01-01"
    assert route_sunset_date({"Sunset": "Thu, 31 Dec 2099 23:30:00 -0200"}) == "2100-01-01"
    assert route_sunset_date({"Sunset": "Thu, 01 Jan 2099 00:00:00 -0000"}) == "2099-01-01"
    assert route_sunset_date({"Sunset": "garbage"}) is None
    assert route_sunset_date({}) is None
    assert route_sunset_date(None) is None


def test_api_client_rejects_a_different_reported_contract(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(
            200,
            headers={"Ravenstash-API-Version": "v9"},
            json={"items": []},
        )
    ]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)

    with pytest.raises(ApiError, match="expects 'v0'") as exc_info:
        ApiClient("https://api.example", "token").get(artifacts_path("repositories"))

    assert exc_info.value.status_code == 502


def test_api_client_error_uses_json_detail(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [httpx.Response(403, json={"detail": "forbidden"})]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)

    with pytest.raises(ApiError) as exc_info:
        ApiClient("https://api.example", "token").get(platform_path("me"))

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "forbidden"


@pytest.mark.parametrize("status", [429, 503])
def test_api_client_retries_reads_after_the_servers_retry_after(monkeypatch, status) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(status, headers={"Retry-After": "3"}, json={"error": {"code": "x"}}),
        httpx.Response(status, headers={"Retry-After": "1"}, json={"error": {"code": "x"}}),
        httpx.Response(200, json={"ok": True}),
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", sleeps.append)

    response = ApiClient("https://api.example", "token").get(platform_path("me"))

    assert response.json() == {"ok": True}
    assert sleeps == [3.0, 1.0]
    assert len(_FakeHttpClient.requests) == 3


def test_api_client_refreshes_a_session_that_expired_while_waiting_to_retry(
    monkeypatch,
) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(429, headers={"Retry-After": "30"}, json={"error": {"code": "x"}}),
        httpx.Response(401, json={"error": {"code": "Unauthorized"}}),
        httpx.Response(200, json={"ok": True}),
    ]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        auth_mod, "refresh_expiring_credential", lambda profile, **kwargs: "new-access"
    )

    response = ApiClient("https://api.example", "old-access", profile="default").get(
        platform_path("me")
    )

    assert response.json() == {"ok": True}
    assert _FakeHttpClient.requests[2][2]["Authorization"] == "Bearer new-access"


def test_api_client_reports_a_retry_after_longer_than_it_waits(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(
            429,
            headers={"Retry-After": "120"},
            json={"error": {"code": "RateLimited", "message": "Too many requests"}},
        )
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", sleeps.append)

    with pytest.raises(ApiError) as exc_info:
        ApiClient("https://api.example", "token").get(platform_path("me"))

    assert sleeps == []
    assert exc_info.value.retry_after == 120.0
    assert "retry after 120s" in str(exc_info.value)


def test_api_client_gives_up_after_bounded_read_retries(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(503, json={"error": {"code": "ServiceUnavailable", "message": "down"}})
        for _ in range(3)
    ]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", lambda _seconds: None)

    with pytest.raises(ApiError) as exc_info:
        ApiClient("https://api.example", "token").get(platform_path("me"))

    assert exc_info.value.status_code == 503
    assert len(_FakeHttpClient.requests) == 3


def test_api_client_does_not_retry_rate_limited_writes(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(429, headers={"Retry-After": "1"}, json={"error": {"code": "RateLimited"}})
    ]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", lambda _seconds: None)

    with pytest.raises(ApiError) as exc_info:
        ApiClient("https://api.example", "token").patch(
            artifacts_path("repositories/ar_xyzabcde"), json={"name": "new"}
        )

    assert exc_info.value.retry_after == 1.0
    assert len(_FakeHttpClient.requests) == 1


def _projection_pending(**headers: str) -> httpx.Response:
    return httpx.Response(
        409,
        headers=headers,
        json={
            "error": {
                "code": "PlatformProjectionPending",
                "message": "Your account is still being set up. Try again in a moment.",
            }
        },
    )


def test_api_client_resends_any_request_once_after_projection_pending(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        _projection_pending(**{"Retry-After": "5"}),
        httpx.Response(201, json={"ok": True}),
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", sleeps.append)

    response = ApiClient("https://api.example", "token").post(
        net_path("networks"), json={"name": "corp"}
    )

    # Answered before anything was written: a plain write is resent once, and the
    # wait is capped at two seconds.
    assert response.json() == {"ok": True}
    assert sleeps == [2.0]
    assert [request[0] for request in _FakeHttpClient.requests] == ["POST", "POST"]
    sent = [request[2]["X-Request-Id"] for request in _FakeHttpClient.requests]
    assert sent[0] == sent[1]


def test_api_client_resends_projection_pending_only_once(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [_projection_pending(), _projection_pending()]
    sleeps: list[float] = []
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", sleeps.append)

    with pytest.raises(ApiError) as exc_info:
        ApiClient("https://api.example", "token").delete(net_path("networks/nw_23456789"))

    assert exc_info.value.code == "PlatformProjectionPending"
    assert sleeps == [1.0]
    assert len(_FakeHttpClient.requests) == 2


def test_api_client_never_resends_another_conflict_or_a_one_shot_read(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(409, json={"error": {"code": "NameConflict", "message": "in use"}}),
        _projection_pending(),
    ]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", lambda _seconds: pytest.fail("waited"))
    client = ApiClient("https://api.example", "token")

    with pytest.raises(ApiError):
        client.post(net_path("networks"), json={"name": "corp"})
    with pytest.raises(ApiError):
        client.get_once(platform_path("me"), timeout=1.0)

    assert len(_FakeHttpClient.requests) == 2


def _projection_unavailable(**headers: str) -> httpx.Response:
    return httpx.Response(
        503,
        headers=headers,
        json={
            "error": {
                "code": "ServiceUnavailable",
                "message": "The account is still being set up; retry shortly",
                "details": {"reason": "platform_projection_pending"},
            },
            "request_id": "req-1",
        },
    )


def test_api_client_resends_a_write_once_after_a_503_projection_pending(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        _projection_unavailable(**{"Retry-After": "1"}),
        httpx.Response(201, json={"ok": True}),
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", sleeps.append)

    response = ApiClient("https://api.example", "token").post(
        net_path("networks"), json={"name": "corp"}
    )

    assert response.json() == {"ok": True}
    assert sleeps == [1.0]
    assert [request[0] for request in _FakeHttpClient.requests] == ["POST", "POST"]


def test_api_client_does_not_resend_a_plain_write_after_another_503(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(
            503,
            headers={"Retry-After": "1"},
            json={"error": {"code": "ServiceBusy", "message": "busy"}},
        ),
    ]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", lambda _seconds: pytest.fail("waited"))

    with pytest.raises(ApiError) as exc_info:
        ApiClient("https://api.example", "token").post(net_path("networks"), json={})

    assert exc_info.value.code == "ServiceBusy"
    assert len(_FakeHttpClient.requests) == 1


def test_api_client_retries_an_idempotent_write_like_a_read(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.ConnectError("reset"),
        httpx.Response(
            503,
            headers={"Retry-After": "1"},
            json={
                "error": {
                    "code": "ServiceBusy",
                    "message": "in progress",
                    "details": {"reason": "idempotency_in_progress"},
                }
            },
        ),
        httpx.Response(201, json={"replayed": True}),
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", sleeps.append)
    client = ApiClient("https://api.example", "token")

    response = client.patch(
        net_path("networks/nw_23456789"),
        json={"name": "corp", "idempotency_key": "k" * 16},
        idempotent=True,
    )

    # The same body (and so the same idempotency key) is sent each time.
    assert response.json() == {"replayed": True}
    assert sleeps == [0.25, 1.0]
    bodies = [request[3].get("json") for request in _FakeHttpClient.requests]
    assert bodies == [{"name": "corp", "idempotency_key": "k" * 16}] * 3
    request_ids = {request[2]["X-Request-Id"] for request in _FakeHttpClient.requests}
    assert len(request_ids) == 1


def test_api_client_put_with_idempotency_key_is_retried(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(429, headers={"Retry-After": "2"}, json={"error": {"code": "RateLimited"}}),
        httpx.Response(200, json={"ok": True}),
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", sleeps.append)

    response = ApiClient("https://api.example", "token").put(
        net_path("networks/nw_23456789/policy"),
        json={"idempotency_key": "k" * 16},
        idempotent=True,
    )

    assert response.json() == {"ok": True}
    assert sleeps == [2.0]


def _outcome_unknown() -> httpx.Response:
    return httpx.Response(500, json={"error": {"code": "OutcomeUnknown", "message": "Unsure."}})


@pytest.mark.parametrize("method", ["post", "put", "patch"])
@pytest.mark.parametrize(
    "path", [net_path("networks/nw_23456789"), ci_path("repositories/cr_7kq2m9xd/runs")]
)
def test_a_change_of_unknown_outcome_is_resent_with_its_key(
    monkeypatch, method: str, path: str
) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        _outcome_unknown(),
        httpx.Response(503, headers={"Retry-After": "2"}, json={"error": {"code": "ServiceBusy"}}),
        httpx.Response(200, json={"replayed": True}),
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", sleeps.append)
    body = {"name": "corp", "idempotency_key": "k" * 16}

    response = getattr(ApiClient("https://api.example", "token"), method)(
        path, json=body, idempotent=True
    )

    assert response.json() == {"replayed": True}
    assert [request[3].get("json") for request in _FakeHttpClient.requests] == [body] * 3
    assert len({request[2]["X-Request-Id"] for request in _FakeHttpClient.requests}) == 1
    assert 0.5 <= sleeps[0] <= 0.6 and sleeps[1] == 2.0


@pytest.mark.parametrize(
    ("code", "body", "idempotent"),
    [
        # A write without a key, also one that rvs repeats after a lost connection.
        ("OutcomeUnknown", {"name": "corp"}, False),
        ("OutcomeUnknown", {"value": "x"}, True),
        # Another 500 says nothing about the change.
        ("InternalServerError", {"idempotency_key": "k" * 16}, True),
    ],
)
def test_other_changes_are_not_resent_after_a_500(
    monkeypatch, code: str, body: dict, idempotent: bool
) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [httpx.Response(500, json={"error": {"code": code}})]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    monkeypatch.setattr("rvs.client.time.sleep", lambda _seconds: None)

    with pytest.raises(ApiError) as failure:
        ApiClient("https://api.example", "token").put(
            ci_path("repositories/cr_7kq2m9xd/secrets/KEY"), json=body, idempotent=idempotent
        )

    assert failure.value.code == code
    assert len(_FakeHttpClient.requests) == 1


def test_retry_after_accepts_seconds_and_http_dates() -> None:
    assert retry_after_seconds({"Retry-After": "7"}) == 7.0
    assert retry_after_seconds({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}) == 0.0
    assert retry_after_seconds({"Retry-After": "soon"}) is None
    assert retry_after_seconds({}) is None


class _PagedClient:
    def __init__(self, pages: list[Any]) -> None:
        self.pages = pages
        self.calls: list[tuple[str, dict | None]] = []

    def get(self, path: str, params: dict | None = None) -> Any:
        self.calls.append((path, params))
        payload = self.pages.pop(0)
        if isinstance(payload, Exception):
            raise payload

        class _Response:
            @staticmethod
            def json() -> Any:
                return payload

        return _Response()


def test_collections_follow_next_cursor_until_null() -> None:
    client = _PagedClient(
        [
            {"items": [{"n": 1}, {"n": 2}], "next_cursor": "c1"},
            {"items": [], "next_cursor": "c2"},
            {"items": [{"n": 3}], "next_cursor": None},
        ]
    )

    items = collection_all(client, "/v0/platform/accounts", {"account_ref": None, "x": "y"})

    assert items == [{"n": 1}, {"n": 2}, {"n": 3}]
    assert client.calls == [
        ("/v0/platform/accounts", {"x": "y", "limit": 100}),
        ("/v0/platform/accounts", {"x": "y", "limit": 100, "cursor": "c1"}),
        ("/v0/platform/accounts", {"x": "y", "limit": 100, "cursor": "c2"}),
    ]


def test_bounded_collection_reads_stop_early_and_keep_the_resume_cursor() -> None:
    client = _PagedClient(
        [
            {"items": [{"n": 1}], "next_cursor": "c1"},
            {"items": [{"n": 2}, {"n": 3}], "next_cursor": "c3"},
        ]
    )

    page = read_collection(client, "/v0/x", max_items=3, cursor="c0")

    assert page.items == [{"n": 1}, {"n": 2}, {"n": 3}]
    assert page.next_cursor == "c3"
    assert client.calls == [
        ("/v0/x", {"limit": 3, "cursor": "c0"}),
        ("/v0/x", {"limit": 2, "cursor": "c1"}),
    ]


@pytest.mark.parametrize(
    "pages",
    [
        [{"items": [], "next_cursor": 5}],
        [{"items": [], "next_cursor": ""}],
        [{"items": [{}, {}], "next_cursor": None}],
        [{"items": [], "next_cursor": "same"}, {"items": [], "next_cursor": "same"}],
        [{"items": [], "next_cursor": cursor} for cursor in ("a", "b", "a")],
        [{"items": [], "next_cursor": "c0"}],
        [[{"n": 1}]],
    ],
)
def test_collections_reject_invalid_pages(pages) -> None:
    with pytest.raises(ValueError):
        read_collection(_PagedClient(pages), "/v0/x", max_items=1, cursor="c0")


def test_collections_stop_reading_an_unending_listing(monkeypatch) -> None:
    monkeypatch.setattr("rvs.api._MAX_COLLECTION_PAGES", 3)
    client = _PagedClient([{"items": [], "next_cursor": f"c{n}"} for n in range(3)])

    with pytest.raises(ValueError, match="did not end"):
        collection_all(client, "/v0/x")


def test_api_errors_read_as_code_and_message() -> None:
    assert str(ApiError(409, {"code": "Conflict", "message": "Name taken"})) == (
        "HTTP 409 Conflict: Name taken"
    )
    assert "without --cursor" in str(
        ApiError(422, {"code": "InvalidCursor", "message": "Invalid cursor"})
    )
    validation = ApiError(
        422,
        {
            "code": "ValidationFailed",
            "message": "Request validation failed",
            "errors": [{"location": ["query", "limit"], "message": "too large", "type": "x"}],
        },
    )
    assert str(validation) == (
        "HTTP 422 ValidationFailed: Request validation failed (query.limit: too large)"
    )
    assert str(ApiError(429, {"code": "RateLimited", "message": "Slow down"}, retry_after=42)) == (
        "HTTP 429 RateLimited: Slow down (retry after 42s)"
    )


def test_a_rejected_cursor_is_surfaced() -> None:
    client = _PagedClient(
        [
            {"items": [{"n": 1}], "next_cursor": "bad"},
            ApiError(422, {"code": "ValidationFailed", "message": "Invalid cursor"}),
        ]
    )

    with pytest.raises(ApiError) as exc_info:
        collection_all(client, "/v0/x")

    assert exc_info.value.status_code == 422


def test_api_client_puts_with_query_parameters(monkeypatch) -> None:
    _FakeHttpClient.requests = []
    _FakeHttpClient.responses = [
        httpx.Response(201, json={"tag": "v1", "digest": "sha256:" + "a" * 64})
    ]
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)

    put = ApiClient("https://api.example", "token").put(
        artifacts_path("repositories/ar_xyzabcde/formats/oci/tags/v1"),
        json={"digest": "sha256:" + "a" * 64},
        params={"path": "images/api"},
    )

    assert _FakeHttpClient.requests[0][0] == "PUT"
    assert _FakeHttpClient.requests[0][3]["params"] == {"path": "images/api"}
    assert put.status_code == 201
