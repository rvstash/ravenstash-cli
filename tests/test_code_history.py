"""`rvs code branch`, `commit`, `tag`, and `compare`: branches, history, tags, comparisons."""

import json
from typing import TYPE_CHECKING, Any

import pytest
from code_support import CODE_META, REPO_REF, error, page, validate_output


if TYPE_CHECKING:
    from code_support import CodeEnv


BASE = f"/v0/code/repositories/{REPO_REF}"
SHA = "4f2c9a1e0b7d3c5a6e8f9012345678901234abcd"
PARENT = "1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d"


def git_commit(sha: str = SHA, summary: str = "Fix the build", **overrides: Any) -> dict:
    commit = {
        "author": {"date": "2026-12-18T17:00:00+07:00", "email": "ann@example.test", "name": "Ann"},
        "committer": {
            "date": "2026-12-18T11:00:00+00:00",
            "email": "bob@example.test",
            "name": "Bob",
        },
        "message": f"{summary}\n\nLonger text.\n",
        "parents": [PARENT],
        "sha": sha,
        "short_sha": sha[:7],
        "summary": summary,
        "verification": {
            "format": "ssh",
            "key_fingerprint": "SHA256:abc",
            "original": None,
            "original_sha": None,
            "reason": None,
            "signed_by_ravenstash": False,
            "signer": "ann",
            "state": "verified",
        },
    }
    commit.update(overrides)
    return commit


def changed_file(path: str = "src/app.py", **overrides: Any) -> dict:
    item = {
        "additions": 2,
        "binary": False,
        "blob_sha": "abc",
        "deletions": 1,
        "old_path": None,
        "patch": "@@ -1 +1,2 @@\n-old\n+new\n+more",
        "path": path,
        "status": "modified",
    }
    item.update(overrides)
    return item


def git_branch(name: str = "main", **overrides: Any) -> dict:
    item = {"commit": git_commit(), "default": name == "main", "name": name, "protected": False}
    item.update(overrides)
    return item


def _repository(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")


# ── branch ───────────────────────────────────────────────────────────────────


def test_branch_list_shows_each_tip_and_flags(code_env: CodeEnv, terminal) -> None:
    _repository(code_env)
    code_env.add(
        "GET",
        f"{BASE}/branches",
        params={"limit": 30},
        json=page([git_branch(protected=True), git_branch("feature/x", commit=git_commit())]),
    )

    result = code_env.invoke("branch", "list", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert "Showing 2 branches in acme/widget" in result.stdout
    assert "default, protected" in result.stdout
    assert "feature/x" in result.stdout
    assert "4f2c9a1" in result.stdout


def test_branch_list_json_and_the_protected_filter(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add(
        "GET",
        f"{BASE}/branches",
        params={"limit": 5, "protected": "false"},
        json=page([git_branch("feature/x")]),
    )

    result = code_env.invoke(
        "branch",
        "list",
        "-R",
        "acme/widget",
        "-L",
        "5",
        "--protected=false",
        "--json",
        "name,isDefault,isProtected,commit",
    )

    assert result.exit_code == 0, result.output
    (item,) = validate_output(result.stdout, "branch", array=True, partial=True)
    assert (item["name"], item["isDefault"], item["isProtected"]) == ("feature/x", False, False)
    assert item["commit"]["oid"] == SHA
    assert item["commit"]["signature"]["state"] == "verified"
    assert item["commit"]["parents"] == [{"oid": PARENT}]


def test_branch_list_whole_objects_and_jq(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/branches", params={"limit": 30}, json=page([git_branch()]))
    _repository(code_env)
    code_env.add("GET", f"{BASE}/branches", params={"limit": 30}, json=page([git_branch()]))

    whole = code_env.invoke("branch", "list", "-R", "acme/widget", root_json=True)
    names = code_env.invoke(
        "branch", "list", "-R", "acme/widget", "--json", "name", "--jq", ".[].name"
    )

    validate_output(whole.stdout, "branch", array=True)
    assert names.stdout == "main\n"


def test_branch_list_empty(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/branches", params={"limit": 30}, json=page([]))

    result = code_env.invoke("branch", "list", "-R", "acme/widget")

    assert result.exit_code == 0
    assert "No branches found in acme/widget." in result.stderr


def test_branch_view_defaults_to_the_default_branch(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/branches/main", json=git_branch(protected=True))

    result = code_env.invoke("branch", "view", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert "main (default, protected)" in result.stdout
    assert SHA in result.stdout
    assert "verified (ann)" in result.stdout
    assert "Ann <ann@example.test>" in result.stdout


def test_branch_view_encodes_a_slash(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/branches/feature/x", json=git_branch("feature/x"))

    result = code_env.invoke("branch", "view", "feature/x", "-R", "acme/widget", "--json", "name")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"name": "feature/x"}


def test_branch_view_of_a_missing_branch(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add(
        "GET", f"{BASE}/branches/nope", status=404, json=error("NotFound", "Branch not found")
    )

    result = code_env.invoke("branch", "view", "nope", "-R", "acme/widget")

    assert result.exit_code == 1
    assert "Branch not found" in result.stderr


def test_browsing_needs_the_browse_feature(code_env: CodeEnv) -> None:
    features = [name for name in CODE_META["features"] if name != "browse"]
    code_env.write_profile(code_meta={**CODE_META, "features": features})

    for args in (
        ["branch", "list"],
        ["commit", "list"],
        ["commit", "view", "main"],
        ["tag", "list"],
        ["compare", "main...dev"],
    ):
        result = code_env.invoke(*args, "-R", "acme/widget")
        assert result.exit_code == 1, args
        assert "does not offer Git hosting browse" in result.stderr
    assert code_env.requests() == []


# ── commit ───────────────────────────────────────────────────────────────────


def test_commit_list_with_ref_and_path(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add(
        "GET",
        f"{BASE}/commits",
        params={"limit": 2, "ref": "dev", "path": "src"},
        json=page([git_commit(), git_commit(PARENT, "Start")]),
    )

    result = code_env.invoke(
        "commit", "list", "-R", "acme/widget", "--ref", "dev", "--path", "src", "-L", "2"
    )

    assert result.exit_code == 0, result.output
    assert "4f2c9a1" in result.stdout
    assert "Fix the build" in result.stdout
    assert "Start" in result.stdout
    assert "2026-12-18T11:00:00Z" in result.stdout


def test_commit_list_json(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/commits", params={"limit": 30}, json=page([git_commit()]))

    result = code_env.invoke("commit", "list", "-R", "acme/widget", root_json=True)

    (item,) = validate_output(result.stdout, "commit", array=True)
    assert item["messageHeadline"] == "Fix the build"
    assert item["messageBody"] == "Longer text."
    assert item["authoredDate"] == "2026-12-18T10:00:00Z"
    assert item["committer"]["name"] == "Bob"


def test_commit_list_follows_pages(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add(
        "GET", f"{BASE}/commits", params={"limit": 30}, json=page([git_commit()], next_cursor="c2")
    )
    code_env.add(
        "GET",
        f"{BASE}/commits",
        params={"limit": 29, "cursor": "c2"},
        json=page([git_commit(PARENT, "Start")]),
    )

    result = code_env.invoke("commit", "list", "-R", "acme/widget", "--json", "oid")

    assert [item["oid"] for item in json.loads(result.stdout)] == [SHA, PARENT]


def test_commit_list_empty(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/commits", params={"limit": 30}, json=page([]))

    result = code_env.invoke("commit", "list", "-R", "acme/widget")

    assert "No commits found in acme/widget." in result.stderr


def _detail(**overrides: Any) -> dict:
    detail = {
        **git_commit(),
        "files": [
            changed_file(),
            changed_file("logo.png", binary=True, patch=None, additions=0, deletions=0),
            changed_file("new.py", old_path="old.py", status="renamed", patch=None),
        ],
        "rewritten_as": [{"kind": "squash", "pull_request_number": 7, "sha": PARENT}],
        "rewritten_from": None,
        "truncated": False,
    }
    detail.update(overrides)
    return detail


def test_commit_view_prints_the_commit_and_its_files(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/commits/main", json=_detail())

    result = code_env.invoke("commit", "view", "main", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    text = result.stdout
    assert f"commit {SHA}" in text
    assert "Author: Ann <ann@example.test>" in text
    assert "Signature: verified (ann)" in text
    assert "Rewritten as (squash): 1a2b3c4" in text
    assert "    Fix the build" in text
    assert " src/app.py | +2 -1 (modified)" in text
    assert " logo.png | binary (modified)" in text
    assert " old.py => new.py | +2 -1 (renamed)" in text
    assert "3 files changed, 4 insertions(+), 2 deletions(-)" in text


def test_commit_view_looks_a_name_with_a_slash_up_as_a_branch(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/branches/feature/x", json=git_branch("feature/x"))
    code_env.add("GET", f"{BASE}/commits/{SHA}", json=_detail())
    _repository(code_env)
    code_env.add(
        "GET", f"{BASE}/branches/release/v1", status=404, json=error("NotFound", "No branch")
    )
    _repository(code_env)
    code_env.add("GET", f"{BASE}/branches/odd/x", json=git_branch("odd/x", commit=None))

    found = code_env.invoke("commit", "view", "feature/x", "-R", "acme/widget")
    missing = code_env.invoke("commit", "view", "release/v1", "-R", "acme/widget")
    empty = code_env.invoke("commit", "view", "odd/x", "-R", "acme/widget")

    assert found.exit_code == 0, found.output
    assert f"commit {SHA}" in found.stdout
    assert missing.exit_code == 1
    assert "acme/widget has no branch named release/v1." in missing.stderr
    assert "tag list --json name,commit" in missing.stderr
    assert "Branch odd/x has no commit." in empty.stderr


def test_a_ref_with_an_empty_component_is_a_usage_error(code_env: CodeEnv) -> None:
    _repository(code_env)

    result = code_env.invoke("branch", "view", "a//b", "-R", "acme/widget")

    assert result.exit_code == 2
    assert "'a//b' is not a valid Git ref name." in result.stderr


def test_commit_view_patch_adds_git_headers_and_warns_when_truncated(code_env: CodeEnv) -> None:
    _repository(code_env)
    rewritten = {
        "kind": "rebase",
        "originals": [{"sha": PARENT, "verification": None}],
        "pull_request_number": 7,
        "signed": 0,
    }
    code_env.add(
        "GET",
        f"{BASE}/commits/{SHA[:7]}",
        json=_detail(
            files=[changed_file()],
            truncated=True,
            rewritten_from=rewritten,
            rewritten_as=[],
            parents=[PARENT, SHA],
            verification=None,
        ),
    )

    result = code_env.invoke("commit", "view", SHA[:7], "-R", "acme/widget", "--patch")

    assert result.exit_code == 0, result.output
    assert "Signature: not checked yet" in result.stdout
    assert "Merge: 1a2b3c4 4f2c9a1" in result.stdout
    assert "Rewritten from (rebase): 1a2b3c4" in result.stdout
    assert (
        "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
        "@@ -1 +1,2 @@\n-old\n+new\n+more\n" in result.stdout
    )
    assert "Some changes are left out" in result.stderr


def test_commit_view_json(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/commits/main", json=_detail())

    result = code_env.invoke("commit", "view", "main", "-R", "acme/widget", root_json=True)

    data = validate_output(result.stdout, "commit-view")
    assert data["files"][0] == {
        "additions": 2,
        "changeType": "MODIFIED",
        "deletions": 1,
        "isBinary": False,
        "patch": "@@ -1 +1,2 @@\n-old\n+new\n+more",
        "path": "src/app.py",
        "previousPath": None,
    }
    assert data["rewrittenAs"] == [{"kind": "squash", "oid": PARENT, "pullRequestNumber": 7}]
    assert data["isTruncated"] is False


# ── tag ──────────────────────────────────────────────────────────────────────


def _tag(name: str = "v1.0.0", **overrides: Any) -> dict:
    item = {
        "commit_sha": SHA,
        "date": "2026-12-18T12:00:00+00:00",
        "message": "First release",
        "name": name,
        "protected": False,
        "sha": "9" * 40,
        "verification": None,
    }
    item.update(overrides)
    return item


def test_tag_list(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add(
        "GET",
        f"{BASE}/tags",
        params={"limit": 30},
        json=page([_tag(protected=True), _tag("v0.9.0", message=None, date=None)]),
    )

    result = code_env.invoke("tag", "list", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert [line.split("\t") for line in result.stdout.splitlines()] == [
        ["v1.0.0", SHA[:7], "protected", "2026-12-18T12:00:00Z", "First release"],
        ["v0.9.0", SHA[:7], "", "", ""],
    ]


def test_tag_list_json_and_empty(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/tags", params={"limit": 30}, json=page([_tag()]))
    _repository(code_env)
    code_env.add("GET", f"{BASE}/tags", params={"limit": 30}, json=page([]))

    result = code_env.invoke("tag", "list", "-R", "acme/widget", root_json=True)
    empty = code_env.invoke("tag", "list", "-R", "acme/widget")

    (item,) = validate_output(result.stdout, "tag", array=True)
    assert item["commit"] == {"oid": SHA}
    assert item["oid"] == "9" * 40
    assert "No tags found in acme/widget." in empty.stderr


# ── compare ──────────────────────────────────────────────────────────────────


def _comparison(**overrides: Any) -> dict:
    item = {
        "ahead_by": 2,
        "base_ref": "main",
        "base_sha": PARENT,
        "behind_by": 1,
        "commits": [git_commit(), git_commit(PARENT, "Second")],
        "files": [changed_file()],
        "head_ref": "feature/x",
        "head_sha": SHA,
        "merge_base_sha": PARENT,
        "status": "diverged",
        "total_commits": 2,
        "truncated": False,
    }
    item.update(overrides)
    return item


def test_compare_prints_the_relation_commits_and_files(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/compare/main...feature/x", json=_comparison())

    result = code_env.invoke("compare", "main...feature/x", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    text = result.stdout
    assert "feature/x is 2 commits ahead of and 1 commit behind main (diverged)." in text
    assert "Second" in text
    assert " src/app.py | +2 -1 (modified)" in text


def test_compare_identical_unrelated_and_partial(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add(
        "GET",
        f"{BASE}/compare/a...b",
        json=_comparison(
            status="identical",
            ahead_by=0,
            behind_by=0,
            commits=[],
            files=[],
            merge_base_sha=None,
            base_ref="a",
            head_ref="b",
        ),
    )
    _repository(code_env)
    code_env.add(
        "GET", f"{BASE}/compare/main...dev", json=_comparison(total_commits=300, truncated=True)
    )

    same = code_env.invoke("compare", "a...b", "-R", "acme/widget")
    partial = code_env.invoke("compare", "main...dev", "-R", "acme/widget", "--patch")

    assert "b and a are identical." in same.stdout
    assert "a and b share no history." in same.stdout
    assert "Showing the first 2 of 300 commits" in partial.stdout
    assert "+++ b/src/app.py" in partial.stdout
    assert "Some changes are left out" in partial.stderr


def test_compare_json(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/compare/main...dev", json=_comparison())

    result = code_env.invoke(
        "compare",
        "main...dev",
        "-R",
        "acme/widget",
        "--json",
        "aheadBy,status,commits",
        "-q",
        "[.aheadBy, .status, (.commits | length)] | @tsv",
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == "2\tdiverged\t2\n"


def test_compare_whole_object(code_env: CodeEnv) -> None:
    _repository(code_env)
    code_env.add("GET", f"{BASE}/compare/main...dev", json=_comparison())

    result = code_env.invoke("compare", "main...dev", "-R", "acme/widget", root_json=True)

    data = validate_output(result.stdout, "comparison")
    assert (data["headRef"], data["mergeBaseOid"]) == ("feature/x", PARENT)


@pytest.mark.parametrize("value", ["main", "main..dev", "...dev", "main...", "a...b...c"])
def test_compare_needs_base_three_dots_head(code_env: CodeEnv, value: str) -> None:
    result = code_env.invoke("compare", value, "-R", "acme/widget")

    assert result.exit_code == 2
    assert "for BASE...HEAD" in result.stderr
    assert code_env.requests() == []


def test_signature_text_names_each_state() -> None:
    from rvs.code.gitobjects import signature_text

    assert signature_text(None) == "not checked yet"
    assert signature_text({"state": "verified", "signer": None}) == "verified"
    assert signature_text({"state": "unverified", "reason": "unknown_key"}) == (
        "unverified: unknown_key"
    )
    assert signature_text({"state": "unsigned"}) == "unsigned"
    assert signature_text({"state": "verified", "signer": "ann", "signed_by_ravenstash": True}) == (
        "verified (ann), signed by Ravenstash"
    )


def test_commit_mappings_accept_sparse_objects() -> None:
    from rvs.code.gitobjects import branch, commit_detail

    assert branch({"name": "x", "commit": None})["commit"] is None
    detail = commit_detail({"rewritten_from": "odd", "rewritten_as": ["odd"]})
    assert detail["rewrittenFrom"] is None
    assert detail["rewrittenAs"] == []
    assert detail["author"] == {"date": None, "email": None, "name": None}
