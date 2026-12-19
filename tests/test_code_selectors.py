"""Which Git repository a command acts on: forms, accounts, resolution, inference."""

from typing import TYPE_CHECKING

import pytest
from code_support import (
    CODE_META,
    ORG_REF,
    PERSONAL_REF,
    REPO_REF,
    error,
    git_repository,
    namespace,
    page,
)
from rvs import config as cfg_mod
from rvs.code import errors, meta, selectors
from rvs.code.errors import CodeError, UsageError


if TYPE_CHECKING:
    from code_support import CodeEnv


PRODUCTION = meta.GitHosts.from_endpoints(cfg_mod.DEFAULT_CODE_ENDPOINTS)


@pytest.mark.parametrize(
    ("value", "path", "via", "realm"),
    [
        ("acme/widget", "acme/widget", "path", None),
        (" acme/widget/ ", "acme/widget", "path", None),
        ("in/cr_7kq2m9xd", "in/cr_7kq2m9xd", "stable", "internal"),
        ("gn/cr_7kq2m9xd", "gn/cr_7kq2m9xd", "stable", "global"),
        ("cr_7kq2m9xd", "cr_7kq2m9xd", "ref", None),
        (" cr_7kq2m9xd ", "cr_7kq2m9xd", "ref", None),
        ("internal:acme/widget", "acme/widget", "path", "internal"),
        ("global:alice/project", "alice/project", "path", "global"),
        ("global:alice/project.git", "alice/project", "path", "global"),
        ("internal:in/cr_7kq2m9xd", "in/cr_7kq2m9xd", "stable", "internal"),
        ("global:gn/cr_7kq2m9xd", "gn/cr_7kq2m9xd", "stable", "global"),
        ("https://git.rvsta.sh/acme/widget", "acme/widget", "https", "internal"),
        ("https://git.rvsta.sh/acme/widget.git", "acme/widget", "https", "internal"),
        ("https://GIT.RAVENSTASH.COM/acme/widget.git/", "acme/widget", "https", "global"),
        ("https://git.ravenstash.com:443/acme/widget", "acme/widget", "https", "global"),
        ("https://git.rvsta.sh/in/cr_7kq2m9xd.git", "in/cr_7kq2m9xd", "https", "internal"),
        ("https://git.ravenstash.com/gn/cr_7kq2m9xd", "gn/cr_7kq2m9xd", "https", "global"),
        ("git@git.rvsta.sh:acme/widget.git", "acme/widget", "ssh", None),
        ("git@git.ravenstash.com:acme/widget", "acme/widget", "ssh", None),
        ("git.rvsta.sh:acme/widget.git", "acme/widget", "ssh", None),
        ("git@git.rvsta.sh:in/cr_7kq2m9xd.git", "in/cr_7kq2m9xd", "ssh", None),
        ("ssh://git@git.ravenstash.com/acme/widget.git", "acme/widget", "ssh", None),
        ("ssh://git@git.rvsta.sh:2222/gn/cr_7kq2m9xd", "gn/cr_7kq2m9xd", "ssh", None),
        ("git.rvsta.sh/acme/widget", "acme/widget", "https", "internal"),
        ("git.ravenstash.com/acme/widget", "acme/widget", "https", "global"),
    ],
)
def test_accepted_forms(value: str, path: str, via: str, realm: str | None) -> None:
    selector = selectors.parse_selector(value, PRODUCTION)

    assert (selector.path, selector.via, selector.realm) == (path, via, realm)


def test_credentials_in_a_url_are_never_displayed() -> None:
    selector = selectors.parse_selector(
        "https://__token__:rvs_secret@git.rvsta.sh/acme/widget.git", PRODUCTION
    )

    assert selector.display == "https://git.rvsta.sh/acme/widget.git"
    with pytest.raises(UsageError) as raised:
        selectors.parse_selector("https://user:rvs_secret@github.com/a/b.git", PRODUCTION)
    assert "rvs_secret" not in raised.value.message


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("https://github.com/acme/widget.git", "not on a Ravenstash Git host"),
        ("git@github.com:acme/widget.git", "not on a Ravenstash Git host"),
        ("ssh://git@github.com/acme/widget", "not on a Ravenstash Git host"),
        ("https://app.ravenstash.com/code/in/acme/widget", "not on a Ravenstash Git host"),
        ("https://ravenstash.com/acme/widget", "not on a Ravenstash Git host"),
        ("http://git.rvsta.sh/acme/widget", "not on a Ravenstash Git host"),
        ("https://git.rvsta.sh/acme/widget?x=1", "not on a Ravenstash Git host"),
        ("https://git.rvsta.sh:99999/acme/widget", "not on a Ravenstash Git host"),
        ("app.ravenstash.com/acme/widget", "not on a Ravenstash Git host"),
        ("https://git.rvsta.sh/code/in/acme/widget", "does not name a Git repository"),
        ("cr_NOTVALID", "not a valid Git repository reference"),
        ("global:in/cr_7kq2m9xd", "puts the global: prefix on a internal"),
        ("internal:gn/cr_7kq2m9xd", "puts the internal: prefix on a global"),
        ("global:alice", "does not name a Git repository"),
        ("internal:", "does not name a Git repository"),
        ("global:cr_7kq2m9xd", "does not name a Git repository"),
        ("Global:alice/project", "not on a Ravenstash Git host"),
        ("cr_7kq2m9x", "not a valid Git repository reference"),
        ("acme/cr_7kq2m9xd", "mixes a reference into a name"),
        ("cr_7kq2m9xd/widget", "mixes a reference into a name"),
        ("in/cr_NOTVALID", "not a valid Git repository reference"),
        ("acme", "does not name a Git repository"),
        ("acme/wid get", "does not name a Git repository"),
        ("", "cannot be empty"),
    ],
)
def test_refused_forms_are_usage_errors(value: str, message: str) -> None:
    with pytest.raises(UsageError) as raised:
        selectors.parse_selector(value, PRODUCTION)

    assert message in raised.value.message
    assert raised.value.exit_code == 2
    assert raised.value.code == "UsageInvalid"


def test_discovered_development_hosts_replace_the_defaults(code_env: CodeEnv) -> None:
    code_env.write_profile(
        code_meta={
            **CODE_META,
            "git_hosts": {"internal": "http://localhost:6021", "global": "http://localhost:6022"},
        }
    )
    hosts = meta.git_hosts()

    internal = selectors.parse_selector("http://localhost:6021/acme/widget.git", hosts)
    global_ = selectors.parse_selector("http://localhost:6022/gn/cr_7kq2m9xd", hosts)
    ssh = selectors.parse_selector("ssh://git@localhost:2222/acme/widget.git", hosts)

    assert (internal.via, internal.realm) == ("https", "internal")
    assert (global_.path, global_.realm) == ("gn/cr_7kq2m9xd", "global")
    assert ssh.via == "ssh"
    with pytest.raises(UsageError):
        selectors.parse_selector("https://git.rvsta.sh/acme/widget", hosts)


def _resolve_params(code_env: CodeEnv) -> dict[str, str]:
    request = code_env.requests("GET", "/v0/code/repositories/resolve")[-1]
    return dict(request.url.params)


def test_path_without_a_selected_account_searches_every_account(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")

    context = selectors.select_repository("acme/widget")

    assert _resolve_params(code_env) == {"path": "acme/widget"}
    assert context.ref == REPO_REF
    assert context.full_name == "acme/widget"
    assert context.path("pulls", 7) == f"/v0/code/repositories/{REPO_REF}/pulls/7"
    assert context.resolved.remote is None


def test_path_uses_the_account_chosen_with_switch(code_env: CodeEnv) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    code_env.resolve("acme/widget", params={"account_ref": ORG_REF})

    selectors.select_repository("acme/widget")

    assert _resolve_params(code_env) == {"path": "acme/widget", "account_ref": ORG_REF}


def test_account_option_resolves_a_handle(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        "/v0/platform/accounts",
        any_params=True,
        json=page([{"ref": ORG_REF, "handle": "acme", "type": "organization"}]),
    )
    code_env.resolve("acme/widget", params={"account_ref": ORG_REF})

    selectors.select_repository("acme/widget", account="org:acme")

    assert _resolve_params(code_env)["account_ref"] == ORG_REF


def test_account_option_takes_a_reference_and_environment_selects_too(
    code_env: CodeEnv, monkeypatch
) -> None:
    code_env.resolve("acme/widget", params={"account_ref": PERSONAL_REF})
    selectors.select_repository("acme/widget", account=PERSONAL_REF)

    monkeypatch.setenv("RVS_ACCOUNT_REF", ORG_REF)
    code_env.resolve("acme/widget", params={"account_ref": ORG_REF})
    selectors.select_repository("acme/widget")


def test_shell_session_selection_applies(code_env: CodeEnv, monkeypatch) -> None:
    monkeypatch.setenv("RVS_SESSION_ID", "shell-1")
    cfg_mod.save_session(cfg_mod.SessionContext(profile="default", account_ref=ORG_REF))
    code_env.resolve("acme/widget", params={"account_ref": ORG_REF})

    selectors.select_repository("acme/widget")


def test_an_access_token_resolves_in_its_own_account(code_env: CodeEnv, monkeypatch) -> None:
    monkeypatch.setenv("RVS_TOKEN", "rvs_pat_example")
    monkeypatch.setenv("RVS_ACCOUNT_REF", ORG_REF)
    code_env.resolve("acme/widget")

    selectors.select_repository("acme/widget")

    assert "account_ref" not in _resolve_params(code_env)


def test_global_prefix_sends_its_realm_and_no_account(code_env: CodeEnv) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    code_env.resolve(
        "alice/project",
        repository=git_repository("project", "alice", realm="global"),
        params={"realm": "global"},
    )

    context = selectors.select_repository("global:alice/project", account="ac_456789ab")

    assert _resolve_params(code_env) == {"path": "alice/project", "realm": "global"}
    assert context.full_name == "alice/project"
    assert context.resolved.selector.display == "global:alice/project"


def test_internal_prefix_sends_its_realm_and_the_selected_account(code_env: CodeEnv) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    code_env.resolve("acme/widget", params={"realm": "internal", "account_ref": ORG_REF})

    selectors.select_repository("internal:acme/widget")

    assert _resolve_params(code_env) == {
        "path": "acme/widget",
        "realm": "internal",
        "account_ref": ORG_REF,
    }


def test_internal_prefix_without_a_selected_account_searches_every_account(
    code_env: CodeEnv,
) -> None:
    code_env.resolve("acme/widget", params={"realm": "internal"})

    selectors.select_repository("internal:acme/widget")

    assert _resolve_params(code_env) == {"path": "acme/widget", "realm": "internal"}


def test_a_git_host_named_like_a_realm_keeps_its_scp_form(code_env: CodeEnv) -> None:
    hosts = meta.GitHosts.from_endpoints(
        cfg_mod.parse_code_endpoints(
            {**CODE_META, "git_hosts": {"internal": "https://global"}}, profile_name="default"
        )
    )

    selector = selectors.parse_selector("global:acme/widget", hosts)

    assert (selector.path, selector.via, selector.realm) == ("acme/widget", "ssh", None)


@pytest.mark.parametrize(
    ("selector", "params", "hint"),
    [
        (
            "global:alice/project",
            {"realm": "global"},
            "Check the name and that you can read it, or use the stable gn/cr_... form",
        ),
        (
            "internal:acme/widget",
            {"realm": "internal", "account_ref": ORG_REF},
            f"It was looked up in the internal namespaces of account acme ({ORG_REF}) only.",
        ),
    ],
)
def test_realm_prefix_not_found_hints(code_env: CodeEnv, selector, params, hint) -> None:
    code_env.write_profile(
        active_account_ref=ORG_REF,
        accounts={ORG_REF: cfg_mod.AccountContext(ORG_REF, "organization", account_handle="acme")},
    )
    path = selector.split(":", 1)[1]
    code_env.resolve(path, params=params, status=404, json=error("NotFound", "Not found"))

    with pytest.raises(CodeError) as raised:
        selectors.select_repository(selector)

    assert raised.value.hint is not None and hint in raised.value.hint


def test_https_url_sends_its_realm_and_no_account(code_env: CodeEnv) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    other = git_repository(
        "site", "lunar", realm="global", account_ref="ac_456789ab", account_handle="lunar"
    )
    code_env.resolve("lunar/site", repository=other, params={"realm": "global"})

    context = selectors.select_repository("https://git.ravenstash.com/lunar/site.git")

    assert _resolve_params(code_env) == {"path": "lunar/site", "realm": "global"}
    assert context.repository["account"]["ref"] == "ac_456789ab"


def test_ssh_url_sends_neither_realm_nor_account(code_env: CodeEnv) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    code_env.resolve("acme/widget")

    selectors.select_repository("git@git.rvsta.sh:acme/widget.git")

    assert _resolve_params(code_env) == {"path": "acme/widget"}


def test_stable_form_of_another_account_prints_the_notice(code_env: CodeEnv, capsys) -> None:
    code_env.write_profile(active_account_ref=PERSONAL_REF)
    code_env.resolve("in/cr_7kq2m9xd")

    context = selectors.select_repository("in/cr_7kq2m9xd")

    assert _resolve_params(code_env) == {"path": "in/cr_7kq2m9xd"}
    assert context.repository["account"]["ref"] == ORG_REF
    captured = capsys.readouterr()
    err = " ".join(captured.err.split())
    assert captured.out == ""
    assert f"in/cr_7kq2m9xd belongs to another account: acme ({ORG_REF})" in err
    assert "The selected account is unchanged" in err


def test_bare_reference_reads_the_git_repository_itself(code_env: CodeEnv, capsys) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    repository = git_repository("site", "alice", realm="global", forks_count=2)
    code_env.detail(repository)

    context = selectors.select_repository(REPO_REF)

    assert code_env.requests("GET", "/v0/code/repositories/resolve") == []
    assert context.ref == REPO_REF
    assert context.full_name == "alice/site"
    assert context.resolved.realm == "global"
    assert context.resolved.selector.stable
    assert not context.resolved.redirected
    captured = capsys.readouterr()
    assert "another account" not in captured.out + captured.err


def test_bare_reference_of_another_account_prints_the_notice(code_env: CodeEnv, capsys) -> None:
    code_env.write_profile(active_account_ref=PERSONAL_REF)
    code_env.detail(git_repository())

    selectors.select_repository(REPO_REF)

    err = " ".join(capsys.readouterr().err.split())
    assert f"{REPO_REF} belongs to another account: acme ({ORG_REF})" in err


def test_bare_reference_not_found_says_so(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        f"/v0/code/repositories/{REPO_REF}",
        status=404,
        json=error("GitRepositoryNotFound", "Git repository not found"),
    )

    with pytest.raises(CodeError) as raised:
        selectors.select_repository(REPO_REF)

    assert raised.value.code == "GitRepositoryNotFound"
    assert raised.value.exit_code == 1
    assert raised.value.hint == "Check the reference and that you can read the Git repository."


def test_stable_form_of_the_selected_account_prints_nothing(code_env: CodeEnv, capsys) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    code_env.resolve("in/cr_7kq2m9xd")

    selectors.select_repository("in/cr_7kq2m9xd")

    captured = capsys.readouterr()
    assert "another account" not in captured.out + captured.err


def test_renamed_path_notes_the_canonical_path(code_env: CodeEnv, capsys) -> None:
    code_env.resolve(
        "acme/old-widget",
        repository=git_repository(),
        redirected=True,
        canonical_path="acme/widget",
    )

    context = selectors.select_repository("acme/old-widget")

    assert context.full_name == "acme/widget"
    assert "acme/old-widget was renamed; it is now acme/widget." in " ".join(
        capsys.readouterr().err.split()
    )


def test_not_found_names_the_account_it_looked_in(code_env: CodeEnv) -> None:
    code_env.write_profile(
        active_account_ref=ORG_REF,
        accounts={ORG_REF: cfg_mod.AccountContext(ORG_REF, "organization", account_handle="acme")},
    )
    code_env.resolve(
        "acme/widget",
        params={"account_ref": ORG_REF},
        status=404,
        json=error("NotFound", "Git repository not found"),
    )
    code_env.resolve(
        "acme/widget",
        params={"realm": "global"},
        status=404,
        json=error("NotFound", "Not found in the global realm"),
    )

    with pytest.raises(CodeError) as raised:
        selectors.select_repository("acme/widget")

    assert raised.value.code == "NotFound"
    assert raised.value.exit_code == 1
    assert raised.value.message == "Git repository not found"
    assert raised.value.hint is not None
    assert f"acme ({ORG_REF}), then as global:acme/widget." in raised.value.hint
    assert "--account" in raised.value.hint
    assert "rvs account switch" in raised.value.hint


def test_not_found_without_an_account_suggests_the_other_forms(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget", status=404, json=error("NotFound", "Git repository not found"))
    code_env.resolve(
        "acme/widget", params={"realm": "global"}, status=404, json=error("NotFound", "x")
    )

    with pytest.raises(CodeError) as raised:
        selectors.select_repository("acme/widget")

    assert raised.value.hint is not None and "in/cr_..." in raised.value.hint
    assert "it was also looked up as global:acme/widget" in raised.value.hint


def test_bare_name_falls_back_to_the_global_realm(code_env: CodeEnv, capsys) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    code_env.resolve(
        "alice/project",
        params={"account_ref": ORG_REF},
        status=404,
        json=error("GitRepositoryNotFound", "Git repository not found"),
    )
    project = git_repository("project", "alice", realm="global", account_handle="alice")
    code_env.resolve("alice/project", repository=project, params={"realm": "global"})

    context = selectors.select_repository("alice/project")

    sent = [dict(request.url.params) for request in code_env.requests("GET")]
    assert sent == [
        {"path": "alice/project", "account_ref": ORG_REF},
        {"path": "alice/project", "realm": "global"},
    ]
    assert context.full_name == "alice/project"
    assert context.resolved.realm == "global"
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("selector", ["internal:acme/widget", "git@git.rvsta.sh:acme/widget"])
def test_only_a_bare_name_falls_back(code_env: CodeEnv, selector: str) -> None:
    params = {"realm": "internal"} if selector.startswith("internal:") else None
    code_env.resolve("acme/widget", params=params, status=404, json=error("NotFound", "x"))

    with pytest.raises(CodeError):
        selectors.select_repository(selector)

    assert len(code_env.requests("GET")) == 1


def test_the_global_fallback_reports_other_refusals(code_env: CodeEnv) -> None:
    code_env.resolve("alice/project", status=404, json=error("NotFound", "x"))
    code_env.resolve(
        "alice/project",
        params={"realm": "global"},
        status=403,
        json=error("CodeBetaAccessRequired", "Git hosting is in private beta."),
    )

    with pytest.raises(CodeError) as raised:
        selectors.select_repository("alice/project")

    assert raised.value.code == "CodeBetaAccessRequired"


def _match(ref: str, namespace_ref: str, handle: str) -> dict[str, str]:
    prefix = "gn" if namespace_ref.startswith("gn_") else "in"
    return {
        "account_ref": ORG_REF,
        "account_handle": handle,
        "namespace_ref": namespace_ref,
        "repository_ref": ref,
        "git_url": f"https://git.rvsta.sh/{prefix}/{ref}.git",
    }


def test_an_internal_match_wins_over_a_global_one(code_env: CodeEnv, capsys) -> None:
    code_env.resolve(
        "alice/project",
        status=409,
        json=error(
            "RepositoryTargetAmbiguous",
            "alice/project matches several Git repositories you can read",
            {
                "matches": [
                    _match("cr_8kq2m9xd", "gn_bcdefghi", "alice"),
                    _match(REPO_REF, "in_abcdefgh", "acme"),
                ]
            },
        ),
    )
    code_env.detail(git_repository("project", "alice"))

    context = selectors.select_repository("alice/project")

    assert context.ref == REPO_REF
    assert context.resolved.realm == "internal"
    assert not context.resolved.redirected
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize(
    "matches",
    [
        [("cr_8kq2m9xd", "in_bcdefghi"), (REPO_REF, "in_abcdefgh")],
        [("cr_8kq2m9xd", "in_bcdefghi"), (REPO_REF, "in_abcdefgh"), ("cr_9kq2m9xd", "gn_x")],
    ],
    ids=["two internal", "two internal and a global one"],
)
def test_several_internal_matches_stay_ambiguous(code_env: CodeEnv, matches) -> None:
    code_env.resolve(
        "alice/project",
        status=409,
        json=error(
            "RepositoryTargetAmbiguous",
            "alice/project matches several Git repositories you can read",
            {"matches": [_match(ref, namespace, "acme") for ref, namespace in matches]},
        ),
    )

    with pytest.raises(CodeError) as raised:
        selectors.select_repository("alice/project")

    assert raised.value.code == "RepositoryTargetAmbiguous"
    assert len(code_env.requests("GET")) == 1


def test_ambiguous_path_lists_the_stable_urls(code_env: CodeEnv) -> None:
    urls = ["https://git.rvsta.sh/in/cr_7kq2m9xd.git", "https://git.rvsta.sh/in/cr_8kq2m9xd.git"]
    code_env.resolve(
        "platform/api",
        status=409,
        json=error(
            "RepositoryTargetAmbiguous",
            f"platform/api matches several Git repositories you can read; use one of: {', '.join(urls)}",
            {
                "matches": [
                    {
                        "account_ref": ORG_REF,
                        "account_handle": "acme",
                        "namespace_ref": "in_abcdefgh",
                        "repository_ref": "cr_7kq2m9xd",
                        "git_url": urls[0],
                    },
                    {
                        "account_ref": "ac_456789ab",
                        "account_handle": "lunar",
                        "namespace_ref": "in_bcdefghi",
                        "repository_ref": "cr_8kq2m9xd",
                        "git_url": urls[1],
                    },
                ]
            },
        ),
    )

    with pytest.raises(CodeError) as raised:
        selectors.select_repository("platform/api")

    assert raised.value.code == "RepositoryTargetAmbiguous"
    assert raised.value.exit_code == 1
    assert raised.value.http_status == 409
    assert raised.value.lines == urls
    assert raised.value.details is not None and len(raised.value.details["matches"]) == 2


def test_feature_is_checked_before_any_request(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    with pytest.raises(CodeError) as raised:
        selectors.select_repository("acme/widget", feature="pulls")

    assert raised.value.code == "FeatureNotEnabled"
    assert code_env.requests() == []


# ── Inference ────────────────────────────────────────────────────────────────


def test_inference_prefers_origin(code_env: CodeEnv) -> None:
    code_env.checkout(
        {
            "fork": "https://git.rvsta.sh/me/widget.git",
            "origin": "git@git.rvsta.sh:acme/widget.git",
            "github": "https://github.com/acme/widget.git",
        }
    )
    code_env.resolve("acme/widget")

    context = selectors.select_repository(None)

    assert context.resolved.remote == "origin"
    assert context.resolved.selector.via == "ssh"


def test_inference_uses_the_only_code_remote(code_env: CodeEnv) -> None:
    code_env.checkout(
        {
            "origin": "https://github.com/acme/widget.git",
            "rvs": "https://git.ravenstash.com/acme/widget.git",
        }
    )
    code_env.resolve("acme/widget", params={"realm": "global"})

    context = selectors.select_repository(None)

    assert context.resolved.remote == "rvs"


def test_several_code_remotes_without_origin_or_terminal_are_ambiguous(
    code_env: CodeEnv,
) -> None:
    code_env.checkout(
        {
            "upstream": "https://git.rvsta.sh/acme/widget.git",
            "mine": "https://git.rvsta.sh/me/widget.git",
        }
    )

    with pytest.raises(UsageError) as raised:
        selectors.select_repository(None)

    assert raised.value.code == errors.AMBIGUOUS_REPOSITORY
    assert raised.value.exit_code == 2
    assert raised.value.details is not None
    assert {item["name"] for item in raised.value.details["remotes"]} == {"upstream", "mine"}


def test_several_code_remotes_prompt_in_a_terminal(code_env: CodeEnv, monkeypatch) -> None:
    code_env.checkout(
        {
            "upstream": "https://git.rvsta.sh/acme/widget.git",
            "mine": "https://git.rvsta.sh/me/widget.git",
        }
    )
    code_env.interactive()
    rendered: list[str] = []

    def choose(*, item_count, initial_index, render, unavailable_message):
        rendered.append(render(0))
        return 0

    monkeypatch.setattr("rvs.interactive.select_index", choose)
    code_env.resolve("acme/widget", params={"realm": "internal"})

    context = selectors.select_repository(None)

    assert context.resolved.remote == "upstream"
    assert "> upstream" in rendered[0]


def test_outside_a_checkout_names_the_repo_option(code_env: CodeEnv) -> None:
    with pytest.raises(UsageError) as raised:
        selectors.select_repository(None)

    assert "-R" in raised.value.message
    assert raised.value.exit_code == 2


def test_a_checkout_without_code_remotes_is_a_usage_error(code_env: CodeEnv) -> None:
    code_env.checkout({"origin": "https://github.com/acme/widget.git"})

    with pytest.raises(UsageError) as raised:
        selectors.select_repository(None)

    assert "No remote of this checkout" in raised.value.message


def test_other_server_profile_infers_from_its_discovered_hosts(code_env: CodeEnv) -> None:
    code_env.write_profile(
        code_meta={
            **CODE_META,
            "git_hosts": {"internal": "https://git.example.test", "global": None},
        }
    )
    code_env.checkout(
        {
            "origin": "https://git.rvsta.sh/acme/widget.git",
            "mirror": "https://git.example.test/acme/widget.git",
        }
    )
    code_env.resolve("acme/widget", params={"realm": "internal"})

    assert selectors.select_repository(None).resolved.remote == "mirror"


# ── Namespaces ───────────────────────────────────────────────────────────────


def test_namespace_by_name_across_accounts(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        "/v0/platform/namespaces",
        params={"limit": 100},
        json=page([namespace("me", account_ref=PERSONAL_REF), namespace("acme")]),
    )

    found = selectors.resolve_namespace(
        selectors.code_client("default"), "ACME", profile_name="default"
    )

    assert found["name"] == "acme"


def test_namespace_in_several_accounts_asks_for_one(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        "/v0/platform/namespaces",
        params={"limit": 100},
        json=page(
            [
                namespace("tools", account_ref=PERSONAL_REF, account_handle="me"),
                namespace("tools", ref="in_bcdefghi"),
            ]
        ),
    )

    with pytest.raises(CodeError) as raised:
        selectors.resolve_namespace(
            selectors.code_client("default"), "tools", profile_name="default"
        )

    assert raised.value.code == "NamespaceAmbiguous"
    assert "acme, me" in raised.value.message


def test_namespace_in_the_selected_account_or_its_default(code_env: CodeEnv) -> None:
    code_env.write_profile(active_account_ref=ORG_REF)
    code_env.add(
        "GET",
        "/v0/platform/namespaces",
        params={"account_ref": ORG_REF, "limit": 100},
        json=page(
            [namespace("acme"), namespace("acme-tools", ref="in_cdefghij", is_default=False)]
        ),
        reusable=True,
    )
    client = selectors.code_client("default")

    named = selectors.resolve_namespace(client, "acme-tools", profile_name="default")
    default = selectors.resolve_namespace(client, None, profile_name="default")

    assert named["ref"] == "in_cdefghij"
    assert default["ref"] == "in_abcdefgh"


def test_default_namespace_without_a_selection_is_the_personal_one(code_env: CodeEnv) -> None:
    code_env.add(
        "GET",
        "/v0/platform/namespaces",
        params={"account_ref": PERSONAL_REF, "limit": 100},
        json=page([namespace("me", account_ref=PERSONAL_REF, account_type="personal")]),
    )

    found = selectors.resolve_namespace(
        selectors.code_client("default"), None, profile_name="default"
    )

    assert found["name"] == "me"


def test_unknown_namespace_is_not_found(code_env: CodeEnv) -> None:
    code_env.add("GET", "/v0/platform/namespaces", params={"limit": 100}, json=page([]))

    with pytest.raises(CodeError) as raised:
        selectors.resolve_namespace(
            selectors.code_client("default"), "nope", profile_name="default"
        )

    assert raised.value.code == "NotFound"
