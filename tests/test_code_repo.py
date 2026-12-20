"""`rvs code repo` commands that only talk to the API: create, list, view, edit, and more."""

import base64
import json
from typing import TYPE_CHECKING, Any

import pytest
import typer
from code_support import (
    CODE_META,
    ORG_REF,
    PERSONAL_REF,
    REPO_REF,
    error,
    git_repository,
    namespace,
    page,
    validate_output,
)
from rvs.code import repositories


if TYPE_CHECKING:
    from code_support import CodeEnv


REPOS = "/v0/code/repositories"
NAMESPACES = "/v0/platform/namespaces"
DETAIL = f"{REPOS}/{REPO_REF}"


def _personal_namespace(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        NAMESPACES,
        params={"account_ref": PERSONAL_REF, "limit": 100},
        json=page(
            [
                namespace(
                    "me",
                    ref="in_mmmmmmmm",
                    account_ref=PERSONAL_REF,
                    account_handle="me",
                    account_type="personal",
                )
            ]
        ),
    )


def _all_namespaces(code_env: CodeEnv, *items: dict[str, Any], realm: str = "all") -> None:
    """A namespace looked up by name: in both realms unless a prefix names one."""
    code_env.add(
        "GET",
        NAMESPACES,
        params={"realm": realm, "limit": 100},
        json=page(list(items) or [namespace()]),
    )


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the polling delays instead of sleeping, on a fake clock."""
    slept: list[float] = []
    now = [0.0]

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(repositories, "_sleep", sleep)
    monkeypatch.setattr(repositories, "_clock", lambda: now[0])
    return slept


# ── create ───────────────────────────────────────────────────────────────────


def test_create_in_the_default_namespace(code_env: CodeEnv) -> None:
    _personal_namespace(code_env)
    created = git_repository("widget", "me")
    code_env.add(
        "POST",
        REPOS,
        match_json={"namespace_ref": "in_mmmmmmmm", "name": "widget"},
        json=created,
    )

    result = code_env.invoke("repo", "create", "widget")

    assert result.exit_code == 0, result.output
    assert "Created Git repository me/widget" in result.stdout
    assert "git clone https://git.rvsta.sh/me/widget.git" in result.stdout
    assert "git remote add origin https://git.rvsta.sh/me/widget.git" in result.stdout
    assert "https://app.ravenstash.com/code/in/me/widget" in result.stdout


@pytest.mark.parametrize(
    "missing", [("html_url",), ("clone_https_url", "stable_url"), ("html_url", "clone_https_url")]
)
def test_create_succeeds_when_the_answer_lacks_display_fields(
    code_env: CodeEnv, missing: tuple[str, ...]
) -> None:
    _personal_namespace(code_env)
    created = git_repository("widget", "me")
    for key in missing:
        created[key] = None
    code_env.add("POST", REPOS, json=created)

    result = code_env.invoke("repo", "create", "widget")

    # The Git repository exists: a missing address is left out, not an error.
    assert result.exit_code == 0, result.output
    assert "Created Git repository me/widget" in result.stdout
    assert result.stderr == ""
    assert ("app.ravenstash.com" in result.stdout) is ("html_url" not in missing)
    assert ("git clone" in result.stdout) is ("clone_https_url" not in missing)


def test_create_with_templates_by_namespace_name(code_env: CodeEnv) -> None:
    _all_namespaces(code_env)
    code_env.add(
        "POST",
        REPOS,
        match_json={
            "namespace_ref": "in_abcdefgh",
            "name": "widget",
            "description": "A widget",
            "add_readme": True,
            "gitignore_template": "Python",
            "license_template": "mit",
        },
        json=git_repository(),
    )

    result = code_env.invoke(
        "repo",
        "create",
        "acme/widget",
        "-d",
        "A widget",
        "--add-readme",
        "-g",
        "Python",
        "-l",
        "mit",
        "--ssh",
    )

    assert result.exit_code == 0, result.output
    assert "git clone git@git.rvsta.sh:acme/widget.git" in result.stdout


GLOBAL_NAMESPACE_REF = "gn_bcdefghj"


def _global_namespace(name: str = "alice") -> dict[str, Any]:
    return namespace(
        name, ref=GLOBAL_NAMESPACE_REF, realm="global", account_handle=name, is_default=False
    )


def test_create_in_a_global_namespace_by_its_prefix(code_env: CodeEnv) -> None:
    _all_namespaces(code_env, _global_namespace(), realm="global")
    code_env.add(
        "POST",
        REPOS,
        match_json={"namespace_ref": GLOBAL_NAMESPACE_REF, "name": "project"},
        json=git_repository(),
    )

    result = code_env.invoke("repo", "create", "global:alice/project")

    assert result.exit_code == 0, result.output


def test_create_without_a_prefix_finds_the_global_namespace(code_env: CodeEnv) -> None:
    _all_namespaces(code_env, namespace("tools"), _global_namespace())
    code_env.add(
        "POST",
        REPOS,
        match_json={"namespace_ref": GLOBAL_NAMESPACE_REF, "name": "project"},
        json=git_repository(),
    )

    result = code_env.invoke("repo", "create", "alice/project")

    assert result.exit_code == 0, result.output


def test_create_prefers_an_internal_namespace_of_the_same_name(code_env: CodeEnv) -> None:
    # SSH's precedence: an internal namespace named like a handle wins.
    _all_namespaces(code_env, _global_namespace(), namespace("alice"))
    code_env.add(
        "POST",
        REPOS,
        match_json={"namespace_ref": "in_abcdefgh", "name": "project"},
        json=git_repository(),
    )

    result = code_env.invoke("repo", "create", "alice/project")

    assert result.exit_code == 0, result.output


def test_create_with_internal_ignores_a_global_namespace(code_env: CodeEnv) -> None:
    _all_namespaces(code_env, _global_namespace(), realm="internal")

    result = code_env.invoke("repo", "create", "internal:alice/project")

    assert result.exit_code == 1
    assert "No namespace internal:alice you can use." in result.stderr
    assert code_env.requests("POST", REPOS) == []


def test_global_prefix_looks_in_every_account(code_env: CodeEnv) -> None:
    # A global name is unique: the selected account does not hide another account's.
    code_env.write_profile(active_account_ref=ORG_REF)
    personal = namespace(
        "alice",
        ref=GLOBAL_NAMESPACE_REF,
        realm="global",
        account_ref=PERSONAL_REF,
        account_handle="alice",
        is_default=False,
    )
    code_env.add("GET", NAMESPACES, params={"realm": "global", "limit": 100}, json=page([personal]))
    code_env.add(
        "POST",
        REPOS,
        match_json={"namespace_ref": GLOBAL_NAMESPACE_REF, "name": "project"},
        json=git_repository(),
    )
    created = code_env.invoke("repo", "create", "global:alice/project")
    code_env.add("GET", NAMESPACES, params={"realm": "global", "limit": 100}, json=page([personal]))
    code_env.add(
        "GET",
        REPOS,
        params={"namespace_ref": GLOBAL_NAMESPACE_REF, "limit": 30},
        json=page([git_repository()]),
    )
    listed = code_env.invoke("repo", "list", "global:alice")

    assert created.exit_code == 0, created.output
    assert listed.exit_code == 0, listed.output
    assert "acme/widget" in listed.stdout


def test_a_missing_global_namespace_names_no_account(code_env: CodeEnv) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    code_env.add("GET", NAMESPACES, params={"realm": "global", "limit": 100}, json=page([]))

    result = code_env.invoke("repo", "create", "global:nobody/project")

    assert result.exit_code == 1
    assert "No namespace global:nobody you can use." in result.stderr


def test_a_namespace_takes_one_realm_prefix(code_env: CodeEnv) -> None:
    result = code_env.invoke("repo", "create", "internal:global:alice/project")

    assert result.exit_code == 2
    assert 'Invalid namespace "internal:global:alice"' in result.stderr
    assert code_env.requests() == []


@pytest.mark.parametrize("name", ["global:project", "internal:project"])
def test_create_with_a_prefix_needs_a_namespace(code_env: CodeEnv, name: str) -> None:
    result = code_env.invoke("repo", "create", name)

    assert result.exit_code == 2
    assert "needs a namespace" in result.stderr
    assert code_env.requests() == []


def test_create_follows_the_saved_git_protocol_and_root_json(code_env: CodeEnv) -> None:
    code_env.write_profile(git_protocol="ssh")
    _all_namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository())

    human = code_env.invoke("repo", "create", "acme/widget")
    _all_namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository())
    as_json = code_env.invoke("repo", "create", "acme/widget", root_json=True)

    assert "git clone git@git.rvsta.sh:acme/widget.git" in human.stdout
    data = validate_output(as_json.stdout, "repository")
    assert data["nameWithOwner"] == "acme/widget"
    assert data["sshUrl"] == "git@git.rvsta.sh:acme/widget.git"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "Pass the new Git repository's name"),
        (("bad name",), "is not a valid Git repository name"),
        (("w", "--wait"), "--wait works only with --import-from"),
        (("w", "--source-username", "u"), "--source-username works only"),
        (("w", "--import-from", "https://h.test/a.git", "--add-readme"), "cannot be combined"),
        (("w", "--import-from", "https://h.test/a.git", "--clone"), "needs --wait"),
        (("w", "--import-from", "https://u:t@h.test/a.git"), "Do not put credentials"),
        (("w", "--import-from", "git@h.test:a.git"), "is not an HTTPS Git URL"),
        (("w", "--source", ".", "--clone"), "cannot be combined with --clone"),
        (("w", "--push"), "work only with --source"),
        (("w", "--https", "--ssh"), "not both"),
        (("w", "--import-from", "https://h.test/a.git", "--wait", "--timeout", "soon"), "duration"),
        (("w", "--import-from", "https://h.test/a.git", "--wait", "--timeout", "0"), "zero"),
    ],
)
def test_create_usage_errors_exit_2_before_any_request(
    code_env: CodeEnv, args: tuple[str, ...], message: str
) -> None:
    result = code_env.invoke("repo", "create", *args)

    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert code_env.requests() == []


def test_create_private_is_the_default(code_env: CodeEnv) -> None:
    _personal_namespace(code_env)
    code_env.add(
        "POST",
        REPOS,
        match_json={"namespace_ref": "in_mmmmmmmm", "name": "widget"},
        json=git_repository("widget", "me"),
    )

    result = code_env.invoke("repo", "create", "widget", "--private")

    assert result.exit_code == 0, result.output
    assert "Created Git repository me/widget" in result.stdout


def test_create_public_is_refused_with_the_settings_advice(code_env: CodeEnv) -> None:
    result = code_env.invoke("repo", "create", "widget", "--public", root_json=True)

    assert result.exit_code == 2, result.output
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "UsageInvalid"
    assert envelope["message"] == "--public is not supported: new Git repositories are private."
    assert envelope["hint"] == (
        "An Admin makes a Git repository public in its settings in the browser."
    )
    assert code_env.requests() == []


def test_create_source_must_be_a_checkout(code_env: CodeEnv) -> None:
    result = code_env.invoke("repo", "create", "w", "--source", str(code_env.work))

    assert result.exit_code == 2
    assert "is not a git checkout" in result.stderr


def test_import_reads_the_token_from_stdin_only(code_env: CodeEnv) -> None:
    _all_namespaces(code_env)
    code_env.add(
        "POST",
        REPOS,
        match_json={
            "namespace_ref": "in_abcdefgh",
            "name": "widget",
            "import": {
                "source_url": "https://github.com/acme/widget.git",
                "source_username": "bob",
                "source_token": "s3cret",
            },
        },
        json=git_repository(import_state="importing"),
    )

    result = code_env.invoke(
        "repo",
        "create",
        "acme/widget",
        "--import-from",
        "https://github.com/acme/widget.git",
        "--source-username",
        "bob",
        "--source-token-stdin",
        input="s3cret\n",
    )

    assert result.exit_code == 0, result.output
    assert "Importing https://github.com/acme/widget.git" in result.stdout
    assert "s3cret" not in result.output


def test_import_token_from_a_terminal_is_a_hidden_prompt(
    code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    code_env.interactive()
    asked: list[dict[str, Any]] = []
    monkeypatch.setattr(typer, "prompt", lambda text, **kwargs: asked.append(kwargs) or "s3cret")
    _all_namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository(import_state="importing"))

    result = code_env.invoke(
        "repo",
        "create",
        "acme/widget",
        "--import-from",
        "https://h.test/a.git",
        "--source-token-stdin",
    )

    assert result.exit_code == 0, result.output
    assert asked[0]["hide_input"] is True
    assert code_env.request_json("POST", REPOS)["import"]["source_token"] == "s3cret"


def test_import_with_an_empty_token_is_refused(code_env: CodeEnv) -> None:
    result = code_env.invoke(
        "repo",
        "create",
        "acme/widget",
        "--import-from",
        "https://h.test/a.git",
        "--source-token-stdin",
        input="\n",
    )

    assert result.exit_code == 2
    assert "read no token" in result.stderr


def _import_state(state: str, phase: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "state": state,
        "phase": phase,
        "source_url": "https://h.test/a.git",
        "source_host": "h.test",
        "source_username": None,
        "bytes_fetched": 0,
        "refs_total": None,
        "default_branch": None,
        "error_code": None,
        "error_message": None,
        "created_at": "2026-12-01T10:00:00Z",
        "started_at": None,
        "finished_at": None,
        "can_cancel": True,
        "can_retry": False,
        **extra,
    }


def test_import_wait_shows_phases_and_succeeds(code_env: CodeEnv, no_sleep: list[float]) -> None:
    _all_namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository(import_state="importing"))
    for state in (
        _import_state("queued"),
        _import_state("running", "fetching"),
        _import_state("running", "fetching"),
        _import_state("running", "pushing"),
        _import_state("succeeded"),
    ):
        code_env.add("GET", f"{DETAIL}/import", json=state)
    code_env.add("GET", DETAIL, json=git_repository(import_state="imported"))

    result = code_env.invoke(
        "repo", "create", "acme/widget", "--import-from", "https://h.test/a.git", "--wait"
    )

    assert result.exit_code == 0, result.output
    assert no_sleep == [2.0, 3.0, 4.5, 6.75]
    assert "Importing into acme/widget: queued" in result.stderr
    assert result.stderr.count("fetching") == 1
    assert "Importing into acme/widget: pushing" in result.stderr
    assert "Imported https://h.test/a.git into acme/widget" in result.stdout


def test_import_wait_delay_stops_growing_at_15_seconds(
    code_env: CodeEnv, no_sleep: list[float]
) -> None:
    _all_namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository(import_state="importing"))
    for _ in range(8):
        code_env.add("GET", f"{DETAIL}/import", json=_import_state("running", "fetching"))
    code_env.add("GET", f"{DETAIL}/import", json=_import_state("succeeded"))
    code_env.add("GET", DETAIL, json=git_repository())

    result = code_env.invoke(
        "repo",
        "create",
        "acme/widget",
        "--import-from",
        "https://h.test/a.git",
        "--wait",
        root_json=True,
    )

    assert result.exit_code == 0, result.output
    assert max(no_sleep) == 15.0
    assert validate_output(result.stdout, "repository")["name"] == "widget"


def test_import_wait_failure_exits_1_with_the_server_code(
    code_env: CodeEnv, no_sleep: list[float]
) -> None:
    _all_namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository(import_state="importing"))
    code_env.add(
        "GET",
        f"{DETAIL}/import",
        json=_import_state(
            "failed", error_code="SourceAuthenticationFailed", error_message="Bad credentials"
        ),
    )

    result = code_env.invoke(
        "repo",
        "create",
        "acme/widget",
        "--import-from",
        "https://h.test/a.git",
        "--wait",
        root_json=True,
    )

    assert result.exit_code == 1
    envelope = json.loads(result.stderr.splitlines()[-1])
    assert envelope["code"] == "SourceAuthenticationFailed"
    assert "Bad credentials" in envelope["message"]


def test_import_wait_canceled(code_env: CodeEnv, no_sleep: list[float]) -> None:
    _all_namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository(import_state="importing"))
    code_env.add("GET", f"{DETAIL}/import", json=_import_state("canceled"))

    result = code_env.invoke(
        "repo", "create", "acme/widget", "--import-from", "https://h.test/a.git", "--wait"
    )

    assert result.exit_code == 1
    assert "was canceled" in result.stderr


def test_import_wait_timeout_is_import_still_running(
    code_env: CodeEnv, no_sleep: list[float]
) -> None:
    _all_namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository(import_state="importing"))
    code_env.add(
        "GET", f"{DETAIL}/import", json=_import_state("running", "fetching"), reusable=True
    )

    result = code_env.invoke(
        "repo",
        "create",
        "acme/widget",
        "--import-from",
        "https://h.test/a.git",
        "--wait",
        "--timeout",
        "1m",
    )

    assert result.exit_code == 1
    assert "still running after 1m" in result.stderr
    assert "rvs code repo view acme/widget" in result.stderr
    assert sum(no_sleep) == 60


def test_import_needs_the_imports_feature(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    result = code_env.invoke(
        "repo", "create", "acme/widget", "--import-from", "https://h.test/a.git", root_json=True
    )

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "FeatureNotEnabled"
    assert code_env.requests() == []


def test_create_conflict_passes_the_server_code_through(code_env: CodeEnv) -> None:
    _all_namespaces(code_env)
    code_env.add(
        "POST",
        REPOS,
        status=409,
        json=error("GitRepositoryNameTaken", "acme/widget already exists."),
    )

    result = code_env.invoke("repo", "create", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "GitRepositoryNameTaken"


def test_create_needs_beta_access(code_env: CodeEnv) -> None:
    _all_namespaces(code_env)
    code_env.add(
        "POST",
        REPOS,
        status=403,
        json=error(
            "CodeBetaAccessRequired",
            "Git hosting is in private beta.",
            {"request_access_url": "https://ravenstash.com/code/"},
        ),
    )

    result = code_env.invoke("repo", "create", "acme/widget")

    assert result.exit_code == 1
    assert "Git hosting is in private beta." in result.stderr
    assert "Request access: https://ravenstash.com/code/" in result.stderr


# ── list ─────────────────────────────────────────────────────────────────────


def test_list_prints_a_table(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        REPOS,
        params={"limit": 30},
        json=page(
            [
                git_repository(),
                git_repository("old", ref="cr_8kq2m9xd", state="archived", is_fork=True),
            ]
        ),
    )

    result = code_env.invoke("repo", "list")

    assert result.exit_code == 0, result.output
    assert "acme/widget" in result.stdout
    assert "private, fork, archived" in result.stdout


def test_list_json_fields_and_the_acting_account(code_env: CodeEnv) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    code_env.add(
        "GET",
        REPOS,
        params={"account_ref": ORG_REF, "limit": 5, "state": "archived"},
        json=page([git_repository(state="archived")]),
    )

    result = code_env.invoke("repo", "list", "-L", "5", "--archived", "--json", "name,isArchived")

    assert result.exit_code == 0, result.output
    data = validate_output(result.stdout, "repository", array=True, partial=True)
    assert data == [{"name": "widget", "isArchived": True}]


def test_list_whole_objects_with_root_json(code_env: CodeEnv) -> None:
    code_env.add(
        "GET", REPOS, params={"limit": 30, "state": "active"}, json=page([git_repository()])
    )

    result = code_env.invoke("repo", "list", "--no-archived", root_json=True)

    assert validate_output(result.stdout, "repository", array=True)[0]["nameWithOwner"] == (
        "acme/widget"
    )


def test_list_one_namespace(code_env: CodeEnv) -> None:
    _all_namespaces(code_env)
    code_env.add(
        "GET",
        REPOS,
        params={"namespace_ref": "in_abcdefgh", "limit": 30},
        json=page([]),
    )

    result = code_env.invoke("repo", "list", "acme")

    assert result.exit_code == 0
    assert "No Git repositories match in acme." in result.stderr


def test_list_deleted_shows_until_when(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        REPOS,
        params={"limit": 30, "state": "deleted"},
        json=page([git_repository(state="deleted", restore_until="2026-12-31T10:00:00Z")]),
    )

    result = code_env.invoke("repo", "list", "--deleted")

    assert "deleted, restorable until 2026-12-31 10:00 UTC" in " ".join(result.stdout.split())


def test_list_client_side_filters_read_until_enough_match(code_env: CodeEnv) -> None:
    fork = git_repository("fork-a", is_fork=True, topics=["cli", "go"], visibility="public")
    code_env.add(
        "GET",
        REPOS,
        params={"limit": 100},
        json=page([git_repository("plain"), git_repository("other")], "c1"),
    )
    code_env.add(
        "GET",
        REPOS,
        params={"limit": 100, "cursor": "c1"},
        json=page([fork, git_repository("fork-b", is_fork=True)], "c2"),
    )

    result = code_env.invoke(
        "repo",
        "list",
        "--fork",
        "--topic",
        "go",
        "--visibility",
        "PUBLIC",
        "-L",
        "1",
        "--json",
        "name",
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [{"name": "fork-a"}]


def test_list_source_filter_stops_at_the_last_page(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        REPOS,
        params={"limit": 100},
        json=page([git_repository("plain"), git_repository("f", is_fork=True)]),
    )

    result = code_env.invoke("repo", "list", "--source", "--json", "name")

    assert json.loads(result.stdout) == [{"name": "plain"}]


@pytest.mark.parametrize(
    "args",
    [
        ("--archived", "--deleted"),
        ("--fork", "--source"),
        ("--visibility", "internal"),
        ("-L", "0"),
        ("--json",),
        ("--json", "stars"),
    ],
)
def test_list_usage_errors(code_env: CodeEnv, args: tuple[str, ...]) -> None:
    result = code_env.invoke("repo", "list", *args)

    assert result.exit_code == 2
    assert code_env.requests() == []


# ── view ─────────────────────────────────────────────────────────────────────


def _file(name: str, text: str, **overrides: Any) -> dict[str, Any]:
    return {
        "type": "file",
        "name": name.rsplit("/", 1)[-1],
        "path": name,
        "encoding": "base64",
        "content": base64.b64encode(text.encode()).decode(),
        "too_large": False,
        **overrides,
    }


def test_view_shows_details_and_the_readme(code_env: CodeEnv) -> None:
    fork = git_repository(
        is_fork=True,
        fork_state="copied",
        website="https://widget.example.test",
        parent={
            "default_branch": "main",
            "deleted": False,
            "name": "widget",
            "namespace_name": "upstream-ns",
            "readable": True,
            "realm": "internal",
            "ref": "cr_8kq2m9xd",
            "visibility": "private",
        },
    )
    code_env.resolve("acme/widget", repository=fork)
    code_env.detail(fork)
    code_env.add("GET", f"{DETAIL}/readme", json=_file("README.md", "# Widget\n\nHello.\n"))

    result = code_env.invoke("repo", "view", "acme/widget")

    assert result.exit_code == 0, result.output
    text = result.stdout
    assert text.startswith("acme/widget")
    assert "https://git.rvsta.sh/acme/widget.git" in text
    assert "in/cr_7kq2m9xd" in text
    assert "upstream-ns/widget" in text
    assert "https://widget.example.test" in text
    assert "# Widget" in text and "Hello." in text


def test_view_readme_of_a_branch_and_ssh_clone_line(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        f"{DETAIL}/readme",
        params={"ref": "dev"},
        json=_file("docs/readme.rst", "Dev branch\n"),
    )

    result = code_env.invoke("repo", "view", "acme/widget", "-b", "dev", "--ssh")

    assert "git@git.rvsta.sh:acme/widget.git" in result.stdout
    assert "Dev branch" in result.stdout


@pytest.mark.parametrize("status", [404, 409])
def test_view_without_a_readme(code_env: CodeEnv, status: int) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", f"{DETAIL}/readme", status=status, json=error("NotFound", "No README"))

    result = code_env.invoke("repo", "view", "acme/widget")

    assert result.exit_code == 0, result.output
    assert "This Git repository has no README." in result.stdout


def test_view_readme_too_large_or_not_text(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        f"{DETAIL}/readme",
        json=_file("README.md", "", content=None, encoding=None, too_large=True),
    )
    code_env.resolve("acme/widget")
    code_env.add(
        "GET", f"{DETAIL}/readme", json=_file("README.md", "", content=None, encoding=None)
    )

    large = code_env.invoke("repo", "view", "acme/widget")
    odd = code_env.invoke("repo", "view", "acme/widget")

    assert "The README (README.md) is larger than 1 MiB; open it in the browser." in large.stdout
    assert "This Git repository has no README." in odd.stdout


def test_view_leaves_the_readme_out_without_the_browse_feature(code_env: CodeEnv) -> None:
    features = [name for name in CODE_META["features"] if name != "browse"]
    code_env.write_profile(code_meta={**CODE_META, "features": features})
    code_env.resolve("acme/widget")

    result = code_env.invoke("repo", "view", "acme/widget")

    assert result.exit_code == 0, result.output
    assert "README" not in result.stdout
    assert code_env.requests("GET", f"{DETAIL}/readme") == []


def test_view_reports_other_readme_failures(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", f"{DETAIL}/readme", status=403, json=error("PermissionDenied", "No"))

    result = code_env.invoke("repo", "view", "acme/widget")

    assert result.exit_code == 1


def test_view_skips_the_readme_while_importing(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget", repository=git_repository(import_state="importing"))

    result = code_env.invoke("repo", "view", "acme/widget")

    assert "importing" in result.stdout
    assert code_env.requests("GET", f"{DETAIL}/readme") == []


def test_view_json_fields_and_whole_objects(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.resolve("acme/widget")
    # Whole objects include forkCount, which resolve does not send.
    code_env.detail(git_repository(forks_count=2))

    fields = code_env.invoke(
        "repo", "view", "acme/widget", "--json", "nameWithOwner,url,defaultBranchRef,owner"
    )
    whole = code_env.invoke("repo", "view", "acme/widget", root_json=True)

    assert validate_output(fields.stdout, "repository", partial=True) == {
        "nameWithOwner": "acme/widget",
        "url": "https://app.ravenstash.com/code/in/acme/widget",
        "defaultBranchRef": {"name": "main"},
        "owner": {"id": "in_abcdefgh", "login": "acme"},
    }
    data = validate_output(whole.stdout, "repository")
    assert data["repositoryRef"] == REPO_REF
    assert (data["forkCount"], data["isFork"], data["parent"]) == (2, False, None)
    assert len(code_env.requests("GET", DETAIL)) == 1


def test_view_json_reads_a_forks_parent_from_the_fork_itself(code_env: CodeEnv) -> None:
    parent = {
        "deleted": False,
        "name": "widget",
        "namespace_name": "upstream",
        "readable": True,
        "realm": "internal",
        "ref": "cr_8kq2m9xd",
    }
    fork = git_repository(is_fork=True, parent=parent, forks_count=1)
    code_env.resolve("acme/widget", repository=fork)
    code_env.detail(fork)

    result = code_env.invoke("repo", "view", "acme/widget", "--json", "isFork,parent,forkCount")

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert (data["isFork"], data["forkCount"]) == (True, 1)
    assert data["parent"]["nameWithOwner"] == "upstream/widget"


def test_view_json_of_a_fork_works_without_the_fork_fields(code_env: CodeEnv) -> None:
    # A server that sends parent and forks_count nowhere: they are null, read once.
    fork = git_repository(is_fork=True)
    del fork["parent"], fork["forks_count"]
    code_env.resolve("acme/widget", repository=fork)
    code_env.detail(fork)

    result = code_env.invoke("repo", "view", "acme/widget", "--json", "isFork,parent,forkCount")

    assert json.loads(result.stdout) == {"isFork": True, "parent": None, "forkCount": None}
    assert len(code_env.requests("GET", DETAIL)) == 1


def test_list_json_reads_fork_fields_only_when_asked(code_env: CodeEnv) -> None:
    fork = git_repository("fork", ref="cr_8kq2m9xd", is_fork=True, forks_count=0)
    fork["parent"] = {"name": "widget", "namespace_name": "upstream", "ref": "cr_9kq2m9xd"}
    plain = git_repository(forks_count=4)
    # The server sends both as null; an older one leaves them out.
    listed = [
        {**fork, "parent": None, "forks_count": None},
        {key: value for key, value in plain.items() if key not in {"parent", "forks_count"}},
    ]
    for _ in range(2):
        code_env.add("GET", REPOS, params={"limit": 30}, json=page(listed))
    code_env.detail(fork)
    code_env.detail(plain)

    names = code_env.invoke("repo", "list", "--json", "name,isFork")
    counted = code_env.invoke("repo", "list", "--json", "name,parent,forkCount")

    assert json.loads(names.stdout) == [
        {"name": "fork", "isFork": True},
        {"name": "widget", "isFork": False},
    ]
    counted_items = json.loads(counted.stdout)
    assert counted_items[0]["parent"]["nameWithOwner"] == "upstream/widget"
    assert [(item["name"], item["forkCount"]) for item in counted_items] == [
        ("fork", 0),
        ("widget", 4),
    ]
    assert counted_items[1]["parent"] is None


def test_view_web_prints_and_opens_only_in_a_terminal(
    code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rvs.code import browse

    opened: list[str] = []
    monkeypatch.setattr(browse, "_open_url", lambda url: opened.append(url) or True)
    code_env.resolve("acme/widget")
    code_env.resolve("acme/widget")

    plain = code_env.invoke("repo", "view", "acme/widget", "--web")
    code_env.interactive()
    in_terminal = code_env.invoke("repo", "view", "acme/widget", "-w", "-b", "dev")

    assert plain.stdout.strip() == "https://app.ravenstash.com/code/in/acme/widget"
    assert in_terminal.stdout.strip() == "https://app.ravenstash.com/code/in/acme/widget/tree/dev"
    assert opened == ["https://app.ravenstash.com/code/in/acme/widget/tree/dev"]


def test_view_not_found_has_a_hint(code_env: CodeEnv) -> None:
    code_env.resolve("acme/nope", status=404, json=error("NotFound", "Git repository not found"))

    result = code_env.invoke("repo", "view", "acme/nope")

    assert result.exit_code == 1
    assert "Git repository not found" in result.stderr
    assert "pass --account" in result.stderr
    assert "global:acme/nope" in result.stderr


# ── edit ─────────────────────────────────────────────────────────────────────


def test_edit_sends_only_the_given_settings(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "PATCH",
        DETAIL,
        match_json={
            "allow_merge_commit": True,
            "allow_squash_merge": False,
            "description": "New",
            "website": "https://w.example.test",
            "default_branch": "trunk",
            "expected_revision": 4,
        },
        json=git_repository(description="New"),
    )

    result = code_env.invoke(
        "repo",
        "edit",
        "--enable-merge-commit",
        "acme/widget",
        "--enable-squash-merge=false",
        "-d",
        "New",
        "--homepage",
        "https://w.example.test",
        "--default-branch",
        "trunk",
    )

    assert result.exit_code == 0, result.output
    assert "Edited Git repository acme/widget" in result.stdout


def test_edit_topics_replace_the_list(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget", repository=git_repository(topics=["cli", "old"]))
    code_env.add(
        "PATCH",
        DETAIL,
        match_json={"topics": ["old", "git", "tools"], "expected_revision": 4},
        json=git_repository(topics=["old", "git", "tools"]),
    )

    result = code_env.invoke(
        "repo",
        "edit",
        "acme/widget",
        "--add-topic",
        "git,tools",
        "--add-topic",
        "git",
        "--remove-topic",
        "cli",
        root_json=True,
    )

    assert result.exit_code == 0, result.output
    assert validate_output(result.stdout, "repository")["repositoryTopics"] == [
        {"name": "old"},
        {"name": "git"},
        {"name": "tools"},
    ]


def test_edit_fast_forward_and_rebase_flags(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "PATCH",
        DETAIL,
        match_json={
            "allow_rebase_merge": True,
            "allow_fast_forward": False,
            "expected_revision": 4,
        },
        json=git_repository(),
    )

    result = code_env.invoke(
        "repo", "edit", "acme/widget", "--enable-rebase-merge=yes", "--enable-fast-forward=0"
    )

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "Pass at least one setting"),
        (("--enable-squash-merge=maybe",), 'Invalid value "maybe" for --enable-squash-merge'),
    ],
)
def test_edit_usage_errors(code_env: CodeEnv, args: tuple[str, ...], message: str) -> None:
    result = code_env.invoke("repo", "edit", "acme/widget", *args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert code_env.requests() == []


@pytest.mark.parametrize(
    ("args", "option"),
    [
        (("--visibility", "public"), "--visibility"),
        (("--visibility=private", "--accept-visibility-change-consequences"), "--visibility"),
        (("--accept-visibility-change-consequences",), "--accept-visibility-change-consequences"),
    ],
)
def test_edit_visibility_is_refused_with_the_settings_address(
    code_env: CodeEnv, args: tuple[str, ...], option: str
) -> None:
    code_env.resolve("acme/widget")

    result = code_env.invoke("repo", "edit", "acme/widget", *args)

    assert result.exit_code == 2, result.output
    text = " ".join(result.stderr.split())
    assert f"{option} is not supported: visibility changes only in the Git repository's" in text
    assert (
        "An Admin makes a Git repository public in its settings in the browser: "
        "https://app.ravenstash.com/code/in/acme/widget/settings"
    ) in text
    assert code_env.requests("PATCH") == []


def test_edit_visibility_outside_a_checkout_is_refused_without_an_address(
    code_env: CodeEnv,
) -> None:
    result = code_env.invoke("repo", "edit", "--visibility", "public", root_json=True)

    assert result.exit_code == 2, result.output
    envelope = json.loads(result.stderr)
    assert envelope["hint"] == (
        "An Admin makes a Git repository public in its settings in the browser."
    )
    assert envelope["details"] == {"option": "--visibility"}
    assert code_env.requests() == []


def test_edit_revision_conflict(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "PATCH", DETAIL, status=409, json=error("RevisionConflict", "Changed since revision 4.")
    )

    result = code_env.invoke("repo", "edit", "acme/widget", "-d", "x", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "RevisionConflict"


# ── rename ───────────────────────────────────────────────────────────────────


def test_rename_with_yes(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        f"{DETAIL}/rename",
        match_json={"name": "gadget", "expected_revision": 4},
        json=git_repository("gadget"),
    )

    result = code_env.invoke("repo", "rename", "gadget", "-R", "acme/widget", "--yes")

    assert result.exit_code == 0, result.output
    assert "Renamed Git repository acme/widget to acme/gadget" in result.stdout


def test_rename_needs_yes_or_a_terminal(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")

    result = code_env.invoke("repo", "rename", "gadget", "-R", "acme/widget")
    missing_name = code_env.invoke("repo", "rename", "-R", "acme/widget")

    assert result.exit_code == 1
    assert "To rename acme/widget without a terminal, pass --yes." in result.stderr
    assert missing_name.exit_code == 2
    assert "Pass the new name" in missing_name.stderr
    assert code_env.requests("POST") == []


def test_rename_asks_for_the_new_name_and_the_typed_name(
    code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    code_env.interactive()
    answers = iter(["gadget", "acme/widget"])
    prompts: list[str] = []
    monkeypatch.setattr(
        typer, "prompt", lambda text, **kwargs: prompts.append(text) or next(answers)
    )
    code_env.resolve("acme/widget")
    code_env.add("POST", f"{DETAIL}/rename", json=git_repository("gadget"))

    result = code_env.invoke("repo", "rename", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert prompts == ["Rename acme/widget to", "Type acme/widget to confirm"]


def test_rename_typed_name_mismatch_changes_nothing(
    code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    code_env.interactive()
    monkeypatch.setattr(typer, "prompt", lambda text, **kwargs: "acme/other")
    code_env.resolve("acme/widget")

    result = code_env.invoke("repo", "rename", "gadget", "-R", "acme/widget")

    assert result.exit_code == 1
    assert "did not match" in result.stderr
    assert code_env.requests("POST") == []


@pytest.mark.parametrize(
    ("remote_url", "selector", "params", "expected"),
    [
        (
            "https://git.rvsta.sh/acme/widget.git",
            "acme/widget",
            {"realm": "internal"},
            "https://git.rvsta.sh/acme/gadget.git",
        ),
        ("git@git.rvsta.sh:acme/widget.git", "acme/widget", {}, "git@git.rvsta.sh:acme/gadget.git"),
        (
            "https://git.rvsta.sh/in/cr_7kq2m9xd.git",
            "in/cr_7kq2m9xd",
            {"realm": "internal"},
            "https://git.rvsta.sh/in/cr_7kq2m9xd.git",
        ),
    ],
)
def test_rename_updates_the_inferred_remote(
    code_env: CodeEnv, remote_url: str, selector: str, params: dict[str, str], expected: str
) -> None:
    path = code_env.checkout({"origin": remote_url})
    code_env.resolve(selector, params=params)
    code_env.add("POST", f"{DETAIL}/rename", json=git_repository("gadget"))

    result = code_env.invoke("repo", "rename", "gadget", "--yes")

    assert result.exit_code == 0, result.output
    assert code_env.git("remote", "get-url", "origin", cwd=path) == expected
    assert ('Updated the "origin" remote' in result.stdout) is (expected != remote_url)


# ── archive, unarchive ───────────────────────────────────────────────────────


def test_archive_with_yes(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "POST",
        f"{DETAIL}/archive",
        match_json={"expected_revision": 4},
        json=git_repository(state="archived"),
    )

    result = code_env.invoke("repo", "archive", "acme/widget", "-y")

    assert result.exit_code == 0, result.output
    assert "Archived Git repository acme/widget" in result.stdout


def test_archive_needs_the_typed_name(code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    code_env.resolve("acme/widget")
    code_env.resolve("acme/widget")
    code_env.add("POST", f"{DETAIL}/archive", json=git_repository(state="archived"))

    without_terminal = code_env.invoke("repo", "archive", "acme/widget")
    code_env.interactive()
    monkeypatch.setattr(typer, "prompt", lambda text, **kwargs: "acme/widget")
    typed = code_env.invoke("repo", "archive", "acme/widget")

    assert without_terminal.exit_code == 1
    assert typed.exit_code == 0, typed.output


def test_archive_and_unarchive_when_already_done(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget", repository=git_repository(state="archived"))
    code_env.resolve("acme/widget")

    archived = code_env.invoke("repo", "archive", "acme/widget", "--yes")
    active = code_env.invoke("repo", "unarchive", "acme/widget", "--yes")

    assert archived.exit_code == 0
    assert "is already archived" in archived.stderr
    assert active.exit_code == 0
    assert "is not archived" in active.stderr
    assert code_env.requests("POST") == []


def test_unarchive_confirms_y_n(code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(3):
        code_env.resolve("acme/widget", repository=git_repository(state="archived"))
    code_env.add("POST", f"{DETAIL}/unarchive", json=git_repository())

    without_terminal = code_env.invoke("repo", "unarchive", "acme/widget")
    code_env.interactive()
    monkeypatch.setattr(typer, "confirm", lambda text, **kwargs: False)
    declined = code_env.invoke("repo", "unarchive", "acme/widget")
    monkeypatch.setattr(typer, "confirm", lambda text, **kwargs: True)
    accepted = code_env.invoke("repo", "unarchive", "acme/widget")

    assert without_terminal.exit_code == 1
    assert declined.exit_code == 1
    assert accepted.exit_code == 0, accepted.output
    assert "Unarchived Git repository acme/widget" in accepted.stdout
    assert len(code_env.requests("POST")) == 1


# ── delete, restore ──────────────────────────────────────────────────────────


def test_delete_sends_the_confirmed_name(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "DELETE",
        DETAIL,
        params={"confirm_name": "acme/widget", "expected_revision": 4},
        status=204,
    )

    result = code_env.invoke("repo", "delete", "acme/widget", "--yes")

    assert result.exit_code == 0, result.output
    assert "Deleted Git repository acme/widget" in result.stdout
    assert "rvs code repo restore in/cr_7kq2m9xd" in result.stdout


def test_delete_typed_name(code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    code_env.interactive()
    code_env.resolve("acme/widget")
    monkeypatch.setattr(typer, "prompt", lambda text, **kwargs: "widget")

    result = code_env.invoke("repo", "delete", "acme/widget")

    assert result.exit_code == 1
    assert code_env.requests("DELETE") == []


def test_delete_needs_a_device_session(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "DELETE",
        DETAIL,
        any_params=True,
        status=403,
        json=error("DeveloperSessionRequired", "Deleting needs `rvs auth login`."),
    )

    result = code_env.invoke("repo", "delete", "acme/widget", "--yes", root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "DeveloperSessionRequired"
    assert envelope["http_status"] == 403


@pytest.mark.parametrize("selector", ["in/cr_7kq2m9xd", "cr_7kq2m9xd"])
def test_restore_by_stable_path(code_env: CodeEnv, selector: str) -> None:
    code_env.add("POST", f"{DETAIL}/restore", json=git_repository())

    result = code_env.invoke("repo", "restore", selector)

    assert result.exit_code == 0, result.output
    assert "Restored Git repository acme/widget" in result.stdout


def test_restore_by_name_under_a_new_name(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        REPOS,
        params={"state": "deleted", "limit": 100},
        json=page([git_repository(state="deleted"), git_repository("other", state="deleted")]),
    )
    code_env.add(
        "POST",
        f"{DETAIL}/restore",
        match_json={"name": "widget2"},
        json=git_repository("widget2"),
    )

    result = code_env.invoke("repo", "restore", "acme/widget", "--name", "widget2", root_json=True)

    assert result.exit_code == 0, result.output
    assert validate_output(result.stdout, "repository")["name"] == "widget2"


def test_restore_by_name_with_a_realm_prefix(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        REPOS,
        params={"state": "deleted", "limit": 100},
        json=page(
            [
                git_repository(state="deleted", ref="cr_8kq2m9xd"),
                git_repository(state="deleted", realm="global"),
            ]
        ),
    )
    code_env.add("POST", f"{DETAIL}/restore", json=git_repository(realm="global"))

    result = code_env.invoke("repo", "restore", "global:acme/widget")

    assert result.exit_code == 0, result.output
    assert "Restored Git repository acme/widget" in result.stdout


def test_restore_none_or_several(code_env: CodeEnv) -> None:
    code_env.add("GET", REPOS, params={"state": "deleted", "limit": 100}, json=page([]))
    code_env.add(
        "GET",
        REPOS,
        params={"state": "deleted", "limit": 100},
        json=page(
            [
                git_repository(state="deleted", deleted_at="2026-12-01T10:00:00Z"),
                git_repository(state="deleted", ref="cr_8kq2m9xd"),
            ]
        ),
    )

    missing = code_env.invoke("repo", "restore", "acme/widget")
    several = code_env.invoke("repo", "restore", "acme/widget", root_json=True)

    assert missing.exit_code == 1
    assert "rvs code repo list --deleted" in missing.stderr
    # Like a checkout with several Code remotes: pick one, so a usage error (exit 2).
    assert several.exit_code == 2
    envelope = json.loads(several.stderr)
    assert envelope["code"] == "AmbiguousRepository"
    assert envelope["details"]["matches"] == ["in/cr_7kq2m9xd", "in/cr_8kq2m9xd"]


def test_restore_window_expired(code_env: CodeEnv) -> None:
    code_env.add(
        "POST",
        f"{DETAIL}/restore",
        status=409,
        json=error("RestoreWindowExpired", "It can no longer be restored."),
    )

    result = code_env.invoke("repo", "restore", "in/cr_7kq2m9xd", "--name", "bad name")
    expired = code_env.invoke("repo", "restore", "in/cr_7kq2m9xd")

    assert result.exit_code == 2
    assert expired.exit_code == 1
    assert "It can no longer be restored." in expired.stderr


# ── sync ─────────────────────────────────────────────────────────────────────


def _fork() -> dict[str, Any]:
    return git_repository(
        "widget",
        "me",
        is_fork=True,
        parent={
            "default_branch": "main",
            "deleted": False,
            "name": "widget",
            "namespace_name": "acme",
            "readable": True,
            "realm": "internal",
            "ref": "cr_8kq2m9xd",
            "visibility": "private",
        },
    )


def _sync(status: str, **extra: Any) -> dict[str, Any]:
    return {
        "branch": "main",
        "head_oid": "a" * 40,
        "parent_full_name": "acme/widget",
        "parent_branch": "main",
        "parent_oid": "b" * 40,
        "ahead_by": 0,
        "behind_by": 2,
        "status": status,
        "can_fast_forward": status == "behind",
        "can_discard": True,
        **extra,
    }


def test_sync_fast_forwards_a_behind_branch(code_env: CodeEnv) -> None:
    code_env.resolve("me/widget", repository=_fork())
    code_env.add("GET", f"{DETAIL}/fork-sync", json=_sync("behind"))
    code_env.add(
        "POST",
        f"{DETAIL}/fork-sync",
        match_json={"action": "fast_forward", "branch": "main", "expected_head_oid": "a" * 40},
        json=_sync("up_to_date"),
    )

    result = code_env.invoke("repo", "sync", "me/widget")

    assert result.exit_code == 0, result.output
    assert 'Synced the "me/widget:main" branch from "acme/widget:main"' in result.stdout


def test_sync_up_to_date_and_ahead(code_env: CodeEnv) -> None:
    code_env.resolve("me/widget", repository=_fork())
    code_env.add(
        "GET",
        f"{DETAIL}/fork-sync",
        params={"branch": "dev"},
        json=_sync("up_to_date", branch="dev"),
    )
    code_env.resolve("me/widget", repository=_fork())
    code_env.add("GET", f"{DETAIL}/fork-sync", json=_sync("ahead"))

    current = code_env.invoke("repo", "sync", "me/widget", "-b", "dev")
    ahead = code_env.invoke("repo", "sync", "me/widget", root_json=True)

    assert 'The "me/widget:dev" branch is up to date' in current.stdout
    assert json.loads(ahead.stdout) == {"status": "ahead"}
    assert code_env.requests("POST") == []


def test_sync_diverged_needs_force(code_env: CodeEnv) -> None:
    code_env.resolve("me/widget", repository=_fork())
    code_env.add("GET", f"{DETAIL}/fork-sync", json=_sync("diverged"))
    code_env.resolve("me/widget", repository=_fork())
    code_env.add("GET", f"{DETAIL}/fork-sync", json=_sync("diverged"))
    code_env.add(
        "POST",
        f"{DETAIL}/fork-sync",
        match_json={"action": "discard", "branch": "main", "expected_head_oid": "a" * 40},
        json=_sync("up_to_date"),
    )

    refused = code_env.invoke("repo", "sync", "me/widget")
    forced = code_env.invoke("repo", "sync", "me/widget", "--force", root_json=True)

    assert refused.exit_code == 1
    assert "--force" in refused.stderr
    assert forced.exit_code == 0, forced.output
    assert json.loads(forced.stdout)["status"] == "up_to_date"


def test_sync_refuses_non_forks_and_unavailable_parents(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.resolve("me/widget", repository=_fork())
    code_env.add("GET", f"{DETAIL}/fork-sync", json=_sync("unavailable"))

    not_fork = code_env.invoke("repo", "sync", "acme/widget")
    unavailable = code_env.invoke("repo", "sync", "me/widget")

    assert not_fork.exit_code == 2
    assert "is not a fork" in not_fork.stderr
    assert unavailable.exit_code == 1
    assert "unavailable" in unavailable.stderr


# ── templates ────────────────────────────────────────────────────────────────


def test_gitignore_and_license_lists(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        "/v0/code/repository-templates/gitignore",
        json={"templates": ["Go", "Python"], "source": {}},
        reusable=True,
    )
    licenses = [{"key": "mit", "spdx_id": "MIT", "name": "MIT License"}]
    code_env.add(
        "GET",
        "/v0/code/repository-templates/licenses",
        json={"licenses": licenses, "source": {}},
        reusable=True,
    )

    gitignore = code_env.invoke("repo", "gitignore", "list")
    gitignore_json = code_env.invoke("repo", "gitignore", "list", root_json=True)
    license_ = code_env.invoke("repo", "license", "list")
    license_json = code_env.invoke("repo", "license", "list", root_json=True)

    assert gitignore.stdout.split() == ["Go", "Python"]
    assert json.loads(gitignore_json.stdout) == ["Go", "Python"]
    assert "MIT License" in license_.stdout
    assert json.loads(license_json.stdout) == licenses
