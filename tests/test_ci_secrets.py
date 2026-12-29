"""`rvs ci secret` and `rvs ci variable`: targets, values, and what never appears."""

import json
import os
import threading

import pytest
from ci_support import (
    ENVIRONMENT_REF,
    ORG_REF,
    REVIEWERS,
    SETTINGS_URL,
    environment,
    error,
    error_object,
    page,
    table_rows,
)
from code_support import INTERNAL_HOST, REPO_REF, git_repository, validate_output
from rvs import output


VALUE = "s3cr3t-value"
ACCOUNT = {"account_ref": ORG_REF}
STORED = {"created": True, "name": "TOKEN", "updated_at": "2026-12-24T10:00:00Z"}


def secret(name="TOKEN", **more):
    return {
        "created_at": "2026-12-01T09:00:00Z",
        "last_used_at": None,
        "name": name,
        "updated_at": "2026-12-24T09:00:00Z",
        **more,
    }


def variable(name="REGION", value="eu", **more):
    return {
        "created_at": "2026-12-01T09:00:00Z",
        "name": name,
        "updated_at": "2026-12-24T09:00:00Z",
        "value": value,
        **more,
    }


# ── Values ───────────────────────────────────────────────────────────────────


def test_set_reads_standard_input_without_its_last_line_end(ci_env):
    ci_env.repository()
    ci_env.add("PUT", "secrets/TOKEN", json=STORED)

    result = ci_env.on_widget("secret", "set", "token", input=f"{VALUE}\n")

    assert result.exit_code == 0, result.output
    assert ci_env.sent("PUT", "secrets/TOKEN") == {"value": VALUE}
    assert "Set secret TOKEN of acme/widget" in result.stdout
    assert VALUE not in result.output


def test_set_keeps_the_spaces_around_a_piped_value(ci_env):
    ci_env.repository()
    ci_env.add("PUT", "secrets/TOKEN", json=STORED)

    ci_env.on_widget("secret", "set", "TOKEN", input=f"  {VALUE}\t \r\n")

    assert ci_env.sent("PUT", "secrets/TOKEN") == {"value": f"  {VALUE}\t "}


def test_set_is_sent_again_after_a_failure_that_may_pass(ci_env):
    ci_env.monkeypatch.setattr("time.sleep", lambda seconds: None)
    ci_env.repository()
    ci_env.add("PUT", "secrets/TOKEN", status=503, json=error("ServiceUnavailable", "Later."))
    ci_env.add("PUT", "secrets/TOKEN", json=STORED)

    result = ci_env.on_widget("secret", "set", "TOKEN", input=VALUE)

    assert result.exit_code == 0, result.output
    assert len(ci_env.requests("PUT", "secrets/TOKEN")) == 2


def test_set_reads_the_exact_bytes_of_a_file(ci_env):
    ci_env.repository()
    ci_env.add("PUT", "secrets/KEY", json=STORED)
    (ci_env.code.work / "key.pem").write_bytes(b"line 1\nline 2\n")

    result = ci_env.on_widget("secret", "set", "KEY", "--file", "key.pem")

    assert result.exit_code == 0, result.output
    assert ci_env.sent("PUT", "secrets/KEY") == {"value": "line 1\nline 2\n"}


def test_set_asks_with_a_hidden_prompt(ci_env):
    ci_env.interactive()
    ci_env.repository()
    ci_env.add("PUT", "secrets/TOKEN", json=STORED)
    ci_env.monkeypatch.setattr("rvs.secrets.context.can_prompt", lambda: True)
    ci_env.monkeypatch.setattr("rvs.secrets.changes.can_prompt", lambda: True)
    asked = []
    ci_env.monkeypatch.setattr("getpass.getpass", lambda prompt: asked.append(prompt) or VALUE)

    result = ci_env.on_widget("secret", "set", "TOKEN")

    assert result.exit_code == 0, result.output
    assert asked == ["Value for TOKEN (input hidden): "]
    assert ci_env.sent("PUT", "secrets/TOKEN") == {"value": VALUE}


@pytest.mark.parametrize(
    "words",
    [
        ["TOKEN", VALUE],
        ["TOKEN", "-b", VALUE],
        ["TOKEN", f"-b{VALUE}"],
        ["TOKEN", "--body", VALUE],
        ["TOKEN", f"--body={VALUE}"],
        ["TOKEN", f"--{VALUE}"],
        ["TOKEN", f"-{VALUE}"],
        ["TOKEN", "--", f"-{VALUE}"],
    ],
)
def test_a_value_on_the_command_line_is_refused_and_never_shown(ci_env, words):
    result = (
        ci_env.on_widget("secret", "set", *words, root_json=True)
        if "--" not in words
        else (ci_env.invoke("secret", "set", "-R", "acme/widget", *words, root_json=True))
    )

    assert result.exit_code == 2, result.output
    assert error_object(result)["code"] == "ValueOnCommandLine"
    assert VALUE not in result.output
    assert ci_env.code.requests() == []


def test_a_value_in_the_name_is_never_shown(ci_env):
    result = ci_env.on_widget("secret", "set", f"TOKEN={VALUE}")

    assert result.exit_code == 2
    assert VALUE not in result.output


@pytest.mark.parametrize("option", ["--app", "-a"])
def test_gh_flags_of_other_kinds_of_secrets_say_why(ci_env, option):
    result = ci_env.on_widget("secret", "set", "TOKEN", option, "dependabot")

    assert result.exit_code == 2
    assert f"{option} is not supported" in result.stderr


def test_no_store_says_what_rvs_does_not_have(ci_env):
    result = ci_env.on_widget("secret", "set", "TOKEN", "--no-store")

    assert result.exit_code == 2
    assert "rvs has no encrypted form of a value to print" in " ".join(result.stderr.split())


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("GITHUB_TOKEN", "starts with GITHUB_"),
        ("github_x", "starts with GITHUB_"),
        ("ravenstash_job_token", "is the token of the job itself"),
        ("1TOKEN", "is not valid"),
        ("MY-TOKEN", "is not valid"),
        ("A" * 256, "is not valid"),
    ],
)
def test_names_are_checked_before_a_value_is_read(ci_env, name, message):
    result = ci_env.on_widget("secret", "set", name, input=VALUE)

    assert result.exit_code == 2
    assert message in result.stderr


@pytest.mark.parametrize("kind", ["secret", "variable"])
@pytest.mark.parametrize(("value", "code"), [("", "EmptyValue"), ("x" * 49_153, "InputInvalid")])
def test_the_size_of_a_value_is_checked(ci_env, kind, value, code):
    ci_env.repository()

    result = ci_env.on_widget(kind, "set", "TOKEN", input=value, root_json=True)

    assert error_object(result)["code"] == code
    assert "xxx" not in result.output


def test_a_prompt_that_takes_no_long_value_names_the_ways_that_do(ci_env):
    ci_env.interactive()
    ci_env.repository()
    ci_env.monkeypatch.setattr("rvs.secrets.context.can_prompt", lambda: True)
    ci_env.monkeypatch.setattr("rvs.secrets.changes.can_prompt", lambda: True)
    ci_env.monkeypatch.setattr("getpass.getpass", lambda prompt: VALUE * 100)

    result = ci_env.on_widget("secret", "set", "TOKEN")

    assert result.exit_code == 2
    assert "pipe it, or use --file" in " ".join(result.stderr.split())
    # `rvs secrets set` has that option, this command does not.
    assert "--stdin" not in result.stderr
    assert VALUE not in result.output


@pytest.mark.parametrize("line", ["TOKEN=", "TOKEN=''"])
def test_an_empty_secret_in_an_env_file_is_refused(ci_env, line):
    ci_env.repository()

    result = ci_env.on_widget("secret", "set", "-f", "-", input=line, root_json=True)

    assert error_object(result)["code"] == "EmptyValue"


def test_an_env_file_sets_several(ci_env):
    ci_env.repository()
    ci_env.add("PUT", "secrets/ONE", json=STORED)
    ci_env.add("PUT", "secrets/TWO", json=STORED)
    (ci_env.code.work / ".env").write_text("# ours\nONE=1\nexport two='a b'\n", encoding="utf-8")

    result = ci_env.on_widget("secret", "set", "--env-file", ".env")

    assert result.exit_code == 0, result.output
    assert ci_env.sent("PUT", "secrets/ONE") == {"value": "1"}
    assert ci_env.sent("PUT", "secrets/TWO") == {"value": "a b"}


# A 409 with this code stops a variable too: only `VariableExists` leads to a change.
REFUSED = {"status": 409, "json": error("SecretExists", "It is linked.")}


@pytest.mark.parametrize("kind", ["secret", "variable"])
def test_an_env_file_that_stops_half_way_says_what_is_missing(ci_env, kind):
    method = "PUT" if kind == "secret" else "POST"
    paths = [f"secrets/{name}" if kind == "secret" else "variables" for name in ("ONE", "TWO")]
    for root_json in (False, True):
        ci_env.repository()
        ci_env.add(method, paths[0], json=STORED)
        ci_env.add(method, paths[1], **REFUSED)

        result = ci_env.on_widget(
            kind, "set", "-f", "-", input="ONE=1\nTWO=2\nTHREE=3\nFOUR=4\n", root_json=root_json
        )

        assert result.exit_code == 1
        if root_json:
            refused = error_object(result)
            assert refused["message"] == "Could not set TWO: It is linked."
            assert refused["code"] == "SecretExists"
            assert refused["details"] == {
                "name": "TWO",
                "not_tried": ["THREE", "FOUR"],
                "set": ["ONE"],
            }
        else:
            assert f"{kind} ONE of acme/widget" in result.stdout
            assert "Error: Could not set TWO: It is linked." in result.stderr
            assert "Not tried after it: THREE, FOUR" in result.stderr


def test_an_env_file_that_loses_the_connection_says_what_is_missing(ci_env):
    import httpx2

    ci_env.monkeypatch.setattr("time.sleep", lambda seconds: None)
    ci_env.repository()
    ci_env.add("PUT", "secrets/ONE", json=STORED)
    ci_env.code.mock.add_exception(httpx2.ConnectError("no route"), is_reusable=True)

    result = ci_env.on_widget("secret", "set", "-f", "-", input="ONE=1\nTWO=2\nTHREE=3\n")

    assert result.exit_code == 1
    assert "Could not set TWO: Could not reach Ravenstash" in result.stderr
    assert "Not tried after it: THREE" in result.stderr


def test_an_env_file_waits_for_a_rate_limit(ci_env):
    waited = []
    ci_env.monkeypatch.setattr("time.sleep", waited.append)
    ci_env.repository()
    ci_env.add("PUT", "secrets/ONE", json=STORED)
    ci_env.add(
        "PUT",
        "secrets/TWO",
        status=429,
        headers={"Retry-After": "42"},
        json=error("RateLimited", "Too many requests"),
    )
    ci_env.add("PUT", "secrets/TWO", json=STORED)

    result = ci_env.on_widget("secret", "set", "-f", "-", input="ONE=1\nTWO=2\n")

    assert result.exit_code == 0, result.output
    assert waited == [42]
    assert "going on in 42 seconds" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="named pipes and links are POSIX")
def test_an_env_file_may_be_a_link_or_a_pipe(ci_env):
    work = ci_env.code.work
    (work / "shared.env").write_text("ONE=1\n")
    (work / ".env").symlink_to("shared.env")
    os.mkfifo(work / "pipe")
    writer = threading.Thread(target=(work / "pipe").write_text, args=("ONE=1\n",))
    writer.start()
    for name in (".env", "pipe"):
        ci_env.repository()
        ci_env.add("PUT", "secrets/ONE", json=STORED)

        result = ci_env.on_widget("secret", "set", "--env-file", name)

        assert result.exit_code == 0, result.output
        assert ci_env.sent("PUT", "secrets/ONE") == {"value": "1"}
    writer.join()


@pytest.mark.skipif(os.name == "nt", reason="there is no /dev/zero")
def test_an_env_file_that_has_no_end_is_refused(ci_env):
    ci_env.repository()
    (ci_env.code.work / ".env").symlink_to("/dev/zero")

    result = ci_env.on_widget("secret", "set", "--env-file", ".env")

    assert result.exit_code == 2
    assert ".env is not a regular file." in result.stderr


def test_an_env_file_is_read_only_up_to_its_limit(ci_env):
    ci_env.repository()
    path = ci_env.code.work / "large.env"
    with path.open("wb") as handle:
        # It takes no room on the disk.
        handle.truncate(1 << 30)

    result = ci_env.on_widget("secret", "set", "--env-file", "large.env")

    assert result.exit_code == 2
    assert "large.env is larger than 1,048,576 bytes." in result.stderr


@pytest.mark.parametrize("option", ["--file", "--env-file"])
def test_a_file_that_cannot_be_read_is_a_usage_error(ci_env, option):
    ci_env.repository()
    name = ["TOKEN"] if option == "--file" else []

    result = ci_env.on_widget("secret", "set", *name, option, "missing", root_json=True)

    assert result.exit_code == 2
    refused = error_object(result)
    assert refused["code"] == "InputInvalid"
    assert refused["message"] == "Could not read missing (No such file or directory)."


@pytest.mark.parametrize("size", [49_153, 60_000, 200_000])
@pytest.mark.parametrize("source", ["standard input", "--file", "--env-file"])
def test_every_message_names_the_limit_of_ci(ci_env, source, size):
    ci_env.repository()
    (ci_env.code.work / "value").write_text("x" * size)
    (ci_env.code.work / ".env").write_text(f"TOKEN={'x' * size}\n")
    words, text = {
        "standard input": (["TOKEN"], "x" * size),
        "--file": (["TOKEN", "--file", "value"], None),
        "--env-file": (["--env-file", ".env"], None),
    }[source]

    result = ci_env.on_widget("secret", "set", *words, input=text)

    assert result.exit_code == 2
    assert "49,152" in result.stderr
    assert "65,536" not in result.stderr


def test_an_env_file_says_what_is_stored_as_it_is_written(ci_env):
    ci_env.repository()
    for name in ("ADDRESS", "KEY"):
        ci_env.add("PUT", f"secrets/{name}", json=STORED)
    text = f"ADDRESS=db://${{USER_NAME}}:{VALUE}@db\nKEY={VALUE}\\nend\n"

    result = ci_env.on_widget("secret", "set", "-f", "-", input=text)

    assert result.exit_code == 0, result.output
    assert ci_env.sent("PUT", "secrets/ADDRESS") == {"value": f"db://${{USER_NAME}}:{VALUE}@db"}
    assert "${...} is stored as it is written, in ADDRESS." in result.stderr
    assert "Some values contain a literal \\n." in result.stderr
    assert VALUE not in result.output


def test_an_env_file_is_refused_whole(ci_env):
    ci_env.repository()
    text = f"ONE={VALUE}\nGITHUB_X={VALUE}\n"

    result = ci_env.on_widget("secret", "set", "-f", "-", input=text)

    assert result.exit_code == 2
    assert "The name on line 2 starts with GITHUB_" in result.stderr
    assert VALUE not in result.output


def test_a_refused_write_shows_no_value(ci_env):
    ci_env.repository()
    ci_env.add("PUT", "secrets/TOKEN", status=403, json=error("Forbidden", "You may not."))

    result = ci_env.on_widget("secret", "set", "TOKEN", input=VALUE, root_json=True)

    assert result.exit_code == 1
    assert VALUE not in result.output


# ── Environments ─────────────────────────────────────────────────────────────


def _environment(ci_env, **overrides):
    ci_env.repository()
    ci_env.add(
        "GET",
        "environments",
        params={"limit": 2, "name": "Production"},
        json=page([environment(**overrides)]),
    )


def test_set_in_an_environment(ci_env):
    _environment(ci_env)
    path = f"environments/{ENVIRONMENT_REF}/secrets/TOKEN"
    ci_env.add("PUT", path, json=STORED)

    result = ci_env.on_widget("secret", "set", "TOKEN", "--env", "Production", input=VALUE)

    assert result.exit_code == 0, result.output
    assert ci_env.sent("PUT", path) == {"value": VALUE}
    assert "environment production of acme/widget" in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        ["secret", "set", "TOKEN"],
        ["secret", "delete", "TOKEN", "--yes"],
        ["variable", "set", "REGION", "--body", "eu"],
        ["variable", "delete", "REGION", "--yes"],
    ],
)
def test_an_environment_with_rules_changes_only_in_the_browser(ci_env, args):
    _environment(ci_env, protection_rules=[REVIEWERS])

    result = ci_env.on_widget(*args, "-e", "Production", root_json=True)

    assert result.exit_code == 1
    refused = error_object(result)
    assert refused["code"] == "BrowserRequired"
    assert refused["details"]["settings_url"] == SETTINGS_URL


def test_rules_that_were_added_in_between_name_the_page(ci_env):
    _environment(ci_env)
    details = {"reason": "environment_has_rules", "settings_url": SETTINGS_URL}
    ci_env.add(
        "PUT",
        f"environments/{ENVIRONMENT_REF}/secrets/TOKEN",
        status=403,
        json=error("Forbidden", "Only in the browser.", details),
    )

    result = ci_env.on_widget("secret", "set", "TOKEN", "-e", "Production", input=VALUE)

    assert result.exit_code == 1
    assert f"Open {SETTINGS_URL}" in result.stderr


def test_an_unknown_environment(ci_env):
    ci_env.repository()
    ci_env.add("GET", "environments", any_params=True, json=page([]))

    result = ci_env.on_widget("secret", "list", "--env", "prod")

    assert result.exit_code == 1
    assert "No environment prod in acme/widget." in result.stderr


# ── Accounts ─────────────────────────────────────────────────────────────────


@pytest.fixture
def org(ci_env):
    ci_env.monkeypatch.setattr(
        "rvs.account.commands.resolve_account",
        lambda selector, profile=None: {"ref": ORG_REF},
    )
    return ci_env


def test_a_new_account_secret_is_private(org):
    org.add(
        "GET", "/v0/ci/secrets/TOKEN", params=ACCOUNT, status=404, json=error("NotFound", "No.")
    )
    org.add("PUT", "/v0/ci/secrets/TOKEN", params=ACCOUNT, json=STORED)

    result = org.invoke("secret", "set", "TOKEN", "--org", "acme", input=VALUE)

    assert result.exit_code == 0, result.output
    assert org.sent("PUT", "/v0/ci/secrets/TOKEN") == {"value": VALUE, "visibility": "private"}


def test_a_new_value_says_nothing_about_who_gets_the_secret(org):
    path = "/v0/ci/secrets/TOKEN"
    org.add("GET", path, params=ACCOUNT, json=secret(visibility="selected"))
    org.add("PUT", path, params=ACCOUNT, json=STORED)

    result = org.invoke("secret", "set", "TOKEN", "-o", "acme", input=VALUE)

    assert result.exit_code == 0, result.output
    # CI keeps the choice, also one that somebody makes at this moment.
    assert org.sent("PUT", path) == {"value": VALUE}


def test_a_secret_that_cannot_be_looked_up_is_not_taken_for_a_new_one(org):
    path = "/v0/ci/secrets/TOKEN"
    org.add("GET", path, params=ACCOUNT, status=403, json=error("Forbidden", "You may not."))

    result = org.invoke("secret", "set", "TOKEN", "-o", "acme", input=VALUE)

    assert result.exit_code == 1
    assert org.requests("PUT", path) == []


def test_selected_repositories_are_looked_up_in_the_account(org):
    org.code.resolve("acme/widget", params=ACCOUNT, repository=git_repository())
    org.add("PUT", "/v0/ci/secrets/TOKEN", params=ACCOUNT, json=STORED)

    result = org.invoke(
        "secret", "set", "TOKEN", "-o", "acme", "--repos", "acme/widget", input=VALUE
    )

    assert result.exit_code == 0, result.output
    assert org.sent("PUT", "/v0/ci/secrets/TOKEN")["selected_repository_refs"] == [REPO_REF]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["-v", "all"], "need --org"),
        (["-o", "acme", "-v", "some"], "for --visibility"),
        (["-o", "acme", "-v", "selected"], "pass --repos or --no-repos-selected"),
        (["-o", "acme", "-v", "all", "--no-repos-selected"], "cannot be combined"),
        (["-o", "acme", "-e", "production"], "Pass either --env or --org"),
        (["-o", "acme", "-R", "acme/widget"], "Pass either --repo or --org"),
        (["-o", "acme", "--account", "other"], "Pass either --account or --org"),
        (["-o", "acme", "--repos", ""], "pass --no-repos-selected"),
        (["-o", "acme", "--repos", " , "], "pass --no-repos-selected"),
        (["-o", "acme", "--repos", "", "-v", "private"], "The value of --repos is empty."),
        (["--repos", ""], "need --org"),
    ],
)
def test_who_gets_it_is_checked(org, args, message):
    if "need" in message:
        org.repository()
        args = [*args, "-R", "acme/widget"]

    result = org.invoke("secret", "set", "TOKEN", *args, input=VALUE)

    assert result.exit_code == 2, result.output
    assert message in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["secret", "list"],
        ["secret", "set", "TOKEN"],
        ["secret", "delete", "TOKEN", "--yes"],
        ["variable", "list"],
        ["variable", "get", "REGION"],
        ["variable", "set", "REGION", "--body", "eu"],
        ["variable", "delete", "REGION", "--yes"],
    ],
)
def test_a_blank_organization_is_not_another_account(ci_env, args):
    # As `--org "$ORG"` with an unset variable passes it.
    ci_env.code.write_profile(active_account_ref="or_another234")

    result = ci_env.invoke(*args, "--org", "", input=VALUE)

    assert result.exit_code == 2, result.output
    assert "The value of --org is empty." in result.stderr
    assert ci_env.code.requests() == []


@pytest.mark.parametrize("option", ["repo", "account", "profile"])
@pytest.mark.parametrize(
    "args",
    [
        ["secret", "set", "TOKEN"],
        ["secret", "delete", "TOKEN", "--yes"],
        ["variable", "set", "REGION"],
        ["variable", "delete", "REGION", "--yes"],
        ["cache", "delete", "--all"],
        ["enable", "--yes"],
        ["disable", "--yes"],
        ["run", "cancel", "4711"],
        ["run", "delete", "4711", "--yes"],
        ["run", "rerun", "4711"],
        ["workflow", "disable", "ci.yml"],
        ["workflow", "enable", "ci.yml"],
        ["workflow", "run", "ci.yml"],
    ],
)
def test_a_command_that_changes_something_takes_no_blank_option(ci_env, args, option):
    ci_env.checkout()

    result = ci_env.invoke(*args, f"--{option}", " ", input=VALUE)

    assert result.exit_code == 2, result.output
    assert f"The value of --{option} is empty." in result.stderr
    assert ci_env.code.requests() == []


def test_a_command_that_reads_takes_a_blank_repo_as_not_given(ci_env):
    ci_env.checkout({"origin": f"{INTERNAL_HOST}/acme/widget.git"})
    ci_env.code.resolve("acme/widget", params={"realm": "internal"})
    ci_env.add("GET", "secrets", any_params=True, json=page([secret()]))

    result = ci_env.invoke("secret", "list", "-R", "")

    assert result.exit_code == 0, result.output


# ── Lists and deletes ────────────────────────────────────────────────────────


def test_list_secrets_of_an_account(org):
    org.add(
        "GET",
        "/v0/ci/secrets",
        any_params=True,
        json=page([secret(visibility="all"), secret("B", last_used_at="2026-12-24T08:00:00Z")]),
    )

    result = org.invoke("secret", "ls", "--org", "acme")

    assert table_rows(result.stdout) == [
        ["TOKEN", "2026-12-24T09:00:00Z", "ALL", "never"],
        ["B", "2026-12-24T09:00:00Z", "", "2026-12-24T08:00:00Z"],
    ]


def test_list_secrets_json(ci_env):
    ci_env.repository()
    ci_env.add("GET", "secrets", any_params=True, json=page([secret()]))

    result = ci_env.on_widget("secret", "list", root_json=True)

    assert validate_output(result.stdout, "ci-secret", array=True)[0]["name"] == "TOKEN"


@pytest.mark.parametrize(
    ("kind", "item"), [("secret", secret), ("variable", variable)], ids=["secret", "variable"]
)
@pytest.mark.parametrize("words", [["-R", "acme/widget"], ["--org", "acme"], ["-e", "Production"]])
def test_a_list_has_every_page(org, kind, item, words):
    if "-e" in words:
        _environment(org)
        path, words = f"environments/{ENVIRONMENT_REF}/{kind}s", [*words, "-R", "acme/widget"]
    elif "-R" in words:
        org.repository()
        path = f"{kind}s"
    else:
        path = f"/v0/ci/{kind}s"
    account = ACCOUNT if "--org" in words else {}
    names = [f"NAME_{number}" for number in range(75)]
    cursor = {}
    for start in range(0, 75, 25):
        following = f"after-{start}" if start < 50 else None
        items = [item(name) for name in names[start : start + 25]]
        org.add(
            "GET",
            path,
            params={**account, "limit": 100, **cursor},
            json=page(items, following),
        )
        cursor = {"cursor": following}

    result = org.invoke(kind, "list", *words)

    assert result.exit_code == 0, result.output
    assert [row[0] for row in table_rows(result.stdout)] == names


@pytest.mark.parametrize("kind", ["secret", "variable"])
def test_delete_of_an_account_names_the_account(org, kind):
    org.add("DELETE", f"/v0/ci/{kind}s/NAME", params=ACCOUNT, status=204)

    result = org.invoke(kind, "delete", "NAME", "--org", "acme", "--yes")

    assert result.exit_code == 0, result.output
    assert f"Deleted {kind} NAME of account acme" in result.stdout


def test_delete_a_secret_needs_a_confirmation(ci_env):
    ci_env.repository()

    result = ci_env.on_widget("secret", "delete", "TOKEN", root_json=True)

    assert error_object(result)["code"] == "ConfirmationRequired"


def test_delete_a_secret(ci_env):
    ci_env.interactive()
    ci_env.repository()
    ci_env.add("DELETE", "secrets/TOKEN", status=204)

    result = ci_env.on_widget("secret", "remove", "TOKEN", input="y\n")

    assert result.exit_code == 0, result.output
    assert "Deleted secret TOKEN of acme/widget" in result.stdout


def test_delete_what_is_not_there(ci_env):
    ci_env.repository()
    ci_env.add("DELETE", "variables/REGION", status=404, json=error("NotFound", "No."))

    result = ci_env.on_widget("variable", "delete", "region", "--yes")

    assert result.exit_code == 1
    assert "No variable REGION in acme/widget, or you may not see it." in result.stderr


# ── Variables ────────────────────────────────────────────────────────────────


def test_variable_get_prints_the_value(ci_env):
    ci_env.repository()
    ci_env.add("GET", "variables/REGION", json=variable(value="[eu]\twest\r\n\x1b[2J"))

    result = ci_env.on_widget("variable", "get", "region")

    assert result.stdout_bytes == b"[eu]\twest\r\n\x1b[2J\n"


def test_variable_get_of_an_account(org):
    org.add("GET", "/v0/ci/variables/REGION", params=ACCOUNT, json=variable())

    result = org.invoke("variable", "get", "REGION", "--org", "acme")

    assert result.stdout == "eu\n", result.output


def test_variable_list_cuts_nothing_for_a_script(ci_env, monkeypatch):
    monkeypatch.setattr(output.console, "width", 80)
    ci_env.repository()
    items = [variable(), variable("DEPLOYMENT_" * 7, value="a\tb\n" + "c" * 300)]
    ci_env.add("GET", "variables", any_params=True, json=page(items))

    result = ci_env.on_widget("variable", "list")

    assert table_rows(result.stdout) == [
        ["REGION", "eu", "2026-12-24T09:00:00Z"],
        ["DEPLOYMENT_" * 7, "a b " + "c" * 300, "2026-12-24T09:00:00Z"],
    ]


def test_variable_list_in_a_terminal_folds_long_names_and_cuts_long_values(
    ci_env, monkeypatch, terminal
):
    monkeypatch.setattr(type(output.console), "is_terminal", property(lambda _: True))
    monkeypatch.setattr(output.console, "width", 80)
    name = "PRODUCTION_DATABASE_CONNECTION_STRING_FOR_THE_REPORTS"
    ci_env.repository()
    ci_env.add("GET", "variables", any_params=True, json=page([variable(name, value="c" * 3000)]))

    rows = ci_env.on_widget("variable", "list").stdout.splitlines()

    cells = [[cell.strip() for cell in row.split("│")] for row in rows if "│" in row]
    # The header has another border, but not in every terminal of Windows.
    cells = [row for row in cells if row[1] != "NAME"]
    assert "".join(row[1] for row in cells) == name
    assert "".join(row[2] for row in cells) == "c" * 200 + "…"


def test_variable_list_json(ci_env):
    ci_env.repository()
    ci_env.add("GET", "variables", any_params=True, json=page([variable()]))

    result = ci_env.on_widget("variable", "list", root_json=True)

    assert validate_output(result.stdout, "ci-variable", array=True)[0]["value"] == "eu"


def test_variable_set_creates_or_updates(ci_env):
    ci_env.repository()
    ci_env.add("POST", "variables", status=201, json=variable())
    result = ci_env.on_widget("variable", "set", "REGION", "--body", "eu")
    assert "Created variable REGION" in result.stdout
    assert ci_env.sent("POST", "variables") == {"name": "REGION", "value": "eu"}

    ci_env.repository()
    ci_env.add("POST", "variables", status=409, json=error("VariableExists", "It exists."))
    ci_env.add("PATCH", "variables/REGION", json=variable(value="us"))
    result = ci_env.on_widget("variable", "set", "REGION", input="us\n")
    assert "Updated variable REGION" in result.stdout
    assert ci_env.sent("PATCH", "variables/REGION") == {"value": "us"}


def test_variable_set_waits_when_ci_takes_no_more_writes(ci_env):
    waited = []
    ci_env.monkeypatch.setattr("time.sleep", waited.append)
    ci_env.repository()
    busy = {"status": 429, "headers": {"Retry-After": "1"}, "json": error("TooManyRequests", "No.")}
    ci_env.add("POST", "variables", **busy)
    ci_env.add("POST", "variables", status=409, json=error("VariableExists", "It exists."))
    ci_env.add("PATCH", "variables/REGION", **busy)
    ci_env.add("PATCH", "variables/REGION", json=variable())

    result = ci_env.on_widget("variable", "set", "--env-file", "-", input="REGION=eu\n")

    assert result.exit_code == 0, result.output
    assert waited == [1, 1]


@pytest.mark.parametrize(
    "words", [["REGION", "--body", ""], ["REGION", "--file", "empty"], ["--env-file", ".env"]]
)
def test_a_variable_may_be_empty_on_purpose(ci_env, words):
    ci_env.repository()
    (ci_env.code.work / "empty").write_text("")
    (ci_env.code.work / ".env").write_text("REGION=\n")
    ci_env.add("POST", "variables", status=201, json=variable(value=""))

    result = ci_env.on_widget("variable", "set", *words)

    assert result.exit_code == 0, result.output
    assert ci_env.sent("POST", "variables") == {"name": "REGION", "value": ""}


def test_an_account_variable_keeps_who_gets_it(org):
    path = "/v0/ci/variables"
    org.add("POST", path, params=ACCOUNT, status=409, json=error("VariableExists", "It exists."))
    org.add("PATCH", f"{path}/REGION", params=ACCOUNT, json=variable())

    result = org.invoke("variable", "set", "REGION", "-b", "eu", "--org", "acme")

    assert result.exit_code == 0, result.output
    assert org.sent("POST", path) == {"name": "REGION", "value": "eu", "visibility": "private"}
    assert org.sent("PATCH", f"{path}/REGION") == {"value": "eu"}


@pytest.mark.parametrize(
    ("words", "sent"),
    [
        (["--visibility", "all"], {"visibility": "all"}),
        (
            ["--repos", "acme/widget"],
            {"selected_repository_refs": [REPO_REF], "visibility": "selected"},
        ),
        (["--no-repos-selected"], {"selected_repository_refs": [], "visibility": "selected"}),
    ],
)
def test_who_gets_an_account_variable(org, words, sent):
    path = "/v0/ci/variables"
    if "--repos" in words:
        org.code.resolve("acme/widget", params=ACCOUNT, repository=git_repository())
    org.add("POST", path, params=ACCOUNT, status=409, json=error("VariableExists", "It exists."))
    org.add("PATCH", f"{path}/REGION", params=ACCOUNT, json=variable())

    result = org.invoke("variable", "set", "REGION", "-b", "eu", "--org", "acme", *words)

    assert result.exit_code == 0, result.output
    assert org.sent("POST", path) == {"name": "REGION", "value": "eu", **sent}
    assert org.sent("PATCH", f"{path}/REGION") == {"value": "eu", **sent}


def test_variable_set_asks_for_the_value_in_a_terminal(ci_env):
    ci_env.interactive()
    ci_env.repository()
    ci_env.add("POST", "variables", status=201, json=variable())

    result = ci_env.on_widget("variable", "set", "REGION", input="eu\n")

    assert result.exit_code == 0, result.output
    assert "Value for REGION" in result.stderr
    assert ci_env.sent("POST", "variables") == {"name": "REGION", "value": "eu"}


def test_variable_set_refuses_an_argument_that_is_no_text(ci_env):
    ci_env.repository()

    # The byte 0xff of a command line, as Python passes it on.
    result = ci_env.on_widget("variable", "set", "REGION", "--body", "eu\udcff", root_json=True)

    assert result.exit_code == 2
    assert error_object(result)["message"] == "An argument is not valid UTF-8 text."


def test_variable_set_takes_one_source(ci_env):
    result = ci_env.on_widget("variable", "set", "REGION", "-b", "eu", "--file", "x")

    assert result.exit_code == 2
    assert "Pass only one of --body and --file." in result.stderr


def test_json_error_details_hold_no_value(ci_env):
    ci_env.repository()
    text = f"ONE={VALUE}\nnot a line {VALUE}\n"

    result = ci_env.on_widget("secret", "set", "-f", "-", input=text, root_json=True)

    refused = error_object(result)
    assert refused["details"] == {"line": 2, "reason": "syntax"}
    assert VALUE not in json.dumps(refused)
