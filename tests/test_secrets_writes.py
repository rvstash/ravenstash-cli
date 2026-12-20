"""`rvs secrets set`, `delete`, `rollback`, `history`, `change` and `import` against a fake API."""

import json
from pathlib import Path
from typing import TYPE_CHECKING

import httpx2 as httpx
import pytest
from rvs import client as client_mod
from rvs.cli import app
from rvs.secrets import changes, commands
from rvs.secrets import context as context_mod
from rvs.secrets.selection import Selection
from secrets_fakes import DEV_REF, PERSONAL_PAT, PROJECT_REF, stderr_json, stdout_json
from typer.testing import CliRunner


if TYPE_CHECKING:
    from secrets_fakes import FakeSecretsApi


runner = CliRunner()
SELECT = ["--project", PROJECT_REF, "--env", "dev"]
PLANTED = "planted-value-0193d0e2"
WHERE = f"{PROJECT_REF} / dev : /"
CHANGE_SETS = "/v0/secrets/change-sets"


@pytest.fixture
def token(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    monkeypatch.setattr(client_mod.time, "sleep", lambda _seconds: None)
    return fake_api


@pytest.fixture
def terminal(monkeypatch) -> None:
    """A person at a terminal answers questions."""
    monkeypatch.setattr(context_mod, "interactive", lambda: True)
    monkeypatch.setattr(commands, "interactive", lambda: True)


def invoke(*arguments: str, json_output: bool = False, input: str | bytes | None = None):
    root = ["--json"] if json_output else []
    return runner.invoke(app, [*root, "secrets", *arguments], input=input)


def paths(fake: FakeSecretsApi) -> list[str]:
    return [r.url.path for r in fake.secrets_requests()]


def assert_no_value_shown(result, *values: str) -> None:
    for value in (PLANTED, *values):
        assert value not in result.stdout
        assert value not in result.stderr


# ── set ───────────────────────────────────────────────────────────────────────


def test_set_reads_stdin_drops_line_ends_and_applies_once(token: FakeSecretsApi) -> None:
    result = invoke("set", "DB_PASSWORD", "--stdin", *SELECT, input=f"{PLANTED}\r\n\n")

    assert result.exit_code == 0, result.output
    assert f"Created DB_PASSWORD in {WHERE} (version 1)." in result.stdout
    assert_no_value_shown(result)
    [body] = token.change_set_bodies()
    key = body.pop("idempotency_key")
    assert len(key) == 36 and key.count("-") == 4
    assert body == {
        "project": PROJECT_REF,
        "environment": "dev",
        "environment_source": "flag",
        "dry_run": False,
        "client": {"name": "rvs", "action": "set"},
        "items": [{"op": "secret.set", "path": "/", "key": "DB_PASSWORD", "value": PLANTED}],
    }
    assert token.current("DB_PASSWORD") == PLANTED


def test_set_sends_the_comment_message_and_folder(token: FakeSecretsApi) -> None:
    result = invoke(
        "set",
        "API_KEY",
        "--stdin",
        "--comment",
        "rotated monthly",
        "--message",
        "rotate",
        "--path",
        "api/",
        "--create-path",
        *SELECT,
        input=PLANTED,
    )

    assert result.exit_code == 0, result.output
    [body] = token.change_set_bodies()
    assert body["message"] == "rotate"
    assert body["items"] == [
        {
            "op": "secret.set",
            "path": "/api",
            "key": "API_KEY",
            "value": PLANTED,
            "comment": "rotated monthly",
            "create_path": True,
        }
    ]
    assert f"{PROJECT_REF} / dev : /api" in result.stdout


@pytest.mark.parametrize(
    "arguments",
    [
        ["DB_PASSWORD", PLANTED],
        [f"DB_PASSWORD={PLANTED}"],
        ["DB_PASSWORD", "--stdin", PLANTED],
        ["DB_PASSWORD", "--", PLANTED],
        ["DB_PASSWORD", f"--{PLANTED}"],
        ["DB_PASSWORD", f"-x{PLANTED}"],
        ["DB_PASSWORD=", "--stdin"],
    ],
)
@pytest.mark.parametrize("json_output", [False, True])
def test_values_on_the_command_line_are_refused_without_echo(
    token: FakeSecretsApi, arguments: list[str], json_output: bool
) -> None:
    result = invoke("set", *arguments, *SELECT, json_output=json_output, input="x")

    assert result.exit_code == 2, result.output
    assert_no_value_shown(result)
    assert token.requests == []
    if json_output:
        error = stderr_json(result)
        assert error["code"] == "ValueOnCommandLine"
        assert error["message"] == changes.VALUE_ON_COMMAND_LINE_MESSAGE
    else:
        assert "never accepted on the command line" in result.stderr


def test_the_set_usage_line_does_not_offer_values(token: FakeSecretsApi) -> None:
    result = invoke("set", "--help")

    assert result.exit_code == 0
    assert "VALUES" not in result.stdout.upper().replace("VALUES ARE NEVER", "")
    assert "KEY" in result.stdout


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--stdin", "--file", "value.txt"], "Pass --stdin or --file, not both."),
        (["--keep-value"], "--keep-value changes only the comment"),
        (["--keep-value", "--comment", "c", "--stdin"], "--keep-value sends no value"),
        (["--message", "m" * 501, "--stdin"], "--message is longer than 500 characters."),
        (["--comment", "c" * 10_001, "--stdin"], "--comment is longer than 10,000 characters."),
    ],
)
def test_set_usage_errors_exit_2_before_anything_is_read(
    token: FakeSecretsApi, arguments: list[str], message: str
) -> None:
    result = invoke("set", "DB_PASSWORD", *arguments, *SELECT, input=PLANTED)

    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert token.requests == []


def test_a_bad_key_is_a_usage_error(token: FakeSecretsApi) -> None:
    result = invoke("set", "1BAD", "--stdin", *SELECT, input=PLANTED, json_output=True)

    assert result.exit_code == 2
    assert stderr_json(result)["code"] == "KeyInvalid"
    assert token.requests == []


@pytest.mark.parametrize(
    "arguments",
    [["get"], ["set", "--stdin"], ["rollback", "--to", "1"], ["history"]],
    ids=["get", "set", "rollback", "history"],
)
def test_every_key_argument_is_checked_the_same_way(
    token: FakeSecretsApi, arguments: list[str]
) -> None:
    result = invoke(arguments[0], "1BAD", *arguments[1:], *SELECT, input=PLANTED, json_output=True)

    assert result.exit_code == 2
    assert stderr_json(result)["code"] == "KeyInvalid"
    assert stderr_json(result)["message"] == (
        "KEY must be a secret name: up to 255 letters, digits, '_', '.' or '-', starting with "
        "a letter or '_'."
    )
    assert token.requests == []


def test_stdin_from_a_terminal_is_refused(monkeypatch, token: FakeSecretsApi) -> None:
    monkeypatch.setattr(changes, "is_terminal", lambda _stream: True)

    result = invoke("set", "DB_PASSWORD", "--stdin", *SELECT)

    assert result.exit_code == 2
    assert "--stdin needs piped input; omit it to be prompted." in result.stderr
    assert token.requests == []


def test_a_file_value_keeps_every_byte(token: FakeSecretsApi, secrets_home: Path) -> None:
    raw = "\ufeffline one\r\nline two\n\n".encode()
    (secrets_home / "value.txt").write_bytes(raw)

    result = invoke("set", "CERT", "--file", "value.txt", *SELECT)

    assert result.exit_code == 0, result.output
    assert token.change_set_bodies()[0]["items"][0]["value"] == raw.decode("utf-8")


def test_an_unreadable_file_names_it(token: FakeSecretsApi) -> None:
    result = invoke("set", "CERT", "--file", "missing.txt", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "InputInvalid"
    assert error["message"].startswith("Could not read missing.txt (")
    assert token.change_set_bodies() == []


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"caf\xe9", "is not valid UTF-8"),
        (b"a\x00b", "contains a NUL character"),
        (b"x" * 65_537, "larger than 65,536 bytes"),
    ],
)
def test_file_values_must_be_utf8_without_nul_and_within_the_cap(
    token: FakeSecretsApi, secrets_home: Path, data: bytes, message: str
) -> None:
    (secrets_home / "value.txt").write_bytes(data)

    result = invoke("set", "CERT", "--file", "value.txt", *SELECT)

    assert result.exit_code == 1
    assert message in result.stderr
    assert token.change_set_bodies() == []


def test_a_value_of_exactly_the_cap_is_sent(token: FakeSecretsApi, secrets_home: Path) -> None:
    (secrets_home / "value.txt").write_bytes(b"x" * 65_536)

    result = invoke("set", "BIG", "--file", "value.txt", *SELECT)

    assert result.exit_code == 0, result.output
    assert len(token.change_set_bodies()[0]["items"][0]["value"]) == 65_536


def test_stdin_above_the_cap_is_refused(token: FakeSecretsApi) -> None:
    result = invoke("set", "BIG", "--stdin", *SELECT, input=b"x" * 65_537 + b"\n")

    assert result.exit_code == 1
    assert "65,537 bytes; the limit is 65,536" in result.stderr
    assert token.change_set_bodies() == []


def test_set_prompts_with_hidden_input(monkeypatch, token: FakeSecretsApi) -> None:
    prompts: list[str] = []
    monkeypatch.setattr(changes, "can_prompt", lambda: True)

    def getpass(prompt: str) -> str:
        prompts.append(prompt)
        return PLANTED

    monkeypatch.setattr("getpass.getpass", getpass)

    result = invoke("set", "DB_PASSWORD", *SELECT)

    assert result.exit_code == 0, result.output
    assert prompts == ["Value for DB_PASSWORD (input hidden): "]
    assert token.change_set_bodies()[0]["items"][0]["value"] == PLANTED
    assert_no_value_shown(result)


def test_a_long_typed_value_is_refused(monkeypatch, token: FakeSecretsApi) -> None:
    monkeypatch.setattr(changes, "can_prompt", lambda: True)
    monkeypatch.setattr("getpass.getpass", lambda _prompt: "x" * 1_000)

    result = invoke("set", "DB_PASSWORD", *SELECT)

    assert result.exit_code == 1
    assert "use --file or --stdin" in result.stderr
    assert token.change_set_bodies() == []


def test_a_typed_value_of_999_bytes_is_sent(monkeypatch, token: FakeSecretsApi) -> None:
    monkeypatch.setattr(changes, "can_prompt", lambda: True)
    monkeypatch.setattr("getpass.getpass", lambda _prompt: "x" * 999)

    result = invoke("set", "DB_PASSWORD", *SELECT)

    assert result.exit_code == 0, result.output


def test_without_a_terminal_set_needs_stdin_or_a_file(token: FakeSecretsApi) -> None:
    result = invoke("set", "DB_PASSWORD", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "InputInvalid"
    assert "--stdin" in error["message"] and "--file" in error["message"]
    assert token.requests == []


def test_keep_value_changes_only_the_comment(token: FakeSecretsApi) -> None:
    token.store("DB_HOST", PLANTED)

    result = invoke("set", "DB_HOST", "--comment", "", "--keep-value", *SELECT)

    assert result.exit_code == 0, result.output
    assert token.change_set_bodies()[0]["items"] == [
        {"op": "secret.set", "path": "/", "key": "DB_HOST", "comment": ""}
    ]
    assert f"Updated the comment of DB_HOST in {WHERE} (version 2)." in result.stdout
    assert token.current("DB_HOST") == PLANTED


def test_an_unchanged_value_says_so(token: FakeSecretsApi) -> None:
    token.store("DB_HOST", PLANTED)

    result = invoke("set", "DB_HOST", "--stdin", *SELECT, input=PLANTED)

    assert result.exit_code == 0, result.output
    assert f"Unchanged DB_HOST in {WHERE} (version 1)." in result.stdout


def test_a_credential_that_cannot_read_values_always_updates(token: FakeSecretsApi) -> None:
    token.store("DB_HOST", PLANTED)
    token.value_read = False

    result = invoke("set", "DB_HOST", "--stdin", *SELECT, input=PLANTED)

    assert result.exit_code == 0, result.output
    assert f"Updated DB_HOST in {WHERE} (version 2)." in result.stdout


def test_set_json_names_the_change_set_never_the_value(token: FakeSecretsApi) -> None:
    result = invoke("set", "DB_PASSWORD", "--stdin", *SELECT, input=PLANTED, json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown == {
        "change_set": shown["change_set"],
        "environment": {"ref": DEV_REF, "slug": "dev"},
        "dry_run": False,
        "replayed": False,
        "revision": 8,
        "items": [
            {
                "ordinal": 0,
                "op": "secret.set",
                "path": "/",
                "key": "DB_PASSWORD",
                "outcome": "created",
                "before_version": None,
                "after_version": 1,
                "after_kind": "literal",
            }
        ],
    }
    assert shown["change_set"].startswith("sc_")
    assert_no_value_shown(result)


def test_a_case_only_match_without_a_terminal_names_both_spellings(
    token: FakeSecretsApi,
) -> None:
    token.store("DB_HOST", "old")

    result = invoke("set", "db_host", "--stdin", *SELECT, input=PLANTED, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "KeyCaseConflict"
    assert error["message"] == (
        "A secret named DB_HOST already exists at dev:/ (you typed db_host). Run again with "
        "--yes to update DB_HOST; it keeps its name."
    )
    assert len(token.change_set_bodies()) == 1
    assert token.current("DB_HOST") == "old"


def test_a_confirmed_case_only_match_resends_with_a_new_key(
    token: FakeSecretsApi, terminal: None, secrets_home: Path
) -> None:
    token.store("DB_HOST", "old")
    (secrets_home / "value.txt").write_text(PLANTED, encoding="utf-8")

    result = invoke("set", "db_host", "--file", "value.txt", *SELECT, input="y\n")

    assert result.exit_code == 0, result.output
    assert "A secret named DB_HOST already exists at dev:/ (you typed db_host)" in result.stderr
    first, second = token.change_set_bodies()
    assert "allow_case_mismatch" not in first["items"][0]
    assert second["items"][0]["allow_case_mismatch"] is True
    assert first["idempotency_key"] != second["idempotency_key"]
    assert f"Updated DB_HOST in {WHERE} (version 2)." in result.stdout
    assert "Stored as DB_HOST; you typed db_host." in result.stderr
    assert token.current("db_host") == PLANTED


def test_a_declined_case_only_match_changes_nothing(
    token: FakeSecretsApi, terminal: None, secrets_home: Path
) -> None:
    token.store("DB_HOST", "old")
    (secrets_home / "value.txt").write_text(PLANTED, encoding="utf-8")

    result = invoke("set", "db_host", "--file", "value.txt", *SELECT, input="n\n")

    assert result.exit_code == 1
    assert "Cancelled." in result.stderr
    assert len(token.change_set_bodies()) == 1
    assert token.current("DB_HOST") == "old"


def test_yes_allows_a_case_only_match_at_once(token: FakeSecretsApi) -> None:
    token.store("DB_HOST", "old")

    result = invoke("set", "db_host", "--stdin", "--yes", *SELECT, input=PLANTED)

    assert result.exit_code == 0, result.output
    [body] = token.change_set_bodies()
    assert body["items"][0]["allow_case_mismatch"] is True


def test_a_write_retried_after_a_lost_answer_reuses_its_key(token: FakeSecretsApi) -> None:
    token.fail_after_apply = 1

    result = invoke("set", "DB_PASSWORD", "--stdin", *SELECT, input=PLANTED, json_output=True)

    assert result.exit_code == 0, result.output
    sent = [r for r in token.secrets_requests() if r.url.path == CHANGE_SETS]
    assert len(sent) == 2
    assert sent[0].content == sent[1].content
    assert sent[0].headers["X-Request-Id"] == sent[1].headers["X-Request-Id"]
    shown = stdout_json(result)
    assert shown["replayed"] is True
    assert shown["change_set"] == next(iter(token.applied.values()))["change_set"]["ref"]
    assert token.stored[("/", "db_password")]["versions"] == [PLANTED]


def test_no_planted_key_or_value_reaches_a_url(token: FakeSecretsApi) -> None:
    result = invoke("set", "PLANTED_KEY_0193", "--stdin", *SELECT, input=PLANTED)

    assert result.exit_code == 0, result.output
    for request in token.requests:
        assert "PLANTED_KEY_0193" not in str(request.url)
        assert PLANTED not in str(request.url)


# ── delete ────────────────────────────────────────────────────────────────────


def test_delete_previews_then_applies_at_the_previewed_revision(token: FakeSecretsApi) -> None:
    token.store("A", "1")
    token.store("B", "2")

    result = invoke("delete", "A", "b", "--yes", "--message", "cleanup", *SELECT)

    assert result.exit_code == 0, result.output
    preview, applied = token.change_set_bodies()
    assert preview["dry_run"] is True
    assert "idempotency_key" not in preview and "expected_revision" not in preview
    assert applied["dry_run"] is False
    assert applied["expected_revision"] == 7
    assert applied["message"] == preview["message"] == "cleanup"
    assert applied["items"] == [
        {"op": "secret.delete", "path": "/", "key": "A"},
        {"op": "secret.delete", "path": "/", "key": "b"},
    ]
    assert f"Deleted 2 secrets (A, B) from {WHERE} (change set sc_" in result.stdout
    assert token.current("A") is None and token.current("B") is None


def test_delete_without_a_terminal_needs_yes_after_the_preview(token: FakeSecretsApi) -> None:
    token.store("A", "1")

    result = invoke("delete", "A", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "ConfirmationRequired"
    assert error["message"] == (f"Delete 1 secret (A) from {WHERE} needs confirmation. Pass --yes.")
    assert len(token.change_set_bodies()) == 1
    assert token.current("A") == "1"


def test_delete_asks_and_shows_how_to_restore(token: FakeSecretsApi, terminal: None) -> None:
    token.store("A", "1")

    result = invoke("delete", "A", *SELECT, input="y\n")

    assert result.exit_code == 0, result.output
    assert "They can be restored with rvs secrets rollback" in result.stderr
    assert f"Delete 1 secret (A) from {WHERE}? [y/N]" in result.stderr
    assert token.current("A") is None


def test_a_declined_delete_changes_nothing(token: FakeSecretsApi, terminal: None) -> None:
    token.store("A", "1")

    result = invoke("delete", "A", *SELECT, input="n\n")

    assert result.exit_code == 1
    assert "Cancelled." in result.stderr
    assert len(token.change_set_bodies()) == 1


def test_delete_of_a_missing_key_stops_before_the_question(
    token: FakeSecretsApi, terminal: None
) -> None:
    token.store("A", "1")

    result = invoke("delete", "A", "NOPE", *SELECT, input="y\n", json_output=False)

    assert result.exit_code == 1
    assert "Nothing was changed; the preview refused these items:" in result.stderr
    assert "NOPE at /: missing" in result.stderr
    assert "[y/N]" not in result.stderr
    assert len(token.change_set_bodies()) == 1
    assert token.current("A") == "1"


def test_delete_refuses_names_that_differ_only_by_case(token: FakeSecretsApi) -> None:
    result = invoke("delete", "A", "a", *SELECT)

    assert result.exit_code == 2
    assert "A and a name the same secret" in result.stderr
    assert token.requests == []


def test_a_change_after_the_preview_is_a_revision_conflict(token: FakeSecretsApi) -> None:
    token.store("A", "1")

    def someone_else_writes() -> None:
        token.revision += 1

    token.on_dry_run = someone_else_writes

    result = invoke("delete", "A", "--yes", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "RevisionConflict"
    assert error["message"] == "The environment changed after the preview; run the command again."
    assert len(token.change_set_bodies()) == 2
    assert token.current("A") == "1"


def test_delete_json_lists_the_items(token: FakeSecretsApi) -> None:
    token.store("A", "1")

    result = invoke("delete", "A", "--yes", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown["revision"] == 8
    assert shown["items"] == [
        {
            "ordinal": 0,
            "op": "secret.delete",
            "path": "/",
            "key": "A",
            "outcome": "deleted",
            "before_version": 1,
            "after_version": 2,
        }
    ]


# ── rollback ──────────────────────────────────────────────────────────────────


def test_rollback_writes_the_old_version_as_a_new_one(token: FakeSecretsApi) -> None:
    token.store("A", "first", "second")

    result = invoke("rollback", "A", "--to", "1", "--yes", *SELECT)

    assert result.exit_code == 0, result.output
    preview, applied = token.change_set_bodies()
    assert preview["items"] == [{"op": "secret.rollback", "path": "/", "key": "A", "to_version": 1}]
    assert applied["expected_revision"] == 7
    assert f"Rolled back A to version 1 in {WHERE} (version 3)." in result.stdout
    assert token.current("A") == "first"


def test_rollback_asks_with_the_version_it_writes(token: FakeSecretsApi) -> None:
    token.store("A", "first", "second")

    result = invoke("rollback", "A", "--to", "1", *SELECT)

    assert result.exit_code == 1
    assert "Roll back A to version 1 (this writes version 3) needs confirmation." in result.stderr


def test_rollback_to_a_deletion_deletes(token: FakeSecretsApi) -> None:
    token.store("A", "first", None, "third")

    result = invoke("rollback", "a", "--to", "2", "--yes", *SELECT)

    assert result.exit_code == 0, result.output
    assert "Rolled back A to version 2, which deleted it" in result.stdout
    assert token.current("A") is None


def test_rollback_to_a_missing_version_points_to_history(token: FakeSecretsApi) -> None:
    token.store("A", "first")

    result = invoke("rollback", "A", "--to", "9", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "NotFound"
    assert error["message"] == "A has no version 9. See rvs secrets history A."
    assert len(token.change_set_bodies()) == 1


def test_rollback_needs_a_positive_version(token: FakeSecretsApi) -> None:
    result = invoke("rollback", "A", "--to", "0", *SELECT)

    assert result.exit_code == 2
    assert token.requests == []


# ── history ───────────────────────────────────────────────────────────────────


def test_history_lists_versions_newest_first_without_values(token: FakeSecretsApi) -> None:
    token.store("A", PLANTED, "second-planted-value", None)

    result = invoke("history", "A", *SELECT)

    assert result.exit_code == 0, result.output
    assert_no_value_shown(result, "second-planted-value")
    body = json.loads(token.secrets_requests()[0].content)
    assert body == {
        "project": PROJECT_REF,
        "environment": "dev",
        "environment_source": "flag",
        "path": "/",
        "key": "A",
        "limit": 50,
    }
    for text in ("VERSION", "deleted", "updated", "created", "sc_b2345678", "alice"):
        assert text in result.stdout
    assert result.stdout.index("deleted") < result.stdout.index("created")


def test_history_json(token: FakeSecretsApi) -> None:
    token.store("A", PLANTED)

    result = invoke("history", "A", "--limit", "5", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    assert stdout_json(result) == {
        "key": "A",
        "path": "/",
        "items": [
            {
                "version": 1,
                "action": "created",
                "kind": "literal",
                "fields_written": ["value"],
                "change_set": "sc_b2345678",
                "actor": {"type": "user", "ref": "us_23456789", "label": "alice"},
                "credential_kind": "cli_session",
                "created_at": "2026-12-10T09:30:00Z",
            }
        ],
    }
    assert json.loads(token.secrets_requests()[0].content)["limit"] == 5


def test_history_of_a_missing_secret_suggests_a_recursive_list(token: FakeSecretsApi) -> None:
    result = invoke("history", "NOPE", *SELECT, "--path", "/api", json_output=True)

    assert result.exit_code == 1
    assert stderr_json(result)["message"] == (
        "No secret named NOPE at dev:/api. It may be in another folder: rvs secrets list "
        "--recursive."
    )


def test_history_with_no_versions_says_so(token: FakeSecretsApi) -> None:
    token.history = []

    result = invoke("history", "A", *SELECT)

    assert result.exit_code == 0
    assert "A has no versions at dev:/." in result.stdout


@pytest.mark.parametrize("limit", ["0", "101"])
def test_history_limit_is_bounded(token: FakeSecretsApi, limit: str) -> None:
    result = invoke("history", "A", "--limit", limit, *SELECT)

    assert result.exit_code == 2
    assert token.requests == []


# ── change list, show, revert ─────────────────────────────────────────────────


def change_set(ref: str, **overrides: object) -> dict:
    """A change set summary, as `GET /change-sets` lists it: no message, no items."""
    found = {
        "ref": ref,
        "environment": {"ref": DEV_REF, "slug": "dev"},
        "source": "api",
        "client": {"name": "rvs", "action": "import"},
        "actor": {"type": "user", "ref": "us_23456789", "label": "alice"},
        "credential_kind": "cli_session",
        "item_count": 2,
        "resulting_revision": 8,
        "reverts_change_set_ref": None,
        "created_at": "2026-12-10T09:30:00Z",
    }
    return found | overrides


def detail(ref: str) -> dict:
    return change_set(ref) | {
        "message": "rvs secrets import",
        "items": [
            {
                "ordinal": 0,
                "op": "secret.set",
                "path": "/",
                "key": "A",
                "outcome": "created",
                "before_version": None,
                "after_version": 1,
            },
            {
                "ordinal": 1,
                "op": "secret.delete",
                "path": "/api",
                "key": "B",
                "outcome": "deleted",
                "before_version": 3,
                "after_version": 4,
            },
        ],
    }


def test_change_list_names_the_environment_by_ref(token: FakeSecretsApi) -> None:
    token.change_sets = [
        change_set("sc_c2345678", reverts_change_set_ref="sc_b2345678"),
        change_set("sc_b2345678"),
    ]

    result = invoke("change", "list", *SELECT)

    assert result.exit_code == 0, result.output
    listed = [r for r in token.secrets_requests() if r.url.path == CHANGE_SETS]
    assert dict(listed[0].url.params) == {
        "project_ref": PROJECT_REF,
        "environment_ref": DEV_REF,
        "limit": "20",
    }
    assert "sc_c2345678" in result.stdout and "reverts sc_b2345678" in result.stdout
    assert "api (rvs import)" in result.stdout


def test_change_list_json(token: FakeSecretsApi) -> None:
    token.change_sets = [change_set("sc_b2345678")]

    result = invoke("change", "list", "--limit", "5", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    assert stdout_json(result) == {
        "items": [
            {
                "ref": "sc_b2345678",
                "environment": {"ref": DEV_REF, "slug": "dev"},
                "source": "api",
                "client": {"name": "rvs", "action": "import"},
                "actor": {"type": "user", "ref": "us_23456789", "label": "alice"},
                "credential_kind": "cli_session",
                "item_count": 2,
                "resulting_revision": 8,
                "reverts": None,
                "created_at": "2026-12-10T09:30:00Z",
            }
        ]
    }


def test_an_empty_change_list_says_so(token: FakeSecretsApi) -> None:
    result = invoke("change", "list", *SELECT)

    assert result.exit_code == 0
    assert "No change sets in platform/payments-api / dev." in result.stdout


def test_change_show_lists_items_without_values(token: FakeSecretsApi) -> None:
    token.details["sc_b2345678"] = detail("sc_b2345678")

    result = invoke("change", "show", "sc_b2345678")

    assert result.exit_code == 0, result.output
    assert paths(token) == ["/v0/secrets/change-sets/sc_b2345678"]
    for text in ("sc_b2345678", "dev (se_4nhx8r2w)", "alice", "rvs secrets import", "3 -> 4"):
        assert text in result.stdout


def test_change_show_json_has_the_items(token: FakeSecretsApi) -> None:
    token.details["sc_b2345678"] = detail("sc_b2345678")

    result = invoke("change", "show", "sc_b2345678", json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown["ref"] == "sc_b2345678"
    # Only the fields the API returns: the detail adds the message and the items.
    assert set(shown) == {
        "ref",
        "environment",
        "source",
        "client",
        "actor",
        "credential_kind",
        "item_count",
        "resulting_revision",
        "reverts",
        "created_at",
        "message",
        "items",
    }
    assert shown["message"] == "rvs secrets import"
    assert [item["key"] for item in shown["items"]] == ["A", "B"]
    assert shown["items"][1] == {
        "ordinal": 1,
        "op": "secret.delete",
        "path": "/api",
        "key": "B",
        "outcome": "deleted",
        "before_version": 3,
        "after_version": 4,
    }


@pytest.mark.parametrize("command", ["show", "revert"])
def test_a_change_set_must_be_a_reference(token: FakeSecretsApi, command: str) -> None:
    result = invoke("change", command, "latest")

    assert result.exit_code == 2
    assert "CHANGE_SET must be a change set reference (sc_...)" in result.stderr
    assert token.requests == []


def test_an_unknown_change_set_is_not_found(token: FakeSecretsApi) -> None:
    result = invoke("change", "show", "sc_z2345678", json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "NotFound"
    assert error["message"].startswith("No change set sc_z2345678 is visible to")


def test_revert_previews_then_writes_a_new_change_set(token: FakeSecretsApi) -> None:
    token.details["sc_b2345678"] = detail("sc_b2345678")

    result = invoke("change", "revert", "sc_b2345678", "--yes", "--message", "undo")

    assert result.exit_code == 0, result.output
    sent = [json.loads(r.content) for r in token.secrets_requests()]
    preview_key = sent[0].pop("idempotency_key")
    key = sent[1].pop("idempotency_key")
    # The dry run carries a key too (ignored there); the apply gets its own.
    assert len(preview_key) == len(key) == 36
    assert preview_key != key
    client = {"name": "rvs", "action": "revert"}
    assert sent[0] == {"dry_run": True, "message": "undo", "client": client}
    assert sent[1] == {"dry_run": False, "message": "undo", "client": client}
    assert "Reverted sc_b2345678 in dev with change set sc_z2345678 (2 items)." in result.stdout


def test_revert_needs_yes_without_a_terminal(token: FakeSecretsApi) -> None:
    token.details["sc_b2345678"] = detail("sc_b2345678")

    result = invoke("change", "revert", "sc_b2345678")

    assert result.exit_code == 1
    assert "Revert sc_b2345678 needs confirmation. Pass --yes." in result.stderr
    assert len(token.secrets_requests()) == 1


def test_revert_json_names_what_it_reverts(token: FakeSecretsApi) -> None:
    token.details["sc_b2345678"] = detail("sc_b2345678")

    result = invoke("change", "revert", "sc_b2345678", "--yes", json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown["reverts"] == "sc_b2345678"
    assert shown["change_set"] == "sc_z2345678"
    assert shown["environment"] == {"ref": DEV_REF, "slug": "dev"}
    assert [item["key"] for item in shown["items"]] == ["A", "B"]


def test_a_refused_revert_names_the_items_that_changed(token: FakeSecretsApi) -> None:
    token.details["sc_b2345678"] = detail("sc_b2345678")
    token.revert_conflict = [1]

    result = invoke("change", "revert", "sc_b2345678", "--yes", json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "RevertConflict"
    assert error["message"] == (
        "These items changed after sc_b2345678, so the revert was refused: B."
    )


# ── dry-run problems stop every previewing command ────────────────────────────


def problem_answer(result: str) -> httpx.Response:
    item = {"ordinal": 0, "op": "secret.set", "path": "/", "key": "A", "result": result}
    if result == "conflict":
        item["code"] = "LockedSecret"
    if result == "invalid":
        item["type"] = "value_too_large"
    return httpx.Response(
        200,
        json={
            "change_set": None,
            "dry_run": True,
            "replayed": False,
            "revision": 7,
            "items": [item],
        },
    )


PREVIEWING = {
    "delete": ["delete", "A", *SELECT],
    "rollback": ["rollback", "A", "--to", "1", *SELECT],
    "revert": ["change", "revert", "sc_b2345678"],
    "import": ["import", "secrets.env", "--on-conflict", "overwrite", *SELECT],
}


@pytest.mark.parametrize(
    ("result", "code", "reason"),
    [
        ("missing", "NotFound", "missing"),
        ("conflict", "LockedSecret", "LockedSecret"),
        ("invalid", "ValidationFailed", "value_too_large"),
    ],
)
@pytest.mark.parametrize("command", sorted(PREVIEWING))
def test_a_refused_preview_item_stops_before_the_question(
    token: FakeSecretsApi,
    terminal: None,
    secrets_home: Path,
    command: str,
    result: str,
    code: str,
    reason: str,
) -> None:
    (secrets_home / "secrets.env").write_text("A=1\n", encoding="utf-8")
    token.replies.append(problem_answer(result))

    answer = invoke(*PREVIEWING[command], input="y\n")

    assert answer.exit_code == 1, answer.output
    if command == "rollback" and result == "missing":
        assert "A has no version 1. See rvs secrets history A." in answer.stderr
    else:
        assert "Nothing was changed; the preview refused these items:" in answer.stderr
        assert f"A at /: {reason}" in answer.stderr
    assert "[y/N]" not in answer.stderr
    looked_up = 1 if result == "missing" and command in {"delete", "rollback"} else 0
    assert len(token.secrets_requests()) == 1 + looked_up


@pytest.mark.parametrize(
    ("result", "code"),
    [("missing", "NotFound"), ("conflict", "LockedSecret"), ("invalid", "ValidationFailed")],
)
@pytest.mark.parametrize("command", ["delete", "rollback", "revert"])
def test_a_refused_preview_item_has_its_code_in_json(
    token: FakeSecretsApi, command: str, result: str, code: str
) -> None:
    token.replies.append(problem_answer(result))

    answer = invoke(*PREVIEWING[command], "--yes", json_output=True)

    assert answer.exit_code == 1, answer.output
    error = stderr_json(answer)
    assert error["code"] == code
    assert error["details"]["keys"] == ["A"]
    # A missing own key is looked up once more: an include may deliver it.
    looked_up = ["/v0/secrets/describe"] if result == "missing" and command != "revert" else []
    assert paths(token) == [paths(token)[0], *looked_up]


def test_a_refused_import_preview_item_has_its_code_in_json(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    (secrets_home / "secrets.env").write_text("A=1\n", encoding="utf-8")
    token.replies.append(problem_answer("invalid"))

    answer = invoke(*PREVIEWING["import"], "--yes", json_output=True)

    assert answer.exit_code == 1, answer.output
    error = stderr_json(answer)
    # The item's problem names the service's code; rvs reports the public name.
    assert error["code"] == "ValidationFailed"
    assert error["details"]["items"] == [
        {
            "path": "/",
            "key": "A",
            "outcome": "rejected",
            "reason": "value_too_large",
            "problem": {"code": "ValidationError", "type": "value_too_large"},
        }
    ]
    assert len(token.secrets_requests()) == 1


# ── import ────────────────────────────────────────────────────────────────────


@pytest.fixture
def env_file(secrets_home: Path) -> Path:
    file = secrets_home / "secrets.env"
    file.write_text(f"A={PLANTED}\nexport B='two words'\n", encoding="utf-8")
    return file


def test_import_previews_and_applies_one_change_set(token: FakeSecretsApi, env_file: Path) -> None:
    result = invoke("import", "secrets.env", "--yes", *SELECT)

    assert result.exit_code == 0, result.output
    preview, applied = token.change_set_bodies()
    assert preview["dry_run"] is True and "idempotency_key" not in preview
    assert preview["client"] == applied["client"] == {"name": "rvs", "action": "import"}
    assert applied["message"] == "rvs secrets import"
    assert applied["expected_revision"] == 7
    assert applied["items"] == [
        {"op": "secret.set", "path": "/", "key": "A", "value": PLANTED},
        {"op": "secret.set", "path": "/", "key": "B", "value": "two words"},
    ]
    assert f"Import 2 secrets from secrets.env into {WHERE}:" in result.stderr
    assert "  Create (2): A, B" in result.stderr
    assert f"Imported into {WHERE} with change set sc_" in result.stdout
    assert ": 2 created." in result.stdout
    assert_no_value_shown(result)


def test_import_keeps_comments_from_the_array_shape(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    source = Path(__file__).parent / "fixtures" / "import" / "array-shared.json"
    (secrets_home / "export.json").write_bytes(source.read_bytes())

    result = invoke("import", "export.json", "--yes", "--path", "/api", "--create-path", *SELECT)

    assert result.exit_code == 0, result.output
    items = token.change_set_bodies()[1]["items"]
    assert items[0] == {
        "op": "secret.set",
        "path": "/api",
        "key": "DB_HOST",
        "value": "db.example.test",
        "comment": "Primary database",
        "create_path": True,
    }
    assert len(items) == 4


def test_existing_keys_need_a_conflict_policy(token: FakeSecretsApi, env_file: Path) -> None:
    token.store("A", "old")

    result = invoke("import", "secrets.env", "--yes", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "ConflictPolicyRequired"
    assert error["message"].startswith("These keys already exist: A. Pass --on-conflict skip")
    assert error["details"] == {"keys": ["A"]}
    assert len(token.change_set_bodies()) == 1


def test_skip_keeps_stored_secrets(token: FakeSecretsApi, env_file: Path) -> None:
    token.store("A", "old")

    result = invoke("import", "secrets.env", "--on-conflict", "skip", "--yes", *SELECT)

    assert result.exit_code == 0, result.output
    assert [item["key"] for item in token.change_set_bodies()[1]["items"]] == ["B"]
    assert "  Skip (1): A" in result.stderr
    assert token.current("A") == "old"


def test_skip_with_every_key_stored_changes_nothing(token: FakeSecretsApi, env_file: Path) -> None:
    token.store("A", "old")
    token.store("B", "old")

    result = invoke("import", "secrets.env", "--on-conflict", "skip", "--yes", *SELECT)

    assert result.exit_code == 0, result.output
    assert "Nothing to import: every key in the file already exists." in result.stdout
    assert len(token.change_set_bodies()) == 1


def test_overwrite_keeps_the_stored_spelling(token: FakeSecretsApi, secrets_home: Path) -> None:
    token.store("DB_HOST", "old")
    token.store("B", "two words")
    (secrets_home / "secrets.env").write_text(
        f"db_host={PLANTED}\nB='two words'\nC=3\n", encoding="utf-8"
    )

    result = invoke("import", "secrets.env", "--on-conflict", "overwrite", "--yes", *SELECT)

    assert result.exit_code == 0, result.output
    assert "Case conflict, the stored name is kept (1): db_host (stored as DB_HOST)" in (
        result.stderr
    )
    assert "  Unchanged (1): B" in result.stderr
    items = token.change_set_bodies()[1]["items"]
    assert items[0]["allow_case_mismatch"] is True
    assert "allow_case_mismatch" not in items[1]
    assert ": 1 created, 1 updated, 1 unchanged." in result.stdout
    assert token.current("DB_HOST") == PLANTED


def test_import_dry_run_changes_nothing(token: FakeSecretsApi, env_file: Path) -> None:
    result = invoke("import", "secrets.env", "--dry-run", *SELECT)

    assert result.exit_code == 0, result.output
    assert "  Create (2): A, B" in result.stderr
    assert len(token.change_set_bodies()) == 1
    assert token.stored == {}


def test_import_dry_run_json(token: FakeSecretsApi, env_file: Path) -> None:
    token.store("A", "old")

    result = invoke("import", "secrets.env", "--dry-run", *SELECT, json_output=True)

    # Existing keys without a policy still fail, after the preview is printed.
    assert result.exit_code == 1
    shown = stdout_json(result)
    assert shown["dry_run"] is True and shown["change_set"] is None
    assert [item["outcome"] for item in shown["items"]] == ["updated", "created"]
    assert stderr_json(result)["code"] == "ConflictPolicyRequired"


def test_import_asks_on_a_terminal(token: FakeSecretsApi, env_file: Path, terminal: None) -> None:
    result = invoke("import", "secrets.env", *SELECT, input="y\n")

    assert result.exit_code == 0, result.output
    assert "Apply these changes? [y/N]" in result.stderr


def test_import_from_a_file_needs_yes_without_a_terminal(
    token: FakeSecretsApi, env_file: Path
) -> None:
    result = invoke("import", "secrets.env", *SELECT)

    assert result.exit_code == 1
    assert "Apply these changes needs confirmation. Pass --yes." in result.stderr
    assert len(token.change_set_bodies()) == 1


def test_import_reads_standard_input_with_a_format(token: FakeSecretsApi) -> None:
    result = invoke(
        "import", "-", "--format", "json", "--yes", *SELECT, input=f'{{"A": "{PLANTED}"}}'
    )

    assert result.exit_code == 0, result.output
    assert "from standard input" in result.stderr
    assert token.current("A") == PLANTED


@pytest.mark.parametrize(
    ("arguments", "code", "status"),
    [
        (["-", "--yes"], "UsageInvalid", 2),
        (["-", "--format", "dotenv"], "ConfirmationRequired", 1),
        (["secrets.env", "--format", "toml"], "UsageInvalid", 2),
        (["secrets.env", "--on-conflict", "merge"], "UsageInvalid", 2),
        (["secrets.env", "--references", "other"], "UsageInvalid", 2),
        (["secrets.env", "--message", "m" * 501], "UsageInvalid", 2),
        (["missing.env", "--yes"], "InputInvalid", 1),
    ],
)
def test_import_refusals_before_any_request(
    token: FakeSecretsApi, env_file: Path, arguments: list[str], code: str, status: int
) -> None:
    result = invoke("import", *arguments, *SELECT, json_output=True, input="A=1\n")

    assert result.exit_code == status, result.output
    assert stderr_json(result)["code"] == code
    assert token.requests == []


def test_import_json_needs_yes(token: FakeSecretsApi, env_file: Path) -> None:
    result = invoke("import", "secrets.env", *SELECT, json_output=True)

    assert result.exit_code == 1
    assert stderr_json(result)["code"] == "ConfirmationRequired"
    assert token.requests == []


def test_an_invalid_file_is_refused_before_any_request(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    (secrets_home / "secrets.env").write_text(f"A='{PLANTED}'x\n", encoding="utf-8")

    result = invoke("import", "secrets.env", "--yes", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "ImportInvalid"
    assert error["details"] == {"reason": "text_after_quote", "line": 1, "key": "A"}
    assert_no_value_shown(result)
    assert token.requests == []


def test_an_empty_file_is_refused(token: FakeSecretsApi, secrets_home: Path) -> None:
    (secrets_home / "secrets.env").write_text("# nothing\n", encoding="utf-8")

    result = invoke("import", "secrets.env", "--yes", *SELECT, json_output=True)

    assert result.exit_code == 1
    assert stderr_json(result)["details"] == {"reason": "empty"}
    assert token.requests == []


def test_template_references_need_a_policy(token: FakeSecretsApi, secrets_home: Path) -> None:
    (secrets_home / "secrets.env").write_text("A='${B}'\nB=1\n", encoding="utf-8")

    refused = invoke("import", "secrets.env", "--yes", *SELECT, json_output=True)
    assert refused.exit_code == 1
    assert stderr_json(refused)["code"] == "ReferencesPolicyRequired"
    assert stderr_json(refused)["details"] == {"keys": ["A"]}
    assert token.requests == []

    literal = invoke("import", "secrets.env", "--yes", "--references", "literal", *SELECT)
    assert literal.exit_code == 0, literal.output
    assert token.current("A") == "${B}"


def test_import_warns_about_flattened_line_breaks(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    (secrets_home / "secrets.env").write_text("A='l1\\nl2'\n", encoding="utf-8")

    result = invoke("import", "secrets.env", "--yes", *SELECT)

    assert result.exit_code == 0, result.output
    assert "Some values contain a literal \\n." in result.stderr


def _import_items(values: list[str]) -> list[dict]:
    return [
        {"op": "secret.set", "path": "/", "key": f"K{index}", "value": value}
        for index, value in enumerate(values)
    ]


def _encoded_size(values: list[str]) -> int:
    selection = Selection(
        project=PROJECT_REF,
        environment="dev",
        environment_source="flag",
        paths=("/",),
        path_source="flag",
    )
    body = changes.change_set_body(
        selection,
        _import_items(values),
        dry_run=False,
        action="import",
        message=commands.IMPORT_MESSAGE,
        expected_revision=7,
    )
    return len(client_mod.encode_json_body(body))


@pytest.mark.parametrize("extra", [0, 1])
def test_the_encoded_size_boundary(token: FakeSecretsApi, secrets_home: Path, extra: int) -> None:
    # Double quotes take two bytes once encoded, so a file under 1 MiB can exceed it.
    values = ['"' * 65_536] * 7
    rest = client_mod.MAX_REQUEST_BODY_BYTES - _encoded_size([*values, ""])
    values.append('"' * (rest // 2))
    padding = client_mod.MAX_REQUEST_BODY_BYTES - _encoded_size(values) + extra
    values[-1] += "x" * padding
    assert _encoded_size(values) == client_mod.MAX_REQUEST_BODY_BYTES + extra
    lines = [f"K{index}='{value}'\n" for index, value in enumerate(values)]
    (secrets_home / "secrets.env").write_text("".join(lines), encoding="utf-8")

    result = invoke("import", "secrets.env", "--yes", *SELECT, json_output=True)

    if extra:
        assert result.exit_code == 1
        error = stderr_json(result)
        assert error["code"] == "RequestTooLarge"
        assert error["details"]["size"] == client_mod.MAX_REQUEST_BODY_BYTES + 1
        assert token.requests == []
    else:
        assert result.exit_code == 0, result.output
        assert len(token.change_set_bodies()) == 2
