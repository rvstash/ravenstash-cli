"""Discovery of Git hosts and features (``GET /v0/code/meta``)."""

from typing import TYPE_CHECKING

import pytest
from code_support import API_URL, CODE_META
from rvs import config as cfg_mod
from rvs.client import ApiRouteRetiredError
from rvs.code import errors, hostconfig, meta


if TYPE_CHECKING:
    from code_support import CodeEnv


META_URL = f"{API_URL}/v0/code/meta"
DEV_META = {
    "git_hosts": {"internal": "http://localhost:6021", "global": "http://localhost:6022"},
    "ssh": {"port": 2222, "host_key_fingerprints": []},
    "features": ["repositories"],
    "minimum_git_version": "2.30.0",
}


def test_sync_stores_changed_discovery_once(code_env: CodeEnv) -> None:
    code_env.mock.add_response(url=META_URL, json=DEV_META)
    code_env.mock.add_response(url=META_URL, json=DEV_META)

    assert meta.sync_code_meta("default", API_URL) == "changed"
    assert meta.sync_code_meta("default", API_URL) == "unchanged"

    hosts = meta.git_hosts("default")
    assert hosts.internal == "http://localhost:6021"
    assert hosts.global_ == "http://localhost:6022"
    assert hosts.ssh_port == 2222
    request = code_env.requests("GET", "/v0/code/meta")[0]
    assert "Authorization" not in request.headers


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (404, {"error": {"code": "NotFound", "message": "Not found"}}),
        (503, {"error": {"code": "ServiceUnavailable", "message": "down"}}),
        (200, {"git_hosts": {"internal": "http://git.example.test"}, "features": []}),
        (200, ["not", "an", "object"]),
    ],
)
def test_failed_discovery_keeps_what_is_stored(code_env: CodeEnv, status: int, payload) -> None:
    before = cfg_mod.load().profiles["default"].code
    code_env.mock.add_response(url=META_URL, status_code=status, json=payload)

    assert meta.sync_code_meta("default", API_URL) == "failed"
    assert cfg_mod.load().profiles["default"].code == before


def test_transport_failure_is_advisory(code_env: CodeEnv) -> None:
    import httpx2

    code_env.mock.add_exception(httpx2.ConnectError("offline"), url=META_URL)

    assert meta.sync_code_meta("default", API_URL) == "failed"


def test_retired_route_is_reported(code_env: CodeEnv) -> None:
    code_env.mock.add_response(
        url=META_URL, status_code=410, json={"error": {"code": "ApiRouteRetired", "message": "x"}}
    )

    with pytest.raises(ApiRouteRetiredError):
        meta.sync_code_meta("default", API_URL)


def test_unsaved_profile_is_not_created(code_env: CodeEnv) -> None:
    code_env.mock.add_response(url=META_URL, json=DEV_META)

    assert meta.sync_code_meta("missing", API_URL) == "unchanged"
    assert "missing" not in cfg_mod.load().profiles


def test_commands_discover_once_when_nothing_is_stored(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta=None)
    code_env.mock.add_response(url=META_URL, json=DEV_META)

    assert meta.git_hosts().internal == "http://localhost:6021"
    # Stored now: no second request.
    assert meta.git_hosts().internal == "http://localhost:6021"
    assert len(code_env.requests("GET", "/v0/code/meta")) == 1


def test_production_defaults_before_discovery(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta=None)
    code_env.mock.add_response(url=META_URL, status_code=404, json={})

    hosts = meta.git_hosts()
    assert hosts.base_urls() == ["https://git.rvsta.sh", "https://git.ravenstash.com"]
    assert hosts.ssh_port == 22
    # Unknown features never refuse locally; the server answers instead.
    assert meta.has_feature("pulls")
    meta.require_feature("pulls")
    # The failed attempt is not repeated in this process.
    assert meta.git_hosts().internal == "https://git.rvsta.sh"
    assert len(code_env.requests("GET", "/v0/code/meta")) == 1


def test_retired_discovery_route_falls_back_to_defaults(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta=None)
    code_env.mock.add_response(url=META_URL, status_code=410, json={})

    assert meta.code_endpoints() == cfg_mod.DEFAULT_CODE_ENDPOINTS


def test_missing_feature_fails_locally(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    assert meta.has_feature("repositories")
    assert not meta.has_feature("pulls")
    with pytest.raises(errors.CodeError) as raised:
        meta.require_feature("pulls")
    assert raised.value.code == "FeatureNotEnabled"
    assert raised.value.exit_code == 1
    assert raised.value.details == {"feature": "pulls"}


def test_hosts_match_scheme_host_and_port(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta=DEV_META)
    hosts = meta.git_hosts()

    assert hosts.realm_for("http", "localhost", 6021) == "internal"
    assert hosts.realm_for("http", "LOCALHOST", 6022) == "global"
    assert hosts.realm_for("https", "localhost", 6021) is None
    assert hosts.realm_for("http", "localhost", 6023) is None
    assert hosts.realm_for("ssh", "localhost", 6021) is None
    assert hosts.hostnames() == {"localhost"}
    assert hosts.display() == "localhost:6021 and localhost:6022"
    assert meta.minimum_git_version() == "2.30.0"

    production = meta.GitHosts.from_endpoints(cfg_mod.DEFAULT_CODE_ENDPOINTS)
    assert production.realm_for("https", "git.rvsta.sh", 443) == "internal"
    assert production.realm_for("https", "git.ravenstash.com", None) == "global"
    assert production.realm_for("http", "git.rvsta.sh", None) is None
    assert production.realm_for("https", "GIT.RVSTA.SH.", None) == "internal"


def test_hosts_are_named_and_matched_as_the_credential_helper_does() -> None:
    hosts = ("https://git.rvsta.sh", "https://git.ravenstash.com", "http://localhost:6021")

    assert hostconfig.display_hosts(hosts) == (
        "git.rvsta.sh, git.ravenstash.com and localhost:6021"
    )
    assert hostconfig.display_hosts(hosts[:1]) == "git.rvsta.sh"
    assert hostconfig.matching_host("https://GIT.rvsta.sh/", hosts) == hosts[0]
    assert hostconfig.matching_host("localhost:6021", hosts) == hosts[2]
    assert hostconfig.matching_host("localhost", hosts) == hosts[2]
    assert hostconfig.matching_host("localhost:6022", hosts) is None
    assert hostconfig.matching_host("https://git.rvsta.sh/acme", hosts) is None
