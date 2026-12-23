"""`rvs secrets init`: write, trust, and clear the ``rvs.toml`` link."""

import json
import os
import stat
from typing import TYPE_CHECKING

import pytest
from rvs import config as cfg_mod
from rvs.cli import app
from rvs.secrets import context as context_mod
from rvs.secrets import link as link_mod
from rvs.secrets import trust
from secrets_fakes import (
    ACCOUNT,
    DEV_REF,
    PERSONAL_PAT,
    PROD_REF,
    PROJECT_REF,
    STAGING_REF,
    WORKLOAD,
    WORKLOAD_SESSIONS,
    api_error,
    assertion,
    signed_in,
    stderr_json,
    write_profile,
)
from typer.testing import CliRunner


if TYPE_CHECKING:
    from pathlib import Path

    from secrets_fakes import FakeSecretsApi


runner = CliRunner()
POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX ownership and modes")


@pytest.fixture
def token(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    return fake_api


@pytest.fixture
def person(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    """A person signed in with a device session, the only credential that records trust."""
    write_profile(ACCOUNT["ref"], "acme")
    signed_in(monkeypatch)
    return fake_api


@pytest.fixture
def terminal(monkeypatch) -> None:
    """A person at a terminal: questions can be asked."""
    monkeypatch.setattr(context_mod, "interactive", lambda: True)
    monkeypatch.setattr("rvs.secrets.commands.interactive", lambda: True)


def init(*arguments: str, json_output: bool = False, input: str | None = None):
    root = ["--json"] if json_output else []
    return runner.invoke(app, [*root, "secrets", "init", *arguments], input=input)


def linked(directory: Path) -> link_mod.Link:
    link = link_mod.discover(directory)
    assert link is not None
    return link


def resolve_calls(fake: FakeSecretsApi) -> list:
    return [r for r in fake.secrets_requests() if r.url.path == "/v0/secrets/projects/resolve"]


# ── writing a link ────────────────────────────────────────────────────────────


def test_init_writes_a_trusted_link_from_flags(token: FakeSecretsApi, secrets_home: Path) -> None:
    result = init("--project", "platform/payments-api", "--env", "dev")

    assert result.exit_code == 0, result.output
    content = (secrets_home / "rvs.toml").read_text(encoding="utf-8")
    assert f'project = "{PROJECT_REF}"' in content
    assert 'project_name = "platform/payments-api"' in content
    assert f'environment = "{DEV_REF}"' in content
    assert 'path = "/"' in content
    if os.name != "nt":
        assert stat.S_IMODE((secrets_home / "rvs.toml").stat().st_mode) == 0o644
    entry = trust.lookup(linked(secrets_home))
    assert entry is not None
    assert (entry.profile, entry.account) == ("default", ACCOUNT["ref"])
    assert "Linked" in result.stdout
    (request,) = resolve_calls(token)
    assert json.loads(request.content) == {"project": "platform/payments-api"}
    # A token acts for its own account: no account_ref is sent.
    assert "account_ref" not in dict(request.url.params)


def test_init_json_result(token: FakeSecretsApi, secrets_home: Path) -> None:
    result = init("--project", PROJECT_REF, "-e", STAGING_REF, "--path", "api/", json_output=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "file": str(secrets_home / "rvs.toml"),
        "trusted": True,
        "project": {"ref": PROJECT_REF, "name": "platform/payments-api"},
        "environment": {"ref": STAGING_REF, "slug": "staging"},
        "path": "/api",
    }


def test_a_device_session_sends_the_acting_account(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path
) -> None:
    write_profile("ac_23456789")
    signed_in(monkeypatch)

    result = init("--project", PROJECT_REF, "--env", "dev")

    assert result.exit_code == 0, result.output
    (request,) = resolve_calls(fake_api)
    assert dict(request.url.params)["account_ref"] == "ac_23456789"
    assert request.headers["Authorization"] == "Bearer session-access-token"


def test_account_flags_and_variable_choose_the_account(
    monkeypatch, token: FakeSecretsApi, secrets_home: Path
) -> None:
    init("--project", PROJECT_REF, "--env", "dev", "--account-ref", "ac_bcde2345", "--yes")
    monkeypatch.setenv("RVS_ACCOUNT_REF", "ac_cdef2345")
    init("--project", PROJECT_REF, "--env", "dev", "--yes")
    init("--project", PROJECT_REF, "--env", "dev", "--account", "org:acme", "--yes")

    refs = [dict(request.url.params).get("account_ref") for request in resolve_calls(token)]
    assert refs == ["ac_bcde2345", "ac_cdef2345", ACCOUNT["ref"]]
    # A token's account lookup is never cached in the profile.
    assert not cfg_mod.CONFIG_FILE.exists()


def test_both_account_options_are_refused(token: FakeSecretsApi) -> None:
    result = init("--project", PROJECT_REF, "--env", "dev", "--account", "x", "--account-ref", "y")

    assert result.exit_code == 2
    assert "Pass --account or --account-ref, not both." in result.stderr
    assert token.secrets_requests() == []


def test_a_ci_workload_session_can_write_a_link(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path
) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion())
    fake_api.credential_kind = "organization_workload"

    result = init("--project", PROJECT_REF, "--env", "dev")

    assert result.exit_code == 0, result.output
    assert len(fake_api.exchanges()) == 1
    (request,) = resolve_calls(fake_api)
    assert request.headers["Authorization"] == f"Bearer {WORKLOAD_SESSIONS[0]}"
    assert "account_ref" not in dict(request.url.params)


@pytest.mark.parametrize("code", ["WorkloadSessionExpired", "CredentialStale"])
def test_an_expired_or_stale_workload_session_is_exchanged_again_once(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path, code: str
) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion())
    fake_api.replies = [api_error(401, code)]

    result = init("--project", PROJECT_REF, "--env", "dev")

    assert result.exit_code == 0, result.output
    assert len(fake_api.exchanges()) == 2
    first, second = resolve_calls(fake_api)
    assert first.headers["X-Request-Id"] == second.headers["X-Request-Id"]
    assert second.headers["Authorization"] == f"Bearer {WORKLOAD_SESSIONS[1]}"


def test_a_workload_session_still_stale_after_one_exchange_points_at_the_workload(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path
) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("RVS_OIDC_TOKEN", assertion())
    fake_api.replies = [api_error(401, "CredentialStale")] * 2

    result = init("--project", PROJECT_REF, "--env", "dev", json_output=True)

    assert result.exit_code == 1, result.output
    assert len(fake_api.exchanges()) == 2
    assert len(resolve_calls(fake_api)) == 2
    error = stderr_json(result)
    assert error["code"] == "CredentialStale"
    assert error["message"].startswith("The CI workload's access changed")
    assert "Run the job again" in error["message"]
    assert "auth login" not in error["message"]
    assert "RVS_TOKEN" not in error["message"]


def test_a_conflicting_ci_configuration_keeps_its_exit_code(
    monkeypatch, fake_api: FakeSecretsApi
) -> None:
    from rvs import entrypoint

    monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    monkeypatch.setattr(
        "sys.argv", ["rvs", "secrets", "init", "--project", PROJECT_REF, "--env", "dev"]
    )

    with pytest.raises(SystemExit) as exited:
        entrypoint.main()

    assert exited.value.code == 78
    assert fake_api.requests == []


def test_a_protected_environment_is_never_linked(token: FakeSecretsApi, secrets_home: Path) -> None:
    result = init("--project", PROJECT_REF, "--env", "prod", json_output=True)

    assert result.exit_code == 1
    assert stderr_json(result) == {
        "level": "error",
        "message": "prod is a protected environment, and a link file never selects one. "
        "Pass --env prod on each command instead.",
        "code": "LinkedEnvironmentProtected",
    }
    assert not (secrets_home / "rvs.toml").exists()


def test_an_environment_an_older_server_calls_restricted_is_never_linked(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    token.former_names = True

    result = init("--project", PROJECT_REF, "--env", "prod", json_output=True)

    assert result.exit_code == 1
    assert stderr_json(result)["code"] == "LinkedEnvironmentProtected"
    assert not (secrets_home / "rvs.toml").exists()


def test_an_unknown_environment_is_reported(token: FakeSecretsApi, secrets_home: Path) -> None:
    result = init("--project", PROJECT_REF, "--env", "qa")

    assert result.exit_code == 1
    assert "platform/payments-api has no environment qa." in result.stderr


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("--project", PROJECT_REF), "needs --project and --env"),
        (("--env", "dev"), "needs --project and --env"),
        ((), "needs --project and --env"),
        (("--project", "Bad Name", "--env", "dev"), "--project must be"),
        (("--project", PROJECT_REF, "--env", "Dev!"), "--env must be"),
        (("--project", PROJECT_REF, "--env", "dev", "--path", "../x"), "--path must be"),
        (("--clear", "--project", PROJECT_REF), "--clear cannot be combined"),
    ],
)
def test_usage_errors_exit_2_without_a_request(
    token: FakeSecretsApi, arguments: tuple[str, ...], message: str
) -> None:
    result = init(*arguments)

    assert result.exit_code == 2
    assert message in result.stderr
    assert token.secrets_requests() == []


def test_server_refusals_use_the_secrets_copy(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path
) -> None:
    write_profile("ac_23456789", handle="alice")
    signed_in(monkeypatch)
    fake_api.replies = [
        api_error(
            403,
            "SecretsBetaAccessRequired",
            capability="secrets.beta_access",
            reason="secrets_beta_access_required",
        )
    ]

    result = init("--project", PROJECT_REF, "--env", "dev", json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["message"] == (
        "Secrets management is not turned on for user:alice. Contact support@ravenstash.com."
    )
    assert error["details"]["capability"] == "secrets.beta_access"
    assert error["request_id"] == "rvs-request"
    assert len(resolve_calls(fake_api)) == 1


def test_a_project_of_another_account_gets_the_device_session_hint(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path
) -> None:
    write_profile()
    signed_in(monkeypatch)
    fake_api.replies = [api_error(404, "NotFound", "Project not found.")]

    result = init("--project", PROJECT_REF, "--env", "dev")

    assert result.exit_code == 1
    assert "pass --account or run rvs account switch" in " ".join(result.stderr.split())


# ── an existing rvs.toml ──────────────────────────────────────────────────────


def test_a_secrets_only_file_is_replaced_after_confirmation(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    (secrets_home / "rvs.toml").write_text("# empty\n", encoding="utf-8")

    refused = init("--project", PROJECT_REF, "--env", "dev")
    replaced = init("--project", PROJECT_REF, "--env", "dev", "--yes")
    again = init("--project", PROJECT_REF, "--env", "dev")

    assert refused.exit_code == 1
    assert "Replace rvs.toml in" in refused.stderr and "Pass --yes" in refused.stderr
    assert replaced.exit_code == 0, replaced.output
    # The same table again needs no question.
    assert again.exit_code == 0, again.output
    assert trust.lookup(linked(secrets_home)) is not None


def test_a_person_can_decline_the_replacement(
    token: FakeSecretsApi, secrets_home: Path, terminal: None
) -> None:
    (secrets_home / "rvs.toml").write_text("# keep me\n", encoding="utf-8")

    result = init("--project", PROJECT_REF, "--env", "dev", input="n\n")

    assert result.exit_code == 1
    assert result.stderr.strip().endswith("Cancelled.")
    assert (secrets_home / "rvs.toml").read_text(encoding="utf-8") == "# keep me\n"


def test_a_file_with_other_settings_is_left_alone(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    original = '[tool]\nname = "x"\n'
    (secrets_home / "rvs.toml").write_text(original, encoding="utf-8")

    text = init("--project", PROJECT_REF, "--env", "dev", "--yes")
    as_json = init("--project", PROJECT_REF, "--env", "dev", "--yes", json_output=True)

    assert text.exit_code == 1
    assert text.stdout.startswith("# Ravenstash Secrets link.")
    assert f'project = "{PROJECT_REF}"' in text.stdout
    assert "add this [secrets] table yourself" in text.stderr
    assert as_json.exit_code == 1
    error = stderr_json(as_json)
    assert error["code"] == "LinkNotWritten"
    assert error["details"]["table"].startswith("# Ravenstash Secrets link.")
    assert (secrets_home / "rvs.toml").read_text(encoding="utf-8") == original


def test_a_symlinked_rvs_toml_is_refused(token: FakeSecretsApi, secrets_home: Path) -> None:
    target = secrets_home.parent / "elsewhere.toml"
    target.write_text("# x\n", encoding="utf-8")
    (secrets_home / "rvs.toml").symlink_to(target)

    result = init("--project", PROJECT_REF, "--env", "dev", "--yes")

    assert result.exit_code == 1
    assert "is a symbolic link" in result.stderr
    assert token.secrets_requests() == []


@POSIX
def test_a_read_only_trust_store_still_writes_the_link(
    monkeypatch, token: FakeSecretsApi, secrets_home: Path
) -> None:
    home = secrets_home.parent / "home" / ".rvs"
    home.chmod(0o500)
    try:
        result = init("--project", PROJECT_REF, "--env", "dev", json_output=True)
    finally:
        home.chmod(0o700)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["trusted"] is False
    warning = stderr_json(result)
    assert warning["level"] == "warning"
    assert warning["message"].startswith("Wrote rvs.toml but could not record trust (")
    assert (secrets_home / "rvs.toml").exists()


# ── the interactive picker ────────────────────────────────────────────────────


def test_a_person_picks_a_project_environment_and_path(
    monkeypatch, token: FakeSecretsApi, secrets_home: Path, terminal: None
) -> None:
    choices = iter([0, 1])
    renders: list[str] = []

    def select_index(*, item_count: int, initial_index: int, render, unavailable_message: str):
        renders.append(render(initial_index))
        return next(choices)

    monkeypatch.setattr("rvs.interactive.select_index", select_index)

    result = init(input="/api/\n")

    assert result.exit_code == 0, result.output
    link = linked(secrets_home)
    assert (link.project, link.environment, link.path) == (PROJECT_REF, STAGING_REF, "/api")
    assert "platform/payments-api (sp_k7qf2m9d)" in renders[0]
    assert "dev (development)" in renders[1]
    assert "prod" not in renders[1]
    assert "Not selectable: prod (protected; pass --env on each command)." in result.stderr
    listing = token.secrets_requests()[0]
    assert (listing.method, listing.url.path) == ("GET", "/v0/secrets/projects")
    assert dict(listing.url.params)["limit"] == "100"


def test_the_picker_reports_an_empty_project_list(
    token: FakeSecretsApi, secrets_home: Path, terminal: None
) -> None:
    token.projects = []

    result = init()

    assert result.exit_code == 1
    assert "No projects are visible to this account." in result.stderr


def test_the_picker_refuses_when_every_environment_is_protected(
    monkeypatch, token: FakeSecretsApi, secrets_home: Path, terminal: None
) -> None:
    from secrets_fakes import ENVIRONMENTS

    monkeypatch.setattr(
        "secrets_fakes.ENVIRONMENTS", [item for item in ENVIRONMENTS if item["protected"]]
    )

    result = init("--project", PROJECT_REF)

    assert result.exit_code == 1
    assert "every one is protected" in result.stderr


# ── trusting the nearest link ─────────────────────────────────────────────────


def write_link(directory: Path, environment: str = DEV_REF) -> None:
    content = link_mod.render(
        project=PROJECT_REF,
        project_name="platform/old-name",
        environment=environment,
        environment_slug="dev",
        path="/",
    )
    (directory / "rvs.toml").write_bytes(content)
    (directory / "rvs.toml").chmod(0o644)


def test_trust_records_the_nearest_link_after_showing_it(
    person: FakeSecretsApi, secrets_home: Path, terminal: None
) -> None:
    write_link(secrets_home)
    nested = secrets_home / "src"
    nested.mkdir()
    os.chdir(nested)

    result = init("--trust", input="y\n")

    assert result.exit_code == 0, result.output
    assert f"rvs.toml in {secrets_home} selects:" in result.stderr
    assert "Account:     acme (ac_acme2345)" in result.stderr
    assert f"Environment: dev (development, {DEV_REF})" in result.stderr
    assert "The names in rvs.toml differ from the current ones" in result.stderr
    assert trust.lookup(linked(secrets_home)) is not None


def test_trust_needs_yes_without_a_terminal(person: FakeSecretsApi, secrets_home: Path) -> None:
    write_link(secrets_home)

    refused = init("--trust", json_output=True)
    accepted = init("--trust", "--yes", json_output=True)

    assert refused.exit_code == 1
    assert stderr_json(refused)["code"] == "ConfirmationRequired"
    assert accepted.exit_code == 0, accepted.output
    assert json.loads(accepted.stdout)["trusted"] is True


def test_trust_refuses_a_link_to_a_protected_environment(
    person: FakeSecretsApi, secrets_home: Path
) -> None:
    write_link(secrets_home, environment=PROD_REF)

    result = init("--trust", "--yes")

    assert result.exit_code == 1
    assert "rvs.toml selects prod, which is now protected" in " ".join(result.stderr.split())
    assert trust.load() == []


def test_trust_refuses_a_link_to_what_an_older_server_calls_restricted(
    person: FakeSecretsApi, secrets_home: Path
) -> None:
    person.former_names = True
    write_link(secrets_home, environment=PROD_REF)

    result = init("--trust", "--yes")

    assert result.exit_code == 1
    assert "rvs.toml selects prod, which is now protected" in " ".join(result.stderr.split())
    assert trust.load() == []


def test_trust_without_a_link_is_a_usage_error(token: FakeSecretsApi) -> None:
    result = init("--trust", "--yes")

    assert result.exit_code == 2
    assert "No rvs.toml with a [secrets] table was found" in result.stderr


@pytest.mark.parametrize("credential", ["token", "workload"])
def test_trust_records_nothing_for_a_token_or_ci_workload(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path, credential: str
) -> None:
    if credential == "token":
        monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    else:
        monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
        monkeypatch.setenv("RVS_OIDC_TOKEN", assertion())
    write_link(secrets_home)
    store = trust.store_path()

    result = init("--trust", "--yes", json_output=True)

    assert result.exit_code == 1, result.output
    error = stderr_json(result)
    assert error["code"] == "LinkNotTrusted"
    assert "records nothing" in error["message"]
    assert "RVS_SECRETS_TRUST_LINK=1" in error["message"]
    assert not store.exists()
    assert fake_api.secrets_requests() == []


@POSIX
def test_trust_reports_an_unsafe_store(person: FakeSecretsApi, secrets_home: Path) -> None:
    write_link(secrets_home)
    store = trust.store_path()
    store.write_text("schema = 1\nlink = []\n", encoding="utf-8")
    store.chmod(0o666)

    result = init("--trust", "--yes", json_output=True)

    assert result.exit_code == 1, result.output
    error = stderr_json(result)
    assert error["code"] == "TrustNotRecorded"
    assert error["message"].startswith(f"Could not record trust for rvs.toml in {secrets_home} (")
    assert "group or others can write it" in error["message"]
    assert "pass --project and --env" in error["message"]
    assert "schema = 1" in store.read_text(encoding="utf-8")


def test_trust_reports_a_read_only_store(
    monkeypatch, person: FakeSecretsApi, secrets_home: Path
) -> None:
    write_link(secrets_home)

    def read_only(*_args: object, **_kwargs: object) -> None:
        raise trust.TrustStoreError(f"{trust.store_path().parent}: Read-only file system")

    monkeypatch.setattr(trust, "record", read_only)

    result = init("--trust", "--yes")

    assert result.exit_code == 1, result.output
    assert not isinstance(result.exception, trust.TrustStoreError)
    assert "Could not record trust" in result.stderr
    assert "Read-only file system" in " ".join(result.stderr.split())


# ── clearing ──────────────────────────────────────────────────────────────────


def test_clear_deletes_a_secrets_only_link_and_forgets_it(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    init("--project", PROJECT_REF, "--env", "dev")
    assert trust.load()

    refused = init("--clear")
    kept = trust.load()
    deleted = init("--clear", "--yes", json_output=True)
    nothing = init("--clear")

    assert refused.exit_code == 1
    assert "Pass --yes" in refused.stderr
    assert len(kept) == 1
    assert deleted.exit_code == 0, deleted.output
    assert json.loads(deleted.stdout) == {
        "file": str(secrets_home / "rvs.toml"),
        "deleted": True,
        "trust_forgotten": True,
    }
    assert not (secrets_home / "rvs.toml").exists()
    assert trust.load() == []
    assert nothing.exit_code == 0
    assert "There is no rvs.toml" in nothing.stdout
    assert token.secrets_requests()[1:] == []


def test_clear_keeps_other_settings_but_forgets_trust(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    init("--project", PROJECT_REF, "--env", "dev")
    path = secrets_home / "rvs.toml"
    path.write_text(path.read_text(encoding="utf-8") + '[tool]\nname = "x"\n', encoding="utf-8")

    result = init("--clear", "--yes")

    assert result.exit_code == 1
    assert "remove its [secrets] table yourself" in result.stderr
    assert path.exists()
    assert trust.load() == []


def test_clear_text_output(token: FakeSecretsApi, secrets_home: Path) -> None:
    init("--project", PROJECT_REF, "--env", "dev")

    result = init("--clear", "--yes")

    assert result.exit_code == 0
    assert "Deleted rvs.toml in" in result.stdout


def test_init_and_clear_use_the_physical_working_directory(
    monkeypatch, token: FakeSecretsApi, secrets_home: Path
) -> None:
    alias = secrets_home.parent / "alias"
    alias.symlink_to(secrets_home, target_is_directory=True)
    monkeypatch.chdir(alias)
    physical = str(secrets_home.resolve() / "rvs.toml")

    written = init("--project", PROJECT_REF, "--env", "dev", json_output=True)
    found = link_mod.discover()
    trusted = found is not None and trust.lookup(found) is not None
    deleted = init("--clear", "--yes", json_output=True)

    assert written.exit_code == 0, written.output
    assert json.loads(written.stdout)["file"] == physical
    assert found is not None
    assert str(found.file) == physical
    assert trusted
    assert deleted.exit_code == 0, deleted.output
    assert json.loads(deleted.stdout) == {
        "file": physical,
        "deleted": True,
        "trust_forgotten": True,
    }
