"""`rvs code repo` commands that run git: clone, fork, and create with --clone or --source.

They clone real bare repositories in temporary directories through ``file://``
clone URLs in the fake API's answers.
"""

import json
from typing import TYPE_CHECKING, Any

import pytest
from code_support import (
    CODE_META,
    PERSONAL_REF,
    REPO_REF,
    git_repository,
    namespace,
    needs_git,
    page,
    validate_output,
)
from rvs.code import gitlocal, repositories


if TYPE_CHECKING:
    from pathlib import Path

    from code_support import CodeEnv


REPOS = "/v0/code/repositories"
DETAIL = f"{REPOS}/{REPO_REF}"
FORK_REF = "cr_9kq2m9xd"
PARENT = {
    "default_branch": "main",
    "deleted": False,
    "name": "widget",
    "namespace_name": "acme",
    "readable": True,
    "realm": "internal",
    "ref": "cr_8kq2m9xd",
    "visibility": "private",
}


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(repositories, "_sleep", sleep)
    monkeypatch.setattr(repositories, "_clock", lambda: now[0])


@pytest.fixture
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record interactive git runs instead of running them."""
    calls: list[list[str]] = []
    monkeypatch.setattr(
        gitlocal, "run_git_interactive", lambda args, cwd=None: calls.append(list(args)) or 0
    )
    return calls


def _served(code_env: CodeEnv, name: str = "widget.git") -> str:
    return code_env.bare_repository(name).as_uri()


# ── clone ────────────────────────────────────────────────────────────────────


def test_clone_by_name_with_git_flags(code_env: CodeEnv) -> None:
    url = _served(code_env)
    code_env.resolve("acme/widget", repository=git_repository(clone_https_url=url))

    result = code_env.invoke("repo", "clone", "acme/widget", "--", "--origin", "source")

    assert result.exit_code == 0, result.output
    checkout = code_env.work / "widget"
    assert (checkout / "README.md").read_text() == "hello\n"
    assert code_env.git("remote", cwd=checkout) == "source"


def test_clone_into_a_directory_over_ssh(code_env: CodeEnv) -> None:
    served = code_env.bare_repository("widget.git")
    code_env.resolve(
        "acme/widget",
        repository=git_repository(clone_https_url="file:///nowhere.git", clone_ssh_url=str(served)),
    )

    result = code_env.invoke("repo", "clone", "acme/widget", "here", "--ssh")

    assert result.exit_code == 0, result.output
    assert (code_env.work / "here" / "README.md").exists()


def test_clone_by_stable_url_names_the_folder_after_the_repository(code_env: CodeEnv) -> None:
    url = _served(code_env, "cr_7kq2m9xd.git")
    code_env.resolve("acme/widget", repository=git_repository(stable_url=url))

    result = code_env.invoke("repo", "clone", "acme/widget", "--stable")

    assert result.exit_code == 0, result.output
    assert (code_env.work / "widget" / "README.md").exists()


@needs_git
def test_clone_failure_exits_with_git_status(code_env: CodeEnv) -> None:
    code_env.resolve(
        "acme/widget",
        repository=git_repository(clone_https_url=(code_env.work / "missing.git").as_uri()),
    )

    result = code_env.invoke("repo", "clone", "acme/widget")

    assert result.exit_code == 128


def test_clone_of_a_fork_adds_and_fetches_upstream(code_env: CodeEnv) -> None:
    fork_url = _served(code_env, "fork.git")
    parent_url = _served(code_env, "parent.git")
    fork = git_repository("widget", "me", is_fork=True, parent=PARENT, clone_https_url=fork_url)
    code_env.resolve("me/widget", repository=fork)
    # resolve sends no parent: it is read from the fork itself.
    code_env.detail(fork)
    code_env.add(
        "GET",
        f"{REPOS}/cr_8kq2m9xd",
        json=git_repository(ref="cr_8kq2m9xd", clone_https_url=parent_url),
    )

    result = code_env.invoke("repo", "clone", "me/widget", "-u", "parent")

    assert result.exit_code == 0, result.output
    checkout = code_env.work / "widget"
    assert code_env.git("remote", "get-url", "parent", cwd=checkout) == parent_url
    assert code_env.git("rev-parse", "--verify", "parent/main", cwd=checkout)


def test_clone_of_a_fork_with_an_unreadable_parent_adds_nothing(code_env: CodeEnv) -> None:
    url = _served(code_env)
    fork = git_repository(
        "widget",
        "me",
        is_fork=True,
        parent={**PARENT, "readable": False, "name": None, "namespace_name": None},
        clone_https_url=url,
    )
    code_env.resolve("me/widget", repository=fork)
    code_env.detail(fork)

    result = code_env.invoke("repo", "clone", "me/widget")

    assert result.exit_code == 0, result.output
    assert code_env.git("remote", cwd=code_env.work / "widget") == "origin"


@needs_git
def test_clone_urls_follow_the_protocol_setting(
    code_env: CodeEnv, git_calls: list[list[str]]
) -> None:
    code_env.write_profile(git_protocol="ssh")
    for _ in range(4):
        code_env.resolve("acme/widget")

    code_env.invoke("repo", "clone", "acme/widget")
    code_env.invoke("repo", "clone", "acme/widget", "--stable")
    code_env.invoke("repo", "clone", "acme/widget", "--https")
    code_env.invoke("repo", "clone", "acme/widget", "--https", "--stable")

    assert git_calls == [
        ["clone", "git@git.rvsta.sh:acme/widget.git", "widget"],
        ["clone", "git@git.rvsta.sh:in/cr_7kq2m9xd.git", "widget"],
        ["clone", "https://git.rvsta.sh/acme/widget.git", "widget"],
        ["clone", "https://git.rvsta.sh/in/cr_7kq2m9xd.git", "widget"],
    ]


@needs_git
def test_clone_over_https_advises_setup_git(code_env: CodeEnv, git_calls: list[list[str]]) -> None:
    code_env.resolve("acme/widget")
    code_env.resolve("acme/widget")
    code_env.resolve("acme/widget")

    without = code_env.invoke("repo", "clone", "acme/widget")
    code_env.git(
        "config", "--global", "credential.https://git.rvsta.sh.helper", "rvs git-credential-rvs"
    )
    configured = code_env.invoke("repo", "clone", "acme/widget")
    over_ssh = code_env.invoke("repo", "clone", "acme/widget", "--ssh")

    assert "rvs auth setup-git" in without.stderr
    assert "rvs auth setup-git" not in configured.stderr
    assert "rvs auth setup-git" not in over_ssh.stderr
    assert len(git_calls) == 3


@needs_git
def test_clone_warns_about_an_old_git(code_env: CodeEnv, git_calls: list[list[str]]) -> None:
    code_env.write_profile(code_meta={**CODE_META, "minimum_git_version": "99.0"})
    code_env.resolve("acme/widget")

    result = code_env.invoke("repo", "clone", "acme/widget")

    assert "older than 99.0" in result.stderr


@needs_git
def test_clone_refusals(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget", repository=git_repository(clone_ssh_url=None))

    both = code_env.invoke("repo", "clone", "acme/widget", "--https", "--ssh")
    no_ssh = code_env.invoke("repo", "clone", "acme/widget", "--ssh")
    missing = code_env.invoke("repo", "clone")

    assert both.exit_code == 2
    assert no_ssh.exit_code == 1
    assert "has no SSH clone URL" in no_ssh.stderr
    assert missing.exit_code == 2


def test_clone_without_git(code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    code_env.resolve("acme/widget")
    monkeypatch.setattr(gitlocal, "find_program", lambda name: None)

    result = code_env.invoke("repo", "clone", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "GitNotFound"


def test_stable_ssh_urls() -> None:
    scp = git_repository()
    port = git_repository(clone_ssh_url="ssh://git@git.rvsta.sh:2222/acme/widget.git")
    global_ = git_repository(realm="global")

    assert repositories.stable_ssh_url(scp) == "git@git.rvsta.sh:in/cr_7kq2m9xd.git"
    assert repositories.stable_ssh_url(port) == "ssh://git@git.rvsta.sh:2222/in/cr_7kq2m9xd.git"
    assert repositories.stable_ssh_url(global_) == "git@git.ravenstash.com:gn/cr_7kq2m9xd.git"
    assert repositories.stable_ssh_url(git_repository(clone_ssh_url=None)) is None
    assert repositories.stable_ssh_url(git_repository(clone_ssh_url="nohost")) is None
    assert repositories.https_base("https://user@git.rvsta.sh:8443/a/b.git") == (
        "https://git.rvsta.sh:8443"
    )
    assert repositories.https_base("git@git.rvsta.sh:a/b.git") is None


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("90", 90.0), ("90s", 90.0), ("30m", 1800.0), ("1h30m", 5400.0), ("2h", 7200.0)],
)
def test_durations(text: str, seconds: float) -> None:
    assert repositories.parse_duration(text) == seconds
    assert repositories.parse_duration(repositories.format_duration(seconds)) == seconds


# ── create --clone, --source ─────────────────────────────────────────────────


def _namespaces(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        "/v0/platform/namespaces",
        params={"realm": "all", "limit": 100},
        json=page([namespace()]),
    )


@needs_git
def test_create_and_clone(code_env: CodeEnv) -> None:
    _namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository(clone_https_url=_served(code_env)))

    result = code_env.invoke("repo", "create", "acme/widget", "--clone")

    assert result.exit_code == 0, result.output
    assert (code_env.work / "widget" / "README.md").exists()
    assert "git remote add" not in result.stdout


def test_create_from_a_local_checkout_and_push(code_env: CodeEnv) -> None:
    served = code_env.bare_repository("empty-source.git")
    code_env.git("--git-dir", str(served), "update-ref", "-d", "refs/heads/main")
    checkout = code_env.checkout()
    _namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository(clone_https_url=served.as_uri()))

    result = code_env.invoke(
        "repo", "create", "acme/widget", "--source", str(checkout), "-r", "hosted", "--push"
    )

    assert result.exit_code == 0, result.output
    assert code_env.git("remote", "get-url", "hosted", cwd=checkout) == served.as_uri()
    head = code_env.git("rev-parse", "HEAD", cwd=checkout)
    assert code_env.git("--git-dir", str(served), "rev-parse", "main") == head
    assert code_env.git("rev-parse", "--abbrev-ref", "main@{upstream}", cwd=checkout) == (
        "hosted/main"
    )


def test_create_from_a_checkout_without_push_and_json(code_env: CodeEnv) -> None:
    checkout = code_env.checkout()
    _namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository())

    result = code_env.invoke("repo", "create", "acme/widget", "-s", ".", root_json=True)

    assert result.exit_code == 0, result.output
    assert validate_output(result.stdout, "repository")["name"] == "widget"
    assert code_env.git("remote", "get-url", "origin", cwd=checkout) == (
        "https://git.rvsta.sh/acme/widget.git"
    )


def test_import_wait_then_clone(code_env: CodeEnv, no_sleep: None) -> None:
    url = _served(code_env)
    _namespaces(code_env)
    code_env.add("POST", REPOS, json=git_repository(import_state="importing"))
    code_env.add("GET", f"{DETAIL}/import", json={"state": "succeeded", "phase": None})
    code_env.add("GET", DETAIL, json=git_repository(clone_https_url=url))

    result = code_env.invoke(
        "repo",
        "create",
        "acme/widget",
        "--import-from",
        "https://h.test/a.git",
        "--wait",
        "--clone",
    )

    assert result.exit_code == 0, result.output
    assert (code_env.work / "widget" / "README.md").exists()


# ── fork ─────────────────────────────────────────────────────────────────────


def _personal_namespaces(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        "/v0/platform/namespaces",
        params={"account_ref": PERSONAL_REF, "limit": 100},
        json=page(
            [namespace("me", ref="in_mmmmmmmm", account_ref=PERSONAL_REF, account_handle="me")]
        ),
    )


def _fork(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "ref": FORK_REF,
        "is_fork": True,
        "fork_state": "copying",
        "parent": {**PARENT, "ref": REPO_REF},
        "account_ref": PERSONAL_REF,
        "account_handle": "me",
        **overrides,
    }
    return git_repository(fields.pop("name", "widget"), "me", **fields)


def _job(state: str, phase: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"state": state, "phase": phase, "error_code": None, "error_message": None, **extra}


def test_fork_into_the_default_namespace(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    _personal_namespaces(code_env)
    code_env.add(
        "POST",
        f"{DETAIL}/forks",
        match_json={"namespace_ref": "in_mmmmmmmm"},
        json={"job": _job("queued"), "repository": _fork()},
    )

    result = code_env.invoke("repo", "fork", "acme/widget")

    assert result.exit_code == 0, result.output
    assert "Created fork me/widget" in result.stdout


def test_fork_with_a_name_and_namespace_as_json(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add(
        "GET",
        "/v0/platform/namespaces",
        params={"realm": "all", "limit": 100},
        json=page([namespace("tools")]),
    )
    code_env.add(
        "POST",
        f"{DETAIL}/forks",
        match_json={"namespace_ref": "in_abcdefgh", "name": "widget-fork"},
        json={"job": _job("queued"), "repository": _fork(name="widget-fork")},
    )

    result = code_env.invoke(
        "repo",
        "fork",
        "acme/widget",
        "--namespace",
        "tools",
        "--fork-name",
        "widget-fork",
        root_json=True,
    )

    assert result.exit_code == 0, result.output
    data = validate_output(result.stdout, "repository")
    assert data["isFork"] is True
    assert data["parent"]["id"] == REPO_REF


def test_fork_and_clone_waits_for_the_copy(code_env: CodeEnv, no_sleep: None) -> None:
    source_url = _served(code_env, "source.git")
    fork_url = _served(code_env, "widget.git")
    code_env.resolve("acme/widget", repository=git_repository(clone_https_url=source_url))
    _personal_namespaces(code_env)
    code_env.add("POST", f"{DETAIL}/forks", json={"job": _job("queued"), "repository": _fork()})
    code_env.add("GET", f"{REPOS}/{FORK_REF}/fork", json=_job("running", "copying_packs"))
    code_env.add("GET", f"{REPOS}/{FORK_REF}/fork", json=_job("succeeded"))
    code_env.add(
        "GET", f"{REPOS}/{FORK_REF}", json=_fork(fork_state=None, clone_https_url=fork_url)
    )

    result = code_env.invoke("repo", "fork", "acme/widget", "--clone", "--", "--quiet")

    assert result.exit_code == 0, result.output
    assert "Copying me/widget: copying_packs" in result.stderr
    checkout = code_env.work / "widget"
    assert code_env.git("remote", "get-url", "upstream", cwd=checkout) == source_url
    assert code_env.git("remote", "get-url", "origin", cwd=checkout) == fork_url


def test_fork_copy_failure(code_env: CodeEnv, no_sleep: None) -> None:
    code_env.resolve("acme/widget")
    _personal_namespaces(code_env)
    code_env.add("POST", f"{DETAIL}/forks", json={"job": _job("queued"), "repository": _fork()})
    code_env.add(
        "GET",
        f"{REPOS}/{FORK_REF}/fork",
        json=_job("failed", error_code="ForkCopyFailed", error_message="Storage error"),
    )

    result = code_env.invoke("repo", "fork", "acme/widget", "--clone")

    assert result.exit_code == 1
    assert "Storage error" in result.stderr


def test_fork_copy_still_running(code_env: CodeEnv, no_sleep: None) -> None:
    code_env.resolve("acme/widget")
    _personal_namespaces(code_env)
    code_env.add("POST", f"{DETAIL}/forks", json={"job": _job("queued"), "repository": _fork()})
    code_env.add("GET", f"{REPOS}/{FORK_REF}/fork", json=_job("running"), reusable=True)

    result = code_env.invoke("repo", "fork", "acme/widget", "--clone", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr.splitlines()[-1])["code"] == "ForkStillCopying"


@pytest.mark.parametrize(
    ("origin", "fork_url"),
    [
        ("https://git.rvsta.sh/acme/widget.git", "https://git.rvsta.sh/me/widget.git"),
        ("git@git.rvsta.sh:acme/widget.git", "git@git.rvsta.sh:me/widget.git"),
    ],
)
def test_fork_remote_moves_origin_to_upstream(
    code_env: CodeEnv, origin: str, fork_url: str
) -> None:
    checkout = code_env.checkout({"origin": origin})
    params = {"realm": "internal"} if origin.startswith("https") else {}
    code_env.resolve("acme/widget", params=params)
    _personal_namespaces(code_env)
    code_env.add("POST", f"{DETAIL}/forks", json={"job": _job("queued"), "repository": _fork()})

    result = code_env.invoke("repo", "fork", "--remote")

    assert result.exit_code == 0, result.output
    assert code_env.git("remote", "get-url", "upstream", cwd=checkout) == origin
    assert code_env.git("remote", "get-url", "origin", cwd=checkout) == fork_url


def test_fork_remote_with_another_name(code_env: CodeEnv) -> None:
    checkout = code_env.checkout({"origin": "https://git.rvsta.sh/acme/widget.git"})
    code_env.resolve("acme/widget", params={"realm": "internal"})
    _personal_namespaces(code_env)
    code_env.add("POST", f"{DETAIL}/forks", json={"job": _job("queued"), "repository": _fork()})

    result = code_env.invoke("repo", "fork", "--remote", "--remote-name", "mine")

    assert result.exit_code == 0, result.output
    assert code_env.git("remote", cwd=checkout).split() == ["mine", "origin"]


@pytest.mark.parametrize(
    ("remotes", "args", "message"),
    [
        (
            {
                "origin": "https://git.rvsta.sh/acme/widget.git",
                "upstream": "https://git.rvsta.sh/x/y.git",
            },
            ("--remote",),
            'Both "origin" and "upstream" remotes exist.',
        ),
        (
            {"origin": "https://git.rvsta.sh/acme/widget.git"},
            ("--remote", "--remote-name", "origin2", "acme/widget"),
            "works only when forking the current checkout",
        ),
    ],
)
def test_fork_remote_refusals(
    code_env: CodeEnv, remotes: dict[str, str], args: tuple[str, ...], message: str
) -> None:
    code_env.checkout(remotes)
    if "acme/widget" in args:
        code_env.resolve("acme/widget")
    else:
        code_env.resolve("acme/widget", params={"realm": "internal"})

    result = code_env.invoke("repo", "fork", *args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert code_env.requests("POST") == []


def test_fork_existing_remote_name(code_env: CodeEnv) -> None:
    code_env.checkout(
        {"origin": "https://git.rvsta.sh/acme/widget.git", "mine": "https://x.test/y.git"}
    )
    code_env.resolve("acme/widget", params={"realm": "internal"})

    result = code_env.invoke("repo", "fork", "--remote", "--remote-name", "mine")

    assert result.exit_code == 2
    assert 'A remote named "mine" already exists.' in result.stderr


def test_fork_usage_errors(code_env: CodeEnv) -> None:
    both = code_env.invoke("repo", "fork", "acme/widget", "--clone", "--remote")
    bad_name = code_env.invoke("repo", "fork", "acme/widget", "--fork-name", "no/slash")

    assert both.exit_code == 2
    assert bad_name.exit_code == 2
    assert code_env.requests() == []


def test_fork_needs_the_forks_feature(code_env: CodeEnv, tmp_path: Path) -> None:
    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    result = code_env.invoke("repo", "fork", "acme/widget")

    assert result.exit_code == 1
    assert "forks" in result.stderr
