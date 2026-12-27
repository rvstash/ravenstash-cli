"""`rvs art audit`: targets, the audit request, rendering, and exit codes."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx2 as httpx
import pytest
from rvs import config as cfg_mod
from rvs import output
from rvs.artifacts.audit import service
from rvs.artifacts.audit.model import Package
from rvs.cli import app
from rvs.client import ApiClient, ApiError
from typer.testing import CliRunner


if TYPE_CHECKING:
    from pathlib import Path


runner = CliRunner()

_ACCOUNT = {"ref": "ac_23456789", "handle": "test-account", "type": "organization"}
_NPM_SELECTION = """
[profiles.default.accounts.ac_23456789.selected_targets.npm]
target_type = "repository"
stable_selector = "in/ar_xyzabcde"
display_selector = "repo:test-account/web"
format = "npm"
namespace_realm = "internal"
namespace_ref = "in_abcdefgh"
namespace_name_cache = "test-account"
repository_ref = "ar_xyzabcde"
repository_name_cache = "web"
account_ref = "ac_23456789"
"""
_PYPI_MIRROR_SELECTION = """
[profiles.default.accounts.ac_23456789.selected_targets.pypi]
target_type = "official_cache"
account_ref = "ac_23456789"
stable_selector = "mirror:rc_23456789"
display_selector = "mirror:pypiorg"
format = "pypi"
remote_cache_ref = "rc_23456789"
remote_name_cache = "pypiorg"
"""
_BASE_CONFIG = """
schema_version = 1
default_profile = "default"

[profiles.default]
api_url = "https://api.ravenstash.com"
account_ref = "ac_23456789"
active_account_ref = "ac_23456789"

[profiles.default.accounts.ac_23456789]
account_type = "organization"
organization_role = "owner"
"""


class _Response:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


Finder = Callable[[str, dict[str, Any]], dict[str, Any]]


def _package_result(fmt: str, entry: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    if overrides.get("source") == "not_served":
        # As Artifacts answers: a version the target does not serve is not checked.
        overrides = {"check_status": "not_checked", **overrides}
    return {
        "name": entry["name"],
        "version": entry["version"],
        "normalized_name": entry["name"],
        "direct": entry["direct"],
        "source": "official",
        "check_status": "complete",
        "check_reason": None,
        "decision": "informational" if fmt == "pypi" else "flagged",
        "findings": [],
        **overrides,
    }


def _finding(severity: str = "high", **overrides: Any) -> dict[str, Any]:
    return {
        "kind": "advisory",
        "id": "GHSA-aaaa-bbbb-cccc",
        "aliases": ["CVE-2026-0001"],
        "summary": "Bad thing",
        "severity": severity,
        "kev": False,
        "epss": 0.1,
        "fixed_versions": ["9.9.9"],
        "component": None,
        "allowed": False,
        "url": "https://osv.dev/vulnerability/GHSA-aaaa-bbbb-cccc",
        **overrides,
    }


class _FakeClient:
    def __init__(
        self,
        finder: Finder | None = None,
        *,
        lane_error: dict[str, dict[str, str]] | None = None,
        lane_extra: dict[str, Any] | None = None,
        post_error: ApiError | None = None,
        gets: dict[str, Any] | None = None,
    ) -> None:
        self.finder = finder or (lambda fmt, entry: _package_result(fmt, entry))
        self.lane_error = lane_error or {}
        self.lane_extra = lane_extra or {}
        self.post_error = post_error
        self.gets = gets or {}
        self.posts: list[dict[str, Any]] = []
        self.get_calls: list[tuple[str, Any]] = []

    def get(self, path: str, params: dict[str, Any] | None = None) -> _Response:
        self.get_calls.append((path, params))
        payload = self.gets.get(path)
        if isinstance(payload, list):
            payload = {"items": payload, "next_cursor": None}
        return _Response(payload)

    def post(self, path: str, json: Any = None, **kwargs: Any) -> _Response:
        assert path == "/v0/artifacts/audits"
        self.posts.append(json)
        if self.post_error is not None:
            raise self.post_error
        results = []
        for lane in json["lanes"]:
            fmt = lane["format"]
            if fmt in self.lane_error:
                results.append({"status": "error", "format": fmt, "error": self.lane_error[fmt]})
                continue
            kind = "repository" if "repository" in lane else "mirror"
            results.append(
                {
                    "status": "ok",
                    "result": {
                        "format": fmt,
                        "target": {
                            "kind": kind,
                            "ref": lane.get("repository") or lane.get("remote_repository"),
                            "display": "x",
                        },
                        "advisory_revision": "rev-42",
                        "advisories_synced_at": datetime.now(UTC).isoformat(),
                        "package_analysis": True,
                        "upsell": None,
                        "packages": [self.finder(fmt, entry) for entry in lane["packages"]],
                        **self.lane_extra,
                    },
                }
            )
        return _Response({"results": results})


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    output.set_json(False)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.delenv("RVS_TOKEN", raising=False)
    monkeypatch.delenv("RVS_WORKLOAD", raising=False)
    monkeypatch.delenv("RVS_ACCOUNT_REF", raising=False)
    monkeypatch.delenv("RVS_PROFILE", raising=False)
    config_dir = tmp_path / ".rvs"
    config_dir.mkdir()
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_dir / "config.toml")
    monkeypatch.setattr(cfg_mod, "PROFILE_ENV_FILE", config_dir / "profiles.env")
    _configure(tmp_path, _NPM_SELECTION + _PYPI_MIRROR_SELECTION)
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    (root / "package.json").write_text(
        json.dumps({"dependencies": {"lodash": "^4"}, "devDependencies": {"jest": "^29"}}),
        encoding="utf-8",
    )
    (root / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"dependencies": {"lodash": "^4"}, "devDependencies": {"jest": "^29"}},
                    "node_modules/lodash": {"version": "4.17.20"},
                    "node_modules/jest": {"version": "29.0.0", "dev": True},
                    "node_modules/gitdep": {"version": "1.0.0", "resolved": "git+https://x/y.git"},
                },
            }
        ),
        encoding="utf-8",
    )
    (root / "requirements.txt").write_text("Django==5.1.2\nrequests>=2\n", encoding="utf-8")
    yield root
    output.set_json(False)


def _configure(tmp_path: Path, selections: str) -> None:
    (tmp_path / ".rvs" / "config.toml").write_text(_BASE_CONFIG + selections, encoding="utf-8")


def _use(monkeypatch, client: _FakeClient) -> _FakeClient:
    monkeypatch.setattr(ApiClient, "from_profile", staticmethod(lambda profile=None: client))
    return client


def _invoke(*args: str):
    try:
        return runner.invoke(app, list(args))
    finally:
        output.set_json(False)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _lodash_high(fmt: str, entry: dict[str, Any]) -> dict[str, Any]:
    if entry["name"] == "lodash":
        return _package_result(fmt, entry, findings=[_finding("high", kev=True)])
    return _package_result(fmt, entry)


def test_each_format_uses_its_own_selected_target(project, monkeypatch):
    client = _use(monkeypatch, _FakeClient(_lodash_high))

    result = _invoke("art", "audit")

    assert result.exit_code == 1, result.output
    (body,) = client.posts
    assert body["lanes"] == [
        {
            "format": "npm",
            "repository": "in/ar_xyzabcde",
            "packages": [
                {"name": "jest", "version": "29.0.0", "direct": True},
                {"name": "lodash", "version": "4.17.20", "direct": True},
            ],
        },
        {
            "format": "pypi",
            "remote_repository": "rc_23456789",
            "account": "ac_23456789",
            "packages": [{"name": "django", "version": "5.1.2", "direct": True}],
        },
    ]
    stderr = _flat(result.stderr)
    assert "npm: " in stderr and "package-lock.json -> repo:test-account/web (2 packages)" in stderr
    assert "-> mirror:pypiorg (1 package)" in stderr
    stdout = _flat(result.stdout)
    assert "GHSA-aaaa-bbbb-cccc (CVE-2026-0001) KEV" in stdout
    assert "9.9.9" in stdout and "flagged" in stdout
    assert "1 package not from a registry, not sent: gitdep (Git)" in stdout
    assert "1 requirement without a pinned version, not audited: requests >=2" in stdout
    assert "pypi · mirror:pypiorg (informational)" in stdout
    assert "Results from a mirror are informational" in stdout
    assert "Advisory data: revision rev-42" in stdout


def test_a_format_without_selection_fails_with_exit_2_over_findings(project, monkeypatch, tmp_path):
    _configure(tmp_path, _NPM_SELECTION)
    repositories = [
        {
            "ref": "ar_zzzzzzzz",
            "name": "py",
            "namespace": {"ref": "in_abcdefgh", "name": "test-account", "realm": "internal"},
            "account": _ACCOUNT,
            "formats": [{"format": "pypi"}],
        }
    ]
    client = _use(
        monkeypatch, _FakeClient(_lodash_high, gets={"/v0/artifacts/repositories": repositories})
    )

    result = _invoke("art", "audit")

    assert result.exit_code == 2, result.output
    assert [lane["format"] for lane in client.posts[0]["lanes"]] == ["npm"]
    text = _flat(result.output)
    assert "No pypi repository or mirror is selected" in text
    assert "rvs art select NAMESPACE/REPOSITORY --format pypi" in text
    assert "Repositories with the pypi format: repo:test-account/py." in text
    assert client.get_calls[0][1]["format"] == "pypi"


def test_target_option_applies_to_every_format(project, monkeypatch):
    repository = {
        "ref": "ar_qqqqqqqq",
        "name": "all",
        "namespace": {"ref": "in_abcdefgh", "name": "test-account", "realm": "internal"},
        "account": _ACCOUNT,
        "formats": [{"format": "npm"}, {"format": "pypi"}],
    }
    client = _use(monkeypatch, _FakeClient(gets={"/v0/artifacts/repositories/resolve": repository}))

    result = _invoke("art", "audit", "--target", "test-account/all", "--fail-on", "none")

    assert result.exit_code == 0, result.output
    assert [lane["repository"] for lane in client.posts[0]["lanes"]] == ["in/ar_qqqqqqqq"] * 2
    assert "no known findings" in result.stdout


def test_target_option_without_the_format_and_mirror_targets(project, monkeypatch):
    repository = {
        "ref": "ar_qqqqqqqq",
        "name": "js",
        "namespace": {"ref": "in_abcdefgh", "name": "test-account", "realm": "internal"},
        "account": _ACCOUNT,
        "formats": [{"format": "npm"}],
    }
    _use(monkeypatch, _FakeClient(gets={"/v0/artifacts/repositories/resolve": repository}))
    result = _invoke("art", "audit", "--target", "test-account/js")
    assert result.exit_code == 2
    assert "'repo:test-account/js' has no pypi format." in _flat(result.output)

    mirror = {
        "ref": "rc_npmnpmnp",
        "source_type": "official",
        "official_source_ref": "npmjs",
        "format": "npm",
        "account": _ACCOUNT,
    }
    client = _use(monkeypatch, _FakeClient(gets={"/v0/artifacts/remote-caches": [mirror]}))
    result = _invoke("art", "audit", "--target", "mirror:npmjs", "--format", "npm")
    assert result.exit_code == 0, result.output
    assert client.posts[0]["lanes"][0]["remote_repository"] == "rc_npmnpmnp"
    assert client.posts[0]["lanes"][0]["account"] == "ac_23456789"


def test_a_mirror_target_applies_to_its_own_format_only(project, monkeypatch):
    mirror = {
        "ref": "rc_npmnpmnp",
        "source_type": "official",
        "official_source_ref": "npmjs",
        "format": "npm",
        "account": _ACCOUNT,
    }

    class ByFormat(_FakeClient):
        def get(self, path: str, params: dict[str, Any] | None = None) -> _Response:
            self.get_calls.append((path, params))
            remotes = [mirror] if (params or {}).get("format") == "npm" else []
            return _Response({"items": remotes, "next_cursor": None})

    client = _use(monkeypatch, ByFormat())
    result = _invoke("art", "audit", "--target", "mirror:npmjs", "--fail-on", "none")
    assert result.exit_code == 0, result.output
    lanes = {lane["format"]: lane for lane in client.posts[0]["lanes"]}
    assert lanes["npm"]["remote_repository"] == "rc_npmnpmnp"
    # PyPI keeps its own selection.
    assert lanes["pypi"]["remote_repository"] == "rc_23456789"

    client = _use(monkeypatch, ByFormat())
    result = _invoke("art", "audit", "--target", "mirror:nothere")
    assert result.exit_code == 2
    assert "is not a mirror of this account for npm or pypi" in _flat(result.output)
    assert client.posts == []


@pytest.mark.parametrize("target", ["repo:only-one-part", "mirror:"])
def test_a_malformed_target_exits_2(project, monkeypatch, target):
    _use(monkeypatch, _FakeClient())
    result = _invoke("art", "audit", "--target", target)
    assert result.exit_code == 2, result.output


def test_dev_optional_packages_need_both_omits(project, monkeypatch):
    (project / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"dependencies": {"lodash": "^4"}},
                    "node_modules/lodash": {"version": "4.17.20"},
                    "node_modules/both": {"version": "1.0.0", "devOptional": True},
                },
            }
        ),
        encoding="utf-8",
    )
    sent = []
    for omit in (["dev"], ["optional"], ["dev,optional"]):
        client = _use(monkeypatch, _FakeClient())
        args = [arg for item in omit for arg in ("--omit", item)]
        result = _invoke("art", "audit", "--format", "npm", *args)
        assert result.exit_code == 0, result.output
        sent.append([item["name"] for item in client.posts[0]["lanes"][0]["packages"]])
    assert sent == [["both", "lodash"], ["both", "lodash"], ["lodash"]]


def test_omit_dev_leaves_out_development_dependencies(project, monkeypatch):
    client = _use(monkeypatch, _FakeClient())
    result = _invoke("art", "audit", "--format", "npm", "--omit", "dev")
    assert result.exit_code == 0, result.output
    assert [item["name"] for item in client.posts[0]["lanes"][0]["packages"]] == ["lodash"]
    assert "1 package omitted with --omit." in _flat(result.stdout)


def test_most_packages_not_served_warns_about_the_target(project, monkeypatch):
    def not_served(fmt, entry):
        return _package_result(fmt, entry, source="not_served", decision="none")

    _use(monkeypatch, _FakeClient(not_served))
    result = _invoke("art", "audit", "--format", "npm")
    assert result.exit_code == 0
    assert "2 of 2 npm packages are not served by repo:test-account/web" in _flat(result.stderr)
    assert "2 packages not served by repo:test-account/web, so not checked" in _flat(result.stdout)


@pytest.mark.parametrize(
    ("findings", "decision", "fail_on", "expected"),
    [
        ([_finding("medium")], "flagged", None, 1),
        ([_finding("medium")], "flagged", "high", 0),
        ([_finding("medium")], "flagged", "moderate", 1),
        ([_finding("unknown")], "flagged", "moderate", 1),
        ([_finding("unknown")], "flagged", "high", 0),
        ([_finding("low")], "flagged", "low", 1),
        ([_finding("critical")], "flagged", "critical", 1),
        ([_finding("critical", allowed=True)], "flagged", None, 0),
        ([_finding("medium")], "allowed", None, 1),
        ([_finding("low")], "allowed", "moderate", 0),
        ([_finding("low", allowed=True)], "allowed", None, 0),
        ([_finding("critical")], "flagged", "blocked", 0),
        ([_finding("low")], "blocked", "blocked", 1),
        ([_finding("critical")], "blocked", "none", 0),
        ([_finding("high")], "informational", "high", 1),
    ],
)
def test_exit_codes_follow_fail_on(project, monkeypatch, findings, decision, fail_on, expected):
    def finder(fmt, entry):
        if entry["name"] == "lodash":
            return _package_result(fmt, entry, findings=findings, decision=decision)
        return _package_result(fmt, entry)

    _use(monkeypatch, _FakeClient(finder))
    args = ["art", "audit", "--format", "npm"]
    if fail_on:
        args += ["--fail-on", fail_on]
    result = _invoke(*args)
    assert result.exit_code == expected, result.output


def test_an_allowed_decision_does_not_mark_its_findings_allowed(project, monkeypatch):
    def finder(fmt, entry):
        if entry["name"] == "lodash":
            return _package_result(
                fmt,
                entry,
                decision="allowed",
                findings=[_finding("medium"), _finding("low", id="GHSA-2", allowed=True)],
            )
        return _package_result(fmt, entry)

    _use(monkeypatch, _FakeClient(finder))
    result = _invoke("--json", "art", "audit", "--format", "npm")
    assert result.exit_code == 1
    summary = json.loads(result.stdout)["values"]["results"][0]["summary"]
    assert summary["findings_by_severity"] == {"moderate": 1}
    assert summary["allowed_findings"] == 1


def test_allowed_findings_are_marked(project, monkeypatch):
    def finder(fmt, entry):
        return _package_result(fmt, entry, findings=[_finding("critical", allowed=True)])

    _use(monkeypatch, _FakeClient(finder))
    result = _invoke("art", "audit", "--format", "npm")
    assert result.exit_code == 0
    assert "allowed" in result.stdout
    assert "2 findings allowed by the repository." in _flat(result.stdout)


def test_lane_error_exits_2_and_other_lanes_still_report(project, monkeypatch):
    client = _use(
        monkeypatch,
        _FakeClient(
            _lodash_high,
            lane_error={"pypi": {"code": "RemoteCacheNotFound", "message": "Mirror not found."}},
        ),
    )
    result = _invoke("art", "audit")
    assert result.exit_code == 2
    assert len(client.posts) == 1
    assert "pypi: Mirror not found. (RemoteCacheNotFound)" in _flat(result.output)
    assert "GHSA-aaaa-bbbb-cccc" in result.stdout


def test_request_errors_exit_2(project, monkeypatch):
    _use(monkeypatch, _FakeClient(post_error=ApiError(404, "Not Found")))
    result = _invoke("art", "audit")
    assert result.exit_code == 2
    assert "does not offer dependency audits yet" in result.output

    refusal = ApiError(422, {"code": "ValidationFailed", "message": "Too many packages in lane 0."})
    _use(monkeypatch, _FakeClient(post_error=refusal))
    result = _invoke("art", "audit", "--format", "npm")
    assert result.exit_code == 2
    assert "Too many packages in lane 0." in _flat(result.output)


def test_upsell_is_printed_once_per_account_and_unchecked_packages_counted(project, monkeypatch):
    def finder(fmt, entry):
        if entry["name"] == "lodash":
            return _package_result(
                fmt,
                entry,
                source="private",
                check_status="not_checked",
                check_reason="plan_required",
                decision="informational",
            )
        if entry["name"] == "jest":
            return _package_result(fmt, entry, source="custom", check_status="checking")
        return _package_result(fmt, entry, check_status="invalid_version", decision="none")

    upsell = {
        "message": "Package analysis is not included in this account's plan.",
        "billing_url": "https://billing.example.test/plans",
    }
    _use(monkeypatch, _FakeClient(finder, lane_extra={"upsell": upsell, "package_analysis": False}))
    result = _invoke("art", "audit")
    assert result.exit_code == 0, result.output
    assert result.stderr.count("Package analysis is not included") == 1
    assert "https://billing.example.test/plans" in result.stderr
    stdout = _flat(result.stdout)
    assert (
        "2 packages not checked: jest@29.0.0 (checking), lodash@4.17.20 (plan required)" in stdout
    )
    assert (
        "1 package comes from custom sources; public advisories are not applied to them." in stdout
    )
    assert "with a version Ravenstash cannot read" in stdout


def test_stale_advisory_data_warns(project, monkeypatch):
    stale = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
    _use(monkeypatch, _FakeClient(lane_extra={"advisories_synced_at": stale}))
    result = _invoke("art", "audit", "--format", "npm")
    assert result.exit_code == 0
    assert "more than 24 hours ago" in result.stderr


def test_json_returns_one_result_per_format(project, monkeypatch):
    _use(monkeypatch, _FakeClient(_lodash_high))
    result = _invoke("--json", "art", "audit")
    assert result.exit_code == 1
    document = json.loads(result.stdout)
    values = document["values"]
    assert values["exit_code"] == 1
    npm_result, pypi_result = values["results"]
    assert npm_result["format"] == "npm" and npm_result["status"] == "ok"
    assert npm_result["target"] == {
        "kind": "repository",
        "ref": "in/ar_xyzabcde",
        "display": "repo:test-account/web",
    }
    assert npm_result["advisory_revision"] == "rev-42"
    jest = next(item for item in npm_result["packages"] if item["name"] == "jest")
    assert jest["dev"] is True
    assert npm_result["summary"]["findings_by_severity"] == {"high": 1}
    assert npm_result["not_from_registry"] == [{"name": "gitdep", "reason": "Git"}]
    assert pypi_result["informational"] is True
    assert pypi_result["not_pinned"] == [{"name": "requests", "requirement": ">=2"}]


def test_nothing_to_audit_names_lockfiles_in_subfolders(tmp_path, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "yarn.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(ApiClient, "from_profile", staticmethod(lambda profile=None: pytest.fail()))
    result = _invoke("art", "audit")
    assert result.exit_code == 2
    text = _flat(result.output)
    assert "Nothing to audit" in text and "yarn.lock" in text and "--recursive" in text


def test_sbom_counts_other_types_without_failing(project, monkeypatch, tmp_path):
    bom = tmp_path / "bom.json"
    bom.write_text(
        json.dumps(
            {
                "bomFormat": "CycloneDX",
                "components": [
                    {"purl": "pkg:npm/lodash@4.17.21"},
                    {"purl": "pkg:maven/org.example/lib@1.0"},
                    {"purl": "pkg:maven/org.example/other@1.0"},
                ],
            }
        ),
        encoding="utf-8",
    )
    client = _use(monkeypatch, _FakeClient())
    result = _invoke("art", "audit", "--sbom", str(bom))
    assert result.exit_code == 0, result.output
    assert [lane["format"] for lane in client.posts[0]["lanes"]] == ["npm"]
    assert "Not audited: maven 2" in _flat(result.stdout)


def test_sbom_components_of_a_format_left_out_are_counted(project, monkeypatch, tmp_path):
    bom = tmp_path / "bom.json"
    bom.write_text(
        json.dumps(
            {
                "bomFormat": "CycloneDX",
                "components": [
                    {"purl": "pkg:npm/lodash@4.17.21"},
                    {"purl": "pkg:pypi/django@5.1.2"},
                ],
            }
        ),
        encoding="utf-8",
    )
    client = _use(monkeypatch, _FakeClient())
    result = _invoke("art", "audit", "--sbom", str(bom), "--format", "pypi")
    assert result.exit_code == 0, result.output
    assert [lane["format"] for lane in client.posts[0]["lanes"]] == ["pypi"]
    assert "Not audited: npm 1" in _flat(result.stdout)


def test_an_sbom_without_npm_or_pypi_components_exits_2(project, monkeypatch, tmp_path):
    bom = tmp_path / "bom.json"
    bom.write_text(
        json.dumps({"bomFormat": "CycloneDX", "components": [{"purl": "pkg:maven/o/l@1"}]}),
        encoding="utf-8",
    )
    client = _use(monkeypatch, _FakeClient())
    result = _invoke("art", "audit", "--sbom", str(bom))
    assert result.exit_code == 2
    assert "has no npm, pypi, or composer components (it has: maven 1)" in _flat(result.output)
    assert client.posts == []


def test_an_unknown_file_exits_2_without_echoing_it(project, monkeypatch):
    (project / ".npmrc").write_text("//r.example/:_authToken=secret-value\n", encoding="utf-8")
    _use(monkeypatch, _FakeClient())
    result = _invoke("art", "audit", "--lockfile", ".npmrc")
    assert result.exit_code == 2
    assert "Cannot tell what" in _flat(result.output)
    assert "secret-value" not in result.output


@pytest.mark.parametrize(
    "args",
    [
        ["--format", "maven"],
        ["--omit", "peer"],
        ["--fail-on", "severe"],
        ["--sbom", "bom.json", "--lockfile", "package-lock.json"],
    ],
)
def test_invalid_options_exit_2_before_any_request(project, monkeypatch, args):
    monkeypatch.setattr(ApiClient, "from_profile", staticmethod(lambda profile=None: pytest.fail()))
    result = _invoke("art", "audit", *args)
    assert result.exit_code == 2


def test_unreadable_sbom_exits_2(project, monkeypatch, tmp_path):
    (tmp_path / "bad.json").write_text("{}", encoding="utf-8")
    result = _invoke("art", "audit", "--sbom", str(tmp_path / "bad.json"))
    assert result.exit_code == 2
    assert "not a CycloneDX" in result.output


# ── request splitting ──


def _target() -> service.LaneTarget:
    return service.LaneTarget("repository", "in/ar_xyzabcde", "repo:a/b", "ac_23456789")


def test_large_lanes_are_split_by_count_and_merged():
    client = _FakeClient()
    packages = [Package(f"p{index}", "1.0.0") for index in range(5001)]
    outcomes = service.run_audits(client, [("npm", _target(), packages)])  # type: ignore[arg-type]
    assert [len(lane["packages"]) for body in client.posts for lane in body["lanes"]] == [5000, 1]
    result = outcomes["npm"].result
    assert result is not None and len(result["packages"]) == 5001


def test_requests_stay_under_the_body_limit_and_four_lanes():
    client = _FakeClient()
    long = "x" * 200
    npm_packages = [Package(f"{long}{index}", "1.0.0") for index in range(4500)]
    pypi_packages = [Package(f"py{index}", "1.0.0") for index in range(10)]
    outcomes = service.run_audits(
        client,
        [("npm", _target(), npm_packages), ("pypi", _target(), pypi_packages)],  # type: ignore[list-item]
    )
    for body in client.posts:
        assert len(json.dumps(body, separators=(",", ":")).encode()) < 1024 * 1024
        assert len(body["lanes"]) <= service.MAX_LANES_PER_REQUEST
    assert len(client.posts) > 1
    assert sum(len(lane["packages"]) for body in client.posts for lane in body["lanes"]) == 4510
    assert len(outcomes["npm"].result["packages"]) == 4500  # type: ignore[index]
    assert len(outcomes["pypi"].result["packages"]) == 10  # type: ignore[index]


def test_merge_keeps_the_oldest_sync_time_and_first_upsell():
    outcome = service.LaneOutcome()
    service._merge(outcome, {"advisories_synced_at": "2026-12-15T10:00:00+00:00", "packages": [{}]})
    service._merge(
        outcome,
        {
            "advisories_synced_at": "2026-12-14T10:00:00+00:00",
            "upsell": {"message": "m"},
            "packages": [{}],
        },
    )
    assert outcome.result is not None
    assert outcome.result["advisories_synced_at"].startswith("2026-12-14")
    assert outcome.result["upsell"] == {"message": "m"}
    assert len(outcome.result["packages"]) == 2


def test_unreadable_responses_are_errors():
    class Broken(_FakeClient):
        def post(self, path, json=None, **kwargs):
            self.posts.append(json)
            return _Response({"results": [{"status": "weird"}]})

    outcomes = service.run_audits(Broken(), [("npm", _target(), [Package("a", "1.0.0")])])  # type: ignore[list-item]
    assert outcomes["npm"].errors == ["The audit failed."]

    class Short(_FakeClient):
        def post(self, path, json=None, **kwargs):
            return _Response({"results": []})

    outcomes = service.run_audits(Short(), [("npm", _target(), [Package("a", "1.0.0")])])  # type: ignore[list-item]
    assert "unreadable audit response" in outcomes["npm"].errors[0]


def test_busy_lanes_are_sent_again(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(service.time, "sleep", sleeps.append)
    busy = {"status": "error", "format": "npm", "error": {"code": "RateLimited", "message": "busy"}}

    class Busy(_FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.answers = [
                {
                    "results": [
                        {"status": "ok", "result": {"format": "pypi", "packages": [{}]}},
                        busy,
                    ]
                },
                {"results": [busy]},
                {"results": [{"status": "ok", "result": {"format": "npm", "packages": [{}]}}]},
            ]

        def post(self, path, json=None, **kwargs):
            self.posts.append(json)
            return _Response(self.answers.pop(0))

    client = Busy()
    outcomes = service.run_audits(
        client,
        [("pypi", _target(), [Package("b", "1.0")]), ("npm", _target(), [Package("a", "1.0.0")])],  # type: ignore[list-item]
    )
    assert sleeps == [1.0, 3.0]
    assert [len(body["lanes"]) for body in client.posts] == [2, 1, 1]
    assert outcomes["npm"].errors == [] and outcomes["pypi"].errors == []
    assert outcomes["npm"].result is not None


def test_a_lane_still_busy_after_the_retries_is_an_error(monkeypatch):
    monkeypatch.setattr(service.time, "sleep", lambda _seconds: None)
    busy = {"status": "error", "format": "npm", "error": {"code": "RateLimited", "message": "busy"}}

    class Busy(_FakeClient):
        def post(self, path, json=None, **kwargs):
            self.posts.append(json)
            return _Response({"results": [busy]})

    client = Busy()
    outcomes = service.run_audits(client, [("npm", _target(), [Package("a", "1.0.0")])])  # type: ignore[list-item]
    assert len(client.posts) == 3
    assert outcomes["npm"].errors == ["busy (RateLimited)"]


@pytest.mark.parametrize(
    "error",
    [
        ApiError(503, "unavailable", retry_after=2.0),
        ApiError(429, "slow down"),
        httpx.ConnectError("refused"),
    ],
)
def test_temporary_request_failures_are_sent_again(monkeypatch, error):
    sleeps: list[float] = []
    monkeypatch.setattr(service.time, "sleep", sleeps.append)

    class Flaky(_FakeClient):
        def post(self, path, json=None, **kwargs):
            if not self.posts:
                self.posts.append(json)
                raise error
            return super().post(path, json, **kwargs)

    client = Flaky()
    outcomes = service.run_audits(client, [("npm", _target(), [Package("a", "1.0.0")])])  # type: ignore[list-item]
    assert outcomes["npm"].errors == [] and outcomes["npm"].result is not None
    assert len(client.posts) == 2
    assert sleeps == [2.0 if isinstance(error, ApiError) and error.retry_after else 1.0]


def test_a_refused_request_is_not_sent_again(monkeypatch):
    monkeypatch.setattr(service.time, "sleep", lambda _seconds: pytest.fail("waited"))
    client = _FakeClient(post_error=ApiError(403, "no access"))
    outcomes = service.run_audits(client, [("npm", _target(), [Package("a", "1.0.0")])])  # type: ignore[list-item]
    assert len(client.posts) == 1 and outcomes["npm"].errors


def test_merge_keeps_the_lowest_advisory_revision():
    outcome = service.LaneOutcome()
    service._merge(outcome, {"advisory_revision": 9, "packages": []})
    service._merge(outcome, {"advisory_revision": 8, "packages": []})
    service._merge(outcome, {"advisory_revision": 10, "packages": []})
    assert outcome.result is not None and outcome.result["advisory_revision"] == 8


def test_flags_follow_the_name_as_sent_when_the_server_lowercases_it():
    from rvs.artifacts.audit.report import FormatReport

    report = FormatReport(
        format="npm",
        packages=[Package("JSONStream", "1.3.5", dev=True)],
        result={
            "packages": [
                {"name": "JSONStream", "normalized_name": "jsonstream", "version": "1.3.5"}
            ]
        },
    )
    assert report.package_results()[0]["dev"] is True


def test_not_served_packages_are_not_also_counted_as_not_checked():
    from rvs.artifacts.audit.report import FormatReport, summarize

    entry = {"name": "a", "version": "1.0.0", "direct": True}
    report = FormatReport(
        format="npm",
        packages=[Package("a", "1.0.0")],
        result={"packages": [_package_result("npm", entry, source="not_served")]},
    )
    summary = summarize(report)
    assert summary["not_served"] == 1 and summary["not_checked"] == 0


def test_a_decision_without_listed_findings_names_the_policy(project, monkeypatch):
    def blocked(fmt, entry):
        if entry["name"] == "lodash":
            return _package_result(fmt, entry, decision="blocked")
        return _package_result(fmt, entry, decision="none")

    _use(monkeypatch, _FakeClient(blocked))
    result = _invoke("art", "audit", "--format", "npm", "--fail-on", "blocked")
    assert result.exit_code == 1, result.output
    assert "blocked by the repository's security policy" in _flat(result.stdout)


def test_content_findings_name_the_package_files() -> None:
    from rvs.artifacts.audit.report import _finding_advisory

    finding = {"kind": "content", "id": "malware_signature", "aliases": []}
    assert _finding_advisory(finding) == "malware_signature in the package's own files"
