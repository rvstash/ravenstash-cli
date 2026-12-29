"""`rvs code release`: gh's release verbs, uploads through signed grants, and downloads."""

import hashlib
import json
import mimetypes
from typing import TYPE_CHECKING, Any

import pytest
from code_support import (
    REPO_REF,
    WEB_HOST,
    CodeEnv,
    error,
    git_repository,
    needs_git,
    page,
    validate_output,
)
from pytest_httpx2 import IteratorStream
from rvs.code import release as release_mod
from rvs.code import release_files
from rvs.code.cli import flag


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


BASE = f"/v0/code/repositories/{REPO_REF}"
WEB = f"{WEB_HOST}/code/in/acme/widget"
STORAGE = "https://storage.example.test"
UPLOAD_URL = f"{STORAGE}/bucket/object-1?X-Signature=abc"
SIGNED_URL = f"{STORAGE}/bucket/object-2?X-Signature=def"
DATA = b"release bytes\n" * 10


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def asset(
    name: str = "tool.tar.gz", state: str = "ready", data: bytes = DATA, **overrides: Any
) -> dict:
    item = {
        "id": f"as_{name}",
        "name": name,
        "label": None,
        "content_type": "application/gzip",
        "size": len(data),
        "sha256": sha(data),
        "download_count": 3,
        "state": state,
        "browser_download_url": f"{WEB}/releases/download/v1.0/{name}",
        "created_at": "2026-12-16T10:00:00Z",
        "updated_at": "2026-12-16T10:00:00Z",
        "uploader": None,
    }
    item.update(overrides)
    return item


def release(tag: str = "v1.0", assets: list[dict] | None = None, **overrides: Any) -> dict:
    item = {
        "id": "rl_1",
        "tag_name": tag,
        "name": "Version 1",
        "body": "Notes",
        "body_html": "<p>Notes</p>",
        "draft": False,
        "prerelease": False,
        "latest": True,
        "make_latest": "auto",
        "author": {"principal_id": "pr-alice", "handle": "alice", "display_label": "Alice"},
        "created_at": "2026-12-15T10:00:00Z",
        "published_at": "2026-12-15T11:00:00Z",
        "updated_at": "2026-12-15T11:00:00Z",
        "html_url": f"{WEB}/releases/tag/{tag}",
        "target_commitish": "main",
        "tag": {"name": tag, "exists": True, "annotated": False, "sha": "a" * 40},
        "assets": assets or [],
    }
    item.update(overrides)
    return item


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch) -> None:
    monkeypatch.setattr(release_files, "_sleep", lambda seconds: None)


def resolved(env: CodeEnv) -> None:
    env.resolve("acme/widget", repository=git_repository())


def by_tag(env: CodeEnv, item: dict, tag: str = "v1.0") -> None:
    env.add("GET", f"{BASE}/releases/tags/{tag}", json=item)


def reservation(env: CodeEnv, name: str, data: bytes, **match: Any) -> None:
    body = {"name": name, "size": len(data), "sha256": sha(data), **match}
    content_type = mimetypes.guess_type(name)[0]
    if content_type:
        body["content_type"] = content_type
    env.add(
        "POST",
        f"{BASE}/releases/rl_1/assets",
        status=201,
        match_json=body,
        json={
            "asset": asset(name, "uploading", data),
            "upload": {
                "method": "PUT",
                "url": UPLOAD_URL,
                "headers": {"Content-Type": "application/octet-stream", "x-amz-meta-check": "1"},
                "url_expires_at": "2026-12-17T13:00:00Z",
                "upload_expires_at": "2026-12-17T14:00:00Z",
            },
        },
    )


def storage_put(env: CodeEnv, status: int = 200) -> None:
    env.mock.add_response(method="PUT", url=UPLOAD_URL, status_code=status)


def completed(
    env: CodeEnv, name: str, data: bytes, *, status: int = 200, state: str = "ready"
) -> None:
    env.add(
        "POST",
        f"{BASE}/releases/rl_1/assets/as_{name}/complete",
        status=status,
        json=asset(name, state, data),
    )


def assert_storage_request_has_no_credential(env: CodeEnv, method: str, url: str) -> Any:
    requests = [r for r in env.mock.get_requests() if r.method == method and str(r.url) == url]
    assert requests, f"no {method} to storage"
    for request in requests:
        assert "authorization" not in {name.lower() for name in request.headers}
        assert "rvs_test_session" not in str(request.headers)
    return requests[-1]


def write(tmp_path: Path, name: str, data: bytes = DATA) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


# ── create ───────────────────────────────────────────────────────────────────


def test_create_publishes_and_prints_the_url(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/releases",
        status=201,
        match_json={"tag_name": "v1.0", "draft": False, "prerelease": False},
        json=release(),
    )

    result = code_env.invoke("release", "create", "v1.0", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == f"{WEB}/releases/tag/v1.0"


def test_create_with_generated_notes_and_gh_boolean_values(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/releases/generate-notes",
        match_json={"tag_name": "v2", "target_commitish": "dev", "previous_tag_name": "v1"},
        json={"name": "v2: things", "body": "## Changes\n* one"},
    )
    code_env.add(
        "POST",
        f"{BASE}/releases",
        status=201,
        match_json={
            "tag_name": "v2",
            "name": "v2: things",
            "body": "Intro\n\n## Changes\n* one",
            "draft": False,
            "prerelease": True,
            "make_latest": "false",
            "target_commitish": "dev",
        },
        json=release("v2"),
    )

    result = code_env.invoke(
        "release", "new", "v2", "-R", "acme/widget", "-n", "Intro", "--generate-notes",
        "--notes-start-tag", "v1", "-p", "--latest=false", "--target", "dev", root_json=True,
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert validate_output(result.stdout, "release")["tagName"] == "v2"


def test_create_reads_notes_from_a_file_and_marks_latest(code_env: CodeEnv, tmp_path) -> None:
    notes = write(tmp_path, "notes.md", b"From file")
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/releases",
        status=201,
        match_json={
            "tag_name": "v1.0",
            "name": "One",
            "body": "From file",
            "draft": True,
            "prerelease": False,
            "make_latest": "true",
        },
        json=release(draft=True),
    )

    result = code_env.invoke(
        "release", "create", "v1.0", "-R", "acme/widget", "-t", "One", "-F", str(notes), "-d",
        "--latest",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr


def test_create_with_files_uploads_them_before_publishing(code_env: CodeEnv, tmp_path) -> None:
    path = write(tmp_path, "tool.tar.gz")
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/releases",
        status=201,
        match_json={"tag_name": "v1.0", "draft": True, "prerelease": False},
        json=release(draft=True),
    )
    reservation(code_env, "tool.tar.gz", DATA, label="Linux")
    storage_put(code_env)
    completed(code_env, "tool.tar.gz", DATA)
    code_env.add(
        "PATCH",
        f"{BASE}/releases/rl_1",
        match_json={"draft": False},
        json=release(assets=[asset()]),
    )

    result = code_env.invoke("release", "create", "v1.0", f"{path}#Linux", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == f"{WEB}/releases/tag/v1.0"
    put = assert_storage_request_has_no_credential(code_env, "PUT", UPLOAD_URL)
    assert put.headers["x-amz-meta-check"] == "1"
    assert put.headers["content-type"] == "application/octet-stream"
    assert put.headers["content-length"] == str(len(DATA))
    assert put.content == DATA


def test_create_draft_with_files_reads_the_release_again(code_env: CodeEnv, tmp_path) -> None:
    path = write(tmp_path, "a.bin")
    resolved(code_env)
    code_env.add("POST", f"{BASE}/releases", status=201, json=release(draft=True))
    reservation(code_env, "a.bin", DATA)
    storage_put(code_env)
    completed(code_env, "a.bin", DATA)
    code_env.add("GET", f"{BASE}/releases/rl_1", json=release(draft=True, assets=[asset("a.bin")]))

    result = code_env.invoke(
        "release", "create", "v1.0", str(path), "-R", "acme/widget", "-d", root_json=True
    )

    assert result.exit_code == 0, result.stderr
    data = validate_output(result.stdout, "release")
    assert data["isDraft"] is True
    assert data["assets"][0]["digest"] == f"sha256:{sha(DATA)}"


def test_create_keeps_a_draft_when_an_upload_fails(code_env: CodeEnv, tmp_path) -> None:
    path = write(tmp_path, "a.bin")
    resolved(code_env)
    code_env.add("POST", f"{BASE}/releases", status=201, json=release(draft=True))
    reservation(code_env, "a.bin", DATA)
    storage_put(code_env, status=403)
    code_env.add("DELETE", f"{BASE}/releases/rl_1/assets/as_a.bin", status=204)

    result = code_env.invoke(
        "release", "create", "v1.0", str(path), "-R", "acme/widget", root_json=True
    )

    assert result.exit_code == 1
    lines = [json.loads(line) for line in result.stderr.splitlines()]
    assert "was saved as a draft" in lines[-2]["message"]
    assert "--draft=false" in lines[-2]["message"]
    assert lines[-1]["code"] == "UploadFailed"
    assert "HTTP 403" in lines[-1]["message"]
    assert "X-Signature" not in result.stderr


def test_create_in_a_terminal_prompts_for_tag_title_and_notes(
    code_env: CodeEnv, monkeypatch
) -> None:
    resolved(code_env)
    code_env.interactive()
    code_env.add(
        "POST",
        f"{BASE}/releases/generate-notes",
        match_json={"tag_name": "v3"},
        json={"name": "v3", "body": "generated"},
    )
    monkeypatch.setattr(release_mod, "edit_text", lambda initial, **_: initial + " edited")
    code_env.add(
        "POST",
        f"{BASE}/releases",
        status=201,
        match_json={
            "tag_name": "v3",
            "name": "Three",
            "body": "generated edited",
            "draft": False,
            "prerelease": False,
        },
        json=release("v3"),
    )

    result = code_env.invoke("release", "create", "-R", "acme/widget", input="v3\nThree\n2\n")

    assert result.exit_code == 0, result.stderr
    assert "Write using generated notes as template" in result.stderr


@pytest.mark.parametrize(("choice", "body"), [("1", "mine"), ("3", None)])
def test_create_in_a_terminal_with_own_or_blank_notes(
    code_env: CodeEnv, monkeypatch, choice: str, body: str | None
) -> None:
    resolved(code_env)
    code_env.interactive()
    monkeypatch.setattr(release_mod, "edit_text", lambda initial, **_: "mine")
    expected: dict[str, Any] = {"tag_name": "v3", "draft": False, "prerelease": False}
    if body:
        expected["body"] = body
    code_env.add("POST", f"{BASE}/releases", status=201, match_json=expected, json=release("v3"))

    result = code_env.invoke("release", "create", "v3", "-R", "acme/widget", input=f"\n{choice}\n")

    assert result.exit_code == 0, result.stderr


def test_create_in_a_terminal_refuses_a_bad_choice_and_an_empty_tag(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.interactive()
    result = code_env.invoke("release", "create", "v3", "-R", "acme/widget", input="\n7\n")
    assert result.exit_code == 2
    assert "Choose 1, 2, or 3." in result.stderr

    resolved(code_env)
    result = code_env.invoke("release", "create", "-R", "acme/widget", input=" \n")
    assert result.exit_code == 2


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["v1", "--notes-start-tag", "v0"], "--notes-start-tag goes with --generate-notes"),
        (["v1", "-n", "a", "-F", "-"], "either --notes or --notes-file"),
        (["v1", "missing.bin"], "missing.bin is not a file"),
    ],
)
def test_create_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("release", "create", *args)

    assert result.exit_code == 2
    assert message in result.stderr


def test_create_without_a_tag_and_terminal(code_env: CodeEnv) -> None:
    resolved(code_env)

    result = code_env.invoke("release", "create", "-R", "acme/widget")

    assert result.exit_code == 2
    assert "pass the release's tag" in result.stderr


def test_create_passes_a_tag_rule_refusal(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/releases",
        status=409,
        json=error("TagRuleViolation", "A tag rule refuses v1.0", {"refusals": [{"rule": 1}]}),
    )

    result = code_env.invoke("release", "create", "v1.0", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "TagRuleViolation"
    assert envelope["details"]["refusals"] == [{"rule": 1}]


def test_files_with_the_same_name_are_refused(code_env: CodeEnv, tmp_path) -> None:
    first = write(tmp_path, "a.bin")
    (tmp_path / "sub").mkdir()
    second = write(tmp_path / "sub", "a.bin")

    result = code_env.invoke("release", "upload", "v1", str(first), str(second))

    assert result.exit_code == 2
    assert "Several files would be named a.bin" in result.stderr


# ── list ─────────────────────────────────────────────────────────────────────


def test_list_prints_gh_columns(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/releases",
        params={"limit": 30},
        json=page(
            [
                release("v2", name=None, latest=False, draft=True, published_at=None),
                release("v1.5", latest=False, prerelease=True),
                release("v1.0"),
                release("v0.9", latest=False),
            ]
        ),
    )

    result = code_env.invoke("release", "ls", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    rows = result.stdout.splitlines()
    draft = next(row for row in rows if "v2" in row)
    assert "Draft" in draft and "2026-12-15T10:00:00Z" in draft
    assert "Pre-release" in next(row for row in rows if "v1.5" in row)
    assert "Latest" in next(row for row in rows if "v1.0" in row)
    assert not any(
        kind in next(row for row in rows if "v0.9" in row) for kind in ("Draft", "Latest")
    )


def test_list_filters_orders_and_limits(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/releases",
        params={"limit": 100},
        json=page([release("v3", draft=True), release("v2", prerelease=True)], "c1"),
    )
    code_env.add(
        "GET",
        f"{BASE}/releases",
        params={"limit": 100, "cursor": "c1"},
        json=page([release("v1"), release("v0")]),
    )

    result = code_env.invoke(
        "release", "list", "-R", "acme/widget", "--exclude-drafts", "--exclude-pre-releases",
        "-O", "asc", "-L", "1", "--json", "tagName,isLatest",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == [{"tagName": "v0", "isLatest": True}]


def test_list_root_json_and_empty_and_bad_order(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/releases", params={"limit": 30}, json=page([release()]))
    result = code_env.invoke("release", "list", "-R", "acme/widget", root_json=True)
    assert result.exit_code == 0, result.stderr
    validate_output(result.stdout, "release", array=True)

    resolved(code_env)
    code_env.add("GET", f"{BASE}/releases", params={"limit": 30}, json=page([]))
    result = code_env.invoke("release", "list", "-R", "acme/widget")
    assert result.exit_code == 0
    assert "No releases found in acme/widget." in result.stderr

    assert code_env.invoke("release", "list", "-O", "newest").exit_code == 2


# ── view ─────────────────────────────────────────────────────────────────────


def test_view_latest_prints_notes_and_files(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/releases/latest",
        json=release(assets=[asset(), asset("big.iso", "verifying", size=12_000_000)]),
    )

    result = code_env.invoke("release", "view", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    out = result.stdout
    assert out.splitlines()[0] == "Version 1"
    assert "Latest • alice released this" in out
    assert "Notes" in out and "Assets" in out
    assert "tool.tar.gz" in out and "140 B" in out
    assert "verifying" in out and "12 MB" in out
    assert f"View on Ravenstash: {WEB}/releases/tag/v1.0" in out


def test_view_draft_by_tag_with_a_slash(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET",
        f"{BASE}/releases/tags/release/2026",
        json=release("release/2026", draft=True, body="", html_url=None, author=None),
    )

    result = code_env.invoke("release", "view", "release/2026", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    assert "Draft • ghost created this" in result.stdout
    assert "No release notes." in result.stdout


def test_view_json_and_web(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    result = code_env.invoke(
        "release", "view", "v1.0", "-R", "acme/widget", "--json", "tagName,assets,author,url"
    )
    assert result.exit_code == 0, result.stderr
    data = validate_output(result.stdout, "release", partial=True)
    assert data["assets"][0] == {
        "contentType": "application/gzip",
        "createdAt": "2026-12-16T10:00:00Z",
        "digest": f"sha256:{sha(DATA)}",
        "downloadCount": 3,
        "id": "as_tool.tar.gz",
        "label": "",
        "name": "tool.tar.gz",
        "size": len(DATA),
        "state": "READY",
        "updatedAt": "2026-12-16T10:00:00Z",
        "url": f"{WEB}/releases/download/v1.0/tool.tar.gz",
    }
    assert data["author"]["login"] == "alice"

    resolved(code_env)
    by_tag(code_env, release())
    result = code_env.invoke("release", "view", "v1.0", "-R", "acme/widget", "-w")
    assert result.exit_code == 0
    assert result.stdout.strip() == f"{WEB}/releases/tag/v1.0"


def test_view_of_a_missing_release(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "GET", f"{BASE}/releases/tags/v9", status=404, json=error("NotFound", "Release not found")
    )
    result = code_env.invoke("release", "view", "v9", "-R", "acme/widget")
    assert result.exit_code == 1
    assert "Release v9 was not found in acme/widget." in result.stderr

    resolved(code_env)
    code_env.add(
        "GET", f"{BASE}/releases/latest", status=404, json=error("NotFound", "Release not found")
    )
    result = code_env.invoke("release", "view", "-R", "acme/widget")
    assert result.exit_code == 1
    assert "acme/widget has no published release." in result.stderr


def test_an_invalid_tag_is_a_usage_error(code_env: CodeEnv) -> None:
    resolved(code_env)

    result = code_env.invoke("release", "view", "a//b", "-R", "acme/widget")

    assert result.exit_code == 2
    assert '"a//b" is not a valid tag name.' in result.stderr


def test_releases_need_the_server_feature(code_env: CodeEnv) -> None:
    from code_support import CODE_META

    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    result = code_env.invoke("release", "view", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "FeatureNotEnabled"


# ── edit ─────────────────────────────────────────────────────────────────────


def test_edit_publishes_with_draft_false(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release(draft=True))
    code_env.add(
        "PATCH",
        f"{BASE}/releases/rl_1",
        match_json={
            "name": "New",
            "body": "B",
            "draft": False,
            "prerelease": False,
            "make_latest": "true",
            "tag_name": "v1.0.1",
            "target_commitish": "abc",
        },
        json=release(),
    )

    result = code_env.invoke(
        "release", "edit", "v1.0", "-R", "acme/widget", "-t", "New", "-n", "B", "--draft=false",
        "--prerelease=false", "--latest=true", "--tag", "v1.0.1", "--target", "abc",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == f"{WEB}/releases/tag/v1.0"


def test_edit_reports_a_release_changed_meanwhile(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release())
    code_env.add(
        "PATCH",
        f"{BASE}/releases/rl_1",
        status=409,
        json=error("Conflict", "The release changed meanwhile; read it again and retry"),
    )

    result = code_env.invoke(
        "release", "edit", "v1.0", "-R", "acme/widget", "--draft", root_json=True
    )

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "Conflict"
    assert envelope["message"] == "The release changed meanwhile; read it again and retry"
    assert envelope["hint"] == release_mod.CHANGED_HINT


def test_edit_to_a_tag_with_a_release_only_says_so(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release())
    code_env.add(
        "PATCH",
        f"{BASE}/releases/rl_1",
        status=409,
        json=error("NameConflict", "A release for this tag already exists"),
    )

    result = code_env.invoke("release", "edit", "v1.0", "-R", "acme/widget", "--tag", "v2")

    assert result.exit_code == 1
    assert "A release for this tag already exists" in result.stderr
    assert release_mod.CHANGED_HINT not in result.stderr


def test_edit_needs_a_change(code_env: CodeEnv) -> None:
    result = code_env.invoke("release", "edit", "v1")

    assert result.exit_code == 2
    assert "Pass at least one change" in result.stderr


def test_gh_boolean_values_after_a_double_dash_are_left_alone() -> None:
    import typer
    from typer.main import get_command

    group: Any = get_command(release_mod.app)
    command = group.commands["edit"]
    ctx = typer.Context(command)
    command.parse_args(ctx, ["--draft=FALSE", "--", "--draft=true"])
    assert ctx.params["tag"] == "--draft=true"
    assert flag(ctx.params["draft"], "--draft") is False


def test_gh_boolean_values_other_than_true_or_false_are_refused(code_env: CodeEnv) -> None:
    result = code_env.invoke("release", "edit", "v1", "--prerelease=maybe", root_json=True)

    assert result.exit_code == 2
    assert json.loads(result.stderr)["message"] == (
        'Invalid value "maybe" for --prerelease: use true or false.'
    )


def test_a_plain_flag_of_the_same_name_keeps_working() -> None:
    # `release edit --draft` takes =false; `release create --draft` is a plain flag.
    import typer
    from typer.main import get_command

    group: Any = get_command(release_mod.app)
    command = group.commands["create"]
    ctx = typer.Context(command)
    command.parse_args(ctx, ["v1", "--draft"])
    assert ctx.params["draft"] is True


# ── delete ───────────────────────────────────────────────────────────────────


def test_delete_confirms_and_keeps_the_tag(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release())
    refused = code_env.invoke("release", "delete", "v1.0", "-R", "acme/widget")
    assert refused.exit_code == 1

    code_env.interactive()
    resolved(code_env)
    by_tag(code_env, release())
    code_env.add("DELETE", f"{BASE}/releases/rl_1", status=204)
    result = code_env.invoke("release", "delete", "v1.0", "-R", "acme/widget", input="y\n")

    assert result.exit_code == 0, result.stderr
    assert "Delete release v1.0 in acme/widget?" in result.stderr
    assert "Deleted release v1.0" in result.stdout
    assert "The v1.0 tag stays in the Git repository." in result.stderr


@pytest.mark.parametrize(
    ("overrides", "kept"),
    [
        ({"draft": True, "tag": {"name": "v1.0", "exists": False}}, False),
        ({"draft": True, "tag": {"name": "v1.0", "exists": True}}, True),
        ({"draft": True, "tag": None}, False),
        ({"draft": False, "tag": None}, True),
    ],
    ids=["unpublished draft", "draft on an existing tag", "old server draft", "old server"],
)
def test_delete_mentions_the_tag_only_when_it_exists(
    code_env: CodeEnv, overrides: dict[str, Any], kept: bool
) -> None:
    resolved(code_env)
    by_tag(code_env, {**release(), **overrides})
    code_env.add("DELETE", f"{BASE}/releases/rl_1", status=204)

    result = code_env.invoke("release", "delete", "v1.0", "-R", "acme/widget", "--yes")

    assert result.exit_code == 0, result.stderr
    assert ("The v1.0 tag stays in the Git repository." in result.stderr) is kept


def test_delete_with_yes_and_a_conflict(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release())
    code_env.add("DELETE", f"{BASE}/releases/rl_1", status=409, json=error("Conflict", "Changed"))

    result = code_env.invoke("release", "delete", "v1.0", "-R", "acme/widget", "--yes")

    assert result.exit_code == 1
    assert release_mod.CHANGED_HINT in result.stderr


# ── upload ───────────────────────────────────────────────────────────────────


def test_upload_waits_while_a_large_file_is_checked(code_env: CodeEnv, tmp_path) -> None:
    path = write(tmp_path, "big.iso")
    resolved(code_env)
    by_tag(code_env, release())
    reservation(code_env, "big.iso", DATA)
    storage_put(code_env)
    completed(code_env, "big.iso", DATA, status=202, state="verifying")
    code_env.add(
        "GET", f"{BASE}/releases/rl_1/assets/as_big.iso", json=asset("big.iso", "verifying")
    )
    code_env.add("GET", f"{BASE}/releases/rl_1/assets/as_big.iso", json=asset("big.iso", "ready"))

    result = code_env.invoke("release", "upload", "v1.0", str(path), "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    assert "Ravenstash is checking big.iso." in result.stderr
    assert "Uploaded 1 file to release v1.0" in result.stdout
    assert_storage_request_has_no_credential(code_env, "PUT", UPLOAD_URL)


def test_upload_stops_waiting_after_the_timeout(code_env: CodeEnv, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(release_files, "VERIFY_TIMEOUT_SECONDS", 0.0)
    path = write(tmp_path, "big.iso")
    resolved(code_env)
    by_tag(code_env, release())
    reservation(code_env, "big.iso", DATA)
    storage_put(code_env)
    completed(code_env, "big.iso", DATA, status=202, state="verifying")
    code_env.add(
        "GET", f"{BASE}/releases/rl_1/assets/as_big.iso", json=asset("big.iso", "verifying")
    )

    result = code_env.invoke(
        "release", "upload", "v1.0", str(path), "-R", "acme/widget", root_json=True
    )

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)[0]["state"] == "VERIFYING"
    assert "still checking big.iso" in result.stderr


def test_upload_reports_bytes_that_failed_the_check(code_env: CodeEnv, tmp_path) -> None:
    path = write(tmp_path, "big.iso")
    resolved(code_env)
    by_tag(code_env, release())
    reservation(code_env, "big.iso", DATA)
    storage_put(code_env)
    completed(code_env, "big.iso", DATA, status=202, state="verifying")
    code_env.add(
        "GET", f"{BASE}/releases/rl_1/assets/as_big.iso", status=404, json=error("NotFound", "x")
    )

    result = code_env.invoke(
        "release", "upload", "v1.0", str(path), "-R", "acme/widget", root_json=True
    )

    assert result.exit_code == 1
    assert json.loads(result.stderr.splitlines()[-1])["code"] == "AssetChecksumMismatch"


def test_upload_passes_other_errors_while_waiting(code_env: CodeEnv, tmp_path) -> None:
    path = write(tmp_path, "big.iso")
    resolved(code_env)
    by_tag(code_env, release())
    reservation(code_env, "big.iso", DATA)
    storage_put(code_env)
    completed(code_env, "big.iso", DATA, status=202, state="verifying")
    code_env.add(
        "GET",
        f"{BASE}/releases/rl_1/assets/as_big.iso",
        status=403,
        json=error("Forbidden", "Not authorized"),
    )

    result = code_env.invoke(
        "release", "upload", "v1.0", str(path), "-R", "acme/widget", root_json=True
    )

    assert result.exit_code == 1
    assert json.loads(result.stderr.splitlines()[-1])["code"] == "PermissionDenied"


def test_upload_refuses_existing_names_without_clobber(code_env: CodeEnv, tmp_path) -> None:
    path = write(tmp_path, "tool.tar.gz")
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))

    result = code_env.invoke(
        "release", "upload", "v1.0", str(path), "-R", "acme/widget", root_json=True
    )

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "AssetExists"
    assert "--clobber" in envelope["hint"]


def test_upload_clobber_replaces_the_file(code_env: CodeEnv, tmp_path) -> None:
    data = b"new bytes"
    path = write(tmp_path, "tool.tar.gz", data)
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    code_env.add("DELETE", f"{BASE}/releases/rl_1/assets/as_tool.tar.gz", status=204)
    reservation(code_env, "tool.tar.gz", data)
    storage_put(code_env)
    completed(code_env, "tool.tar.gz", data)

    result = code_env.invoke(
        "release", "upload", "v1.0", str(path), "-R", "acme/widget", "--clobber", root_json=True
    )

    assert result.exit_code == 0, result.stderr
    data_out = json.loads(result.stdout)
    validate_output(json.dumps(data_out[0]), "release-asset")


def test_upload_clobber_of_a_file_being_checked(code_env: CodeEnv, tmp_path) -> None:
    path = write(tmp_path, "tool.tar.gz")
    resolved(code_env)
    by_tag(code_env, release(assets=[asset(state="verifying")]))
    code_env.add(
        "DELETE",
        f"{BASE}/releases/rl_1/assets/as_tool.tar.gz",
        status=409,
        json=error("Conflict", "Code is checking this release file; delete it once the check ends"),
    )

    result = code_env.invoke(
        "release", "upload", "v1.0", str(path), "-R", "acme/widget", "--clobber"
    )

    assert result.exit_code == 1
    assert "Code is checking this release file" in result.stderr
    assert release_mod.VERIFYING_HINT in result.stderr


def test_upload_reservation_conflict_and_complete_mismatch(code_env: CodeEnv, tmp_path) -> None:
    path = write(tmp_path, "notes.weird")
    resolved(code_env)
    by_tag(code_env, release())
    code_env.add(
        "POST",
        f"{BASE}/releases/rl_1/assets",
        status=409,
        json=error("NameConflict", "The release already has a file with this name"),
    )
    result = code_env.invoke("release", "upload", "v1.0", str(path), "-R", "acme/widget")
    assert result.exit_code == 1
    assert "--clobber" in result.stderr

    resolved(code_env)
    by_tag(code_env, release())
    code_env.add(
        "POST",
        f"{BASE}/releases/rl_1/assets",
        status=409,
        json=error(
            "LimitReached",
            "A release can have at most 1000 files.",
            {"name": "release_files", "limit": 1000, "used": 1000},
        ),
    )
    result = code_env.invoke("release", "upload", "v1.0", str(path), "-R", "acme/widget")
    assert result.exit_code == 1
    assert "at most 1000 files" in result.stderr
    assert "release delete-asset" in result.stderr and "--clobber" not in result.stderr

    resolved(code_env)
    by_tag(code_env, release())
    reservation(code_env, "notes.weird", DATA)
    storage_put(code_env)
    code_env.add(
        "POST",
        f"{BASE}/releases/rl_1/assets/as_notes.weird/complete",
        status=422,
        json=error("ValidationFailed", "The uploaded content does not match the declared SHA-256"),
    )
    result = code_env.invoke("release", "upload", "v1.0", str(path), "-R", "acme/widget")
    assert result.exit_code == 1
    assert "changed while it was uploaded" in result.stderr


def test_upload_transport_failure_never_prints_the_signed_url(code_env: CodeEnv, tmp_path) -> None:
    import httpx2

    path = write(tmp_path, "a.bin")
    resolved(code_env)
    by_tag(code_env, release())
    reservation(code_env, "a.bin", DATA)
    code_env.mock.add_exception(httpx2.ConnectError(f"cannot reach {UPLOAD_URL}"), url=UPLOAD_URL)
    code_env.add(
        "DELETE", f"{BASE}/releases/rl_1/assets/as_a.bin", status=409, json=error("Conflict", "x")
    )

    result = code_env.invoke("release", "upload", "v1.0", str(path), "-R", "acme/widget")

    assert result.exit_code == 1
    assert "ConnectError while talking to the storage service" in result.stderr
    assert "X-Signature" not in result.stderr


# ── download ─────────────────────────────────────────────────────────────────


def grant(env: CodeEnv, name: str, tag: str = "v1.0", url: str = SIGNED_URL) -> None:
    env.add(
        "POST",
        f"{BASE}/releases/download",
        match_json={"tag_name": tag, "asset_name": name},
        json={"url": url, "expires_at": "2026-12-17T13:00:00Z"},
    )


def test_download_follows_storage_redirects_without_credentials(
    code_env: CodeEnv, tmp_path
) -> None:
    first = f"{STORAGE}/redirect?X-Signature=1"
    resolved(code_env)
    by_tag(code_env, release(assets=[asset(), asset("other.zip", data=b"zip")]))
    grant(code_env, "tool.tar.gz", url=first)
    code_env.mock.add_response(
        method="GET", url=first, status_code=302, headers={"Location": SIGNED_URL}
    )
    code_env.mock.add_response(method="GET", url=SIGNED_URL, content=DATA)
    target = tmp_path / "out"

    result = code_env.invoke(
        "release", "download", "v1.0", "-R", "acme/widget", "-p", "*.tar.gz", "-D", str(target)
    )

    assert result.exit_code == 0, result.stderr
    assert (target / "tool.tar.gz").read_bytes() == DATA
    assert not list(target.glob(".*"))
    assert_storage_request_has_no_credential(code_env, "GET", first)
    assert_storage_request_has_no_credential(code_env, "GET", SIGNED_URL)
    api = code_env.requests("POST", f"{BASE}/releases/download")[0]
    assert api.headers["authorization"] == "Bearer rvs_test_session"


def test_download_latest_needs_a_pattern(code_env: CodeEnv) -> None:
    result = code_env.invoke("release", "download")

    assert result.exit_code == 2
    assert "Pass --pattern" in result.stderr


def test_download_latest_with_a_pattern_into_the_current_directory(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add("GET", f"{BASE}/releases/latest", json=release(assets=[asset("a.zip")]))
    grant(code_env, "a.zip")
    code_env.mock.add_response(method="GET", url=SIGNED_URL, content=DATA)

    result = code_env.invoke(
        "release", "download", "-R", "acme/widget", "-p", "*.zip", root_json=True
    )

    assert result.exit_code == 0, result.stderr
    assert (code_env.work / "a.zip").read_bytes() == DATA
    assert json.loads(result.stdout) == {"files": ["a.zip"]}


def test_download_existing_files_need_clobber_or_skip(code_env: CodeEnv) -> None:
    (code_env.work / "tool.tar.gz").write_bytes(b"old")
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    refused = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", root_json=True)
    assert refused.exit_code == 1
    assert json.loads(refused.stderr)["code"] == "FileExists"

    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    skipped = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", "--skip-existing")
    assert skipped.exit_code == 0
    assert (code_env.work / "tool.tar.gz").read_bytes() == b"old"

    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    grant(code_env, "tool.tar.gz")
    code_env.mock.add_response(method="GET", url=SIGNED_URL, content=DATA)
    replaced = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", "--clobber")
    assert replaced.exit_code == 0, replaced.stderr
    assert "Downloaded tool.tar.gz" in replaced.stdout
    assert (code_env.work / "tool.tar.gz").read_bytes() == DATA


def test_download_to_an_output_file_and_to_stdout(code_env: CodeEnv, tmp_path) -> None:
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    grant(code_env, "tool.tar.gz")
    code_env.mock.add_response(method="GET", url=SIGNED_URL, content=DATA)
    target = tmp_path / "renamed.tgz"
    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", "-O", str(target))
    assert result.exit_code == 0, result.stderr
    assert target.read_bytes() == DATA

    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    grant(code_env, "tool.tar.gz")
    code_env.mock.add_response(method="GET", url=SIGNED_URL, content=DATA)
    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", "-O", "-")
    assert result.exit_code == 0, result.stderr
    assert result.stdout_bytes == DATA


def test_download_refuses_a_wrong_checksum_and_leaves_no_file(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    grant(code_env, "tool.tar.gz")
    code_env.mock.add_response(method="GET", url=SIGNED_URL, content=b"tampered")

    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "ChecksumMismatch"
    assert list(code_env.work.iterdir()) == []


def test_download_storage_failure_does_not_print_the_signed_url(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    grant(code_env, "tool.tar.gz")
    code_env.mock.add_response(method="GET", url=SIGNED_URL, status_code=403)

    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "DownloadFailed"
    assert "HTTP 403" in envelope["message"]
    assert "X-Signature" not in result.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["v1", "--clobber", "--skip-existing"], "either --clobber or --skip-existing"),
        (["v1", "-D", "x", "-O", "y"], "either --dir or --output"),
    ],
)
def test_download_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("release", "download", *args)

    assert result.exit_code == 2
    assert message in result.stderr


def test_download_without_matching_files_and_several_for_one_output(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release(assets=[asset("a.zip", state="uploading")]))
    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget")
    assert result.exit_code == 1
    assert "Release v1.0 has no files." in result.stderr

    resolved(code_env)
    by_tag(code_env, release(assets=[asset("a.zip")]))
    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", "-p", "*.exe")
    assert result.exit_code == 1
    assert "No files match the file pattern." in result.stderr

    resolved(code_env)
    by_tag(code_env, release(assets=[asset("a.zip"), asset("b.zip")]))
    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", "-O", "x")
    assert result.exit_code == 2
    assert "2 files match" in result.stderr


@pytest.mark.parametrize("name", ["../evil", "..", "a\\b"])
def test_download_refuses_file_names_that_leave_the_directory(code_env: CodeEnv, name: str) -> None:
    resolved(code_env)
    by_tag(code_env, release(assets=[asset(name)]))

    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "InvalidResponse"


def link(path: Path, target: str) -> None:
    path.symlink_to(target, target_is_directory=True)


@needs_git
@pytest.mark.parametrize("directory", ["hooks", "dist", "dist/new", ".git/hooks"])
def test_download_into_no_git_folder_and_through_no_link_of_a_checkout(
    code_env: CodeEnv, tmp_path: Path, directory: str
) -> None:
    root = code_env.checkout()
    (tmp_path / "outside").mkdir()
    link(root / "dist", str(tmp_path / "outside"))
    link(root / "hooks", ".git/hooks")
    resolved(code_env)
    by_tag(code_env, release(assets=[asset("pre-commit")]))

    result = code_env.invoke(
        "release", "download", "v1.0", "-R", "acme/widget", "-D", directory, root_json=True
    )

    assert result.exit_code == 1, result.output
    assert json.loads(result.stderr)["code"] == "UnsafeFolder"
    assert not (root / ".git" / "hooks" / "pre-commit").exists()
    assert list((tmp_path / "outside").iterdir()) == []


def test_download_follows_no_link_in_place_of_its_partial_file(
    code_env: CodeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = tmp_path / "mine"
    mine.write_text("mine")
    monkeypatch.setattr(release_files.secrets, "token_hex", lambda _size: "0")
    (code_env.work / ".rvs-download-0").symlink_to(mine)
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    grant(code_env, "tool.tar.gz")

    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", root_json=True)

    assert json.loads(result.stderr)["code"] == "DownloadFailed"
    assert mine.read_text() == "mine"
    assert not (code_env.work / "tool.tar.gz").exists()


def test_two_downloads_of_one_file_at_once_are_both_complete(code_env: CodeEnv) -> None:
    file = code_env.work / "tool.tar.gz"
    sizes = []

    def save() -> None:
        release_files.save(
            SIGNED_URL, file, api_url="https://api.example.test", label="tool", expected=len(DATA)
        )
        sizes.append(file.stat().st_size)

    def first() -> Iterator[bytes]:
        yield DATA[:1]
        # The second one starts and ends while the first is under way.
        save()
        yield DATA[1:]

    code_env.mock.add_response(method="GET", url=SIGNED_URL, stream=IteratorStream(first()))
    code_env.mock.add_response(method="GET", url=SIGNED_URL, content=DATA)

    save()

    assert sizes == [len(DATA)] * 2
    assert file.read_bytes() == DATA
    assert list(code_env.work.iterdir()) == [file]


def test_download_stops_after_the_size_of_the_file(code_env: CodeEnv) -> None:
    def endless() -> Iterator[bytes]:
        yield b"x" * release_files.CHUNK_SIZE
        raise AssertionError("the download went on")

    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    grant(code_env, "tool.tar.gz")
    code_env.mock.add_response(method="GET", url=SIGNED_URL, stream=IteratorStream(endless()))

    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", root_json=True)

    assert json.loads(result.stderr)["code"] == "ChecksumMismatch"
    assert list(code_env.work.iterdir()) == []


PLAIN_URL = "http://localhost:9000/object?X-Signature=ghi"


def test_download_takes_no_storage_address_without_https(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    grant(code_env, "tool.tar.gz", url=PLAIN_URL)

    result = code_env.invoke("release", "download", "v1.0", "-R", "acme/widget", root_json=True)

    message = json.loads(result.stderr)["message"]
    assert message.endswith("failed: the address of the storage service is not https.")
    assert list(code_env.work.iterdir()) == []


def test_storage_beside_an_api_without_https_needs_none(code_env: CodeEnv, tmp_path: Path) -> None:
    code_env.mock.add_response(method="GET", url=PLAIN_URL, content=DATA)

    release_files.save(PLAIN_URL, tmp_path / "file", api_url="http://localhost:8080", label="file")

    assert (tmp_path / "file").read_bytes() == DATA


# ── delete-asset ─────────────────────────────────────────────────────────────


def test_delete_asset_confirms(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    assert (
        code_env.invoke(
            "release", "delete-asset", "v1.0", "tool.tar.gz", "-R", "acme/widget"
        ).exit_code
        == 1
    )

    code_env.interactive()
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    code_env.add("DELETE", f"{BASE}/releases/rl_1/assets/as_tool.tar.gz", status=204)
    result = code_env.invoke(
        "release", "delete-asset", "v1.0", "tool.tar.gz", "-R", "acme/widget", input="y\n"
    )

    assert result.exit_code == 0, result.stderr
    assert "Delete tool.tar.gz in release v1.0 in acme/widget?" in result.stderr
    assert "Deleted tool.tar.gz from release v1.0" in result.stdout


def test_delete_asset_of_a_file_being_checked_and_a_missing_file(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_tag(code_env, release(assets=[asset()]))
    code_env.add(
        "DELETE",
        f"{BASE}/releases/rl_1/assets/as_tool.tar.gz",
        status=409,
        json=error("AssetVerifying", "Code is checking this release file"),
    )
    result = code_env.invoke(
        "release", "delete-asset", "v1.0", "tool.tar.gz", "-R", "acme/widget", "-y", root_json=True
    )
    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "AssetVerifying"
    assert envelope["hint"] == release_mod.VERIFYING_HINT

    resolved(code_env)
    by_tag(code_env, release())
    result = code_env.invoke("release", "delete-asset", "v1.0", "x.zip", "-R", "acme/widget", "-y")
    assert result.exit_code == 1
    assert "Release v1.0 has no file named x.zip." in result.stderr
