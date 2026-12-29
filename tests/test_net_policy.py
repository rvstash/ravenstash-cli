"""`rvs net policy get|test|apply`: a network's access policy."""

import json

import pytest
from net_support import NETWORK_REF, error, network, page


NETWORKS = "/v0/net/networks"
POLICY = f"{NETWORKS}/{NETWORK_REF}/policy"
TEXT = '{\n  // Engineers reach the CI runners.\n  "grants": []\n}\n'


def _policy(version: int = 3, **overrides) -> dict:
    item = {
        "network_ref": NETWORK_REF,
        "version": version,
        "text": TEXT,
        "sha256": "ab" * 32,
        "compiled_sha256": "cd" * 32,
        "author": {"type": "user", "principal_id": "u-1", "handle": "ada", "display_label": "Ada"},
        "message": "Lock down CI",
        "rollback_of": None,
        "created_at": "2026-12-03T10:00:00Z",
        "teams": [],
        "problems": [],
    }
    item.update(overrides)
    return item


def _check(valid: bool = True, **overrides) -> dict:
    item = {
        "valid": valid,
        "errors": [],
        "error_count": 0,
        "failed_tests": [],
        "failed_test_count": 0,
        "tests_run": 2,
        "tests_not_run": 0,
        "warnings": [],
        "team_groups": [],
        "compiled_sha256": "cd" * 32 if valid else None,
    }
    item.update(overrides)
    return item


def _preview(**overrides) -> dict:
    item = _check(
        base_version=3,
        changes=[
            {
                "src": {"ref": "nd_abcdefgh2345", "name": "laptop"},
                "dst": {"ref": "nd_bcdefghi2345", "name": "ci"},
                "gained": ["tcp:22"],
                "lost": [],
            },
            {
                "src": {"ref": "nd_bcdefghi2345", "name": "ci"},
                "dst": {"ref": "nd_abcdefgh2345", "name": "laptop"},
                "gained": [],
                "lost": ["*"],
            },
        ],
        pairs_gained=1,
        pairs_lost=1,
        truncated=False,
    )
    item.update(overrides)
    return item


def _file(tmp_path, text: str = TEXT):
    path = tmp_path / "policy.hujson"
    path.write_text(text, encoding="utf-8")
    return str(path)


# ── get ──────────────────────────────────────────────────────────────────────


def test_get_prints_only_the_text_on_stdout(net_env) -> None:
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    net_env.add("GET", POLICY, json=_policy())

    result = net_env.invoke("policy", "get")

    assert result.exit_code == 0, result.output
    assert result.stdout == TEXT
    assert "Policy version 3 by ada: Lock down CI" in result.stderr


def test_get_a_version_into_a_file(net_env, tmp_path) -> None:
    net_env.add("GET", f"{POLICY}/versions/2", json=_policy(2, message=None))
    target = tmp_path / "out.hujson"

    result = net_env.invoke(
        "policy", "get", "--network", NETWORK_REF, "--version", "2", "-o", str(target)
    )

    assert result.exit_code == 0, result.output
    assert target.read_text(encoding="utf-8") == TEXT
    assert result.stdout == ""
    assert f"Wrote it to {target}" in result.stderr


def test_get_into_a_file_with_json_writes_the_file_too(net_env, tmp_path) -> None:
    net_env.add("GET", POLICY, json=_policy())
    target = tmp_path / "out.hujson"

    result = net_env.invoke("policy", "get", "--network", NETWORK_REF, "-o", str(target), "--json")

    assert result.exit_code == 0, result.output
    assert target.read_text(encoding="utf-8") == TEXT
    assert json.loads(result.stdout)["version"] == 3


def test_get_a_version_no_longer_kept_says_why(net_env) -> None:
    net_env.add("GET", f"{POLICY}/versions/2", status=404, json=error("NotFound", "Not found."))

    result = net_env.invoke(
        "policy", "get", "--network", NETWORK_REF, "--version", "2", root_json=True
    )

    assert result.exit_code == 1
    reported = json.loads(result.stderr.strip().splitlines()[-1])
    assert reported["code"] == "NotFound"
    assert reported["message"] == "No policy version 2 in this network."
    assert "newest policy versions" in reported["hint"]


def test_get_the_version_in_force_keeps_the_server_refusal(net_env) -> None:
    net_env.add("GET", POLICY, status=404, json=error("NotFound", "Not found."))

    result = net_env.invoke("policy", "get", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    reported = json.loads(result.stderr.strip().splitlines()[-1])
    assert reported["code"] == "NotFound"
    assert "policy version" not in reported["message"]


def test_get_json_prints_the_server_object(net_env) -> None:
    net_env.add("GET", POLICY, json=_policy())

    result = net_env.invoke("policy", "get", "--network", NETWORK_REF, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == _policy()


def test_get_by_someone_not_an_admin_is_refused(net_env) -> None:
    net_env.add(
        "GET", POLICY, status=403, json=error("AdminRequired", "Only a Network Admin can do this.")
    )

    result = net_env.invoke("policy", "get", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr.strip().splitlines()[-1])["code"] == "AdminRequired"


# ── test ─────────────────────────────────────────────────────────────────────


def test_test_sends_the_file_and_saves_nothing(net_env, tmp_path) -> None:
    net_env.add("POST", f"{POLICY}/validate", json=_check(warnings=["user:zed names nobody"]))

    result = net_env.invoke("policy", "test", _file(tmp_path), "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert net_env.request_json("POST", f"{POLICY}/validate") == {"text": TEXT}
    assert "valid; 2 test(s) passed" in result.stdout
    assert "user:zed names nobody" in result.stderr
    assert not net_env.requests("PUT")


def test_test_reads_standard_input(net_env) -> None:
    net_env.add("POST", f"{POLICY}/validate", json=_check())

    result = net_env.invoke("policy", "test", "-", "--network", NETWORK_REF, input=TEXT)

    assert result.exit_code == 0, result.output
    assert net_env.request_json("POST", f"{POLICY}/validate") == {"text": TEXT}


def test_test_names_errors_and_failed_tests(net_env, tmp_path) -> None:
    net_env.add(
        "POST",
        f"{POLICY}/validate",
        json=_check(
            False,
            errors=[{"message": 'unknown group "group:x"', "line": 3, "column": 12}],
            error_count=1,
            failed_tests=[
                {
                    "kind": "acl",
                    "index": 0,
                    "src": "user:bob",
                    "dst": "tag:ci:22",
                    "user": "",
                    "want": "accept",
                    "got": "deny",
                    "line": 7,
                    "column": 5,
                }
            ],
            failed_test_count=1,
        ),
    )

    result = net_env.invoke("policy", "test", _file(tmp_path), "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert 'line 3, column 12: unknown group "group:x"' in result.stderr
    assert (
        "line 7, column 5: test 1: user:bob -> tag:ci:22: expected accept, got deny"
        in result.stderr
    )
    assert "1 error(s), 1 failed test(s)" in result.stderr


def test_test_json_prints_the_result_and_the_error(net_env, tmp_path) -> None:
    net_env.add("POST", f"{POLICY}/validate", json=_check(False, error_count=1))

    result = net_env.invoke("policy", "test", _file(tmp_path), "--network", NETWORK_REF, "--json")

    assert result.exit_code == 1
    assert json.loads(result.stdout)["valid"] is False
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert envelope["code"] == "PolicyInvalid"


def test_an_empty_file_is_a_usage_error(net_env, tmp_path) -> None:
    result = net_env.invoke("policy", "test", _file(tmp_path, "  \n"), "--network", NETWORK_REF)

    assert result.exit_code == 2
    assert not net_env.requests()


# ── apply ────────────────────────────────────────────────────────────────────


def test_apply_previews_asks_and_saves_from_the_previewed_version(net_env, tmp_path) -> None:
    net_env.add("POST", f"{POLICY}/preview", json=_preview())
    net_env.add("PUT", POLICY, json=_policy(4))

    result = net_env.invoke(
        "policy", "apply", _file(tmp_path), "--network", NETWORK_REF, "-m", "Lock down CI", "--yes"
    )

    assert result.exit_code == 0, result.output
    assert net_env.write_json("PUT", POLICY) == {
        "text": TEXT,
        "expected_version": 3,
        "message": "Lock down CI",
    }
    assert "1 device pair(s) gain access, 1 lose access" in result.stderr
    assert "+ laptop (nd_abcdefgh2345) -> ci (nd_bcdefghi2345): tcp:22" in result.stderr
    assert "- ci (nd_bcdefghi2345) -> laptop (nd_abcdefgh2345): *" in result.stderr
    assert f"Saved policy version 4 of {NETWORK_REF}" in result.stdout


def test_apply_without_a_terminal_needs_yes(net_env, tmp_path) -> None:
    net_env.add("POST", f"{POLICY}/preview", json=_preview())

    result = net_env.invoke("policy", "apply", _file(tmp_path), "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert "--yes" in result.stderr
    assert not net_env.requests("PUT")


def test_apply_dry_run_saves_nothing(net_env, tmp_path) -> None:
    net_env.add("POST", f"{POLICY}/preview", json=_preview())

    result = net_env.invoke(
        "policy", "apply", _file(tmp_path), "--network", NETWORK_REF, "--dry-run", "--json"
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["pairs_lost"] == 1
    assert not net_env.requests("PUT")


@pytest.mark.parametrize(
    ("fields", "said"),
    # An earlier server does not send the field.
    [({"incomplete": True}, True), ({}, False)],
    ids=["incomplete", "no-field"],
)
def test_a_preview_of_a_part_of_the_devices_says_so(net_env, tmp_path, fields, said) -> None:
    preview = _preview(changes=[], pairs_gained=0, pairs_lost=0, **fields)
    net_env.add("POST", f"{POLICY}/preview", json=preview)

    result = net_env.invoke(
        "policy", "apply", _file(tmp_path), "--network", NETWORK_REF, "--dry-run"
    )

    assert result.exit_code == 0, result.output
    assert ("Only a part of the devices was compared" in result.stderr) is said


def test_apply_stops_on_an_invalid_policy(net_env, tmp_path) -> None:
    net_env.add(
        "POST",
        f"{POLICY}/preview",
        json=_preview(
            valid=False, errors=[{"message": "bad", "line": 1, "column": 1}], error_count=1
        ),
    )

    result = net_env.invoke("policy", "apply", _file(tmp_path), "--network", NETWORK_REF, "--yes")

    assert result.exit_code == 1
    assert "line 1, column 1: bad" in result.stderr
    assert result.stderr.count("is not valid") == 1
    assert not net_env.requests("PUT")


def test_apply_reports_a_version_saved_meanwhile(net_env, tmp_path) -> None:
    net_env.add("POST", f"{POLICY}/preview", json=_preview())
    net_env.add(
        "PUT",
        POLICY,
        status=409,
        json=error("RevisionConflict", "This changed since you read it.", {"current_version": 4}),
    )

    result = net_env.invoke(
        "policy", "apply", _file(tmp_path), "--network", NETWORK_REF, "--yes", root_json=True
    )

    assert result.exit_code == 1
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert envelope["code"] == "RevisionConflict"
    assert "another policy version" in envelope["hint"]


def test_apply_of_the_policy_in_force_changes_nothing(net_env, tmp_path) -> None:
    net_env.add(
        "POST", f"{POLICY}/preview", json=_preview(changes=[], pairs_gained=0, pairs_lost=0)
    )
    net_env.add("PUT", POLICY, json=_policy(3))

    result = net_env.invoke("policy", "apply", _file(tmp_path), "--network", NETWORK_REF, "--yes")

    assert result.exit_code == 0, result.output
    assert "no device pair gains or loses access" in result.stderr
    assert "unchanged; version 3 stays in force" in result.stderr
