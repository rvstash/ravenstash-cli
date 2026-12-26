"""`rvs ssh-key` and `rvs gpg-key`, against the fake API of ``code_env``."""

import base64
import hashlib
import json
from typing import TYPE_CHECKING, Any

import pytest
from code_support import CodeEnv, error, load_schema, page, validate
from rvs import output
from rvs.cli import app
from rvs.code import fields, gpg_keys, keyfiles, ssh_keys
from typer.testing import CliRunner


if TYPE_CHECKING:
    from pathlib import Path


runner = CliRunner()
SSH_KEYS = "/v0/platform/ssh-keys"
GPG_KEYS = "/v0/platform/gpg-keys"
# A well-formed Ed25519 public key blob with a placeholder key.
BLOB = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + b"\x01" * 32
ENCODED = base64.b64encode(BLOB).decode()
FINGERPRINT = "SHA256:" + base64.b64encode(hashlib.sha256(BLOB).digest()).decode().rstrip("=")
PUBLIC_KEY = f"ssh-ed25519 {ENCODED} ann@laptop"
DASHES = "-" * 5


def armor(kind: str) -> str:
    """An armored block header and footer; built here so no key header sits in the source."""
    return f"{DASHES}BEGIN {kind}{DASHES}\n\nmQINBGabc\n{DASHES}END {kind}{DASHES}\n"


GPG_PUBLIC = armor("PGP PUBLIC KEY BLOCK")


def ssh_key(**overrides: Any) -> dict[str, Any]:
    key = {
        "ref": "uk_23456789",
        "title": "ann@laptop",
        "key_type": "ssh-ed25519",
        "key_bits": 256,
        "fingerprint": FINGERPRINT,
        "created_at": "2026-12-01T10:00:00Z",
        "last_used_at": None,
        "usage": "authentication",
    }
    key.update(overrides)
    return key


def gpg_key(**overrides: Any) -> dict[str, Any]:
    key = {
        "ref": "gk_23456789",
        "primary_fingerprint": "3aa5c34371567bd2" * 2 + "3aa5c343",
        "key_id": "3AA5C34371567BD2",
        "subkey_fingerprints": ["4bb6d45482678ce3" * 2 + "4bb6d454"],
        "key_algorithm": "ed25519",
        "emails": [
            {"email": "ann@example.test", "verified": True},
            {"email": "ann@old.test", "verified": False},
        ],
        "key_created_at": "2026-11-01T10:00:00Z",
        "expires_at": None,
        "revoked": False,
        "created_at": "2026-12-01T10:00:00Z",
    }
    key.update(overrides)
    return key


def invoke(*args: str, input: str | None = None, root_json: bool = False):
    argv = ["--json"] if root_json else []
    result = runner.invoke(app, [*argv, *args], input=input)
    output.set_json(False)
    return result


def no_requests(code_env: CodeEnv) -> bool:
    return code_env.requests() == []


# ── ssh-key add ──────────────────────────────────────────────────────────────


def test_ssh_key_add_from_a_file(code_env: CodeEnv, tmp_path: Path) -> None:
    key_file = tmp_path / "id_ed25519.pub"
    key_file.write_text(f"{PUBLIC_KEY}\n", encoding="utf-8")
    code_env.add(
        "POST",
        SSH_KEYS,
        status=201,
        json=ssh_key(),
        match_json={"public_key": PUBLIC_KEY, "title": "ann@laptop", "usage": "authentication"},
    )

    result = invoke("ssh-key", "add", str(key_file))

    assert result.exit_code == 0, result.output
    assert 'Added SSH key "ann@laptop" (uk_23456789) to your account.' in result.stdout
    assert result.stdout.count(FINGERPRINT) == 2
    assert "Fingerprint (local)" in result.stdout
    assert "Fingerprint (Ravenstash)" in result.stdout
    assert result.stderr == ""


@pytest.mark.parametrize("argv", [["-"], []])
def test_ssh_key_add_from_stdin_with_title_and_type(code_env: CodeEnv, argv: list[str]) -> None:
    code_env.add(
        "POST",
        SSH_KEYS,
        status=201,
        json=ssh_key(title="CI signing", usage="signing"),
        match_json={"public_key": PUBLIC_KEY, "title": "CI signing", "usage": "signing"},
    )

    result = invoke(
        "ssh-key", "add", *argv, "-t", "CI signing", "--type", "signing", input=PUBLIC_KEY
    )

    assert result.exit_code == 0, result.output
    assert 'Added SSH key "CI signing"' in result.stdout


def test_ssh_key_title_defaults_to_the_host_name(code_env: CodeEnv, monkeypatch) -> None:
    monkeypatch.setattr(keyfiles.socket, "gethostname", lambda: "build-01")
    line = f"ssh-ed25519 {ENCODED}"
    code_env.add(
        "POST",
        SSH_KEYS,
        status=201,
        json=ssh_key(title="build-01"),
        match_json={"public_key": line, "title": "build-01", "usage": "both"},
    )

    result = invoke("ssh-key", "add", "-", "--type", "both", input=f"\n{line}\r\n\n")

    assert result.exit_code == 0, result.output


def test_default_title_is_cut_to_the_server_length(monkeypatch) -> None:
    monkeypatch.setattr(keyfiles.socket, "gethostname", lambda: "")

    assert keyfiles.default_title("x" * 150) == "x" * 100
    assert keyfiles.default_title(None) == "SSH key"


@pytest.mark.parametrize(
    "content",
    [
        armor("OPENSSH PRIVATE KEY"),
        armor("RSA PRIVATE KEY"),
        armor("EC PRIVATE KEY"),
        armor("PRIVATE KEY"),
        armor("ENCRYPTED PRIVATE KEY"),
        "PuTTY-User-Key-File-3: ssh-ed25519\nEncryption: none\n",
        f"{PUBLIC_KEY}\n{armor('OPENSSH PRIVATE KEY')}",
    ],
)
def test_ssh_private_keys_are_refused_locally(code_env: CodeEnv, tmp_path: Path, content: str):
    key_file = tmp_path / "id_ed25519"
    key_file.write_text(content, encoding="utf-8")

    result = invoke("ssh-key", "add", str(key_file))

    assert result.exit_code == 2
    assert "This is a private key; it was not sent." in result.stderr
    assert ".pub" in result.stderr
    assert no_requests(code_env)


def test_ssh_private_key_refusal_in_json(code_env: CodeEnv) -> None:
    result = invoke("ssh-key", "add", "-", input=armor("OPENSSH PRIVATE KEY"), root_json=True)

    assert result.exit_code == 2
    assert json.loads(result.stderr)["code"] == "PrivateKeyRefused"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("not a key", "This is not an OpenSSH public key"),
        ("", "This is not an OpenSSH public key"),
        (f"ssh-ed25519 {ENCODED[:-3]}!!", "This is not an OpenSSH public key"),
        (f"ssh-ed25519 {ENCODED[1:]}", "This is not an OpenSSH public key"),
        (f"{PUBLIC_KEY}\n{PUBLIC_KEY}\n", "Pass one public key"),
    ],
)
def test_invalid_ssh_input_is_refused_locally(code_env: CodeEnv, content: str, message: str):
    result = invoke("ssh-key", "add", "-", input=content)

    assert result.exit_code == 2
    assert message in result.stderr
    assert no_requests(code_env)


def test_binary_input_is_refused_locally(code_env: CodeEnv, tmp_path: Path) -> None:
    for name, data in (("nul", b"\0\x01binary"), ("latin", b"\xff\xfe\xfa")):
        key_file = tmp_path / name
        key_file.write_bytes(data)

        result = invoke("ssh-key", "add", str(key_file))

        assert result.exit_code == 2
        assert "This is not an OpenSSH public key" in result.stderr
    assert no_requests(code_env)


def test_utf16_key_files_from_windows_powershell(code_env: CodeEnv, tmp_path: Path) -> None:
    ssh_file = tmp_path / "id_ed25519.pub"
    ssh_file.write_bytes(f"{PUBLIC_KEY}\r\n".encode("utf-16"))
    gpg_file = tmp_path / "key.asc"
    gpg_file.write_bytes(GPG_PUBLIC.encode("utf-16-be").join([b"\xfe\xff", b""]))
    code_env.add(
        "POST",
        SSH_KEYS,
        status=201,
        json=ssh_key(),
        match_json={"public_key": PUBLIC_KEY, "title": "ann@laptop", "usage": "authentication"},
    )
    code_env.add(
        "POST", GPG_KEYS, status=201, json=gpg_key(), match_json={"armored_public_key": GPG_PUBLIC}
    )

    assert invoke("ssh-key", "add", str(ssh_file)).exit_code == 0
    assert invoke("gpg-key", "add", str(gpg_file)).exit_code == 0

    broken = tmp_path / "broken.pub"
    broken.write_bytes(b"\xff\xfe" + b"\x00\xd8")
    assert invoke("ssh-key", "add", str(broken)).exit_code == 2


def test_ssh_key_add_needs_input(code_env: CodeEnv, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(keyfiles, "stdin_is_terminal", lambda: True)

    result = invoke("ssh-key", "add")

    assert result.exit_code == 2
    assert "Pass the public key file, or - to read it from stdin." in result.stderr

    missing = invoke("ssh-key", "add", str(tmp_path / "missing.pub"), root_json=True)
    assert missing.exit_code == 2
    assert json.loads(missing.stderr)["code"] == "FileNotReadable"
    assert no_requests(code_env)


def test_ssh_key_add_refuses_an_unknown_type(code_env: CodeEnv) -> None:
    result = invoke("ssh-key", "add", "-", "--type", "deploy", input=PUBLIC_KEY)

    assert result.exit_code == 2
    assert (
        'Invalid value "deploy" for --type: use authentication, signing, or both.' in result.stderr
    )
    assert no_requests(code_env)


def test_recent_authentication_required_is_printed_without_a_login(code_env: CodeEnv) -> None:
    message = (
        "Adding a key needs a sign-in approved in the last hour; run `rvs auth login` again, "
        "or add the key in the web app."
    )
    code_env.add("POST", SSH_KEYS, status=428, json=error("RecentAuthenticationRequired", message))

    result = invoke("ssh-key", "add", "-", input=PUBLIC_KEY)

    assert result.exit_code == 1
    assert message in result.stderr
    assert len(code_env.requests()) == 1

    code_env.add("POST", SSH_KEYS, status=428, json=error("RecentAuthenticationRequired", message))
    envelope = json.loads(invoke("ssh-key", "add", "-", input=PUBLIC_KEY, root_json=True).stderr)
    assert envelope["code"] == "RecentAuthenticationRequired"
    assert envelope["http_status"] == 428


@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        (403, "CliSessionRequired", "Sign in with `rvs auth login`; API tokens cannot add keys."),
        (403, "CodeBetaAccessRequired", "Git hosting is in private beta."),
        (422, "SshKeyTooWeak", "RSA keys need at least 3072 bits."),
        (409, "SshKeyAlreadyRegistered", "This key is already registered."),
        (409, "SshKeyLimitReached", "You have 50 SSH keys."),
    ],
)
def test_ssh_key_add_server_refusals(code_env: CodeEnv, status: int, code: str, message: str):
    code_env.add("POST", SSH_KEYS, status=status, json=error(code, message))

    result = invoke("ssh-key", "add", "-", input=PUBLIC_KEY, root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == code
    assert envelope["message"].startswith(message.rstrip("."))


def test_fingerprint_mismatch_is_warned_about(code_env: CodeEnv) -> None:
    other = "SHA256:" + "B" * 43
    code_env.add("POST", SSH_KEYS, status=201, json=ssh_key(fingerprint=other))

    result = invoke("ssh-key", "add", "-", input=PUBLIC_KEY)

    assert result.exit_code == 0
    assert f"Ravenstash reports fingerprint {other}, not {FINGERPRINT}" in result.stderr


def test_ssh_key_add_json(code_env: CodeEnv) -> None:
    code_env.add("POST", SSH_KEYS, status=201, json=ssh_key())

    result = invoke("ssh-key", "add", "-", input=PUBLIC_KEY, root_json=True)

    assert result.exit_code == 0
    assert json.loads(result.stdout) == ssh_keys.SSH_KEY_FIELDS.project(ssh_key())


# ── ssh-key list ─────────────────────────────────────────────────────────────


def test_ssh_key_list_table(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        SSH_KEYS,
        any_params=True,
        json=page(
            [ssh_key(), ssh_key(ref="uk_3456789a", title="ci", last_used_at="2026-12-02T08:00:00Z")]
        ),
    )

    result = invoke("ssh-key", "list")

    assert result.exit_code == 0, result.output
    assert "ann@laptop" in result.stdout
    assert "uk_3456789a" in result.stdout
    assert "2026-12-02T08:00:00Z" in result.stdout
    assert "never" in result.stdout


def test_ssh_key_list_follows_pages(code_env: CodeEnv) -> None:
    code_env.add("GET", SSH_KEYS, params={"limit": 100}, json=page([ssh_key()], "next"))
    code_env.add(
        "GET",
        SSH_KEYS,
        params={"limit": 100, "cursor": "next"},
        json=page([ssh_key(ref="uk_3456789a")]),
    )

    result = invoke("ssh-key", "ls", "--json", "id")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [{"id": "uk_23456789"}, {"id": "uk_3456789a"}]


def test_ssh_key_list_empty(code_env: CodeEnv) -> None:
    code_env.add("GET", SSH_KEYS, any_params=True, json=page([]), reusable=True)

    result = invoke("ssh-key", "list")

    assert result.exit_code == 0
    assert result.stdout == ""
    assert "No SSH keys in your account." in result.stderr
    assert json.loads(invoke("ssh-key", "list", root_json=True).stdout) == []


def test_ssh_key_list_json_fields(code_env: CodeEnv) -> None:
    bare = invoke("ssh-key", "list", "--json")
    assert bare.exit_code == 2
    assert "  fingerprint" in bare.stderr
    assert no_requests(code_env)

    code_env.add("GET", SSH_KEYS, any_params=True, json=page([ssh_key()]))
    result = invoke("ssh-key", "list", "--json", "title,fingerprint,usage")

    assert json.loads(result.stdout) == [
        {"title": "ann@laptop", "fingerprint": FINGERPRINT, "usage": "authentication"}
    ]


def test_ssh_key_list_needs_a_device_session(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        SSH_KEYS,
        any_params=True,
        status=403,
        json=error("CliSessionRequired", "Sign in with `rvs auth login`."),
    )

    result = invoke("ssh-key", "list")

    assert result.exit_code == 1
    assert "Sign in with `rvs auth login`." in result.stderr


# ── ssh-key delete ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "selector", ["uk_23456789", FINGERPRINT, FINGERPRINT.removeprefix("SHA256:")]
)
def test_ssh_key_delete(code_env: CodeEnv, selector: str) -> None:
    code_env.add("GET", SSH_KEYS, any_params=True, json=page([ssh_key()]))
    code_env.add("DELETE", f"{SSH_KEYS}/uk_23456789", status=204)

    result = invoke("ssh-key", "delete", selector, "--yes")

    assert result.exit_code == 0, result.output
    assert 'Deleted SSH key "ann@laptop" (uk_23456789) from your account.' in result.stdout
    assert code_env.requests("DELETE")[0].url.params.get("compromised") is None


def test_ssh_key_delete_compromised_json(code_env: CodeEnv) -> None:
    code_env.add("GET", SSH_KEYS, any_params=True, json=page([ssh_key()]))
    code_env.add("DELETE", f"{SSH_KEYS}/uk_23456789", status=204, params={"compromised": "true"})

    result = invoke("ssh-key", "delete", "uk_23456789", "-y", "--compromised", root_json=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["id"] == "uk_23456789"


def test_ssh_key_delete_needs_yes_without_a_terminal(code_env: CodeEnv) -> None:
    code_env.add("GET", SSH_KEYS, any_params=True, json=page([ssh_key()]))

    result = invoke("ssh-key", "delete", "uk_23456789")

    assert result.exit_code == 1
    assert "pass --yes" in result.stderr
    assert code_env.requests("DELETE") == []


@pytest.mark.parametrize(("answer", "deleted"), [("y\n", True), ("n\n", False)])
def test_ssh_key_delete_asks_in_a_terminal(code_env: CodeEnv, answer: str, deleted: bool):
    code_env.interactive()
    code_env.add("GET", SSH_KEYS, any_params=True, json=page([ssh_key()]))
    if deleted:
        code_env.add("DELETE", f"{SSH_KEYS}/uk_23456789", status=204)

    result = invoke("ssh-key", "delete", "uk_23456789", input=answer)

    assert result.exit_code == (0 if deleted else 1)
    assert 'Delete SSH key "ann@laptop" (uk_23456789)?' in result.stderr
    assert len(code_env.requests("DELETE")) == (1 if deleted else 0)


def test_ssh_key_delete_unknown_key(code_env: CodeEnv) -> None:
    code_env.add("GET", SSH_KEYS, any_params=True, json=page([ssh_key()]))

    result = invoke("ssh-key", "delete", "uk_3456789a", "--yes", root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "SshKeyNotFound"
    assert envelope["hint"] == "Run `rvs ssh-key list` to see them."


def test_ssh_key_delete_server_refusal(code_env: CodeEnv) -> None:
    code_env.add("GET", SSH_KEYS, any_params=True, json=page([ssh_key()]))
    code_env.add(
        "DELETE",
        f"{SSH_KEYS}/uk_23456789",
        status=404,
        json=error("SshKeyNotFound", "SSH key not found."),
    )

    result = invoke("ssh-key", "delete", "uk_23456789", "--yes")

    assert result.exit_code == 1
    assert "SSH key not found." in result.stderr


# ── gpg-key ──────────────────────────────────────────────────────────────────


def test_gpg_key_add_from_a_file(code_env: CodeEnv, tmp_path: Path) -> None:
    key_file = tmp_path / "key.asc"
    key_file.write_text(GPG_PUBLIC, encoding="utf-8")
    code_env.add(
        "POST",
        GPG_KEYS,
        status=201,
        json=gpg_key(),
        match_json={"armored_public_key": GPG_PUBLIC},
    )

    result = invoke("gpg-key", "add", str(key_file))

    assert result.exit_code == 0, result.output
    assert "Added GPG key 3AA5C34371567BD2 (gk_23456789) to your account." in result.stdout
    assert "ann@old.test (not verified)" in result.stdout
    assert "Signatures verify only for the verified emails of your account." in result.stderr


@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_gpg_key_add_sends_unix_line_endings(
    code_env: CodeEnv, tmp_path: Path, newline: str
) -> None:
    # A key saved on Windows is sent as one saved elsewhere.
    key_file = tmp_path / "key.asc"
    key_file.write_bytes(GPG_PUBLIC.replace("\n", newline).encode("utf-8"))
    code_env.add(
        "POST",
        GPG_KEYS,
        status=201,
        json=gpg_key(),
        match_json={"armored_public_key": GPG_PUBLIC},
    )

    result = invoke("gpg-key", "add", str(key_file))

    assert result.exit_code == 0, result.output


def test_gpg_key_add_from_stdin_json(code_env: CodeEnv) -> None:
    code_env.add("POST", GPG_KEYS, status=201, json=gpg_key(emails=[]))

    result = invoke("gpg-key", "add", input=GPG_PUBLIC, root_json=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == gpg_keys.GPG_KEY_FIELDS.project(gpg_key(emails=[]))
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("content", "message", "code"),
    [
        (
            armor("PGP PRIVATE KEY BLOCK"),
            "This is a private key; it was not sent.",
            "PrivateKeyRefused",
        ),
        (GPG_PUBLIC + armor("PGP PRIVATE KEY BLOCK"), "This is a private key", "PrivateKeyRefused"),
        ("mQINBGabc", "This is not an armored GPG public key block.", "InvalidGpgKey"),
        (PUBLIC_KEY, "This is not an armored GPG public key block.", "InvalidGpgKey"),
    ],
)
def test_gpg_key_add_refuses_locally(code_env: CodeEnv, content: str, message: str, code: str):
    result = invoke("gpg-key", "add", "-", input=content, root_json=True)

    assert result.exit_code == 2
    envelope = json.loads(result.stderr)
    assert envelope["code"] == code
    assert envelope["message"].startswith(message)
    assert "gpg --armor --export" in envelope["hint"]
    assert no_requests(code_env)


def test_gpg_binary_export_is_refused_locally(code_env: CodeEnv, tmp_path: Path) -> None:
    key_file = tmp_path / "key.gpg"
    key_file.write_bytes(b"\x95\x01\0binary secret key packet")

    result = invoke("gpg-key", "add", str(key_file))

    assert result.exit_code == 2
    assert "This is not an armored GPG public key block." in result.stderr
    assert no_requests(code_env)


def test_gpg_key_add_recent_authentication(code_env: CodeEnv) -> None:
    code_env.add(
        "POST",
        GPG_KEYS,
        status=428,
        json=error("RecentAuthenticationRequired", "Run `rvs auth login` again."),
    )

    result = invoke("gpg-key", "add", "-", input=GPG_PUBLIC)

    assert result.exit_code == 1
    assert "Run `rvs auth login` again." in result.stderr
    assert len(code_env.requests()) == 1


def test_gpg_key_list(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        GPG_KEYS,
        any_params=True,
        json=page(
            [
                gpg_key(),
                gpg_key(ref="gk_3456789a", key_id="1111222233334444", revoked=True),
                gpg_key(
                    ref="gk_456789ab", key_id="5555666677778888", expires_at="2027-01-01T00:00:00Z"
                ),
            ]
        ),
    )

    result = invoke("gpg-key", "list")

    assert result.exit_code == 0, result.output
    assert "3AA5C34371567BD2" in result.stdout
    assert "revoked" in result.stdout
    assert "2027-01-01T00:00:00Z" in result.stdout
    assert "never" in result.stdout


def test_gpg_key_list_empty_and_json(code_env: CodeEnv) -> None:
    code_env.add("GET", GPG_KEYS, any_params=True, json=page([]))
    empty = invoke("gpg-key", "ls")
    assert empty.exit_code == 0
    assert "No GPG keys in your account." in empty.stderr

    code_env.add("GET", GPG_KEYS, any_params=True, json=page([gpg_key()]))
    result = invoke("gpg-key", "list", "--json", "keyId,emails")
    assert json.loads(result.stdout) == [
        {
            "keyId": "3AA5C34371567BD2",
            "emails": [
                {"email": "ann@example.test", "verified": True},
                {"email": "ann@old.test", "verified": False},
            ],
        }
    ]


@pytest.mark.parametrize(
    "selector",
    [
        "gk_23456789",
        "3aa5c34371567bd2",
        "0x3AA5C34371567BD2",
        "3AA5 C343 7156 7BD2 3AA5 C343 7156 7BD2 3AA5 C343",
    ],
)
def test_gpg_key_delete(code_env: CodeEnv, selector: str) -> None:
    code_env.add(
        "GET",
        GPG_KEYS,
        any_params=True,
        json=page(
            [
                gpg_key(ref="gk_3456789a", key_id="1111222233334444", primary_fingerprint="1" * 40),
                gpg_key(),
            ]
        ),
    )
    code_env.add("DELETE", f"{GPG_KEYS}/gk_23456789", status=204)

    result = invoke("gpg-key", "delete", selector, "--yes")

    assert result.exit_code == 0, result.output
    assert "Deleted GPG key 3AA5C34371567BD2 (gk_23456789) from your account." in result.stdout


def test_gpg_key_delete_compromised_json(code_env: CodeEnv) -> None:
    code_env.add("GET", GPG_KEYS, any_params=True, json=page([gpg_key()]))
    code_env.add("DELETE", f"{GPG_KEYS}/gk_23456789", status=204, params={"compromised": "true"})

    result = invoke("gpg-key", "delete", "gk_23456789", "-y", "--compromised", root_json=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["keyId"] == "3AA5C34371567BD2"


def test_gpg_key_delete_unknown_and_unconfirmed(code_env: CodeEnv) -> None:
    code_env.add("GET", GPG_KEYS, any_params=True, json=page([gpg_key()]), reusable=True)

    unknown = invoke("gpg-key", "delete", "1111222233334444", "--yes")
    assert unknown.exit_code == 1
    assert "No GPG key 1111222233334444 in your account." in unknown.stderr

    unconfirmed = invoke("gpg-key", "delete", "gk_23456789")
    assert unconfirmed.exit_code == 1
    assert code_env.requests("DELETE") == []


# ── JSON field snapshots ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("fieldset", "full", "sparse"),
    [
        (
            ssh_keys.SSH_KEY_FIELDS,
            ssh_key(last_used_at="2026-12-02T08:00:00Z"),
            ssh_key(),
        ),
        (
            gpg_keys.GPG_KEY_FIELDS,
            gpg_key(expires_at="2027-01-01T00:00:00Z"),
            gpg_key(emails=[], subkey_fingerprints=[]),
        ),
    ],
)
def test_key_field_sets_match_their_snapshots(
    fieldset: fields.FieldSet, full: dict[str, Any], sparse: dict[str, Any]
) -> None:
    schema = load_schema(fieldset.name)

    assert fields.REGISTRY[fieldset.name] is fieldset
    assert sorted(schema["properties"]) == sorted(fieldset.names())
    assert sorted(schema["required"]) == sorted(fieldset.names())
    assert schema["additionalProperties"] is False
    validate(fieldset.project(full), schema)
    validate(fieldset.project(sparse), schema)
