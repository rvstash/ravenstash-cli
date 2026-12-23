"""What a `rvs secrets` command works on: selectors, links, trust, and the acting account."""

import itertools
import os
import sys
from typing import TYPE_CHECKING

import pytest
from rvs import config as cfg_mod
from rvs import output
from rvs.secrets import context as context_mod
from rvs.secrets import link as link_mod
from rvs.secrets import selection as sel
from rvs.secrets import trust
from rvs.secrets.api import Credential
from rvs.secrets.errors import ErrorContext, SecretsError
from secrets_fakes import (
    ACCOUNT,
    AUTOMATION_TOKEN,
    DEV_REF,
    PERSONAL_PAT,
    PROD_REF,
    PROJECT_REF,
    STAGING_REF,
    WORKLOAD,
    assertion,
    signed_in,
    write_profile,
)


if TYPE_CHECKING:
    from pathlib import Path

    from secrets_fakes import FakeSecretsApi


SESSION = Credential("session", "cli_session", "default")
TOKEN = Credential("token", "personal_pat", "default")
PROFILE_ACCOUNT = "ac_23456789"


def refused(call, *args, **kwargs) -> SecretsError:
    with pytest.raises(SecretsError) as raised:
        call(*args, **kwargs)
    return raised.value


# ── folder paths ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/", "/"),
        ("api", "/api"),
        ("/api", "/api"),
        ("api/", "/api"),
        ("/api/", "/api"),
        ("a/b_c/D-9", "/a/b_c/D-9"),
        ("/".join(["f"] * 20), "/" + "/".join(["f"] * 20)),
        ("x" * 64, "/" + "x" * 64),
    ],
)
def test_folder_paths_are_canonical(value: str, expected: str) -> None:
    assert sel.normalize_path(value) == expected


@pytest.mark.parametrize(
    "value",
    ["", "//", "/a//b", "a//", ".", "..", "a/./b", "a/../b", "a b", "a.b", "é", "x" * 65, "a\\b"],
)
def test_bad_folder_paths_are_usage_errors(value: str) -> None:
    error = refused(sel.normalize_path, value)

    assert (error.code, error.exit_code) == ("PathInvalid", 2)
    assert "--path must be / or folder names" in str(error)


def test_more_than_twenty_levels_are_refused() -> None:
    error = refused(sel.normalize_path, "/".join(["f"] * 21), option="--to")

    assert str(error) == "--to is deeper than 20 folders."
    assert error.exit_code == 2


def test_a_git_bash_rewritten_path_gets_the_msys_hint(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    error = refused(sel.normalize_path, "C:/Program Files/Git/api")

    assert error.code == "PathInvalid"
    assert "Git Bash rewrites arguments" in str(error)
    assert "MSYS_NO_PATHCONV=1" in str(error)


# ── selectors ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "value",
    [
        PROJECT_REF,
        "payments-api",
        "a",
        "a" * 64,
        "api2",
        "platform/payments-api",
        "Platform-Team/api",
        "in_abcdefgh/payments-api",
    ],
)
def test_project_selectors(value: str) -> None:
    assert sel.validate_project(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "Payments",
        "1api",
        "-api",
        "api-",
        "a--b",
        "a_b",
        "a" * 65,
        "sp_short",
        "a/b/c",
        "/api",
        "platform/",
        "-ns/api",
        "platform/Api",
        "pay ments",
    ],
)
def test_bad_project_selectors_are_usage_errors(value: str) -> None:
    error = refused(sel.validate_project, value)

    assert (error.code, error.exit_code) == ("SelectionInvalid", 2)


@pytest.mark.parametrize("value", ["dev", "0", "prod-eu-1", "a" * 64, DEV_REF])
def test_environment_selectors(value: str) -> None:
    assert sel.validate_environment(value) == value


@pytest.mark.parametrize("value", ["", "Dev", "-dev", "dev-", "dev_eu", "a" * 65, "se_x"])
def test_bad_environment_selectors_are_usage_errors(value: str) -> None:
    error = refused(sel.validate_environment, value)

    assert (error.code, error.exit_code) == ("SelectionInvalid", 2)


# ── flags, then a trusted link ────────────────────────────────────────────────


def a_link(tmp_path: Path, path: str) -> link_mod.Link:
    return link_mod.Link(
        file=tmp_path / "rvs.toml",
        sha256="0" * 64,
        project=PROJECT_REF,
        environment=DEV_REF,
        path=path,
    )


PROJECTS = (None, PROJECT_REF, "platform/payments-api")
ENVIRONMENTS = (None, "dev", STAGING_REF)
PATHS = ((), ("api",), ("/a/", "b"))
LINKS = (None, "/", "/web")


@pytest.mark.parametrize(
    ("project", "environment", "paths", "linked_path"),
    list(itertools.product(PROJECTS, ENVIRONMENTS, PATHS, LINKS)),
)
def test_selection_matrix(
    tmp_path: Path,
    project: str | None,
    environment: str | None,
    paths: tuple[str, ...],
    linked_path: str | None,
) -> None:
    link = a_link(tmp_path, linked_path) if linked_path is not None else None
    discovered: list[bool] = []
    trusted: list[link_mod.Link] = []

    def discover() -> link_mod.Link | None:
        discovered.append(True)
        return link

    def require_trust(found: link_mod.Link) -> tuple[str, None]:
        trusted.append(found)
        return trust.STORE, None

    def select() -> sel.Selection:
        return sel.require_selection(
            project=project,
            environment=environment,
            paths=paths,
            discover=discover,
            require_trust=require_trust,
        )

    flag_paths = tuple(sel.normalize_path(path) for path in paths)
    if project is not None and environment is None:
        error = refused(select)
        assert (error.code, error.exit_code, str(error)) == (
            "SelectionRequired",
            2,
            "--project needs --env.",
        )
        assert discovered == []
        return
    if project is not None:
        chosen = select()
        assert (chosen.project, chosen.environment, chosen.environment_source) == (
            project,
            environment,
            sel.FLAG,
        )
        assert chosen.paths == (flag_paths or ("/",))
        assert chosen.path_source == (sel.FLAG if paths else sel.DEFAULT)
        assert (chosen.link, chosen.trust) == (None, None)
        # Flags win: no link is read, so an untrusted one never matters.
        assert discovered == [] and trusted == []
        return
    if link is None:
        error = refused(select)
        assert (error.code, error.exit_code) == ("SelectionRequired", 2)
        assert "Pass --project and --env, or run rvs secrets init." in str(error)
        return
    chosen = select()
    assert trusted == [link]
    assert chosen.project == PROJECT_REF
    assert chosen.environment == (environment or DEV_REF)
    assert chosen.environment_source == (sel.FLAG if environment else sel.LINK)
    assert chosen.paths == (flag_paths or (linked_path,))
    assert chosen.path_source == (sel.FLAG if paths else sel.LINK)
    assert (chosen.link, chosen.trust) == (link, trust.STORE)


def test_an_untrusted_link_stops_the_command(tmp_path: Path) -> None:
    link = a_link(tmp_path, "/")

    def require_trust(found: link_mod.Link):
        raise trust.not_trusted(found)

    error = refused(
        sel.require_selection,
        project=None,
        environment="dev",
        discover=lambda: link,
        require_trust=require_trust,
    )

    assert error.code == "LinkNotTrusted"
    assert error.exit_code == 1


def test_selectors_are_checked_before_any_link_is_read(tmp_path: Path) -> None:
    def discover():
        raise AssertionError("no link is read")

    for project, environment, paths in [
        (None, "Bad", ()),
        (None, "dev", ("..",)),
        ("Bad", "dev", ()),
        (PROJECT_REF, "dev!", ()),
    ]:
        error = refused(
            sel.require_selection,
            project=project,
            environment=environment,
            paths=paths,
            discover=discover,
            require_trust=lambda _link: (trust.STORE, None),
        )
        assert error.exit_code == 2


# ── the acting account ────────────────────────────────────────────────────────


@pytest.fixture
def profile(secrets_home: Path) -> None:
    write_profile(PROFILE_ACCOUNT, handle="alice")


def entry(account: str | None, profile: str = "default") -> trust.TrustEntry:
    return trust.TrustEntry(
        file="/x/rvs.toml", sha256="0" * 64, trusted_at="2026-12-01T00:00:00Z", profile=profile,
        account=account,
    )  # fmt: skip


def test_a_device_session_acts_for_the_profile_account(profile: None) -> None:
    assert sel.acting_account(SESSION) == sel.ActingAccount(PROFILE_ACCOUNT, "user:alice")


def test_a_trusted_link_steers_a_device_session_to_its_account(profile: None) -> None:
    acting = sel.acting_account(SESSION, trust_entry=entry(ACCOUNT["ref"]))

    assert acting == sel.ActingAccount(ACCOUNT["ref"], None)


@pytest.mark.parametrize("trusted", [entry(ACCOUNT["ref"], profile="work"), entry(None)])
def test_a_link_trusted_elsewhere_or_without_an_account_is_ignored(
    profile: None, trusted: trust.TrustEntry
) -> None:
    assert sel.acting_account(SESSION, trust_entry=trusted).ref == PROFILE_ACCOUNT


def test_the_account_variable_beats_the_link_and_profile(monkeypatch, profile: None) -> None:
    monkeypatch.setenv("RVS_ACCOUNT_REF", f" {PROFILE_ACCOUNT} ")

    acting = sel.acting_account(SESSION, trust_entry=entry(ACCOUNT["ref"]))

    assert acting == sel.ActingAccount(PROFILE_ACCOUNT, "user:alice")


def test_the_account_ref_flag_beats_everything(monkeypatch, profile: None) -> None:
    monkeypatch.setenv("RVS_ACCOUNT_REF", "ac_cdef2345")

    acting = sel.acting_account(TOKEN, account_ref="ac_bcde2345", trust_entry=entry("ac_x"))

    assert acting == sel.ActingAccount("ac_bcde2345", None)


def test_account_option_errors(profile: None) -> None:
    both = refused(sel.acting_account, SESSION, account="acme", account_ref="ac_bcde2345")
    empty = refused(sel.acting_account, SESSION, account_ref=" ")

    assert (both.code, both.exit_code) == ("SelectionInvalid", 2)
    assert str(empty) == "--account-ref cannot be empty."


def test_automation_sends_no_account_unless_asked(monkeypatch, profile: None) -> None:
    assert sel.acting_account(TOKEN, trust_entry=entry(ACCOUNT["ref"])) == sel.ActingAccount(None)
    workload = Credential("oidc", None, "default")
    assert sel.acting_account(workload).ref is None
    monkeypatch.setenv("RVS_ACCOUNT_REF", ACCOUNT["ref"])
    assert sel.acting_account(workload).ref == ACCOUNT["ref"]


def test_a_signed_out_profile_sends_no_account(secrets_home: Path) -> None:
    assert sel.acting_account(SESSION) == sel.ActingAccount(None)


def test_an_account_name_is_looked_up_and_cached_only_for_a_device_session(
    monkeypatch, profile: None
) -> None:
    from rvs.account import commands as account_cmd

    calls: list[tuple[str, str]] = []
    item = {"ref": ACCOUNT["ref"], "handle": "acme", "type": "organization"}

    def resolve_account(selector: str, profile: str | None = None) -> dict:
        calls.append(("resolve", selector))
        return item

    def accounts(profile: str | None = None) -> list[dict]:
        calls.append(("accounts", str(profile)))
        return [item]

    monkeypatch.setattr(account_cmd, "resolve_account", resolve_account)
    monkeypatch.setattr(account_cmd, "accounts", accounts)

    assert sel.acting_account(SESSION, account="org:acme") == sel.ActingAccount(
        ACCOUNT["ref"], "org:acme"
    )
    assert sel.acting_account(TOKEN, account="acme") == sel.ActingAccount(
        ACCOUNT["ref"], "org:acme"
    )
    assert calls == [("resolve", "org:acme"), ("accounts", "default")]


def test_a_broken_profile_has_no_cached_name(monkeypatch, profile: None) -> None:
    cfg_mod.CONFIG_FILE.write_text("not = [toml\n", encoding="utf-8")

    assert sel.cached_account_name("default", PROFILE_ACCOUNT) is None
    assert sel.cached_account_name("default", None) is None


# ── open_selection with the API ───────────────────────────────────────────────


class Questions(list[str]):
    """The questions asked, and the answers still to give (yes when none are left)."""

    def __init__(self) -> None:
        super().__init__()
        self.answers: list[bool] = []


@pytest.fixture
def asked(monkeypatch) -> Questions:
    """A person at a terminal; the questions asked are recorded."""
    questions = Questions()

    def ask(question: str) -> bool:
        questions.append(question)
        return questions.answers.pop(0) if questions.answers else True

    monkeypatch.setattr(context_mod, "interactive", lambda: True)
    monkeypatch.setattr(context_mod, "ask", ask)
    return questions


def write_link(directory: Path, environment: str = DEV_REF, path: str = "/api") -> None:
    content = link_mod.render(
        project=PROJECT_REF,
        project_name="platform/payments-api",
        environment=environment,
        environment_slug="dev",
        path=path,
    )
    (directory / "rvs.toml").write_bytes(content)
    (directory / "rvs.toml").chmod(0o644)


def open_here(**kwargs):
    defaults = {"profile": None, "project": None, "environment": None}
    return context_mod.open_selection(ErrorContext(), **(defaults | kwargs))


def account_refs(fake: FakeSecretsApi) -> list[str | None]:
    return [dict(r.url.params).get("account_ref") for r in fake.secrets_requests()]


def test_flags_select_without_reading_a_link(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path
) -> None:
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    (secrets_home / "rvs.toml").write_text("not toml [", encoding="utf-8")

    chosen, api, credential = open_here(project=PROJECT_REF, environment="dev", paths=["x"])

    assert (chosen.project, chosen.environment, chosen.paths) == (PROJECT_REF, "dev", ("/x",))
    assert (credential.source, credential.kind) == ("token", "personal_pat")
    assert api.account_ref is None
    assert fake_api.requests == []


def test_a_person_trusts_a_link_once(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path, asked: Questions
) -> None:
    write_profile(PROFILE_ACCOUNT)
    signed_in(monkeypatch)
    write_link(secrets_home)
    nested = secrets_home / "a" / "b"
    nested.mkdir(parents=True)
    os.chdir(nested)

    first, api, _ = open_here()
    second, again, _ = open_here()

    assert len(asked) == 1
    assert asked[0].startswith(f"rvs.toml in {secrets_home} selects:")
    assert asked[0].endswith("Trust this file for `rvs secrets` commands?")
    assert (first.project, first.environment, first.paths) == (PROJECT_REF, DEV_REF, ("/api",))
    assert first.trust == second.trust == trust.STORE
    # The question used the profile's account; the trusted link then acts for
    # the account that owns the project.
    assert account_refs(fake_api) == [PROFILE_ACCOUNT]
    assert api.account_ref == again.account_ref == ACCOUNT["ref"]
    recorded = trust.load()
    assert [(item.profile, item.account) for item in recorded] == [("default", ACCOUNT["ref"])]


def test_a_declined_link_is_not_recorded(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path, asked: Questions
) -> None:
    write_profile(PROFILE_ACCOUNT)
    signed_in(monkeypatch)
    write_link(secrets_home)
    asked.answers.append(False)

    error = refused(open_here)

    assert (error.code, str(error)) == ("Cancelled", "Cancelled.")
    assert trust.load() == []


@pytest.mark.parametrize("former_names", [False, True])
def test_a_link_to_a_protected_environment_is_refused_before_asking(
    monkeypatch,
    fake_api: FakeSecretsApi,
    secrets_home: Path,
    asked: Questions,
    former_names: bool,
) -> None:
    fake_api.former_names = former_names
    write_profile(PROFILE_ACCOUNT)
    signed_in(monkeypatch)
    write_link(secrets_home, environment=PROD_REF)

    error = refused(open_here)

    assert error.code == "LinkedEnvironmentProtected"
    assert asked == []


@pytest.mark.parametrize("variable", ["RVS_TOKEN", "RVS_WORKLOAD"])
def test_automation_never_asks_and_never_trusts(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path, asked: Questions, variable: str
) -> None:
    if variable == "RVS_TOKEN":
        monkeypatch.setenv("RVS_TOKEN", AUTOMATION_TOKEN)
    else:
        monkeypatch.setenv("RVS_WORKLOAD", WORKLOAD)
        monkeypatch.setenv("RVS_OIDC_TOKEN", assertion())
    write_link(secrets_home)

    error = refused(open_here)

    assert error.code == "LinkNotTrusted"
    assert "rvs secrets init --trust" in str(error)
    assert "RVS_SECRETS_TRUST_LINK=1" in str(error)
    assert asked == []
    assert fake_api.requests == []


def test_the_trust_variable_skips_the_check_with_a_warning_each_time(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path, capsys
) -> None:
    monkeypatch.setenv("RVS_TOKEN", AUTOMATION_TOKEN)
    monkeypatch.setenv("RVS_SECRETS_TRUST_LINK", "1")
    write_link(secrets_home)

    first, api, _ = open_here()
    open_here(environment="staging")

    assert first.trust == trust.ENVIRONMENT_VARIABLE
    assert api.account_ref is None
    assert capsys.readouterr().err.count("without a trust check (RVS_SECRETS_TRUST_LINK=1)") == 2
    assert trust.load() == []


@pytest.mark.parametrize("value", ["true", "yes", "0", ""])
def test_other_trust_variable_values_are_ignored(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path, capsys, value: str
) -> None:
    monkeypatch.setenv("RVS_TOKEN", AUTOMATION_TOKEN)
    monkeypatch.setenv("RVS_SECRETS_TRUST_LINK", value)
    write_link(secrets_home)

    error = refused(open_here)

    assert error.code == "LinkNotTrusted"
    assert "only the value 1 skips the trust check" in capsys.readouterr().err


def test_a_token_uses_a_link_trusted_on_this_computer(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path
) -> None:
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    write_link(secrets_home)
    link = link_mod.discover()
    assert link is not None
    trust.record(link, profile="default", account=ACCOUNT["ref"])

    chosen, api, _ = open_here(environment="staging", paths=["/", "web"])

    assert (chosen.environment, chosen.environment_source) == ("staging", sel.FLAG)
    assert chosen.paths == ("/", "/web")
    # A token acts for its own account even when the link recorded one.
    assert api.account_ref is None
    assert fake_api.requests == []


class Terminal:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


@pytest.mark.parametrize(
    ("stdin", "stderr", "json_output", "expected"),
    [
        (True, True, False, True),
        (True, True, True, False),
        (False, True, False, False),
        (True, False, False, False),
    ],
)
def test_questions_need_two_terminals_and_text_output(
    monkeypatch, secrets_home: Path, stdin: bool, stderr: bool, json_output: bool, expected: bool
) -> None:
    monkeypatch.setattr(sys, "stdin", Terminal(stdin))
    monkeypatch.setattr(sys, "stderr", Terminal(stderr))
    output.set_json(json_output)

    assert context_mod.interactive() is expected


def test_without_a_terminal_a_device_session_is_not_asked(
    monkeypatch, fake_api: FakeSecretsApi, secrets_home: Path
) -> None:
    write_profile(PROFILE_ACCOUNT)
    signed_in(monkeypatch)
    write_link(secrets_home)
    monkeypatch.setattr(context_mod, "interactive", lambda: False)

    error = refused(open_here)

    assert error.code == "LinkNotTrusted"
    assert fake_api.requests == []
