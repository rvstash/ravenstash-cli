"""`rvs code repo download`: source archives from Code's signed addresses."""

import json
from typing import TYPE_CHECKING, Any

import pytest
from code_support import CODE_META, REPO_REF, error, git_repository, needs_git, validate_output


if TYPE_CHECKING:
    from pathlib import Path

    from code_support import CodeEnv


BASE = f"/v0/code/repositories/{REPO_REF}"
SIGNED_URL = "https://storage.example.test/archive?X-Signature=secret"
SHA = "c0ffee" + "0" * 34
DATA = b"\x1f\x8b archive bytes"


def link(fmt: str = "tar.gz", ref: str = "main", **overrides: Any) -> dict[str, Any]:
    extension = "zip" if fmt == "zip" else "tar.gz"
    return {
        "commit_sha": SHA,
        "expires_at": "2026-12-19T12:01:00Z",
        "filename": f"widget-{ref.replace('/', '-')}.{extension}",
        "format": fmt,
        "ref": ref,
        "url": SIGNED_URL,
        **overrides,
    }


def answer(env: CodeEnv, route: str = "tarball/main", **link_fields: Any) -> None:
    env.resolve("acme/widget")
    env.add("GET", f"{BASE}/{route}", json=link(**link_fields))


def storage(env: CodeEnv, status: int = 200) -> None:
    env.mock.add_response(method="GET", url=SIGNED_URL, status_code=status, content=DATA)


def storage_requests(env: CodeEnv) -> list[Any]:
    return [r for r in env.mock.get_requests() if str(r.url) == SIGNED_URL]


def test_download_saves_the_default_branch_as_tar_gz(code_env: CodeEnv, tmp_path: Path) -> None:
    answer(code_env)
    storage(code_env)

    result = code_env.invoke("repo", "download", "acme/widget", "-D", str(tmp_path / "out"))

    assert result.exit_code == 0, result.output
    assert (tmp_path / "out" / "widget-main.tar.gz").read_bytes() == DATA
    assert not list((tmp_path / "out").glob(".*"))
    assert "Downloaded" in result.stderr + result.stdout
    assert "main at c0ffee000000" in result.stderr + result.stdout
    assert "X-Signature" not in result.output
    (request,) = storage_requests(code_env)
    assert "authorization" not in {name.lower() for name in request.headers}
    api = code_env.requests("GET", f"{BASE}/tarball/main")[0]
    assert api.headers["authorization"] == "Bearer rvs_test_session"


def test_download_a_zip_of_a_ref_with_a_slash(code_env: CodeEnv, tmp_path: Path) -> None:
    answer(code_env, "zipball/release/1.0", fmt="zip", ref="release/1.0")
    storage(code_env)
    target = tmp_path / "src.zip"

    result = code_env.invoke(
        "repo", "download", "acme/widget", "-A", "zip", "-r", "release/1.0", "-O", str(target)
    )

    assert result.exit_code == 0, result.output
    assert target.read_bytes() == DATA


def test_download_to_standard_output(code_env: CodeEnv) -> None:
    answer(code_env)
    storage(code_env)

    result = code_env.invoke("repo", "download", "acme/widget", "-O", "-")

    assert result.exit_code == 0, result.stderr
    assert result.stdout_bytes == DATA


@needs_git
@pytest.mark.parametrize("option", [("-D", "hooks"), ("-O", "hooks/pre-commit")])
def test_download_leads_through_no_link_of_a_checkout(
    code_env: CodeEnv, option: tuple[str, str]
) -> None:
    root = code_env.checkout()
    (root / "hooks").symlink_to(".git/hooks", target_is_directory=True)
    answer(code_env, filename="pre-commit")

    result = code_env.invoke("repo", "download", "acme/widget", *option, root_json=True)

    assert result.exit_code == 1, result.output
    assert json.loads(result.stderr)["code"] == "UnsafeFolder"
    assert not (root / ".git" / "hooks" / "pre-commit").exists()


def test_json_fields_print_the_link_without_downloading(code_env: CodeEnv) -> None:
    answer(code_env)
    answer(code_env)

    with_url = code_env.invoke("repo", "download", "acme/widget", "--json", "url,filename")
    without = code_env.invoke("repo", "download", "acme/widget", "--json", "filename,commit,format")
    every = code_env.invoke("repo", "download", "acme/widget", "--json")

    assert with_url.exit_code == 0, with_url.output
    assert json.loads(with_url.stdout) == {"filename": "widget-main.tar.gz", "url": SIGNED_URL}
    assert json.loads(without.stdout) == {
        "commit": {"oid": SHA},
        "filename": "widget-main.tar.gz",
        "format": "tar.gz",
    }
    assert every.exit_code == 2
    assert "url" in every.stderr
    assert storage_requests(code_env) == []


def test_json_fields_match_the_schema(code_env: CodeEnv) -> None:
    answer(code_env)
    fields = "commit,expiresAt,filename,format,ref,url"

    result = code_env.invoke("repo", "download", "acme/widget", "--json", fields)

    assert result.exit_code == 0, result.output
    validate_output(result.stdout, "archive-link")


def test_root_json_downloads_and_never_prints_the_url(code_env: CodeEnv, tmp_path: Path) -> None:
    answer(code_env)
    storage(code_env)

    result = code_env.invoke("repo", "download", "acme/widget", "-D", str(tmp_path), root_json=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "file": str(tmp_path / "widget-main.tar.gz"),
        "format": "tar.gz",
        "ref": "main",
        "commit": {"oid": SHA},
    }
    assert "X-Signature" not in result.output


def test_an_existing_file_needs_clobber(code_env: CodeEnv, tmp_path: Path) -> None:
    target = tmp_path / "widget-main.tar.gz"
    target.write_bytes(b"old")
    answer(code_env)
    answer(code_env)
    storage(code_env)

    refused = code_env.invoke("repo", "download", "acme/widget", "-D", str(tmp_path))
    replaced = code_env.invoke("repo", "download", "acme/widget", "-D", str(tmp_path), "--clobber")

    assert refused.exit_code == 1
    assert "already exists" in refused.stderr
    assert "--clobber" in refused.stderr
    assert replaced.exit_code == 0, replaced.output
    assert target.read_bytes() == DATA


def test_a_storage_failure_names_no_address_and_leaves_no_file(
    code_env: CodeEnv, tmp_path: Path
) -> None:
    answer(code_env)
    storage(code_env, status=403)
    folder = tmp_path / "out"

    result = code_env.invoke("repo", "download", "acme/widget", "-D", str(folder))

    assert result.exit_code == 1
    assert "Downloading widget-main.tar.gz failed" in result.stderr
    assert "the storage service answered HTTP 403" in result.stderr
    assert "X-Signature" not in result.output
    assert list(folder.iterdir()) == []


def test_an_unusable_file_name_is_refused(code_env: CodeEnv, tmp_path: Path) -> None:
    answer(code_env, filename="../escape.tar.gz")

    result = code_env.invoke("repo", "download", "acme/widget", "-D", str(tmp_path))

    assert result.exit_code == 1
    assert "unusable file name" in result.stderr
    assert storage_requests(code_env) == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["-A", "7z"], 'Invalid value "7z" for --archive'),
        (["-D", "x", "-O", "y"], "Pass either --dir or --output, not both."),
    ],
)
def test_usage_errors_send_nothing(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("repo", "download", "acme/widget", *args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert code_env.requests() == []


def test_an_empty_repository_needs_a_ref(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget", repository=git_repository(default_branch=None))

    result = code_env.invoke("repo", "download", "acme/widget")

    assert result.exit_code == 2
    assert "acme/widget has no default branch; pass --ref." in result.stderr


def test_a_missing_ref_is_reported(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", f"{BASE}/tarball/nope", status=404, json=error("NotFound", "No such ref"))

    result = code_env.invoke("repo", "download", "acme/widget", "-r", "nope")

    assert result.exit_code == 1
    assert "No such ref" in result.stderr


def test_download_needs_the_browse_feature(code_env: CodeEnv) -> None:
    features = [name for name in CODE_META["features"] if name != "browse"]
    code_env.write_profile(code_meta={**CODE_META, "features": features})

    result = code_env.invoke("repo", "download", "acme/widget")

    assert result.exit_code == 1
    assert "does not offer Git hosting browse" in result.stderr
    assert code_env.requests() == []
