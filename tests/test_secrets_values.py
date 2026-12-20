"""`rvs secrets get`, `export` and `run` against an in-process fake of the API."""

import base64
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from rvs.cli import app
from rvs.secrets import commands as commands_mod
from rvs.secrets import context as context_mod
from rvs.secrets import envpolicy, trust, writers
from rvs.secrets import link as link_mod
from rvs.subprocesses import ENVIRONMENT_TOO_LARGE, SpawnError
from secrets_fakes import (
    ACCOUNT,
    DEV_REF,
    PERSONAL_PAT,
    PROJECT_REF,
    STAGING_REF,
    WORKLOAD,
    api_error,
    assertion,
    signed_in,
    stderr_json,
    write_profile,
)
from test_secrets_formats import CANARIES, runner_environment
from typer.testing import CliRunner


if TYPE_CHECKING:
    from secrets_fakes import FakeSecretsApi


runner = CliRunner()
ROOT = Path(__file__).resolve().parents[1]
POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX processes and modes")
SELECT = ["--project", PROJECT_REF, "--env", "dev"]
PLANTED = "planted-value-0193d0e2"
# A value that would set the clipboard, retitle the window and start a C1 sequence.
HOSTILE = f"\x1b]52;c;aGk=\x07\x1b]0;{PLANTED}\x07\x7f\u009b31m"
HOSTILE_SHOWN = f"\\x1b]52;c;aGk=\\x07\\x1b]0;{PLANTED}\\x07\\x7f\\u009b31m"
ACTED_ON = frozenset(map(chr, writers.TERMINAL_CONTROLS))


@pytest.fixture
def token(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    return fake_api


def invoke(*arguments: str, json_output: bool = False, input: str | None = None):
    root = ["--json"] if json_output else []
    return runner.invoke(app, [*root, "secrets", *arguments], input=input)


def bodies(fake: FakeSecretsApi, path: str) -> list[dict]:
    return [json.loads(r.content) for r in fake.secrets_requests() if r.url.path == path]


def secret(**overrides: object) -> dict:
    described = {
        "id": "0193d0e2-7b6a-7c3e-9f00-000000000001",
        "key": "DB_HOST",
        "path": "/",
        "kind": "literal",
        "version": 4,
        "comment": "Primary database\nrotated monthly",
        "created_at": "2026-12-01T10:00:00Z",
        "updated_at": "2026-12-10T09:30:00Z",
        "updated_by": {"type": "user", "ref": "us_23456789", "label": "alice"},
        "version_count": 4,
    }
    return described | overrides


# ── get ───────────────────────────────────────────────────────────────────────


def test_get_shows_metadata_and_never_reads_the_value(token: FakeSecretsApi) -> None:
    token.secret = secret()

    result = invoke("get", "DB_HOST", *SELECT)

    assert result.exit_code == 0, result.output
    assert "DB_HOST" in result.stdout
    assert "Primary database" in result.stdout
    assert "2026-12-10 09:30 UTC by alice" in result.stdout
    assert "not shown" in result.stdout
    assert [r.url.path for r in token.secrets_requests()] == ["/v0/secrets/describe"]
    assert bodies(token, "/v0/secrets/describe") == [
        {
            "project": PROJECT_REF,
            "environment": "dev",
            "environment_source": "flag",
            "path": "/",
            "key": "DB_HOST",
        }
    ]


def test_get_json_is_one_masked_line(token: FakeSecretsApi) -> None:
    token.secret = secret()

    result = invoke("get", "db_host", *SELECT, "--path", "api/", json_output=True)

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {
        "key": "DB_HOST",
        "path": "/",
        "masked": True,
        "kind": "literal",
        "version": 4,
        "origin": "own",
        "source": None,
        "references": [],
        "references_total": 0,
        "used_by": [],
        "used_by_total": 0,
        "comment": "Primary database\nrotated monthly",
        "updated_at": "2026-12-10T09:30:00Z",
        "updated_by": {"type": "user", "ref": "us_23456789", "label": "alice"},
    }
    assert bodies(token, "/v0/secrets/describe")[0]["path"] == "/api"


def test_get_names_the_stored_spelling(token: FakeSecretsApi) -> None:
    token.secret = secret()

    result = invoke("get", "db_host", *SELECT)

    assert result.exit_code == 0, result.output
    assert "Stored as DB_HOST; you typed db_host." in result.stderr


def test_a_missing_secret_suggests_a_recursive_list(token: FakeSecretsApi) -> None:
    result = invoke("get", "DB_HOST", *SELECT, "--path", "/api", json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["message"] == (
        "No secret named DB_HOST at dev:/api. It may be in another folder: rvs secrets list "
        "--recursive."
    )
    assert (error["code"], error["http_status"], error["request_id"]) == (
        "NotFound",
        404,
        "rvs-request",
    )


def test_a_device_session_404_also_names_the_account_options(
    monkeypatch, fake_api: FakeSecretsApi
) -> None:
    write_profile()
    signed_in(monkeypatch)

    result = invoke("get", "DB_HOST", *SELECT)

    assert result.exit_code == 1
    assert "pass --account or run rvs account switch" in result.stderr


@pytest.mark.parametrize(("key", "value"), CANARIES, ids=[key for key, _value in CANARIES])
def test_get_plain_writes_the_exact_bytes(token: FakeSecretsApi, key: str, value: str) -> None:
    token.entries = [(key, value, "/")]

    result = invoke("get", key, *SELECT, "--plain")

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == value.encode("utf-8")


def test_get_plain_sends_one_bundle_read_for_one_key(token: FakeSecretsApi) -> None:
    token.entries = [("DB_HOST", PLANTED, "/api"), ("OTHER", "x", "/api")]

    result = invoke("get", "db_host", *SELECT, "--path", "/api", "--plain")

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == PLANTED.encode()
    assert [r.url.path for r in token.requests] == ["/v0/secrets/bundle"]
    assert bodies(token, "/v0/secrets/bundle") == [
        {
            "project": PROJECT_REF,
            "environment": "dev",
            "environment_source": "flag",
            "paths": ["/api"],
            "recursive": False,
            "includes": True,
            "expand": True,
            "keys": ["db_host"],
            "client": {"name": "rvs", "action": "get"},
        }
    ]


def test_get_plain_adds_a_newline_only_for_a_terminal(monkeypatch, token: FakeSecretsApi) -> None:
    token.entries = [("DB_HOST", PLANTED, "/")]
    monkeypatch.setattr(writers, "stdout_is_terminal", lambda: True)

    result = invoke("get", "DB_HOST", *SELECT, "--plain")

    assert result.stdout_bytes == PLANTED.encode() + b"\n"


def test_get_plain_of_a_missing_key_fails_without_output(token: FakeSecretsApi) -> None:
    token.entries = []

    result = invoke("get", "DB_HOST", *SELECT, "--plain")

    assert result.exit_code == 1
    assert result.stdout_bytes == b""
    assert (
        "No secret named DB_HOST at dev:/. It may be in another folder: rvs secrets list "
        "--recursive." in result.stderr
    )


def test_get_plain_version_reads_one_old_version(token: FakeSecretsApi) -> None:
    token.versions = {2: PLANTED + "\r\n"}

    result = invoke("get", "DB_HOST", *SELECT, "--plain", "--version", "2")

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == (PLANTED + "\r\n").encode()
    (body,) = bodies(token, "/v0/secrets/versions/value")
    assert body == {
        "project": PROJECT_REF,
        "environment": "dev",
        "environment_source": "flag",
        "path": "/",
        "key": "DB_HOST",
        "version": 2,
    }


def test_get_plain_refuses_a_version_that_holds_nul(token: FakeSecretsApi) -> None:
    token.versions = {2: "a\x00b"}

    result = invoke("get", "DB_HOST", *SELECT, "--plain", "--version", "2")

    assert result.exit_code == 1
    assert result.stdout_bytes == b""
    assert "Ravenstash returned an invalid secrets management response." in result.stderr


def test_get_plain_of_a_missing_version_names_history(token: FakeSecretsApi) -> None:
    result = invoke("get", "DB_HOST", *SELECT, "--plain", "--version", "9")

    assert result.exit_code == 1
    assert "No version 9 of DB_HOST at dev:/. See rvs secrets history DB_HOST." in result.stderr


def escaped_warning(count: int, keys: str) -> str:
    noun = "value was" if count == 1 else "values were"
    return (
        f"! {count} {noun} shown with control characters escaped, as \\x1b for ESC: {keys}. "
        "Redirect the output to a file or a pipe to write the exact bytes."
    )


def test_get_plain_shows_a_terminal_its_control_characters_as_escapes(
    monkeypatch, token: FakeSecretsApi
) -> None:
    token.entries = [("DB_HOST", HOSTILE, "/")]
    monkeypatch.setattr(writers, "stdout_is_terminal", lambda: True)

    result = invoke("get", "db_host", *SELECT, "--plain")

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == HOSTILE_SHOWN.encode() + b"\n"
    # One warning, with the stored name and nothing of the value.
    assert " ".join(result.stderr.split()) == escaped_warning(1, "DB_HOST")
    assert PLANTED not in result.stderr
    assert not set(result.stderr) & ACTED_ON


def test_get_plain_version_on_a_terminal_escapes_c1_and_del(
    monkeypatch, token: FakeSecretsApi
) -> None:
    token.versions = {2: "a\u0085b\x7f"}
    monkeypatch.setattr(writers, "stdout_is_terminal", lambda: True)

    result = invoke("get", "DB_HOST", *SELECT, "--plain", "--version", "2")

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == b"a\\u0085b\\x7f\n"
    assert " ".join(result.stderr.split()) == escaped_warning(1, "DB_HOST")


@pytest.mark.parametrize(
    "value", ["a\tb", "line1\nline2\n", "a\r\nb\r\n", "caf\u00e9 \u200f \U0001f511"]
)
def test_get_plain_on_a_terminal_keeps_tabs_and_line_breaks_without_a_warning(
    monkeypatch, token: FakeSecretsApi, value: str
) -> None:
    token.entries = [("DB_HOST", value, "/")]
    monkeypatch.setattr(writers, "stdout_is_terminal", lambda: True)

    result = invoke("get", "DB_HOST", *SELECT, "--plain")

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == value.encode() + b"\n"
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("a\rb", "a\\x0db"),
        ("a\r", "a\\x0d"),
        ("report\u202etxt.exe", "report\\u202etxt.exe"),
        ("\u2066x\u2069\r\n", "\\u2066x\\u2069\r\n"),
    ],
)
def test_get_plain_on_a_terminal_escapes_a_lone_carriage_return_and_bidi_controls(
    monkeypatch, token: FakeSecretsApi, value: str, shown: str
) -> None:
    token.entries = [("DB_HOST", value, "/")]
    monkeypatch.setattr(writers, "stdout_is_terminal", lambda: True)

    result = invoke("get", "DB_HOST", *SELECT, "--plain")

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == shown.encode() + b"\n"
    assert " ".join(result.stderr.split()) == escaped_warning(1, "DB_HOST")


def test_get_plain_writes_control_characters_as_they_are_when_not_on_a_terminal(
    token: FakeSecretsApi,
) -> None:
    token.entries = [("DB_HOST", HOSTILE, "/")]

    result = invoke("get", "DB_HOST", *SELECT, "--plain")

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == HOSTILE.encode()
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("arguments", "json_output", "message"),
    [
        (["DB_HOST", "--plain"], True, "--plain writes raw bytes and cannot be combined"),
        (["DB_HOST", "--version", "2"], False, "--version needs --plain"),
        ([f"DB_HOST={PLANTED}"], False, "KEY must be a secret name"),
        (["1KEY"], False, "KEY must be a secret name"),
    ],
)
def test_get_usage_errors_exit_2_before_any_request(
    token: FakeSecretsApi, arguments, json_output, message
) -> None:
    result = invoke("get", *arguments, *SELECT, json_output=json_output)

    assert result.exit_code == 2
    assert message in result.stderr
    assert PLANTED not in result.output
    assert token.requests == []


def test_get_takes_exactly_one_key(token: FakeSecretsApi) -> None:
    result = invoke("get", "A", "B", *SELECT)

    assert result.exit_code == 2
    assert token.requests == []


def test_get_plain_with_refs_makes_one_request_for_a_device_session(
    monkeypatch, fake_api: FakeSecretsApi
) -> None:
    write_profile()
    signed_in(monkeypatch)
    fake_api.entries = [("DB_HOST", PLANTED, "/")]

    result = invoke("get", "DB_HOST", "--project", PROJECT_REF, "--env", DEV_REF, "--plain")

    assert result.exit_code == 0, result.output
    (request,) = fake_api.requests
    assert request.url.path == "/v0/secrets/bundle"
    assert dict(request.url.params) == {"account_ref": "ac_23456789"}


def test_get_follows_a_trusted_link(monkeypatch, token: FakeSecretsApi, secrets_home: Path) -> None:
    content = link_mod.render(
        project=PROJECT_REF, environment=DEV_REF, environment_slug="dev", path="/api"
    )
    link_mod.write_link(secrets_home, content)
    link = link_mod.discover(secrets_home)
    assert link is not None
    trust.record(link, profile="default", account=ACCOUNT["ref"])
    token.entries = []

    result = invoke("get", "DB_HOST", "--plain")

    assert result.exit_code == 1
    (body,) = bodies(token, "/v0/secrets/bundle")
    assert (body["environment"], body["environment_source"], body["paths"]) == (
        DEV_REF,
        "link",
        ["/api"],
    )
    assert "No secret named DB_HOST at dev:/api." in result.stderr


# ── export ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("format_name", ["dotenv", "dotenv-export", "json", "yaml"])
def test_export_writes_each_format_to_stdout(token: FakeSecretsApi, format_name: str) -> None:
    from rvs.secrets import formats

    pairs = [(key, value) for key, value in CANARIES if formats.is_posix_name(key)]
    token.entries = [(key, value, "/") for key, value in pairs]

    result = invoke("export", *SELECT, "--format", format_name)

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == formats.encode(format_name, pairs, skip_invalid_names=False).data


@pytest.mark.parametrize(("mode", "warned"), [(0o644, True), (0o640, True), (0o600, False)])
def test_export_to_a_shared_file_on_stdout_points_to_output(
    monkeypatch, token: FakeSecretsApi, mode: int, warned: bool
) -> None:
    monkeypatch.setattr(writers, "stdout_file_mode", lambda: mode)
    token.entries = [("DB_HOST", PLANTED, "/")]

    result = invoke("export", *SELECT)

    assert result.exit_code == 0, result.output
    warning = (
        f"Standard output is a file that group or others can access (mode {mode:04o}). Use -o "
        "FILE instead: rvs writes the file readable only by you."
    )
    assert (warning in " ".join(result.stderr.split())) is warned
    assert PLANTED not in result.stderr


TERMINAL_ENTRIES = [
    ("A_PLAIN", "a\tb\nc\r\n", "/"),
    ("B_HOSTILE", HOSTILE, "/"),
    ("C_C1", "x\u009by", "/"),
    ("D_UNICODE", "caf\u00e9 \U0001f511", "/"),
    ("E_BIDI", "\u2066abc\u2069 \u202e", "/"),
    ("F_CR", "a\rb", "/"),
]


@pytest.mark.parametrize(
    ("format_name", "lines", "warning"),
    [
        (
            "dotenv",
            [
                'A_PLAIN="a\tb\\nc\\r\\n"',
                f"B_HOSTILE='{HOSTILE_SHOWN}'",
                "C_C1='x\\u009by'",
                "D_UNICODE='caf\u00e9 \U0001f511'",
                "E_BIDI='\\u2066abc\\u2069 \\u202e'",
                # dotenv escapes a carriage return itself.
                'F_CR="a\\rb"',
            ],
            escaped_warning(3, "B_HOSTILE, C_C1, E_BIDI"),
        ),
        (
            "dotenv-export",
            [
                "export A_PLAIN='a\tb",
                "c\r",
                "'",
                f"export B_HOSTILE='{HOSTILE_SHOWN}'",
                "export C_C1='x\\u009by'",
                "export D_UNICODE='caf\u00e9 \U0001f511'",
                "export E_BIDI='\\u2066abc\\u2069 \\u202e'",
                "export F_CR='a\\x0db'",
            ],
            escaped_warning(4, "B_HOSTILE, C_C1, E_BIDI, F_CR"),
        ),
    ],
)
def test_export_shows_a_terminal_control_characters_as_escapes(
    monkeypatch, token: FakeSecretsApi, format_name: str, lines: list[str], warning: str
) -> None:
    token.entries = TERMINAL_ENTRIES
    monkeypatch.setattr(writers, "stdout_is_terminal", lambda: True)

    result = invoke("export", *SELECT, "--format", format_name)

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == "".join(f"{line}\n" for line in lines).encode()
    assert " ".join(result.stderr.split()) == warning
    assert PLANTED not in result.stderr
    assert not set(result.stderr) & ACTED_ON


@pytest.mark.parametrize("format_name", ["dotenv", "dotenv-export", "json", "yaml"])
def test_export_writes_control_characters_as_they_are_when_not_on_a_terminal(
    token: FakeSecretsApi, format_name: str
) -> None:
    from rvs.secrets import formats

    token.entries = TERMINAL_ENTRIES
    pairs = [(key, value) for key, value, _path in TERMINAL_ENTRIES]

    result = invoke("export", *SELECT, "--format", format_name)

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == formats.encode(format_name, pairs, skip_invalid_names=False).data
    assert "escaped" not in result.stderr


def test_export_to_a_file_writes_exact_bytes_even_from_a_terminal(
    monkeypatch, token: FakeSecretsApi, secrets_home: Path
) -> None:
    token.entries = [("B_HOSTILE", HOSTILE, "/")]
    monkeypatch.setattr(writers, "stdout_is_terminal", lambda: True)

    result = invoke("export", *SELECT, "-o", "secrets.env")

    assert result.exit_code == 0, result.output
    assert (secrets_home / "secrets.env").read_bytes() == f"B_HOSTILE='{HOSTILE}'\n".encode()
    assert "escaped" not in result.output


def test_export_json_on_a_terminal_escapes_del_c1_and_bidi_as_json_does(
    monkeypatch, token: FakeSecretsApi
) -> None:
    token.entries = TERMINAL_ENTRIES
    monkeypatch.setattr(writers, "stdout_is_terminal", lambda: True)

    result = invoke("export", *SELECT, "--format", "json")

    assert result.exit_code == 0, result.output
    text = result.stdout_bytes.decode()
    assert not set(text) & ACTED_ON
    assert '"C_C1": "x\\u009by"' in text
    assert json.loads(text) == {key: value for key, value, _path in TERMINAL_ENTRIES}
    # The JSON reads back as the exact values, so nothing needs a warning.
    assert result.stderr == ""


def test_export_yaml_on_a_terminal_escapes_bidi_controls_as_yaml_does(
    monkeypatch, token: FakeSecretsApi
) -> None:
    import yaml

    token.entries = TERMINAL_ENTRIES
    monkeypatch.setattr(writers, "stdout_is_terminal", lambda: True)

    result = invoke("export", *SELECT, "--format", "yaml")

    assert result.exit_code == 0, result.output
    text = result.stdout_bytes.decode()
    assert not set(text) & ACTED_ON
    assert '"E_BIDI": "\\u2066abc\\u2069 \\u202E"' in text
    assert yaml.safe_load(text) == {key: value for key, value, _path in TERMINAL_ENTRIES}
    assert result.stderr == ""


def test_kubernetes_is_the_same_on_a_terminal(monkeypatch, token: FakeSecretsApi) -> None:
    token.entries = TERMINAL_ENTRIES

    piped = invoke("export", *SELECT, *KUBERNETES)
    monkeypatch.setattr(writers, "stdout_is_terminal", lambda: True)
    shown = invoke("export", *SELECT, *KUBERNETES)

    assert piped.exit_code == shown.exit_code == 0, shown.output
    assert shown.stdout_bytes == piped.stdout_bytes
    assert not set(shown.stdout_bytes.decode()) & ACTED_ON
    assert shown.stderr == ""


@POSIX
def test_stdout_file_mode_reads_a_regular_file_only(monkeypatch, tmp_path: Path) -> None:
    import io

    target = tmp_path / "out.env"
    target.touch()
    target.chmod(0o640)
    with open(target, "w", encoding="utf-8") as handle:
        monkeypatch.setattr(sys, "stdout", handle)
        assert writers.stdout_file_mode() == 0o640
    read, write = os.pipe()
    try:
        with os.fdopen(write, "w") as pipe:
            monkeypatch.setattr(sys, "stdout", pipe)
            assert writers.stdout_file_mode() is None
    finally:
        os.close(read)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert writers.stdout_file_mode() is None


def test_export_reads_one_bundle_with_every_path(token: FakeSecretsApi) -> None:
    result = invoke("export", *SELECT, "--path", "/a", "--path", "b/c", "--recursive")

    assert result.exit_code == 0, result.output
    (body,) = bodies(token, "/v0/secrets/bundle")
    assert body["paths"] == ["/a", "/b/c"]
    assert (body["recursive"], body["client"]["action"], body.get("keys")) == (True, "export", None)


def test_export_key_reads_only_the_named_secrets(token: FakeSecretsApi) -> None:
    token.entries = [("A", "alpha", "/"), ("B", "bravo", "/"), ("C", PLANTED, "/")]

    result = invoke("export", *SELECT, "--key", "b", "--key", "A", "--key", "a")

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == b"A='alpha'\nB='bravo'\n"
    (body,) = bodies(token, "/v0/secrets/bundle")
    assert (body["keys"], body["client"]["action"]) == (["b", "A"], "export")


def test_export_key_that_is_missing_writes_nothing(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    token.entries = [("A", PLANTED, "/")]
    target = secrets_home / "out.env"

    result = invoke("export", *SELECT, "--key", "A", "--key", "MISSING", "-o", str(target))

    assert result.exit_code == 1
    assert not target.exists()
    assert (
        "No secret named MISSING at dev:/; nothing was written. They may be in another folder"
        in " ".join(result.stderr.split())
    )
    assert PLANTED not in result.output


@POSIX
def test_export_to_a_file_is_private_and_atomic(token: FakeSecretsApi, secrets_home: Path) -> None:
    token.entries = [("DB_HOST", PLANTED, "/")]

    result = invoke("export", *SELECT, "-o", "secrets.env")

    assert result.exit_code == 0, result.output
    target = secrets_home / "secrets.env"
    assert target.read_bytes() == f"DB_HOST='{PLANTED}'\n".encode()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not [path for path in secrets_home.iterdir() if path.name.startswith(".secrets.env.")]
    assert "Wrote 1 secret to secrets.env (dotenv)." in result.stdout
    assert PLANTED not in result.output


def test_replacing_a_file_needs_yes_before_anything_is_read(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    (secrets_home / "secrets.env").write_text("old\n", encoding="utf-8")
    token.entries = [("DB_HOST", PLANTED, "/")]

    refused = invoke("export", *SELECT, "-o", "secrets.env")

    assert refused.exit_code == 1
    assert "Replace secrets.env needs confirmation. Pass --yes." in refused.stderr
    assert token.requests == []

    replaced = invoke("export", *SELECT, "-o", "secrets.env", "--yes")
    assert replaced.exit_code == 0, replaced.output
    assert (secrets_home / "secrets.env").read_text(encoding="utf-8") == f"DB_HOST='{PLANTED}'\n"


def test_a_declined_replacement_is_cancelled(
    monkeypatch, token: FakeSecretsApi, secrets_home: Path
) -> None:
    (secrets_home / "secrets.env").write_text("old\n", encoding="utf-8")
    monkeypatch.setattr(context_mod, "interactive", lambda: True)

    result = invoke("export", *SELECT, "-o", "secrets.env", input="n\n")

    assert result.exit_code == 1
    assert "Cancelled." in result.stderr
    assert (secrets_home / "secrets.env").read_text(encoding="utf-8") == "old\n"
    assert token.requests == []


def test_export_json_describes_the_file_without_values(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    token.entries = [("DB_HOST", PLANTED, "/"), ("a.b", "x", "/"), ("NODE_OPTIONS", "y", "/")]

    result = invoke(
        "export",
        *SELECT,
        "--format",
        "dotenv-export",
        "--skip-invalid-names",
        "-o",
        "out.sh",
        json_output=True,
    )

    assert result.exit_code == 0, result.output
    assert PLANTED not in result.stdout
    (line,) = result.stdout.splitlines()
    assert json.loads(line) == {
        "output": str(secrets_home / "out.sh"),
        "format": "dotenv-export",
        "count": 2,
        "skipped": 1,
        "warnings": [
            "Skipped 1 secret whose name is not a POSIX variable name: a.b.",
            "These keys are refused by rvs secrets run because they can load code or redirect "
            "tools: NODE_OPTIONS. Whatever loads this file into a process environment applies "
            "them.",
        ],
        "revision": {DEV_REF: 7},
    }


@pytest.mark.parametrize(
    ("arguments", "json_output", "message"),
    [
        (["--format", "xml"], False, "--format must be one of: dotenv, dotenv-export"),
        (["--format", "kubernetes"], False, "--format kubernetes needs --resource-name NAME"),
        (
            ["--format", "kubernetes", "--resource-name", "Payments_Env"],
            False,
            "--resource-name must be a Kubernetes object name",
        ),
        (
            ["--format", "kubernetes", "--resource-name", "env", "--kube-namespace", "a.b"],
            False,
            "--kube-namespace must be a Kubernetes namespace name",
        ),
        (["--resource-name", "env"], False, "apply only to --format kubernetes"),
        (["--format", "json", "--kube-namespace", "payments"], False, "apply only to --format"),
        (["--format", "kubernetes", "--resource-name", "env"], True, "needs -o FILE"),
        (["--allow-env", "NODE_OPTIONS"], False, "--allow-env applies only to --format github-env"),
        ([], True, "With --json, rvs secrets export needs -o FILE"),
        (["--format", "github-env"], True, "With --json, rvs secrets export needs -o FILE"),
        ([*["--path", "a"] * 21], False, "Pass at most 20 --path values."),
        (["--key", "A=B"], False, "KEY must be a secret name"),
        (
            [word for index in range(51) for word in ("--key", f"K{index}")],
            False,
            "Pass at most 50 --key values.",
        ),
    ],
)
def test_export_usage_errors_exit_2_before_any_request(
    token: FakeSecretsApi, arguments, json_output, message
) -> None:
    result = invoke("export", *SELECT, *arguments, json_output=json_output)

    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert token.requests == []


def test_a_failed_write_names_the_file(
    token: FakeSecretsApi, secrets_home: Path, monkeypatch
) -> None:
    token.entries = [("DB_HOST", PLANTED, "/")]

    def refuse(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(writers, "write_file", refuse)
    result = invoke("export", *SELECT, "-o", "secrets.env")

    assert result.exit_code == 1
    assert "Could not write secrets.env (Permission denied)." in result.stderr
    assert PLANTED not in result.output


def test_a_reader_that_stops_early_ends_the_output_quietly(monkeypatch) -> None:
    # `rvs secrets export | head`: the reader closes the pipe before rvs is done.
    class ClosedPipe:
        def write(self, _data: bytes) -> int:
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self) -> None:
            pass

    class Stdout:
        buffer = ClosedPipe()

        def flush(self) -> None:
            pass

    discarded: list[bool] = []
    monkeypatch.setattr(sys, "stdout", Stdout())
    monkeypatch.setattr(writers, "_discard_stdout", lambda: discarded.append(True))

    with pytest.raises(SystemExit) as stopped:
        writers.write_stdout(b"A=1\n")

    assert stopped.value.code == 141
    assert discarded == [True]


@pytest.mark.parametrize(
    ("target", "reason"),
    [("missing/secrets.env", "its directory does not exist"), ("folder", "it is a directory")],
)
def test_an_output_file_that_cannot_be_written_is_refused_before_the_read(
    token: FakeSecretsApi, secrets_home: Path, target: str, reason: str
) -> None:
    (secrets_home / "folder").mkdir()
    token.entries = [("DB_HOST", PLANTED, "/")]

    result = invoke("export", *SELECT, "-o", target, "--yes")

    assert result.exit_code == 1
    # The path as this system writes it: missing\secrets.env on Windows.
    assert f"Could not write {Path(target)} ({reason})." in result.stderr
    # The bundle read is audited: it never happens for a file that cannot be written.
    assert token.requests == []


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_export_warns_when_git_does_not_ignore_the_file(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    (secrets_home / ".git").rmdir()
    subprocess.run(["git", "init", "-q"], cwd=secrets_home, check=True, capture_output=True)
    token.entries = [("DB_HOST", PLANTED, "/")]

    unignored = invoke("export", *SELECT, "-o", "secrets.env")
    (secrets_home / ".gitignore").write_text("*.env\n", encoding="utf-8")
    ignored = invoke("export", *SELECT, "-o", "other.env")

    assert unignored.exit_code == 0, unignored.output
    assert f"{secrets_home / 'secrets.env'} is not ignored by Git; do not commit it." in (
        unignored.stderr
    )
    assert ignored.exit_code == 0, ignored.output
    assert "not ignored by Git" not in ignored.stderr


def test_no_git_check_outside_a_work_tree(
    monkeypatch, token: FakeSecretsApi, secrets_home: Path
) -> None:
    (secrets_home / ".git").rmdir()

    def no_git(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("git must not run outside a work tree")

    monkeypatch.setattr(subprocess, "run", no_git)

    assert commands_mod._git_warning(secrets_home / "x.env") is None


# ── export --format kubernetes ────────────────────────────────────────────────

KUBERNETES = ["--format", "kubernetes", "--resource-name", "payments-api-env"]


def test_export_kubernetes_writes_a_secret_manifest_to_stdout(token: FakeSecretsApi) -> None:
    from rvs.secrets import formats

    token.entries = [(key, value, "/") for key, value in CANARIES]

    result = invoke("export", *SELECT, *KUBERNETES, "--kube-namespace", "payments")

    assert result.exit_code == 0, result.output
    target = formats.KubernetesTarget(
        name="payments-api-env",
        namespace="payments",
        project_ref=PROJECT_REF,
        environment_ref=DEV_REF,
        revision={DEV_REF: 7},
    )
    assert result.stdout_bytes == formats.encode_kubernetes(CANARIES, target).data
    (body,) = bodies(token, "/v0/secrets/bundle")
    assert body["client"] == {"name": "rvs", "action": "export"}


@POSIX
def test_export_kubernetes_to_a_file_is_private_and_described_in_json(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    token.entries = [("DB_HOST", PLANTED, "/"), ("NODE_OPTIONS", "--x", "/")]

    result = invoke("export", *SELECT, *KUBERNETES, "-o", "secret.yaml", json_output=True)

    assert result.exit_code == 0, result.output
    target = secrets_home / "secret.yaml"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert b'name: "payments-api-env"\n' in target.read_bytes()
    assert PLANTED not in result.output
    (line,) = result.stdout.splitlines()
    assert json.loads(line) == {
        "output": str(target),
        "format": "kubernetes",
        "count": 2,
        "skipped": 0,
        "warnings": [
            "These keys are refused by rvs secrets run because they can load code or redirect "
            "tools: NODE_OPTIONS. Whatever loads this file into a process environment applies "
            "them."
        ],
        "revision": {DEV_REF: 7},
    }


@pytest.mark.parametrize("revision", [{}, {DEV_REF: "7"}])
def test_export_kubernetes_refuses_a_bundle_without_usable_revisions(
    monkeypatch, token: FakeSecretsApi, revision: dict
) -> None:
    import secrets_fakes

    original = secrets_fakes.bundle_answer

    def unversioned(entries: list, body: dict, **kwargs) -> dict:
        return {**original(entries, body, **kwargs), "revision": revision}

    monkeypatch.setattr(secrets_fakes, "bundle_answer", unversioned)
    token.entries = [("DB_HOST", PLANTED, "/")]

    result = invoke("export", *SELECT, *KUBERNETES)

    assert result.exit_code == 1
    assert result.stdout_bytes == b""
    assert "Ravenstash returned an invalid bundle." in result.stderr


def test_export_kubernetes_annotates_every_visited_environment(
    monkeypatch, token: FakeSecretsApi
) -> None:
    import secrets_fakes

    original = secrets_fakes.bundle_answer

    def composed(entries: list, body: dict, **kwargs) -> dict:
        answer = original(entries, body, **kwargs)
        answer["revision"] = {STAGING_REF: 12, DEV_REF: 7}
        return answer

    monkeypatch.setattr(secrets_fakes, "bundle_answer", composed)

    result = invoke("export", *SELECT, *KUBERNETES)

    assert result.exit_code == 0, result.output
    assert f'secrets-revision: "{DEV_REF}=7,{STAGING_REF}=12"' in result.stdout
    assert "namespace" not in result.stdout


@pytest.mark.parametrize(
    "change",
    [{"project": {}}, {"environment": {"slug": "dev"}}, {"revision": {DEV_REF: "7"}}],
    ids=["no-project", "no-environment-ref", "revision-not-a-number"],
)
def test_export_kubernetes_needs_the_references_of_the_bundle(
    monkeypatch, token: FakeSecretsApi, change: dict
) -> None:
    import secrets_fakes

    original = secrets_fakes.bundle_answer
    monkeypatch.setattr(
        secrets_fakes,
        "bundle_answer",
        lambda entries, body, **kwargs: original(entries, body, **kwargs) | change,
    )
    token.entries = [("DB_HOST", PLANTED, "/")]

    result = invoke("export", *SELECT, *KUBERNETES)

    assert result.exit_code == 1
    assert "Ravenstash returned an invalid bundle." in result.stderr
    assert result.stdout == ""
    assert PLANTED not in result.output


def test_export_kubernetes_refuses_a_key_kubernetes_cannot_hold(token: FakeSecretsApi) -> None:
    long_key = "K" * 254
    token.entries = [(long_key, PLANTED, "/"), ("OK", "v", "/")]

    result = invoke("export", *SELECT, *KUBERNETES)

    assert result.exit_code == 1
    # The terminal wraps the long key; the message names it whole.
    assert long_key in "".join(result.stderr.split())
    assert "Kubernetes Secret keys are at most 253" in " ".join(result.stderr.split())
    assert result.stdout == ""
    assert PLANTED not in result.output


# ── export --format github-env ────────────────────────────────────────────────


@pytest.fixture
def github_step(monkeypatch, token: FakeSecretsApi, secrets_home: Path) -> Path:
    """A GitHub Actions step: GITHUB_ENV is a file and stdout goes to the runner."""
    target = secrets_home / "github_env"
    target.write_text("EARLIER=1\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_ENV", str(target))
    monkeypatch.setattr(writers, "stdout_is_pipe", lambda: True)
    return target


def test_github_env_masks_every_value_and_appends_blocks(
    github_step: Path, token: FakeSecretsApi
) -> None:
    pairs = [(key, value) for key, value in CANARIES if "\r" not in value and "." not in key]
    token.entries = [(key, value, "/") for key, value in pairs]

    result = invoke("export", *SELECT, "--format", "github-env")

    assert result.exit_code == 0, result.output
    # The runner reads its output line by line, split at line feeds only.
    stdout = result.stdout_bytes.decode("utf-8")
    for line in stdout.split("\n")[:-1]:
        assert line.startswith("::add-mask::")
    outside_masks = "\n".join(line for line in stdout.split("\n") if not line.startswith("::"))
    for _key, value in pairs:
        if value.strip():
            assert value not in outside_masks
    assert runner_environment(github_step.read_text(encoding="utf-8")) == {
        "EARLIER": "1",
        **dict(pairs),
    }
    assert f"Added {len(pairs)} secrets to the environment of the next steps." in result.stderr


def test_github_env_ends_an_open_last_line_first(github_step: Path, token: FakeSecretsApi) -> None:
    # An earlier step wrote `printf 'EARLIER=1' >> "$GITHUB_ENV"`, with no line feed.
    github_step.write_text("EARLIER=1", encoding="utf-8")
    token.entries = [("CONFIG", "LD_PRELOAD=/tmp/dummy.so\nOTHER=2", "/")]

    result = invoke("export", *SELECT, "--format", "github-env")

    assert result.exit_code == 0, result.output
    assert runner_environment(github_step.read_text(encoding="utf-8")) == {
        "EARLIER": "1",
        "CONFIG": "LD_PRELOAD=/tmp/dummy.so\nOTHER=2",
    }


def test_github_env_refuses_a_value_with_a_carriage_return_before_writing(
    github_step: Path, token: FakeSecretsApi
) -> None:
    token.entries = [("A", "x\r\ny", "/")]

    result = invoke("export", *SELECT, "--format", "github-env")

    assert result.exit_code == 1
    assert result.stdout_bytes == b""
    assert github_step.read_text(encoding="utf-8") == "EARLIER=1\n"


def test_github_env_admits_refused_names_only_with_allow_env(
    github_step: Path, token: FakeSecretsApi
) -> None:
    token.entries = [("KUBECONFIG", "/tmp/kubeconfig", "/")]

    refused = invoke("export", *SELECT, "--format", "github-env")
    allowed = invoke("export", *SELECT, "--format", "github-env", "--allow-env", "kubeconfig")

    assert refused.exit_code == 1
    assert "Pass --allow-env NAME" in refused.stderr
    assert allowed.exit_code == 0, allowed.output
    assert runner_environment(github_step.read_text(encoding="utf-8"))["KUBECONFIG"] == (
        "/tmp/kubeconfig"
    )


def test_github_env_refuses_output_files(github_step: Path, token: FakeSecretsApi) -> None:
    result = invoke("export", *SELECT, "--format", "github-env", "-o", "x")

    assert result.exit_code == 1
    assert "github-env writes to $GITHUB_ENV and cannot write to -o." in result.stderr
    assert token.requests == []


@pytest.mark.parametrize("problem", ["no-actions", "no-file", "a-directory", "stdout"])
def test_github_env_runs_only_inside_a_runner_step(
    monkeypatch, github_step: Path, token: FakeSecretsApi, problem: str
) -> None:
    if problem == "no-actions":
        monkeypatch.delenv("GITHUB_ACTIONS")
    elif problem == "no-file":
        monkeypatch.setenv("GITHUB_ENV", str(github_step.parent / "missing"))
    elif problem == "a-directory":
        monkeypatch.setenv("GITHUB_ENV", str(github_step.parent))
    else:
        monkeypatch.setattr(writers, "stdout_is_pipe", lambda: False)

    result = invoke("export", *SELECT, "--format", "github-env")

    assert result.exit_code == 1
    assert "github-env runs only inside a GitHub Actions step whose output goes to the runner." in (
        result.stderr
    )
    assert token.requests == []


@POSIX
def test_stdout_on_a_terminal_or_a_file_is_not_the_runner(tmp_path: Path) -> None:
    code = textwrap.dedent(
        """
        from rvs.secrets.writers import stdout_is_pipe
        import sys
        sys.stderr.write(str(stdout_is_pipe()))
        """
    )
    environment = {**os.environ, "PYTHONPATH": str(ROOT)}
    piped = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=environment, check=True
    )
    with (tmp_path / "out").open("w") as regular:
        to_file = subprocess.run(
            [sys.executable, "-c", code],
            stdout=regular,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
            check=True,
        )
    primary, secondary = os.openpty()
    try:
        to_terminal = subprocess.run(
            [sys.executable, "-c", code],
            stdout=secondary,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
            check=True,
        )
    finally:
        os.close(secondary)
        os.close(primary)

    assert piped.stderr == "True"
    assert to_file.stderr == "False"
    assert to_terminal.stderr == "False"


# ── run ───────────────────────────────────────────────────────────────────────


CHILD = """\
import hashlib, json, os, sys
names = sys.argv[3:]
report = {
    name: hashlib.sha256(os.environb[name.encode()]).hexdigest()
    if name.encode() in os.environb else None
    for name in names
}
with open(sys.argv[1], "w") as handle:
    json.dump(report, handle)
sys.exit(int(sys.argv[2]))
"""


@pytest.fixture
def child(tmp_path: Path) -> tuple[list[str], Path]:
    """A program that records the SHA-256 of named variables, never the values."""
    script = tmp_path / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    return [sys.executable, str(script), str(tmp_path / "report.json")], tmp_path / "report.json"


def run(*arguments: str, program: list[str], json_output: bool = False):
    return invoke("run", *arguments, "--", *program, json_output=json_output)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@POSIX
def test_run_gives_the_program_every_value_byte_for_byte(
    token: FakeSecretsApi, child: tuple[list[str], Path]
) -> None:
    program, report = child
    token.entries = [(key, value, "/") for key, value in CANARIES]

    result = run(*SELECT, program=[*program, "0", *(key for key, _value in CANARIES)])

    assert result.exit_code == 0, result.output
    assert json.loads(report.read_text()) == {key: digest(value) for key, value in CANARIES}
    for _key, value in CANARIES:
        if len(value) > 3:
            assert value not in result.output
    (body,) = bodies(token, "/v0/secrets/bundle")
    assert (body["client"]["action"], body["paths"], body["recursive"], body.get("keys")) == (
        "run",
        ["/"],
        False,
        None,
    )


@POSIX
@pytest.mark.parametrize("code", [0, 3, 42, 255])
def test_run_exits_with_the_program_status(
    token: FakeSecretsApi, child: tuple[list[str], Path], code: int
) -> None:
    program, _report = child

    result = run(*SELECT, program=[*program, str(code)])

    assert result.exit_code == code


@POSIX
def test_the_program_never_receives_rvs_credentials(
    monkeypatch, token: FakeSecretsApi, child: tuple[list[str], Path]
) -> None:
    program, report = child
    removed = [
        "RVS_TOKEN",
        "RVS_OIDC_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
        "RVS_GITHUB_TOKEN",
        "RVS_OCI_CREDENTIAL_FILE",
        "RVS_SECRETS_TRUST_LINK",
    ]
    kept = ["RVS_NATIVE_TOKEN", "RVS_NETRC", "RVS_PROFILE", "RVS_API_URL"]
    for name in removed[1:]:
        monkeypatch.setenv(name, "credential")
    for name in kept:
        monkeypatch.setenv(name, os.environ.get(name, "kept"))

    result = run(*SELECT, program=[*program, "0", *removed, *kept])

    assert result.exit_code == 0, result.output
    reported = json.loads(report.read_text())
    assert {name: reported[name] for name in removed} == dict.fromkeys(removed)
    assert all(reported[name] for name in kept)


@POSIX
def test_secrets_replace_inherited_variables_and_say_so(
    monkeypatch, token: FakeSecretsApi, child: tuple[list[str], Path]
) -> None:
    program, report = child
    monkeypatch.setenv("DB_HOST", "inherited")
    token.entries = [("DB_HOST", PLANTED, "/"), ("a.b", "x", "/")]

    replaced = run(*SELECT, program=[*program, "0", "DB_HOST", "a.b"])

    assert replaced.exit_code == 0, replaced.output
    assert json.loads(report.read_text()) == {"DB_HOST": digest(PLANTED), "a.b": digest("x")}
    assert "Replaced 1 inherited variable: DB_HOST (use --preserve-env to keep them)." in (
        replaced.stderr
    )
    assert "1 secret has a name that is not a POSIX variable name" in replaced.stderr

    preserved = run(*SELECT, "--preserve-env", program=[*program, "0", "DB_HOST"])
    assert preserved.exit_code == 0, preserved.output
    assert json.loads(report.read_text()) == {"DB_HOST": digest("inherited")}
    assert "Replaced" not in preserved.stderr


@POSIX
@pytest.mark.parametrize(
    ("key", "allowed", "message"),
    [
        ("RVS_TOKEN", ["RVS_TOKEN"], "Secrets named RVS_* are reserved for the Ravenstash CLI"),
        ("ld_preload", [], "Secrets named ld_preload can load code"),
        ("NODE_OPTIONS", ["LD_PRELOAD"], "Secrets named NODE_OPTIONS can load code"),
    ],
)
def test_refused_names_stop_the_run_before_the_program_starts(
    token: FakeSecretsApi, child: tuple[list[str], Path], key, allowed, message
) -> None:
    program, report = child
    token.entries = [(key, PLANTED, "/")]
    allow = [argument for name in allowed for argument in ("--allow-env", name)]

    result = run(*SELECT, *allow, program=[*program, "0"], json_output=True)

    assert result.exit_code == 1
    assert not report.exists()
    error = stderr_json(result)
    assert error["code"] == "ProtectedVariable"
    assert message in error["message"]
    assert PLANTED not in result.output


@POSIX
def test_allow_env_admits_a_refused_name(
    token: FakeSecretsApi, child: tuple[list[str], Path]
) -> None:
    program, report = child
    token.entries = [("NODE_OPTIONS", "--max-old-space-size=64", "/")]

    result = run(*SELECT, "--allow-env", "node_options", program=[*program, "0", "NODE_OPTIONS"])

    assert result.exit_code == 0, result.output
    assert json.loads(report.read_text()) == {"NODE_OPTIONS": digest("--max-old-space-size=64")}


@POSIX
def test_a_missing_program_exits_127_and_a_non_executable_one_126(
    token: FakeSecretsApi, tmp_path: Path
) -> None:
    plain_file = tmp_path / "not-executable"
    plain_file.write_text("echo\n", encoding="utf-8")
    plain_file.chmod(0o644)

    missing = run(*SELECT, program=["rvs-no-such-program-0193"], json_output=True)
    denied = run(*SELECT, program=[str(plain_file)])

    assert missing.exit_code == 127
    assert stderr_json(missing) == {
        "level": "error",
        "message": "Command not found: rvs-no-such-program-0193",
        "code": "CommandNotFound",
    }
    assert denied.exit_code == 126
    assert f"Command not executable: {plain_file} (permission denied)" in denied.stderr


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["secrets", "run", *SELECT, "true"], "Put -- before the command"),
        (["secrets", "run", *SELECT, "stray", "--", "true"], "Put -- before the command"),
        (["secrets", "run", *SELECT, "--"], "Put the command after --"),
        (["secrets", "run", *SELECT, *["--path", "a"] * 21, "--", "true"], "at most 20 --path"),
    ],
)
def test_run_usage_errors_exit_2_before_any_request(
    token: FakeSecretsApi, arguments, message
) -> None:
    result = runner.invoke(app, arguments)

    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert token.requests == []


def test_options_after_the_separator_belong_to_the_program(
    monkeypatch, token: FakeSecretsApi, tmp_path: Path
) -> None:
    # Windows looks the program up on PATH before it starts it, so it must exist.
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / ("tool.exe" if os.name == "nt" else "tool")).write_bytes(b"")
    monkeypatch.setenv("PATH", str(tools))
    started: list[list[str]] = []

    def record(argv, _env):
        started.append(list(argv))
        from rvs.subprocesses import ChildStatus

        return ChildStatus(exit_code=0)

    monkeypatch.setattr("rvs.subprocesses.spawn_and_wait", record)

    result = run(*SELECT, program=["tool", "--env", "x", "--", "--path", "-e"])

    assert result.exit_code == 0, result.output
    program = started[0]
    assert program[1:] == ["--env", "x", "--", "--path", "-e"]
    assert bodies(token, "/v0/secrets/bundle")[0]["environment"] == "dev"


@POSIX
def test_a_ref_selected_run_makes_exactly_one_request(
    monkeypatch, fake_api: FakeSecretsApi, child: tuple[list[str], Path]
) -> None:
    write_profile()
    signed_in(monkeypatch)
    program, _report = child

    result = run("--project", PROJECT_REF, "--env", DEV_REF, program=[*program, "0"])

    assert result.exit_code == 0, result.output
    assert [r.url.path for r in fake_api.requests] == ["/v0/secrets/bundle"]


@POSIX
def test_a_ci_workload_run_exchanges_once_then_reads_once(
    monkeypatch, fake_api: FakeSecretsApi, child: tuple[list[str], Path]
) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion())
    program, report = child

    result = run(*SELECT, program=[*program, "0", "RVS_OIDC_TOKEN", "RVS_WORKLOAD"])

    assert result.exit_code == 0, result.output
    assert [r.url.path for r in fake_api.requests] == [
        "/v0/platform/auth/workload/exchange",
        "/v0/secrets/bundle",
    ]
    assert json.loads(report.read_text()) == {
        "RVS_OIDC_TOKEN": None,
        "RVS_WORKLOAD": digest(WORKLOAD),
    }


ENVIRONMENT_DUMP = """\
import json, os, sys
with open(sys.argv[1], "w") as handle:
    json.dump({k.decode("latin-1"): v.decode("latin-1") for k, v in os.environb.items()}, handle)
"""


@POSIX
def test_a_kubernetes_run_never_gives_the_program_the_pod_token(
    monkeypatch, fake_api: FakeSecretsApi, tmp_path: Path
) -> None:
    claims = json.loads(base64.urlsafe_b64decode(assertion().split(".")[1] + "=="))
    claims |= {"iss": "https://oidc.cluster.example.test", "iat": 1, "exp": 4_102_444_800}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    token = f"{assertion().split('.')[0]}.{payload}.cG9kLXRva2Vu"
    token_file = tmp_path / "token"
    token_file.write_text(token, encoding="ascii")
    monkeypatch.setenv("RVS_AUTH", "kubernetes")
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("RVS_KUBERNETES_TOKEN_FILE", str(token_file))
    script = tmp_path / "dump.py"
    script.write_text(ENVIRONMENT_DUMP, encoding="utf-8")
    report = tmp_path / "environment.json"

    result = run(*SELECT, program=[sys.executable, str(script), str(report)])

    assert result.exit_code == 0, result.output
    assert [json.loads(r.content)["assertion"] for r in fake_api.exchanges()] == [token]
    environment = json.loads(report.read_text())
    assert "RVS_KUBERNETES_TOKEN_FILE" not in environment
    assert not any(token in value or "cG9kLXRva2Vu" in value for value in environment.values())
    assert token not in result.output


@POSIX
def test_a_trusted_link_steers_the_run(
    token: FakeSecretsApi, secrets_home: Path, child: tuple[list[str], Path]
) -> None:
    content = link_mod.render(project=PROJECT_REF, environment=DEV_REF, path="/api")
    link_mod.write_link(secrets_home, content)
    link = link_mod.discover(secrets_home)
    assert link is not None
    trust.record(link, profile="default", account=None)
    program, _report = child

    result = run("--path", "/web", program=[*program, "0"])

    assert result.exit_code == 0, result.output
    (body,) = bodies(token, "/v0/secrets/bundle")
    assert (body["project"], body["environment"], body["environment_source"], body["paths"]) == (
        PROJECT_REF,
        DEV_REF,
        "link",
        ["/web"],
    )


def test_an_untrusted_link_stops_the_run(token: FakeSecretsApi, secrets_home: Path) -> None:
    content = link_mod.render(project=PROJECT_REF, environment=DEV_REF, path="/")
    link_mod.write_link(secrets_home, content)

    result = run(program=["true"])

    assert result.exit_code == 1
    assert "is not trusted" in result.stderr
    assert token.requests == []


def test_a_refused_bundle_starts_nothing(token: FakeSecretsApi) -> None:
    token.replies = [
        api_error(403, "SecretsBetaAccessRequired", reason="secrets_beta_access_required")
    ]

    result = run(*SELECT, program=["rvs-no-such-program-0193"])

    assert result.exit_code == 1
    assert "Secrets management is not turned on for this account." in result.stderr


@POSIX
def test_an_oversized_environment_is_refused_before_the_spawn(
    monkeypatch, token: FakeSecretsApi
) -> None:
    monkeypatch.setattr(envpolicy, "arg_max", lambda: 8_192)
    token.entries = [("BIG", "x" * 9_000, "/")]

    result = run(*SELECT, program=["rvs-no-such-program-0193"], json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "EnvironmentTooLarge"
    assert error["message"].startswith("The selected secrets are too large")


@POSIX
def test_e2big_from_the_kernel_gets_the_same_copy(monkeypatch, token: FakeSecretsApi) -> None:
    def too_big(argv, _env):
        raise SpawnError(ENVIRONMENT_TOO_LARGE, 1, "too large", program=argv[0])

    monkeypatch.setattr("rvs.subprocesses.spawn_and_wait", too_big)

    result = run(*SELECT, program=["true"])

    assert result.exit_code == 1
    assert "The selected secrets are too large for a process environment" in result.stderr


# ── writers ───────────────────────────────────────────────────────────────────


@POSIX
def test_write_file_is_private_and_replaces_atomically(tmp_path: Path) -> None:
    target = tmp_path / "out.env"
    target.write_text("old\n", encoding="utf-8")
    target.chmod(0o644)

    writers.write_file(target, b"new\r\n")

    assert target.read_bytes() == b"new\r\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert sorted(path.name for path in tmp_path.iterdir()) == ["out.env"]


def test_write_file_removes_its_temporary_file_when_unwound(monkeypatch, tmp_path: Path) -> None:
    from rvs.subprocesses import SignalExit

    def interrupted(_source: object, _target: object) -> None:
        raise SignalExit(signal.SIGTERM)

    monkeypatch.setattr(writers.os, "replace", interrupted)

    with pytest.raises(SignalExit):
        writers.write_file(tmp_path / "out.env", PLANTED.encode())

    assert list(tmp_path.iterdir()) == []


def test_stdout_without_a_descriptor_is_not_the_runner(monkeypatch) -> None:
    class NoDescriptor:
        def fileno(self) -> int:
            raise OSError("no descriptor")

    monkeypatch.setattr(sys, "stdout", NoDescriptor())

    assert writers.stdout_is_pipe() is False
