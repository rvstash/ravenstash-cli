"""`rvs secrets example-env`: keys with empty values, from metadata only."""

import json
import os
import stat
from typing import TYPE_CHECKING

import httpx2 as httpx
import pytest
from rvs.cli import app
from secrets_fakes import DEV_REF, PERSONAL_PAT, PROJECT_REF, STAGING_REF
from test_secrets_resources import secret_row
from typer.testing import CliRunner


if TYPE_CHECKING:
    from pathlib import Path

    from secrets_fakes import FakeSecretsApi


runner = CliRunner()
SELECT = ["--project", PROJECT_REF, "--env", "dev"]


@pytest.fixture
def token(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    fake_api.listed_secrets = [
        secret_row("db_host", has_comment=True, comment_first_line="Primary database host"),
        secret_row("API_KEY"),
        secret_row("OLD_KEY", state="deleted"),
        secret_row(
            "SHARED_URL",
            origin="include",
            source={"environment_ref": STAGING_REF, "path": "/shared"},
            has_comment=True,
            comment_first_line="\x1b[31mred\x07 and\u2028more\x85 ",
        ),
    ]
    return fake_api


def invoke(*arguments: str, json_output: bool = False):
    root = ["--json"] if json_output else []
    return runner.invoke(app, [*root, "secrets", "example-env", *arguments])


def requested(fake: FakeSecretsApi) -> list[tuple[str, dict]]:
    return [
        (request.url.path.removeprefix("/v0/secrets/"), json.loads(request.content))
        for request in fake.secrets_requests()
    ]


def listing(path: str, *secrets: dict, includes: list | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "environment": {"ref": DEV_REF, "slug": "dev"},
            "path": path,
            "folder": {"ref": "sf_root2345", "path": path},
            "revision": {DEV_REF: 7},
            "folders": [],
            "items": list(secrets),
            "next_cursor": None,
            "includes": includes or [],
        },
    )


def test_keys_are_written_sorted_with_comments_and_without_values(
    token: FakeSecretsApi,
) -> None:
    result = invoke(*SELECT)

    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "API_KEY=\n# Primary database host\ndb_host=\n# [31mred  and more\nSHARED_URL=\n"
    )
    assert requested(token) == [
        (
            "listing",
            {
                "project": PROJECT_REF,
                "environment": "dev",
                "environment_source": "flag",
                "path": "/",
                "recursive": False,
                # Only the first line of each comment is read.
                "comments": "first_line",
            },
        )
    ]


def test_no_comments_and_the_listing_options_pass_through(token: FakeSecretsApi) -> None:
    result = invoke(*SELECT, "--no-comments", "--recursive", "--no-includes")

    assert result.exit_code == 0, result.output
    assert result.stdout == "API_KEY=\ndb_host=\nSHARED_URL=\n"
    ((_route, body),) = requested(token)
    assert (body["recursive"], body["includes"]) == (True, False)
    assert "comments" not in body


def test_each_path_is_listed_and_a_later_one_replaces_a_key(token: FakeSecretsApi) -> None:
    token.replies = [
        listing("/", secret_row("TOKEN", comment_first_line="root"), secret_row("A")),
        listing("/api", secret_row("TOKEN", "/api", comment_first_line="api"), secret_row("B")),
    ]

    result = invoke(*SELECT, "--path", "/", "--path", "/api", "--path", "/")

    assert result.exit_code == 0, result.output
    assert result.stdout == "A=\nB=\n# api\nTOKEN=\n"
    assert [body["path"] for _route, body in requested(token)] == ["/", "/api"]


def test_keys_that_differ_only_by_case_are_written_once(token: FakeSecretsApi) -> None:
    # A bundle read compares keys ignoring case: the later folder's spelling wins.
    token.replies = [
        listing("/", secret_row("DB_HOST", comment_first_line="root")),
        listing("/api", secret_row("db_host", "/api", comment_first_line="api")),
    ]

    result = invoke(*SELECT, "--path", "/", "--path", "/api")

    assert result.exit_code == 0, result.output
    assert result.stdout == "# api\ndb_host=\n"


def test_an_include_listed_twice_is_counted_once(token: FakeSecretsApi) -> None:
    hidden = {
        "path": "/a/b",
        "position": 1,
        "source": {"environment_ref": STAGING_REF, "path": "/"},
        "keys_hidden": True,
    }
    # A recursive listing of /a lists /a/b's includes too.
    token.replies = [
        listing("/a", secret_row("A", "/a"), includes=[hidden]),
        listing("/a/b", secret_row("B", "/a/b"), includes=[hidden]),
    ]

    result = invoke(*SELECT, "--path", "/a", "--path", "/a/b", "--recursive")

    assert result.exit_code == 0, result.output
    assert "1 include hides its keys from you" in " ".join(result.stderr.split())


def test_hidden_include_keys_are_reported(token: FakeSecretsApi) -> None:
    hidden = {
        "path": "/",
        "position": 1,
        "source": {"environment_ref": STAGING_REF, "path": "/"},
        "keys_hidden": True,
    }
    token.replies = [listing("/", secret_row("A"), includes=[hidden])]

    result = invoke(*SELECT)

    assert result.exit_code == 0, result.output
    assert result.stdout == "A=\n"
    assert "1 include hides its keys from you, so the file lacks them" in " ".join(
        result.stderr.split()
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_an_output_file_is_written_for_committing(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    target = secrets_home / ".env.example"

    result = invoke(*SELECT, "-o", str(target), json_output=True)

    assert result.exit_code == 0, result.output
    assert target.read_text() == (
        "API_KEY=\n# Primary database host\ndb_host=\n# [31mred  and more\nSHARED_URL=\n"
    )
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert json.loads(result.stdout) == {
        "output": str(target),
        "count": 3,
        "keys": ["API_KEY", "db_host", "SHARED_URL"],
        "warnings": [],
    }


def test_an_existing_file_is_replaced_only_when_confirmed(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    target = secrets_home / ".env.example"
    target.write_text("KEEP=\n")

    refused = invoke(*SELECT, "-o", str(target))
    assert refused.exit_code != 0
    assert target.read_text() == "KEEP=\n"
    assert token.secrets_requests() == []

    replaced = invoke(*SELECT, "-o", str(target), "--yes")
    assert replaced.exit_code == 0, replaced.output
    assert "Wrote 3 keys without values to" in " ".join(replaced.stdout.split())
    assert target.read_text().startswith("API_KEY=\n")


def test_json_needs_an_output_file(token: FakeSecretsApi) -> None:
    result = invoke(*SELECT, json_output=True)

    assert result.exit_code == 2
    assert token.secrets_requests() == []


def test_a_listed_key_that_is_not_a_secret_name_is_an_invalid_response(
    token: FakeSecretsApi,
) -> None:
    token.listed_secrets = [secret_row("A=B")]

    result = invoke(*SELECT)

    assert result.exit_code == 1
    assert result.stdout == ""


def test_a_missing_folder_says_how_to_find_one(token: FakeSecretsApi) -> None:
    result = invoke(*SELECT, "--path", "/nowhere")

    assert result.exit_code == 1
    assert "No folder /nowhere in dev" in " ".join(result.stderr.split())
