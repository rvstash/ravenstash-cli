"""`rvs code status`: set and list commit statuses."""

import json
from typing import TYPE_CHECKING, Any

import pytest
from code_pr_support import REPO_PATH, code_person, status_entry
from code_support import CODE_META, INTERNAL_HOST, error, validate_output


if TYPE_CHECKING:
    from code_support import CodeEnv


SHA = "c" * 40


def _created(state: str = "success", context: str = "ci/build") -> dict[str, Any]:
    return status_entry(context, state, required=None, creator=code_person("ci", "pr_ci"))


def test_set_posts_the_status(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        f"{REPO_PATH}/commits/{SHA}/statuses",
        status=201,
        match_json={
            "state": "success",
            "context": "ci/build",
            "target_url": "https://ci.example.test/1",
            "description": "Built",
        },
        json=_created(),
    )

    result = code_env.invoke(
        "status",
        "set",
        SHA.upper(),
        "-R",
        "acme/widget",
        "-s",
        "success",
        "-c",
        " ci/build ",
        "-u",
        "https://ci.example.test/1",
        "-d",
        "Built",
    )

    assert result.exit_code == 0, result.output
    assert "Set ci/build to success on ccccccc in acme/widget" in result.stdout


def test_set_json_follows_the_field_set(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "POST", f"{REPO_PATH}/commits/{SHA}/statuses", status=201, json=_created("failure")
    )

    result = code_env.invoke(
        "status",
        "set",
        SHA,
        "-R",
        "acme/widget",
        "--state",
        "failure",
        "--context",
        "ci/build",
        root_json=True,
    )

    data = validate_output(result.stdout, "commit-status")
    assert data["state"] == "FAILURE"
    assert data["isRequired"] is None
    assert data["creator"]["login"] == "ci"


def test_set_resolves_a_ref_in_the_checkout(code_env: CodeEnv) -> None:
    path = code_env.checkout({"origin": f"{INTERNAL_HOST}/acme/widget.git"})
    head = code_env.git("rev-parse", "HEAD", cwd=path)
    code_env.resolve("acme/widget", params={"realm": "internal"})
    code_env.add(
        "POST", f"{REPO_PATH}/commits/{head}/statuses", status=201, json=_created("pending")
    )

    result = code_env.invoke("status", "set", "HEAD", "-s", "pending", "-c", "ci/build")

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            [SHA, "-s", "done", "-c", "x"],
            'Invalid value "done" for --state: use pending, success, failure, or error.',
        ),
        ([SHA, "-s", "success", "-c", " "], "--context cannot be empty"),
        (["abc1234", "-s", "success", "-c", "x"], "is not a full commit ID"),
        (["-s", "success", "-c", "x", "--", "-x"], "is not a full commit ID"),
    ],
)
def test_set_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("status", "set", *args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert not code_env.requests()


def test_set_needs_the_statuses_feature(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    result = code_env.invoke(
        "status", "set", SHA, "-R", "acme/widget", "-s", "success", "-c", "x", root_json=True
    )

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "FeatureNotEnabled"


def test_set_reports_refusals(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        f"{REPO_PATH}/commits/{SHA}/statuses",
        status=422,
        json=error("ValidationFailed", "The commit does not exist."),
    )

    result = code_env.invoke("status", "set", SHA, "-R", "acme/widget", "-s", "error", "-c", "x")

    assert result.exit_code == 1
    assert "The commit does not exist." in result.stderr


def _combined(statuses: list[dict[str, Any]], state: str | None = "failure") -> dict[str, Any]:
    return {"sha": SHA, "state": state, "statuses": statuses, "total_count": len(statuses)}


def test_list_prints_the_combined_state_and_contexts(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        f"{REPO_PATH}/commit-status",
        params={"ref": "main"},
        json=_combined(
            [status_entry(required=True), status_entry("ci/lint", "failure", description=None)]
        ),
    )

    result = code_env.invoke("status", "list", "main", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == "acme/widget ccccccc: failure (2 contexts)"
    assert "CONTEXT" in result.stdout and "TARGET URL" in result.stdout
    assert "yes" in result.stdout and "2026-12-06 11:00 UTC" in result.stdout


def test_list_of_one_context_without_a_state(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        f"{REPO_PATH}/commit-status",
        params={"ref": "v1.0"},
        json=_combined([status_entry()], state=None),
    )

    result = code_env.invoke("status", "list", "v1.0", "-R", "acme/widget")

    assert "acme/widget ccccccc: no state (1 context)" in result.stdout


def test_list_without_statuses(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        f"{REPO_PATH}/commit-status",
        params={"ref": "main"},
        json={"sha": None, "state": None, "statuses": [], "total_count": 0},
    )

    result = code_env.invoke("status", "list", "main", "-R", "acme/widget")

    assert result.exit_code == 0
    assert "No commit statuses on main (main) in acme/widget" in result.stderr


def test_list_json_fields(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        f"{REPO_PATH}/commit-status",
        params={"ref": "main"},
        json=_combined([status_entry(required=True)]),
    )
    picked = code_env.invoke(
        "status", "list", "main", "-R", "acme/widget", "--json", "context,state,isRequired"
    )

    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        f"{REPO_PATH}/commit-status",
        params={"ref": "main"},
        json=_combined([status_entry()]),
    )
    whole = code_env.invoke("status", "list", "main", "-R", "acme/widget", root_json=True)

    assert json.loads(picked.stdout) == [
        {"context": "ci/build", "state": "SUCCESS", "isRequired": True}
    ]
    validate_output(whole.stdout, "commit-status", array=True)


def test_list_expands_head_and_abbreviated_ids_in_a_checkout(code_env: CodeEnv) -> None:
    path = code_env.checkout({"origin": f"{INTERNAL_HOST}/acme/widget.git"})
    head = code_env.git("rev-parse", "HEAD", cwd=path)
    for ref in ("HEAD", head[:8], "main"):
        code_env.resolve("acme/widget", params={"realm": "internal"})
        code_env.add(
            "GET",
            f"{REPO_PATH}/commit-status",
            params={"ref": "main" if ref == "main" else head},
            json=_combined([status_entry()]),
        )
        result = code_env.invoke("status", "list", ref)
        assert result.exit_code == 0, (ref, result.output)


def test_list_passes_unknown_abbreviations_through(code_env: CodeEnv) -> None:
    code_env.checkout({"origin": f"{INTERNAL_HOST}/acme/widget.git"})
    code_env.resolve("acme/widget", params={"realm": "internal"})
    code_env.add(
        "GET",
        f"{REPO_PATH}/commit-status",
        params={"ref": "deadbeef"},
        json=_combined([status_entry()]),
    )

    result = code_env.invoke("status", "list", "deadbeef")

    assert result.exit_code == 0, result.output


def test_list_refuses_an_empty_ref(code_env: CodeEnv) -> None:
    result = code_env.invoke("status", "list", " ")

    assert result.exit_code == 2
    assert "REF cannot be empty" in result.stderr


def test_status_help_lists_both_commands(code_env: CodeEnv) -> None:
    result = code_env.invoke("status", "--help")

    assert result.exit_code == 0
    assert "set" in result.stdout and "list" in result.stdout
