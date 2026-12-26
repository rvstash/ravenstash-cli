"""`rvs ci enable`, `disable`, `status`, `cache`, and `env`."""

import json

import pytest
from ci_support import (
    CI_FILE,
    ENVIRONMENT_REF,
    REVIEWERS,
    RUN_ID,
    SETTINGS_URL,
    environment,
    error,
    error_object,
    page,
    person,
    run,
    settings,
    table_rows,
    workflow,
)
from code_support import validate_output


DEPLOY_FILE = ".github/workflows/deploy.yml"
OFF = {"enabled": False, "updated_at": None}


def report_entry(path=CI_FILE, name="CI", **overrides):
    needs = {
        "actions": ["actions/checkout@v5"],
        "all_secrets": False,
        "environments": [],
        "labels": ["ubuntu-latest"],
        "missing_labels": [],
        "secrets": [],
        "variables": [],
    }
    return {
        "deploys": False,
        "errors": [],
        "events": ["push"],
        "name": name,
        "needs": needs | overrides.pop("needs", {}),
        "notes": [],
        "path": path,
        "publishes": False,
        "scheduled": False,
        "uses_secrets": False,
        "valid": True,
        **overrides,
    }


REPORT = {
    "commit_sha": "c" * 40,
    "workflows": [
        report_entry(),
        report_entry(
            DEPLOY_FILE,
            "Deploy",
            deploys=True,
            errors=[{"code": "syntax", "column": 5, "line": 9, "message": "Bad.", "path": None}],
            events=["workflow_dispatch"],
            needs={"environments": ["production"], "missing_labels": ["gpu"], "all_secrets": True},
            notes=[
                {
                    "code": "unknown_labels",
                    "column": 14,
                    "line": 7,
                    "message": "No machine has the labels gpu.",
                    "path": None,
                }
            ],
            uses_secrets=True,
            valid=False,
        ),
    ],
}


def test_enable_shows_the_report_and_turns_every_workflow_on(ci_env):
    ci_env.interactive()
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(**OFF))
    ci_env.add("POST", "report", match_json={}, json=REPORT)
    ci_env.add("PUT", "permissions", json=settings())

    result = ci_env.on_widget("enable", input="y\n")

    assert result.exit_code == 0, result.output
    assert result.stdout.startswith(
        "Workflow files at commit ccccccc:\n"
        "\n"
        f"✓ CI - {CI_FILE}\n"
        "  Events: push\n"
        "  Runs on: ubuntu-latest\n"
        "  Actions: actions/checkout@v5\n"
        "\n"
        f"X Deploy - {DEPLOY_FILE}: not valid\n"
        "  Events: workflow_dispatch\n"
        "  It deploys, uses secrets.\n"
        "  Runs on: ubuntu-latest\n"
        "  Secrets: any secret, by a name known only when it runs\n"
        "  Environments: production\n"
        "  Actions: actions/checkout@v5\n"
        f"  error: {DEPLOY_FILE}:9:5: Bad. (syntax)\n"
        f"  note: {DEPLOY_FILE}:7:14: No machine has the labels gpu. (unknown_labels)\n"
        "\n"
        "AFTER THIS\n"
        f"on  {CI_FILE}\n"
        f"on  {DEPLOY_FILE}\n"
    )
    assert ci_env.sent("PUT", "permissions") == {
        "enabled": True,
        "workflows": [
            {"enabled": True, "path": CI_FILE},
            {"enabled": True, "path": DEPLOY_FILE},
        ],
    }


def test_enable_of_an_archived_repository_does_not_name_itself_as_the_way(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(**OFF))
    ci_env.add("POST", "report", json={"commit_sha": None, "workflows": []})
    refused = error("CiDisabled", "The Git repository is archived or disabled.")
    ci_env.add("PUT", "permissions", status=409, json=refused)

    result = ci_env.on_widget("enable", "--yes")

    assert result.exit_code == 1
    assert "The Git repository is archived or disabled." in result.stderr
    assert "rvs ci enable" not in result.stderr
    # A repository without a commit has no report to show.
    assert "Workflow files at commit" not in result.stdout


def test_enable_with_chosen_workflows_and_settings(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(**OFF))
    ci_env.add("POST", "report", json=REPORT)
    ci_env.add("PUT", "permissions", json=settings(new_workflows="ask"))

    result = ci_env.on_widget(
        *("enable", "--yes", "-w", "ci.yml", "--new-workflows", "ask", "--fork-pull-requests"),
        root_json=True,
    )

    assert validate_output(result.stdout, "ci-settings")["newWorkflows"] == "ask"
    assert ci_env.sent("PUT", "permissions") == {
        "enabled": True,
        "new_workflows": "ask",
        "run_fork_pull_requests": True,
        "workflows": [
            {"enabled": True, "path": CI_FILE},
            {"enabled": False, "path": DEPLOY_FILE},
        ],
    }


def test_enable_again_keeps_a_workflow_off_that_a_person_switched_off(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(enabled=False))
    ci_env.add("POST", "report", json=REPORT)
    deploy = workflow("Deploy", path=DEPLOY_FILE, state="disabled_manually")
    ci_env.add("GET", "workflows", any_params=True, json=page([workflow(), deploy]))
    ci_env.add("PUT", "permissions", json=settings())

    result = ci_env.on_widget("enable", "--yes")

    assert f"off {DEPLOY_FILE}" in result.stdout
    assert ci_env.sent("PUT", "permissions")["workflows"][1]["enabled"] is False


def test_enable_dry_run_changes_nothing(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(**OFF))
    ci_env.add("POST", "report", json=REPORT)

    result = ci_env.on_widget("enable", "--dry-run", root_json=True)

    assert validate_output(result.stdout, "ci-report")["workflows"][1]["needs"]["allSecrets"]


def test_enable_when_it_is_on_already(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings())

    result = ci_env.on_widget("enable")

    assert result.exit_code == 0
    assert "CI is already on for acme/widget" in result.stdout


def test_change_one_setting_without_a_report(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings())
    ci_env.add("PUT", "permissions", json=settings(run_fork_pull_requests=False))

    result = ci_env.on_widget("enable", "--no-fork-pull-requests", "--yes")

    assert result.exit_code == 0, result.output
    assert ci_env.sent("PUT", "permissions") == {"enabled": True, "run_fork_pull_requests": False}


def test_enable_with_an_unknown_file(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(**OFF))
    ci_env.add("POST", "report", json=REPORT)

    result = ci_env.on_widget("enable", "-w", "nightly.yml", "--yes")

    assert result.exit_code == 1
    assert f"It has: {CI_FILE}, {DEPLOY_FILE}" in result.stderr


@pytest.mark.parametrize("value", ["", " , "])
def test_enable_with_a_blank_workflow_does_not_turn_all_on(ci_env, value):
    result = ci_env.on_widget("enable", "-w", value, "--yes")

    assert result.exit_code == 2
    assert "The value of --workflow is empty." in result.stderr
    assert ci_env.code.requests() == []


def test_enable_without_a_terminal_needs_yes(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(**OFF))
    ci_env.add("POST", "report", json=REPORT)

    result = ci_env.on_widget("enable")

    assert result.exit_code == 1
    assert "pass --yes" in result.stderr
    assert not ci_env.requests("PUT", "permissions")


def test_enable_with_a_token(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(**OFF))
    ci_env.add(
        "POST", "report", status=403, json=error("DeveloperSessionRequired", "Sign in as a person.")
    )

    result = ci_env.on_widget("enable", "--yes", root_json=True)

    assert error_object(result)["code"] == "DeveloperSessionRequired"
    assert "auth login" in error_object(result)["hint"]


def test_disable(ci_env):
    ci_env.repository()
    ci_env.add("PUT", "permissions", match_json={"enabled": False}, json=settings(enabled=False))

    result = ci_env.on_widget("disable", "--yes")

    assert result.exit_code == 0, result.output
    assert "CI is off for acme/widget" in result.stdout


def test_status(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(new_workflows="ask"))
    ci_env.add("GET", "workflows", any_params=True, json=page([workflow()]))
    ci_env.add("GET", "runs", params={"limit": 5}, json=page([run()]))
    usage = {
        "active_caches_count": 3,
        "active_caches_size_bytes": 1_500_000,
        "limit_bytes": 12_000_000_000,
    }
    ci_env.add("GET", "cache/usage", json=usage)

    result = ci_env.on_widget("status")

    assert result.stdout == (
        "CI is on for acme/widget\n"
        "New workflows: a Maintainer turns each on once\n"
        "Pull requests from forks: do not run\n"
        "Caches: 3, 1.5 MB of 12 GB\n"
        "\n"
        "WORKFLOWS\n"
        "CI (ci.yml): active\n"
        "\n"
        "LATEST RUNS\n"
        "✓ success  Add the widget, CI [main] about 1 hour ago (4711)\n"
    )


@pytest.mark.parametrize(
    ("found", "line"),
    [
        (
            {
                "stop": {
                    "message": "Ravenstash has stopped CI for this account.",
                    "scope": "account",
                }
            },
            "Ravenstash has stopped CI for this account.",
        ),
        (
            {"account_enabled": False},
            "An administrator turned CI off for the whole organization. Nothing starts.",
        ),
    ],
)
def test_status_says_why_nothing_starts(ci_env, found, line):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(**found))
    ci_env.add("GET", "workflows", any_params=True, json=page([]))
    ci_env.add("GET", "runs", any_params=True, json=page([]))
    ci_env.add("GET", "cache/usage", json={})

    result = ci_env.on_widget("status")

    assert result.stdout.startswith(f"CI is on for acme/widget\n{line}\n")


def test_status_json(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings())
    ci_env.add("GET", "workflows", any_params=True, json=page([workflow()]))
    ci_env.add("GET", "runs", any_params=True, json=page([run()]))
    ci_env.add("GET", "cache/usage", json={})

    result = ci_env.on_widget("status", root_json=True)

    assert validate_output(result.stdout, "ci-status")["latestRuns"][0]["databaseId"] == RUN_ID


def test_status_while_it_is_off(ci_env):
    ci_env.repository()
    ci_env.add("GET", "permissions", json=settings(**OFF))
    ci_env.add(
        "GET", "workflows", any_params=True, status=409, json=error("CiDisabled", "CI is off.")
    )

    result = ci_env.on_widget("status")

    assert result.stdout == "CI is off for acme/widget\nTurn it on with `rvs ci enable`.\n"


# ── cache ────────────────────────────────────────────────────────────────────


def cache(number=7, **overrides):
    return {
        "created_at": "2026-12-24T08:00:00Z",
        "id": number,
        "key": "uv-linux-abc",
        "last_accessed_at": "2026-12-24T09:00:00Z",
        "ref": "refs/heads/main",
        "size_bytes": 2_000_000,
        "trust": "trusted",
        "version": "v1",
        **overrides,
    }


def test_cache_list(ci_env):
    ci_env.repository()
    ci_env.add(
        "GET",
        "caches",
        params={
            "direction": "asc",
            "key": "uv-",
            "limit": 30,
            "ref": "refs/heads/main",
            "sort": "size_bytes",
        },
        json=page([cache()]),
    )

    result = ci_env.on_widget(
        "cache", "list", "-k", "uv-", "-r", "main", "-S", "size_in_bytes", "-O", "asc"
    )

    assert table_rows(result.stdout) == [
        [
            "7",
            "uv-linux-abc",
            "2.0 MB",
            "2026-12-24T08:00:00Z",
            "2026-12-24T09:00:00Z",
            "refs/heads/main",
        ],
    ]


def test_cache_list_of_none_is_a_note(ci_env):
    ci_env.repository()
    ci_env.add("GET", "caches", any_params=True, json=page([]))

    result = ci_env.on_widget("cache", "list")

    assert result.exit_code == 0
    assert result.stdout == ""
    assert "No caches found in acme/widget." in result.stderr


def test_cache_list_json(ci_env):
    ci_env.repository()
    ci_env.add("GET", "caches", any_params=True, json=page([cache()]))

    result = ci_env.on_widget("cache", "list", root_json=True)

    assert validate_output(result.stdout, "ci-cache", array=True)[0]["sizeInBytes"] == 2_000_000


def test_cache_delete_by_id_and_by_key(ci_env):
    ci_env.repository()
    ci_env.add("DELETE", "caches/7", status=204)
    assert ci_env.on_widget("cache", "delete", "7").exit_code == 0

    ci_env.repository()
    ci_env.add(
        "DELETE",
        "caches",
        params={"key": "uv-linux-abc", "ref": "refs/pull/3/merge"},
        json={"items": [cache(), cache(8)]},
    )
    result = ci_env.on_widget("cache", "delete", "uv-linux-abc", "--ref", "refs/pull/3/merge")
    assert "Deleted 2 caches of acme/widget" in result.stdout

    ci_env.repository()
    of_a_branch = {"key": "uv-linux-abc", "ref": "refs/heads/main"}
    ci_env.add("DELETE", "caches", params=of_a_branch, json={"items": [cache()]})
    result = ci_env.on_widget("cache", "delete", "uv-linux-abc", "-r", "main")
    assert "Deleted 1 cache of acme/widget" in result.stdout


def test_cache_delete_all(ci_env):
    ci_env.repository()
    ci_env.add("GET", "caches", any_params=True, json=page([cache(), cache(8)]))
    ci_env.add("DELETE", "caches/7", status=204)
    ci_env.add("DELETE", "caches/8", status=404, json=error("NotFound", "Gone."))

    assert ci_env.on_widget("cache", "delete", "--all").exit_code == 0

    ci_env.repository()
    of_one_ref = {"limit": 100, "ref": "refs/pull/3/merge"}
    ci_env.add("GET", "caches", params=of_one_ref, json=page([cache(9)]))
    ci_env.add("DELETE", "caches/9", status=204)

    result = ci_env.on_widget("cache", "delete", "--all", "--ref", "refs/pull/3/merge")

    assert "Deleted 1 cache of acme/widget for refs/pull/3/merge" in result.stdout


def test_cache_delete_all_waits_for_a_rate_limit(ci_env):
    slept = []
    ci_env.monkeypatch.setattr("time.sleep", slept.append)
    ci_env.repository()
    ci_env.add("GET", "caches", any_params=True, json=page([cache(), cache(8)]))
    ci_env.add("DELETE", "caches/7", status=204)
    ci_env.add(
        "DELETE",
        "caches/8",
        status=429,
        headers={"Retry-After": "41"},
        json=error("RateLimited", "Too many requests."),
    )
    ci_env.add("DELETE", "caches/8", status=204)

    result = ci_env.on_widget("cache", "delete", "--all")

    assert result.exit_code == 0, result.output
    assert slept == [41]
    assert "Deleted 2 caches of acme/widget" in result.stdout


def test_cache_delete_all_waits_three_times_at_most(ci_env):
    slept = []
    ci_env.monkeypatch.setattr("time.sleep", slept.append)
    ci_env.repository()
    ci_env.add("GET", "caches", any_params=True, json=page([cache()]))
    ci_env.add(
        "DELETE",
        "caches/7",
        status=429,
        headers={"Retry-After": "41"},
        json=error("RateLimited", "Too many requests."),
        reusable=True,
    )

    result = ci_env.on_widget("cache", "delete", "--all", root_json=True)

    assert result.exit_code == 1
    assert error_object(result)["code"] == "RateLimited"
    assert slept == [41, 41, 41]


@pytest.mark.parametrize(("option", "exit_code"), [([], 1), (["--succeed-on-no-caches"], 0)])
def test_cache_delete_all_of_none(ci_env, option, exit_code):
    ci_env.repository()
    ci_env.add("GET", "caches", any_params=True, json=page([]))

    assert ci_env.on_widget("cache", "delete", "--all", *option).exit_code == exit_code


def test_cache_delete_of_an_unknown_key(ci_env):
    ci_env.repository()
    ci_env.add("DELETE", "caches", any_params=True, json={"items": []})

    result = ci_env.on_widget("cache", "delete", "nope")

    assert result.exit_code == 1
    assert "No cache with the key nope" in result.stderr


def test_cache_delete_of_an_unknown_number(ci_env):
    ci_env.repository()
    ci_env.add("DELETE", "caches/99", status=404, json=error("NotFound", "Not Found"))

    result = ci_env.on_widget("cache", "delete", "99")

    assert result.exit_code == 1
    assert "No cache 99 in acme/widget, or you may not see it." in result.stderr


@pytest.mark.parametrize(
    "args", [[], ["7", "--all"], ["7", "-r", "main"], ["7", "--succeed-on-no-caches"]]
)
def test_cache_delete_usage(ci_env, args):
    assert ci_env.on_widget("cache", "delete", *args).exit_code == 2


# ── env ──────────────────────────────────────────────────────────────────────


PROTECTED = environment(
    deployment_branch_policy={
        "custom_branch_policies": True,
        "policies": [{"name": "release/*", "type": "branch"}, {"name": "v*", "type": "tag"}],
        "protected_branches": False,
    },
    latest_deployment={
        "approved_by": person("grace"),
        "created_at": "2026-12-24T09:00:00Z",
        "creator": person(),
        "environment": {"name": "production", "ref": ENVIRONMENT_REF},
        "environment_url": "https://widget.example",
        "html_url": "https://app.ravenstash.com/deployment",
        "id": 12,
        "job_ref": "wj_abcdefgh2345",
        "ref": "main",
        "run_ref": "wr_abcdefgh2345",
        "sha": "a" * 40,
        "state": "in_progress",
        "updated_at": "2026-12-24T09:00:00Z",
    },
    protection_rules=[
        REVIEWERS,
        {"type": "wait_timer", "wait_timer": 1},
        {"type": "branch_policy"},
    ],
)


def test_env_list(ci_env):
    ci_env.repository()
    ci_env.add("GET", "environments", any_params=True, json=page([PROTECTED, environment("dev")]))

    result = ci_env.on_widget("env", "list")

    assert table_rows(result.stdout) == [
        ["production", "3", "in progress aaaaaaa 2026-12-24T09:00:00Z", ENVIRONMENT_REF],
        ["dev", "none", "none", ENVIRONMENT_REF],
    ]


def test_env_view_says_the_rules_in_words(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"environments/{ENVIRONMENT_REF}", json=PROTECTED)

    result = ci_env.on_widget("env", "view", ENVIRONMENT_REF)

    assert result.stdout == (
        f"production ({ENVIRONMENT_REF})\n"
        "\n"
        "RULES\n"
        "A job waits for the approval of one of: grace, Platform; "
        "nobody approves a run of their own\n"
        "A job waits 1 minute\n"
        "Only these branches and tags deploy to it: release/*, v* (tag)\n"
        "\n"
        "LAST DEPLOYMENT\n"
        "in progress aaaaaaa about 1 hour ago from main\n"
        "Started by ada\n"
        "Approved by grace\n"
        "https://widget.example\n"
        "https://app.ravenstash.com/deployment\n"
        "\n"
        "To see its secrets, run `rvs ci secret list --env we_abcdefgh`.\n"
        f"Change its rules in the browser: {SETTINGS_URL}\n"
    )


def test_env_view_web_and_json(ci_env):
    ci_env.repository()
    ci_env.add("GET", "environments", any_params=True, json=page([PROTECTED]))
    assert ci_env.on_widget("env", "view", "production", "-w").stdout == f"{SETTINGS_URL}\n"

    ci_env.repository()
    ci_env.add("GET", "environments", any_params=True, json=page([PROTECTED]))
    result = ci_env.on_widget("env", "view", "production", root_json=True)
    item = validate_output(result.stdout, "ci-environment")
    assert item["latestDeployment"]["state"] == "in_progress"
    assert json.dumps(item["protectionRules"][1]) == '{"type": "wait_timer", "wait_timer": 1}'
