"""`rvs secrets` in a protected environment: asking in the browser, then the same request again."""

import json
from typing import TYPE_CHECKING

import httpx2 as httpx
import pytest
from rvs import permissions
from rvs.cli import app
from secrets_fakes import (
    ACCOUNT,
    DEV_REF,
    PERMISSION_CODE,
    PROD_REF,
    PROJECT_REF,
    STAGING_REF,
    api_error,
    signed_in,
    stderr_json,
    stdout_json,
    write_profile,
)
from typer.testing import CliRunner


if TYPE_CHECKING:
    from secrets_fakes import FakeSecretsApi


SELECT = ["--project", PROJECT_REF, "--env", "dev"]
URL = f"https://app.example.test/allow/{PERMISSION_CODE}"
runner = CliRunner()


@pytest.fixture
def person(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    """Signed in on this device; time passes only while rvs waits for the browser."""
    write_profile(ACCOUNT["ref"], "acme")
    signed_in(monkeypatch)

    class Clock:
        now = 0.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    monkeypatch.setattr(permissions, "time", Clock())
    return fake_api


def invoke(*arguments: str, json_output: bool = False, input: str | None = None):
    root = ["--json"] if json_output else []
    return runner.invoke(app, [*root, "secrets", *arguments], input=input)


def values(fake: FakeSecretsApi, path: str) -> list[dict]:
    return [
        json.loads(request.content)
        for request in fake.secrets_requests()
        if request.url.path == f"/v0/secrets/{path}"
    ]


def test_a_read_asks_names_the_environment_and_repeats_the_same_request(
    person: FakeSecretsApi,
) -> None:
    person.entries = [("DB_HOST", "db.internal", "/")]
    person.ask_permission("pending", "allowed")

    result = invoke("get", "DB_HOST", "--plain", *SELECT)

    assert result.exit_code == 0, result.output
    assert result.stdout == "db.internal\n" or result.stdout == "db.internal"
    lines = result.stderr.splitlines()
    assert lines[:3] == [
        "dev is a protected environment.",
        f"Allow this device to read it: {URL}",
        "Waiting for at most 90 seconds…",
    ]
    assert lines[3].startswith("Allowed until ")
    first, second = values(person, "bundle")
    assert first == second
    assert person.permission_polls == 2


def test_export_keeps_standard_output_for_the_values(person: FakeSecretsApi) -> None:
    person.entries = [("DB_HOST", "db.internal", "/")]
    person.ask_permission("allowed")

    result = invoke("export", "--format", "json", *SELECT)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"DB_HOST": "db.internal"}
    assert URL in result.stderr


def test_a_write_repeats_its_idempotency_key(person: FakeSecretsApi) -> None:
    person.ask_permission("allowed", actions=["write"])

    result = invoke("set", "DB_HOST", "--stdin", *SELECT, input="db.internal")

    assert result.exit_code == 0, result.output
    assert f"Allow this device to change it: {URL}" in result.stderr
    first, second = values(person, "change-sets")
    assert first == second and len(first["idempotency_key"]) == 36
    assert person.current("DB_HOST") == "db.internal"


def test_an_import_from_standard_input_never_reads_an_answer_from_it(
    person: FakeSecretsApi,
) -> None:
    person.ask_permission("pending", "allowed", actions=["read", "write"])

    result = invoke(
        "import", "-", "--format", "dotenv", "--yes", *SELECT, input="DB_HOST=db.internal\n"
    )

    assert result.exit_code == 0, result.output
    assert f"Allow this device to read and change it: {URL}" in result.stderr
    assert person.current("DB_HOST") == "db.internal"


def test_an_old_version_asks_too(person: FakeSecretsApi) -> None:
    person.versions = {3: "old"}
    person.ask_permission("allowed")

    result = invoke("get", "DB_HOST", "--version", "3", "--plain", *SELECT)

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "old"
    assert len(values(person, "versions/value")) == 2


def test_a_read_across_environments_asks_once_for_all_of_them(person: FakeSecretsApi) -> None:
    person.entries = [("DB_HOST", "db.internal", "/")]
    person.ask_permission("allowed", environment_refs=[DEV_REF, STAGING_REF, PROD_REF])

    result = invoke("get", "DB_HOST", "--plain", *SELECT)

    assert result.exit_code == 0, result.output
    assert "dev, staging and prod are protected environments." in result.stderr
    assert f"Allow this device to read them: {URL}" in result.stderr


def test_an_environment_whose_name_is_unknown_is_shown_by_reference(
    person: FakeSecretsApi,
) -> None:
    person.ask_permission("denied", environment_refs=["se_unknown2"])

    result = invoke("get", "DB_HOST", "--plain", *SELECT)

    assert "se_unknown2 is a protected environment." in result.stderr


def test_nobody_answers_and_the_command_can_be_run_again(person: FakeSecretsApi) -> None:
    person.entries = [("DB_HOST", "db.internal", "/")]
    person.ask_permission("pending")

    result = invoke("get", "DB_HOST", "--plain", *SELECT)

    assert result.exit_code == 75, result.output
    assert result.stdout == ""
    assert f"Allow it at {URL}, then run the same command again." in " ".join(result.stderr.split())


def test_a_denied_request_exits_1(person: FakeSecretsApi) -> None:
    person.ask_permission("denied")

    result = invoke("get", "DB_HOST", "--plain", *SELECT)

    assert result.exit_code == 1
    assert "Error: The request was denied in the browser." in result.stderr
    assert len(values(person, "bundle")) == 1


def test_signing_the_device_out_reports_the_sign_in(person: FakeSecretsApi) -> None:
    person.ask_permission(api_error(401, "Unauthorized"))

    result = invoke("get", "DB_HOST", "--plain", *SELECT)

    assert result.exit_code == 1
    assert "Your sign-in is no longer valid" in " ".join(result.stderr.split())


def test_json_errors_carry_the_request(person: FakeSecretsApi) -> None:
    person.ask_permission("pending")

    result = invoke("set", "DB_HOST", "--stdin", *SELECT, json_output=True, input="x")

    assert result.exit_code == 75, result.output
    assert result.stdout == ""
    assert stderr_json(result) == {
        "level": "error",
        "message": f"Allow it at {URL}, then run the same command again.",
        "code": "CliPermissionRequired",
        "permission_code": PERMISSION_CODE,
        "permission_url": URL,
        "expires_at": "2026-12-23T14:42:00Z",
    }


def test_json_results_stay_one_object_on_standard_output(person: FakeSecretsApi) -> None:
    person.ask_permission("allowed", actions=["write"])

    result = invoke("set", "DB_HOST", "--stdin", *SELECT, json_output=True, input="x")

    assert result.exit_code == 0, result.output
    assert stdout_json(result)["items"][0]["key"] == "DB_HOST"
    asked = json.loads(result.stderr.splitlines()[0])
    assert asked["permission_url"] == URL


def test_ctrl_c_while_waiting_ends_like_any_command(monkeypatch, person: FakeSecretsApi) -> None:
    person.ask_permission("pending")

    def interrupt(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(permissions.time, "sleep", interrupt)
    result = invoke("get", "DB_HOST", "--plain", *SELECT)

    assert result.exit_code == 130
    assert "Stopped waiting. Allow it at" in result.stderr


def test_a_blocked_environment_is_never_asked_about(person: FakeSecretsApi) -> None:
    person.replies = [
        api_error(
            403,
            "CliAccessBlocked",
            environment_refs=[DEV_REF],
            web_url="https://app.example.test/acme/secrets",
        )
    ]

    result = invoke("get", "DB_HOST", "--plain", *SELECT)

    assert result.exit_code == 1
    shown = " ".join(result.stderr.split())
    assert "block the command line for the protected environment dev:" in shown
    assert "Use the browser: https://app.example.test/acme/secrets." in shown
    assert person.permission_polls == 0


def test_a_revert_names_the_environment_of_its_change_set(person: FakeSecretsApi) -> None:
    ref = "sc_a2345678"
    person.details[ref] = {
        "change_set": ref,
        "ref": ref,
        "environment": {"ref": DEV_REF, "slug": "dev"},
        "items": [],
    }
    refused = api_error(
        403,
        "CliPermissionRequired",
        permission_code=PERMISSION_CODE,
        permission_url=URL,
        expires_at="2026-12-23T14:42:00Z",
        poll_interval_seconds=2,
        window_seconds=3600,
        environment_refs=[DEV_REF],
        actions=["write"],
    )
    person.ask_permission("denied")
    person.permission = {"permission_code": PERMISSION_CODE, "expires_at": None}
    person.replies = [refused]

    result = invoke("change", "revert", ref, "--yes")

    assert result.exit_code == 1
    assert "dev is a protected environment." in result.stderr
    assert f"Allow this device to change it: {URL}" in result.stderr


def test_a_page_the_api_should_not_name_is_refused(person: FakeSecretsApi) -> None:
    person.ask_permission("allowed", permission_url=f"https://evil.test/allow/{PERMISSION_CODE}")

    result = invoke("get", "DB_HOST", "--plain", *SELECT)

    assert result.exit_code == 1
    assert "evil.test" not in result.output
    assert person.permission_polls == 0


def test_a_poll_that_cannot_connect_keeps_waiting(person: FakeSecretsApi) -> None:
    person.entries = [("DB_HOST", "db.internal", "/")]
    person.ask_permission(httpx.ConnectError("down"), "allowed")

    result = invoke("get", "DB_HOST", "--plain", *SELECT)

    assert result.exit_code == 0, result.output
