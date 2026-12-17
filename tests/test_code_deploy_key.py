"""`rvs code repo deploy-key`: list, add, and delete, as `gh repo deploy-key`."""

import codecs
import json
from typing import TYPE_CHECKING, Any

import pytest
from code_support import CODE_META, REPO_REF, error, page, validate_output


if TYPE_CHECKING:
    from code_support import CodeEnv


KEYS = f"/v0/code/repositories/{REPO_REF}/deploy-keys"
PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ3x ci@build-host"
# Split so the tracked-text credential scan does not flag this fake header.
PRIVATE_KEY_HEADER = "-----BEGIN OPENSSH PRIVATE" + " KEY-----"


def _key(**overrides: Any) -> dict[str, Any]:
    return {
        "ref": "dk_abcdefgh",
        "title": "ci@build-host",
        "key_type": "ssh-ed25519",
        "key_bits": 256,
        "fingerprint": "SHA256:abc",
        "read_only": True,
        "created_by": {"handle": "ada", "display_label": "Ada", "principal_id": "pr_1"},
        "created_at": "2026-12-01T10:00:00Z",
        "last_used_at": None,
        **overrides,
    }


def _deploy_page(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {**page(items), "allowed": True, "max_keys": 50}


def test_list_table_and_json(code_env: CodeEnv) -> None:
    for _ in range(3):
        code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        KEYS,
        params={"limit": 100},
        json=_deploy_page([_key(), _key(ref="dk_bcdefghi", read_only=False)]),
        reusable=True,
    )

    table = code_env.invoke("repo", "deploy-key", "list", "-R", "acme/widget")
    fields = code_env.invoke(
        "repo", "deploy-key", "list", "-R", "acme/widget", "--json", "id,readOnly,title"
    )
    whole = code_env.invoke("repo", "deploy-key", "list", "-R", "acme/widget", root_json=True)

    assert table.exit_code == 0, table.output
    assert "dk_abcdefgh" in table.stdout and "read-write" in table.stdout
    assert validate_output(fields.stdout, "deploy-key", array=True, partial=True) == [
        {"id": "dk_abcdefgh", "readOnly": True, "title": "ci@build-host"},
        {"id": "dk_bcdefghi", "readOnly": False, "title": "ci@build-host"},
    ]
    data = validate_output(whole.stdout, "deploy-key", array=True)
    assert data[0]["createdBy"]["login"] == "ada"


def test_list_empty_and_gh_only_fields(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", KEYS, params={"limit": 100}, json=_deploy_page([]))

    empty = code_env.invoke("repo", "deploy-key", "list", "-R", "acme/widget")
    key_field = code_env.invoke("repo", "deploy-key", "list", "-R", "acme/widget", "--json", "key")

    assert empty.exit_code == 0
    assert "No deploy keys in acme/widget." in empty.stderr
    assert key_field.exit_code == 2
    assert 'Unknown JSON field: "key"' in key_field.stderr


def test_add_from_a_file_with_its_comment_as_title(code_env: CodeEnv) -> None:
    key_file = code_env.work / "deploy.pub"
    key_file.write_text(PUBLIC_KEY + "\n", encoding="utf-8")
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        KEYS,
        match_json={"public_key": PUBLIC_KEY, "title": "ci@build-host", "read_only": True},
        json=_key(),
    )

    result = code_env.invoke("repo", "deploy-key", "add", str(key_file), "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert "Deploy key added to acme/widget: SHA256:abc" in result.stdout


def test_add_from_stdin_with_write_access_and_a_title(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        KEYS,
        match_json={"public_key": "ssh-ed25519 AAAA", "title": "Deploy", "read_only": False},
        json=_key(title="Deploy", read_only=False),
    )

    result = code_env.invoke(
        "repo",
        "deploy-key",
        "add",
        "-",
        "-w",
        "-t",
        "Deploy",
        "-R",
        "acme/widget",
        input="ssh-ed25519 AAAA\n",
        root_json=True,
    )

    assert result.exit_code == 0, result.output
    assert validate_output(result.stdout, "deploy-key")["readOnly"] is False


def test_add_reads_a_utf16_key_file(code_env: CodeEnv) -> None:
    key_file = code_env.work / "deploy.pub"
    key_file.write_bytes(codecs.BOM_UTF16_LE + (PUBLIC_KEY + "\r\n").encode("utf-16-le"))
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        KEYS,
        match_json={"public_key": PUBLIC_KEY, "title": "ci@build-host", "read_only": True},
        json=_key(),
    )

    result = code_env.invoke("repo", "deploy-key", "add", str(key_file), "-R", "acme/widget")

    assert result.exit_code == 0, result.output


def test_add_without_a_comment_uses_the_file_name(code_env: CodeEnv) -> None:
    key_file = code_env.work / "release.pub"
    key_file.write_text("ssh-ed25519 AAAA\n", encoding="utf-8")
    code_env.resolve("acme/widget")
    code_env.add("POST", KEYS, json=_key(title="release"))

    result = code_env.invoke("repo", "deploy-key", "add", str(key_file), "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert code_env.request_json("POST", KEYS)["title"] == "release"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (PRIVATE_KEY_HEADER + "\nabc\n", "This is a private key; it was not sent."),
        ("\n", "is not an OpenSSH public key"),
        (None, "Could not read"),
        (b"\xff\xfe\x00\xd8", "is not an OpenSSH public key"),
        ("ssh-ed25519 AAAA a\nssh-ed25519 AAAA b\n", "more than one line"),
    ],
)
def test_add_refusals_exit_2(code_env: CodeEnv, content: str | bytes | None, message: str) -> None:
    key_file = code_env.work / "key"
    if isinstance(content, bytes):
        key_file.write_bytes(content)
    elif content is not None:
        key_file.write_text(content, encoding="utf-8")

    result = code_env.invoke("repo", "deploy-key", "add", str(key_file), "-R", "acme/widget")

    assert result.exit_code == 2
    assert message in result.stderr
    assert code_env.requests() == []


def test_add_needs_a_recent_sign_in(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        KEYS,
        status=428,
        json=error(
            "RecentAuthenticationRequired",
            "Run `rvs auth login` again, or add the key in the web app.",
        ),
    )

    result = code_env.invoke(
        "repo", "deploy-key", "add", "-", "-R", "acme/widget", input=PUBLIC_KEY, root_json=True
    )

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "RecentAuthenticationRequired"
    assert "rvs auth login" in envelope["message"]


def test_delete(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("DELETE", f"{KEYS}/dk_abcdefgh", status=204)

    result = code_env.invoke("repo", "deploy-key", "delete", "dk_abcdefgh", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert "Deploy key deleted from acme/widget" in result.stdout


def test_deploy_keys_need_the_feature(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    result = code_env.invoke("repo", "deploy-key", "list", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "FeatureNotEnabled"
