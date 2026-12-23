"""`rvs secrets status`, `list`, and the folder, project, and environment commands."""

import json
from typing import TYPE_CHECKING

import httpx2 as httpx
import pytest
from rvs import client as client_mod
from rvs.auth import control
from rvs.cli import app
from rvs.secrets import commands as commands_mod
from rvs.secrets import context as context_mod
from rvs.secrets import link as link_mod
from rvs.secrets import trust
from secrets_fakes import (
    ACCOUNT,
    AUTOMATION_TOKEN,
    DEV_REF,
    NAMESPACE,
    PERSONAL_PAT,
    PROD_REF,
    PROJECT_REF,
    WORKLOAD,
    api_error,
    assertion,
    signed_in,
    stderr_json,
    stdout_json,
    write_profile,
)
from typer.testing import CliRunner


if TYPE_CHECKING:
    from pathlib import Path

    from secrets_fakes import FakeSecretsApi


runner = CliRunner()
SELECT = ["--project", PROJECT_REF, "--env", "dev"]
PLANTED = "planted-value-0193d0e2"


@pytest.fixture
def token(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    monkeypatch.setattr(client_mod.time, "sleep", lambda _seconds: None)
    return fake_api


@pytest.fixture
def person(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    write_profile(ACCOUNT["ref"], "acme")
    signed_in(monkeypatch)
    monkeypatch.setattr(client_mod.time, "sleep", lambda _seconds: None)
    return fake_api


def invoke(*arguments: str, json_output: bool = False, input: str | None = None):
    root = ["--json"] if json_output else []
    return runner.invoke(app, [*root, "secrets", *arguments], input=input)


def paths(fake: FakeSecretsApi) -> list[str]:
    return [r.url.path for r in fake.secrets_requests()]


def bodies(fake: FakeSecretsApi, path: str) -> list[dict]:
    return [json.loads(r.content) for r in fake.secrets_requests() if r.url.path == path]


def write_link(directory: Path, *, environment: str = DEV_REF, path: str = "/") -> link_mod.Link:
    content = link_mod.render(
        project=PROJECT_REF,
        project_name="platform/payments-api",
        environment=environment,
        environment_slug="dev",
        path=path,
    )
    (directory / "rvs.toml").write_bytes(content)
    (directory / "rvs.toml").chmod(0o644)
    found = link_mod.discover(directory)
    assert found is not None
    return found


def one_line(text: str) -> str:
    return " ".join(text.split())


# The whole box-drawing block: on a legacy Windows console, such as a Windows
# runner without a terminal, Rich swaps the heavy header for single lines (├┼┤).
BOX_CHARACTERS = frozenset(map(chr, range(0x2500, 0x2580)))


def table_rows(text: str) -> list[list[str]]:
    """The cells of each table line, without Rich's box characters."""
    rows = []
    for line in text.splitlines():
        cells = [cell for cell in line.split() if not set(cell) <= BOX_CHARACTERS]
        if cells:
            rows.append(cells)
    return rows


# ── status ────────────────────────────────────────────────────────────────────


def test_status_without_a_selection_checks_the_credential_once(token: FakeSecretsApi) -> None:
    result = invoke("status", json_output=True)

    assert result.exit_code == 0, result.output
    assert stdout_json(result) == {
        "credential": {"kind": "personal_pat", "source": "token", "profile": "default"},
        "link": None,
        "project": None,
        "environment": None,
        "path": None,
        "access": None,
    }
    (request,) = token.requests
    assert (request.method, request.url.path) == ("GET", "/v0/secrets/projects")
    assert dict(request.url.params) == {"limit": "1"}


@pytest.mark.parametrize("code", ["InvalidCredential", "Unauthorized"])
def test_status_without_a_selection_exits_1_for_a_revoked_token(
    token: FakeSecretsApi, code: str
) -> None:
    token.replies = [api_error(401, code)]

    result = invoke("status")

    assert result.exit_code == 1
    assert "Your sign-in is no longer valid, or the token in RVS_TOKEN expired" in one_line(
        result.stderr
    )
    assert len(token.requests) == 1


def test_status_with_flags_resolves_the_selection(token: FakeSecretsApi) -> None:
    result = invoke("status", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown["project"] == {
        "ref": PROJECT_REF,
        "name": "payments-api",
        "namespace": dict(NAMESPACE),
        "account": {"ref": "ac_acme2345", "handle": "acme", "type": "organization"},
        "from": "flag",
    }
    assert shown["environment"] == {
        "ref": DEV_REF,
        "slug": "dev",
        "tier": "development",
        "protected": False,
        "cli_access": "ask",
        "confirmation_window_seconds": 3600,
        "from": "flag",
    }
    assert shown["path"] == {"value": "/", "from": "default"}
    assert shown["access"] == {
        "metadata_read": True,
        "value_read": True,
        "value_write": True,
        "blocked_for_session": False,
        "credential_expiry_ok": None,
    }
    assert paths(token) == ["/v0/secrets/projects/resolve"]


def test_status_reports_a_trusted_link_and_its_account(
    person: FakeSecretsApi, secrets_home: Path
) -> None:
    link = write_link(secrets_home, path="/api")
    trust.record(link, profile="default", account="ac_bcde2345")

    result = invoke("status", json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown["credential"] == {"kind": "cli_session", "source": "session", "profile": "default"}
    assert shown["link"] == {"file": str(secrets_home / "rvs.toml"), "trust": "store"}
    assert shown["project"]["from"] == "link"
    assert shown["environment"]["from"] == "link"
    assert shown["path"] == {"value": "/api", "from": "link"}
    (request,) = person.secrets_requests()
    # The trust entry's account steers the request.
    assert dict(request.url.params)["account_ref"] == "ac_bcde2345"


def test_status_reports_an_untrusted_link_and_never_asks(
    monkeypatch, person: FakeSecretsApi, secrets_home: Path
) -> None:
    write_link(secrets_home)
    monkeypatch.setattr(context_mod, "interactive", lambda: True)

    result = invoke("status", "--env", "staging", json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown["link"]["trust"] == "untrusted"
    assert shown["environment"]["slug"] == "staging"
    assert shown["environment"]["from"] == "flag"
    assert trust.load() == []


def test_status_names_the_trust_variable(
    monkeypatch, token: FakeSecretsApi, secrets_home: Path
) -> None:
    write_link(secrets_home)
    monkeypatch.setenv("RVS_SECRETS_TRUST_LINK", "1")

    result = invoke("status", json_output=True)

    assert result.exit_code == 0, result.output
    assert stdout_json(result)["link"]["trust"] == "environment_variable"


def test_status_takes_a_workload_kind_from_resolve(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path
) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion())
    fake_api.credential_kind = "organization_workload"

    result = invoke("status", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    assert stdout_json(result)["credential"] == {
        "kind": "organization_workload",
        "source": "oidc",
        "profile": "default",
    }


def test_status_names_an_organization_automation_token_as_the_server_does(
    monkeypatch, fake_api: FakeSecretsApi
) -> None:
    monkeypatch.setenv("RVS_TOKEN", AUTOMATION_TOKEN)

    result = invoke("status", json_output=True)

    assert result.exit_code == 0, result.output
    assert stdout_json(result)["credential"] == {
        "kind": "organization_workload",
        "source": "token",
        "profile": "default",
    }


def test_status_warns_about_a_link_to_a_protected_environment(
    token: FakeSecretsApi, secrets_home: Path, monkeypatch
) -> None:
    write_link(secrets_home, environment=PROD_REF)
    monkeypatch.setenv("RVS_SECRETS_TRUST_LINK", "1")

    result = invoke("status")

    assert result.exit_code == 0, result.output
    assert "rvs.toml selects prod, which is now protected" in one_line(result.stderr)


def test_status_text(token: FakeSecretsApi) -> None:
    result = invoke("status", *SELECT, "--path", "/api")

    assert result.exit_code == 0, result.output
    text = one_line(result.stdout)
    assert "Credential personal_pat from RVS_TOKEN, profile default" in text
    assert "Link none" in text
    assert f"Project platform/payments-api ({PROJECT_REF}), from flag" in text
    assert f"Environment dev (development, {DEV_REF}), from flag" in text
    assert "Path /api, from flag" in text
    assert "Access metadata, read values, write values" in text


def test_status_without_a_selection_says_how_to_select(token: FakeSecretsApi) -> None:
    result = invoke("status")

    assert result.exit_code == 0, result.output
    assert "No project selected." in result.stdout


def test_status_exits_1_without_a_credential(fake_api: FakeSecretsApi) -> None:
    result = invoke("status")

    assert result.exit_code == 1
    assert "No token for profile 'default'" in result.stderr
    assert fake_api.requests == []


def test_status_shows_the_beta_access_copy(token: FakeSecretsApi) -> None:
    token.replies = [api_error(403, "SecretsBetaAccessRequired", capability="secrets.beta_access")]

    result = invoke("status", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "SecretsBetaAccessRequired"
    assert error["message"].startswith("Secrets management is not turned on for")


def test_status_with_project_reads_no_link(token: FakeSecretsApi, secrets_home: Path) -> None:
    (secrets_home / "rvs.toml").write_text("[secrets\n", encoding="utf-8")

    result = invoke("status", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    assert stdout_json(result)["link"] is None


def test_a_gateway_page_is_never_printed(token: FakeSecretsApi) -> None:
    token.replies = [httpx.Response(500, text="<html>planted-gateway-page</html>")]

    result = invoke("status", *SELECT)

    assert result.exit_code == 1
    (sent,) = [request.headers["X-Request-Id"] for request in token.secrets_requests()]
    assert one_line(result.stderr) == (
        f"Error: Secrets management is unavailable right now (request ID {sent}). rvs does "
        "not fall back to cached values."
    )
    assert "planted" not in result.output


def test_status_needs_env_with_project(token: FakeSecretsApi) -> None:
    result = invoke("status", "--project", PROJECT_REF)

    assert result.exit_code == 2
    assert "--project needs --env." in result.stderr


# ── list and folder list ──────────────────────────────────────────────────────


def secret_row(key: str, path: str = "/", **extra: object) -> dict:
    return {
        "id": "0193d0e2-7b6a-7c3e-9f00-000000000001",
        "key": key,
        "path": path,
        "kind": "literal",
        "version": 2,
        "has_comment": False,
        "comment_first_line": None,
        "updated_at": "2026-12-10T09:30:00Z",
        "updated_by": {"type": "user", "ref": "us_23456789", "label": "alice"},
        "state": "live",
        **extra,
    }


@pytest.fixture
def listed(token: FakeSecretsApi) -> FakeSecretsApi:
    token.listed_folders = [
        {"ref": "sf_web23456", "name": "web", "path": "/web", "state": "live"},
        {"ref": "sf_api23456", "name": "api", "path": "/api", "state": "live"},
    ]
    token.listed_secrets = [
        secret_row("db_host", has_comment=True),
        secret_row("LD_PRELOAD"),
        secret_row("RVS_PROFILE"),
        secret_row("API_KEY"),
    ]
    return token


def test_list_json_sorts_folders_first_and_marks_refused_names(listed: FakeSecretsApi) -> None:
    result = invoke("list", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown["project"] == PROJECT_REF
    assert shown["environment"] == {"ref": DEV_REF, "slug": "dev"}
    # The revision of every environment the listing visited, as the server sends it.
    assert (shown["path"], shown["recursive"], shown["revision"]) == ("/", False, {DEV_REF: 7})
    assert shown["folders"] == [
        {"ref": "sf_api23456", "path": "/api"},
        {"ref": "sf_web23456", "path": "/web"},
    ]
    assert [item["key"] for item in shown["secrets"]] == [
        "API_KEY",
        "db_host",
        "LD_PRELOAD",
        "RVS_PROFILE",
    ]
    assert [item["run_refused"] for item in shown["secrets"]] == [False, False, True, True]
    assert shown["secrets"][1] == {
        "key": "db_host",
        "path": "/",
        "kind": "literal",
        "version": 2,
        "has_comment": True,
        "origin": "own",
        "source": None,
        "overrides": False,
        "references_cross_protection": False,
        "run_refused": False,
        "updated_at": "2026-12-10T09:30:00Z",
    }
    assert shown["includes"] == []
    (body,) = bodies(listed, "/v0/secrets/listing")
    assert body == {
        "project": PROJECT_REF,
        "environment": "dev",
        "environment_source": "flag",
        "path": "/",
        "recursive": False,
    }


def test_list_text_has_a_footer_for_refused_names(listed: FakeSecretsApi) -> None:
    result = invoke("list", *SELECT)

    assert result.exit_code == 0, result.output
    rows = table_rows(result.stdout)
    header = next(row for row in rows if "KEY" in row)
    assert header == ["KEY", "VERSION", "UPDATED", "COMMENT", "NOTE"]
    keys = [row[0] for row in rows[rows.index(header) + 1 :]]
    assert keys == ["api/", "web/", "API_KEY", "db_host", "LD_PRELOAD", "RVS_PROFILE"]
    assert "refused by run" in result.stdout
    assert one_line(result.stderr) == (
        "-> rvs secrets run stops when the selection holds a secret marked 'refused by run', "
        "unless --allow-env NAME admits it; RVS_* names are never admitted."
    )


def test_a_recursive_list_adds_the_path_column(listed: FakeSecretsApi) -> None:
    listed.listed_secrets = [secret_row("TOKEN", "/api")]

    result = invoke("list", *SELECT, "--recursive")

    assert result.exit_code == 0, result.output
    header = next(row for row in table_rows(result.stdout) if "KEY" in row)
    assert header == ["KEY", "PATH", "VERSION", "UPDATED", "COMMENT", "NOTE"]
    (body,) = bodies(listed, "/v0/secrets/listing")
    assert body["recursive"] is True
    for request in listed.secrets_requests():
        assert "TOKEN" not in str(request.url)


def test_an_empty_folder_is_reported(token: FakeSecretsApi) -> None:
    result = invoke("list", *SELECT)

    assert result.exit_code == 0, result.output
    assert f"No folders or secrets in {PROJECT_REF} / dev : /." in one_line(result.stdout)


def test_a_missing_folder_points_to_folder_list(token: FakeSecretsApi) -> None:
    result = invoke("list", *SELECT, "--path", "/nope")

    assert result.exit_code == 1
    assert (
        "No folder /nope in dev. Check --path, or run rvs secrets folder list --recursive."
        in one_line(result.stderr)
    )


def test_folder_list(listed: FakeSecretsApi) -> None:
    text = invoke("folder", "list", *SELECT)
    shown = invoke("folder", "list", *SELECT, json_output=True)

    assert text.exit_code == 0, text.output
    assert "/api" in text.stdout and "sf_web23456" in text.stdout
    assert "API_KEY" not in text.stdout
    assert shown.exit_code == 0, shown.output
    assert [folder["path"] for folder in stdout_json(shown)["folders"]] == ["/api", "/web"]


def test_list_through_a_trusted_link(person: FakeSecretsApi, secrets_home: Path) -> None:
    link = write_link(secrets_home)
    trust.record(link, profile="default", account=ACCOUNT["ref"])

    result = invoke("list", json_output=True)

    assert result.exit_code == 0, result.output
    (body,) = bodies(person, "/v0/secrets/listing")
    assert (body["project"], body["environment"], body["environment_source"]) == (
        PROJECT_REF,
        DEV_REF,
        "link",
    )


# ── folder create and delete ──────────────────────────────────────────────────


def test_folder_create_sends_one_change_set(token: FakeSecretsApi) -> None:
    result = invoke("folder", "create", "api/v2/", "--create-path", "--message", "m", *SELECT)

    assert result.exit_code == 0, result.output
    (body,) = token.change_set_bodies()
    assert body["dry_run"] is False
    assert len(body["idempotency_key"]) == 36
    assert body["message"] == "m"
    assert body["items"] == [{"op": "folder.create", "path": "/api/v2", "create_path": True}]
    assert "Created folder /api/v2 in" in one_line(result.stdout)
    assert "(change set sc_" in result.stdout


def test_folder_create_refuses_a_bad_path(token: FakeSecretsApi) -> None:
    result = invoke("folder", "create", "a/../b", *SELECT)

    assert result.exit_code == 2
    assert "PATH must be / or folder names" in one_line(result.stderr)
    assert token.requests == []


def test_folder_rename_sends_one_change_set(token: FakeSecretsApi) -> None:
    result = invoke("folder", "rename", "api/v1", "v2", "--message", "m", *SELECT)

    assert result.exit_code == 0, result.output
    (body,) = token.change_set_bodies()
    assert (body["dry_run"], body["message"]) == (False, "m")
    assert body["items"] == [{"op": "folder.rename", "path": "/api/v1", "new_name": "v2"}]
    assert "Renamed folder /api/v1 to /api/v2 in" in one_line(result.stdout)
    assert "(change set sc_" in result.stdout


def test_folder_rename_json_names_the_new_path(token: FakeSecretsApi) -> None:
    result = invoke("folder", "rename", "/old", "new", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown["new_path"] == "/new"
    assert shown["change_set"]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["/api", "a/b"], "NAME must be one folder name"),
        (["/api", ".."], "NAME must be one folder name"),
        (["/", "top"], "The root folder / cannot be renamed."),
        (["a/../b", "c"], "PATH must be / or folder names"),
    ],
)
def test_folder_rename_refuses_bad_names_before_any_request(
    token: FakeSecretsApi, arguments: list[str], message: str
) -> None:
    result = invoke("folder", "rename", *arguments, *SELECT)

    assert result.exit_code == 2
    assert message in one_line(result.stderr)
    assert token.change_set_bodies() == []


def test_folder_rename_names_what_depends_on_the_folder(token: FakeSecretsApi) -> None:
    token.replies = [
        api_error(
            409,
            "DependentsExist",
            dependents=[{"kind": "include", "environment_ref": DEV_REF, "path": "/web"}],
            dependents_count=1,
        )
    ]

    result = invoke("folder", "rename", "/api", "v2", *SELECT)

    assert result.exit_code == 1
    assert one_line(result.stderr).endswith(
        "Folder /api is used by references or includes: dev:/web. Remove them in the same "
        "change, or first."
    )


def test_an_empty_folder_is_deleted_without_a_question(token: FakeSecretsApi) -> None:
    result = invoke("folder", "delete", "/old", *SELECT)

    assert result.exit_code == 0, result.output
    preview, applied = token.change_set_bodies()
    assert preview["dry_run"] is True and "idempotency_key" not in preview
    assert applied["expected_revision"] == 7
    assert applied["items"] == [{"op": "folder.delete", "path": "/old"}]
    assert "Deleted folder /old from" in one_line(result.stdout)


def test_a_folder_that_is_not_empty_needs_recursive(token: FakeSecretsApi) -> None:
    token.folder_contents["/api"] = (3, 12)

    result = invoke("folder", "delete", "/api", "--yes", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "FolderNotEmpty"
    assert error["message"] == (
        "Folder /api is not empty. Pass --recursive to delete it with its contents."
    )
    assert len(token.change_set_bodies()) == 1  # the dry run only


def test_a_recursive_delete_says_what_goes_and_asks(token: FakeSecretsApi) -> None:
    token.folder_contents["/api"] = (3, 12)

    refused = invoke("folder", "delete", "/api", "--recursive", *SELECT, json_output=True)
    accepted = invoke("folder", "delete", "/api", "--recursive", "--yes", *SELECT)

    assert refused.exit_code == 1
    assert stderr_json(refused)["message"] == (
        "Delete /api with 3 folders and 12 secrets needs confirmation. Pass --yes."
    )
    assert accepted.exit_code == 0, accepted.output
    assert "Deleted folder /api with 3 folders and 12 secrets from" in one_line(accepted.stdout)
    assert token.folders_changed == [{"op": "folder.delete", "path": "/api", "recursive": True}]


def test_a_person_confirms_a_recursive_delete(monkeypatch, token: FakeSecretsApi) -> None:
    from rvs.secrets import commands

    token.folder_contents["/api"] = (1, 1)
    monkeypatch.setattr(context_mod, "interactive", lambda: True)
    monkeypatch.setattr(commands, "interactive", lambda: True)

    result = invoke("folder", "delete", "/api", "--recursive", *SELECT, input="y\n")

    assert result.exit_code == 0, result.output
    assert "Delete /api with 1 folder and 1 secret? [y/N]" in one_line(result.stderr)


# ── project list, show, and create ────────────────────────────────────────────


def project_item(ref: str, name: str, namespace: dict, environments: int = 3) -> dict:
    return {
        "project": {
            "ref": ref,
            "name": name,
            "description": f"{name} secrets",
            "namespace": namespace,
            "account": dict(ACCOUNT),
        },
        "environments": [{"ref": f"se_{index}2345678"} for index in range(environments)],
    }


@pytest.fixture
def projects(token: FakeSecretsApi) -> FakeSecretsApi:
    other = {"ref": "in_bcdefghi", "name": "web"}
    token.projects = [
        project_item("sp_b2345678", "storefront", other, 2),
        project_item(PROJECT_REF, "payments-api", dict(NAMESPACE)),
    ]
    return token


def test_project_list_json(projects: FakeSecretsApi) -> None:
    result = invoke("project", "list", json_output=True)

    assert result.exit_code == 0, result.output
    assert stdout_json(result) == {
        "items": [
            {
                "ref": PROJECT_REF,
                "name": "payments-api",
                "namespace": dict(NAMESPACE),
                "description": "payments-api secrets",
                "environment_count": 3,
            },
            {
                "ref": "sp_b2345678",
                "name": "storefront",
                "namespace": {"ref": "in_bcdefghi", "name": "web"},
                "description": "storefront secrets",
                "environment_count": 2,
            },
        ]
    }


def test_project_list_by_namespace_ref_and_name(projects: FakeSecretsApi) -> None:
    by_ref = invoke("project", "list", "--namespace", "in_bcdefghi", json_output=True)
    by_name = invoke("project", "list", "--namespace", "web", json_output=True)

    assert by_ref.exit_code == 0, by_ref.output
    first, second = projects.secrets_requests()
    assert dict(first.url.params)["namespace_ref"] == "in_bcdefghi"
    assert "namespace_ref" not in dict(second.url.params)
    assert [item["name"] for item in stdout_json(by_name)["items"]] == ["storefront"]


def test_project_list_with_no_match(projects: FakeSecretsApi) -> None:
    result = invoke("project", "list", "--namespace", "missing")

    assert result.exit_code == 0, result.output
    assert "No projects in namespace missing." in result.stdout


def test_project_list_refuses_a_bad_namespace(projects: FakeSecretsApi) -> None:
    result = invoke("project", "list", "--namespace", "not a namespace")

    assert result.exit_code == 2
    assert projects.requests == []


def test_project_list_text(projects: FakeSecretsApi) -> None:
    result = invoke("project", "list")

    assert result.exit_code == 0, result.output
    assert "platform/payments-api" in result.stdout
    assert "web/storefront" in result.stdout


@pytest.mark.parametrize(
    "account",
    [
        {"ref": "ac_acme2345", "handle": "acme", "type": "organization"},
        {"ref": "ac_acme2345", "handle": "acme", "type": "organization", "later": 1},
    ],
    ids=["handle-type", "later-field"],
)
def test_the_project_s_account_is_read_by_handle_and_type(
    monkeypatch, token: FakeSecretsApi, account: dict
) -> None:
    import secrets_fakes

    monkeypatch.setattr(secrets_fakes, "ACCOUNT", account)

    status = invoke("status", *SELECT, json_output=True)
    shown = invoke("project", "show", "--project", PROJECT_REF)

    assert status.exit_code == 0, status.output
    assert stdout_json(status)["project"]["account"] == {
        "ref": "ac_acme2345",
        "handle": "acme",
        "type": "organization",
    }
    assert shown.exit_code == 0, shown.output
    assert "acme (organization)" in one_line(shown.stdout)


def test_project_show_returns_the_resolve_shape(token: FakeSecretsApi) -> None:
    shown = invoke("project", "show", "--project", "platform/payments-api", json_output=True)
    text = invoke("project", "show", "--project", PROJECT_REF)

    assert shown.exit_code == 0, shown.output
    answer = stdout_json(shown)
    assert answer["project"]["ref"] == PROJECT_REF
    assert [entry["environment"]["slug"] for entry in answer["environments"]] == [
        "dev",
        "staging",
        "prod",
    ]
    assert text.exit_code == 0, text.output
    assert f"platform/payments-api ({PROJECT_REF})" in text.stdout
    assert "metadata; no values from a signed-in session" in one_line(text.stdout)


def test_environment_list_needs_only_a_project(token: FakeSecretsApi) -> None:
    result = invoke("environment", "list", "--project", PROJECT_REF)

    assert result.exit_code == 0, result.output
    prod = next(row for row in table_rows(result.stdout) if row[0] == "prod")
    assert prod[:5] == ["prod", "Prod", "production", "yes", "blocked"]
    dev = next(row for row in table_rows(result.stdout) if row[0] == "dev")
    assert dev[3] == "metadata,"  # neither protected nor a command-line setting
    (request,) = token.secrets_requests()
    assert json.loads(request.content) == {"project": PROJECT_REF}


def test_an_older_server_s_restricted_environments_are_shown_as_protected(
    token: FakeSecretsApi,
) -> None:
    token.former_names = True

    listed = invoke("environment", "list", "--project", PROJECT_REF)
    printed = invoke("environment", "list", "--project", PROJECT_REF, json_output=True)
    created = invoke(
        "environment", "create", "prod-eu", "--tier", "production", "--project", PROJECT_REF
    )
    shown = invoke("status", "--project", PROJECT_REF, "--env", "prod", json_output=True)

    prod = next(row for row in table_rows(listed.stdout) if row[0] == "prod")
    assert prod[:5] == ["prod", "Prod", "production", "yes", "-"]
    environments = [entry["environment"] for entry in stdout_json(printed)["environments"]]
    assert [item["protected"] for item in environments] == [False, False, True]
    assert all("restricted" not in item for item in environments)
    assert "Created prod-eu (production, protected)." in one_line(created.output)
    assert stdout_json(shown)["environment"]["protected"] is True


@pytest.mark.parametrize(
    ("environment", "label"),
    [
        ({"protected": False, "cli_access": "ask", "confirmation_window_seconds": 3600}, ""),
        (
            {"protected": True, "cli_access": "ask", "confirmation_window_seconds": 3600},
            "asks in the browser (1 h)",
        ),
        (
            {"protected": True, "cli_access": "ask", "confirmation_window_seconds": 5400},
            "asks in the browser (1 h 30 min)",
        ),
        (
            {"protected": True, "cli_access": "ask", "confirmation_window_seconds": 900},
            "asks in the browser (15 min)",
        ),
        ({"protected": True, "cli_access": "ask"}, "asks in the browser"),
        ({"protected": True, "cli_access": "allow"}, "never asks"),
        ({"protected": True, "cli_access": "block"}, "blocked"),
        ({"protected": True, "cli_access": "later"}, "later"),
        ({"protected": True}, "-"),
    ],
)
def test_a_protected_environment_says_how_it_treats_the_command_line(
    environment: dict, label: str
) -> None:
    assert commands_mod._command_line_label(environment) == label


def test_status_says_how_a_protected_environment_treats_the_command_line(
    token: FakeSecretsApi,
) -> None:
    result = invoke("status", "--project", PROJECT_REF, "--env", "prod")

    assert result.exit_code == 0, result.output
    shown = one_line(result.stdout)
    assert "prod (production, protected, se_8rkw2n4z), from flag" in shown
    assert "Command line blocked" in shown


def test_environment_list_through_a_trusted_link(
    person: FakeSecretsApi, secrets_home: Path
) -> None:
    link = write_link(secrets_home)
    trust.record(link, profile="default", account=ACCOUNT["ref"])

    result = invoke("environment", "list", json_output=True)

    assert result.exit_code == 0, result.output
    (request,) = person.secrets_requests()
    assert json.loads(request.content) == {"project": PROJECT_REF}


def test_environment_list_without_a_project(token: FakeSecretsApi) -> None:
    result = invoke("environment", "list")

    assert result.exit_code == 2
    assert "No project selected. Pass --project, or run rvs secrets init." in one_line(
        result.stderr
    )


def test_project_create_sends_one_generated_key(person: FakeSecretsApi) -> None:
    person.replies = [httpx.Response(503, json={"error": {"code": "ServiceBusy"}})]

    result = invoke("project", "create", "platform/billing", "--description", "Billing")

    assert result.exit_code == 0, result.output
    first, second = bodies(person, "/v0/secrets/projects")
    assert first == second
    assert len(first.pop("idempotency_key")) == 36
    assert first == {"namespace": "platform", "name": "billing", "description": "Billing"}
    assert f"Created platform/billing ({PROJECT_REF})." in one_line(result.stdout)
    assert (
        "prod is protected. Your access covers dev and staging; to work in prod, give "
        "yourself access in the browser."
    ) in one_line(result.stderr)


def test_project_create_needs_namespace_and_name(person: FakeSecretsApi) -> None:
    result = invoke("project", "create", "billing")

    assert result.exit_code == 2
    assert "NAMESPACE/NAME" in result.stderr
    assert person.secrets_requests() == []


def test_project_create_by_a_token_gets_the_management_copy(token: FakeSecretsApi) -> None:
    token.replies = [api_error(403, "Forbidden", required=["project.create"])]

    result = invoke("project", "create", "platform/billing", json_output=True)

    assert result.exit_code == 1
    assert stderr_json(result)["message"] == (
        "Managing projects needs a signed-in session: unset RVS_TOKEN or RVS_WORKLOAD and run "
        "rvs auth login."
    )


def test_a_create_cut_off_in_transit_may_have_succeeded(person: FakeSecretsApi) -> None:
    person.replies = [httpx.ReadError("connection reset")] * 4

    result = invoke("project", "create", "platform/billing", json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "NetworkError"
    assert error["message"].endswith(
        "The request may have succeeded; check with rvs secrets project list."
    )


# ── environment create ────────────────────────────────────────────────────────


def test_environment_create_by_ref_sends_the_slug_as_name(person: FakeSecretsApi) -> None:
    result = invoke("environment", "create", "qa", "--tier", "staging", "--project", PROJECT_REF)

    assert result.exit_code == 0, result.output
    assert paths(person) == [f"/v0/secrets/projects/{PROJECT_REF}/environments"]
    (body,) = bodies(person, f"/v0/secrets/projects/{PROJECT_REF}/environments")
    assert len(body.pop("idempotency_key")) == 36
    assert body == {"slug": "qa", "name": "qa", "tier": "staging"}
    assert "Created qa (staging)." in result.stdout


def test_environment_create_by_name_resolves_the_project_first(person: FakeSecretsApi) -> None:
    result = invoke(
        "environment",
        "create",
        "prod-eu",
        "--tier",
        "production",
        "--name",
        "Production EU",
        "--position",
        "4",
        "--project",
        "platform/payments-api",
    )

    assert result.exit_code == 0, result.output
    assert paths(person) == [
        "/v0/secrets/projects/resolve",
        f"/v0/secrets/projects/{PROJECT_REF}/environments",
    ]
    (body,) = bodies(person, f"/v0/secrets/projects/{PROJECT_REF}/environments")
    assert (body["name"], body["position"]) == ("Production EU", 4)
    assert (
        "Created prod-eu (production, protected). No one can use its values yet; give access "
        "in the browser."
    ) in one_line(result.stdout)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["qa", "--tier", "test"], "--tier must be one of: development, staging, production."),
        (["QA", "--tier", "staging"], "SLUG must be 1-64 lowercase letters"),
    ],
)
def test_environment_create_usage_errors(
    person: FakeSecretsApi, arguments: list[str], message: str
) -> None:
    result = invoke("environment", "create", *arguments, "--project", PROJECT_REF)

    assert result.exit_code == 2
    assert message in one_line(result.stderr)
    assert person.secrets_requests() == []


# ── CI federation exits pass through ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("reply", "exit_code"),
    [
        (api_error(503, control.ISSUER_UNAVAILABLE), control.FEDERATION_TEMPORARY_EXIT_CODE),
        (api_error(403, control.WORKLOAD_UNAVAILABLE), control.FEDERATION_CONFIG_EXIT_CODE),
    ],
)
def test_ci_federation_exits_pass_through_unchanged(
    monkeypatch, capsys, fake_api: FakeSecretsApi, reply: httpx.Response, exit_code: int
) -> None:
    from rvs import entrypoint

    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion())
    monkeypatch.setattr(control.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(fake_api, "_exchange", lambda: reply)
    monkeypatch.setattr("sys.argv", ["rvs", "secrets", "get", "DB_PASSWORD", "--plain", *SELECT])

    with pytest.raises(SystemExit) as exited:
        entrypoint.main()

    assert exited.value.code == exit_code
    assert fake_api.secrets_requests() == []
    stderr = capsys.readouterr().err
    assert "NetworkError" not in stderr
    assert "Could not reach the Ravenstash API" not in stderr
    assert PLANTED not in stderr
