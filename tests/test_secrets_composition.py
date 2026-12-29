"""`rvs secrets` templates and includes against a fake API.

Covers the reference grammar (with the shared vectors), `set --template`,
`--no-expand` and `--no-includes`, `import --references template`, composed
listings and details, the include commands, and the copy of their refusals.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING

import httpx2 as httpx
import pytest
from rvs import client as client_mod
from rvs import subprocesses
from rvs.cli import app
from rvs.secrets import commands, importers, templates
from rvs.secrets.errors import ErrorContext, SecretsError, describe_api_error
from secrets_fakes import (
    DEV_REF,
    PERSONAL_PAT,
    PROD_REF,
    PROJECT_REF,
    STAGING_REF,
    api_error,
    resolved,
    stderr_json,
    stdout_json,
)
from typer.testing import CliRunner


if TYPE_CHECKING:
    from secrets_fakes import FakeSecretsApi


runner = CliRunner()
SELECT = ["--project", PROJECT_REF, "--env", "dev"]
PLANTED = "planted-template-0193d0e2"
FIXTURES = Path(__file__).parent / "fixtures"
VECTORS = json.loads((FIXTURES / "reference-grammar.json").read_text(encoding="utf-8"))
CHANGE_SETS = "/v0/secrets/change-sets"
RESOLVE = "/v0/secrets/projects/resolve"
META = "/v0/secrets/meta"
NOT_ENABLED = "Templates and includes are not enabled on this server yet."


@pytest.fixture
def token(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    monkeypatch.setattr(client_mod.time, "sleep", lambda _seconds: None)
    return fake_api


def invoke(*arguments: str, json_output: bool = False, input: str | bytes | None = None):
    root = ["--json"] if json_output else []
    return runner.invoke(app, [*root, "secrets", *arguments], input=input)


def paths(fake: FakeSecretsApi) -> list[str]:
    return [r.url.path for r in fake.secrets_requests()]


def bodies(fake: FakeSecretsApi, path: str) -> list[dict]:
    return [json.loads(r.content) for r in fake.secrets_requests() if r.url.path == path]


BOX_CHARACTERS = frozenset("┃│┏┓┗┛┡┩└┘━─┳╇┻┴╋┼")


def one_line(text: str) -> str:
    """The words of *text* on one line, without the box characters of tables."""
    return " ".join(word for word in text.split() if not set(word) <= BOX_CHARACTERS)


def preview(*items: dict) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "change_set": None,
            "dry_run": True,
            "replayed": False,
            "revision": 7,
            "items": list(items),
        },
    )


def secret(**overrides: object) -> dict:
    described = {
        "id": "0193d0e2-7b6a-7c3e-9f00-000000000001",
        "key": "DB_URL",
        "path": "/",
        "kind": "literal",
        "version": 4,
        "comment": None,
        "created_at": "2026-12-01T10:00:00Z",
        "updated_at": "2026-12-10T09:30:00Z",
        "updated_by": {"type": "user", "ref": "us_23456789", "label": "alice"},
        "version_count": 4,
    }
    return described | overrides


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
        "state": "active",
        **extra,
    }


def include_row(
    environment_ref: str, source_path: str, position: int, path: str = "/", **extra: object
) -> dict:
    return {
        "path": path,
        "position": position,
        "source": {"environment_ref": environment_ref, "path": source_path},
        "crosses_protection": False,
        "keys_hidden": False,
        **extra,
    }


# ── the reference grammar ─────────────────────────────────────────────────────


@pytest.mark.parametrize("vector", VECTORS["vectors"], ids=[v["name"] for v in VECTORS["vectors"]])
def test_the_shared_grammar_vectors(vector: dict) -> None:
    if vector["valid"]:
        found = templates.parse(vector["text"])
        assert [
            {"environment": item.environment, "path": item.path, "key": item.key} for item in found
        ] == vector["references"]
        templates.check("KEY", vector["text"])
        return
    with pytest.raises(templates.TemplateSyntaxError) as raised:
        templates.parse(vector["text"])
    assert raised.value.reason == vector["reason"]
    with pytest.raises(SecretsError) as refused:
        templates.check("KEY", vector["text"])
    assert refused.value.details["reason"] == vector["reason"]


def test_the_limits_match_the_vectors() -> None:
    assert templates.MAX_SEGMENTS == VECTORS["max_segments"]
    assert templates.MAX_REFERENCES == VECTORS["max_references"]
    assert set(templates.REASONS) == {
        vector["reason"] for vector in VECTORS["vectors"] if not vector["valid"]
    }


@pytest.mark.parametrize(
    ("text", "position"),
    [
        ("${A} ${ B}", 6),
        ("prefix ${DB_HOST", 8),
        ("é€${}", 3),
        ("${A} ${B} ${C:-x}", 11),
    ],
)
def test_the_position_is_the_character_of_the_invalid_reference(text: str, position: int) -> None:
    with pytest.raises(templates.TemplateSyntaxError) as raised:
        templates.parse(text)

    assert raised.value.position == position


def test_a_hundred_references_pass_and_one_more_does_not() -> None:
    assert len(templates.parse("${A}" * 100)) == 100
    with pytest.raises(SecretsError) as raised:
        templates.check("DB_URL", "${A}" * 101)

    assert raised.value.code == "LimitExceeded"
    assert str(raised.value) == (
        "DB_URL holds more than 100 references, the limit for one template."
    )


def test_a_syntax_error_names_the_key_and_position_never_the_text() -> None:
    with pytest.raises(SecretsError) as raised:
        templates.check("DB_URL", f"postgres://{PLANTED}@${{ DB_HOST}}")

    message = str(raised.value)
    assert message == (
        "DB_URL is not a valid template (whitespace inside the braces, at character 38). Fix "
        "the reference, or store the value as a literal."
    )
    assert PLANTED not in message
    assert raised.value.code == "ReferenceSyntaxInvalid"
    assert raised.value.exit_code == 1
    assert raised.value.details == {"reason": "whitespace", "position": 38}


# ── set --template ────────────────────────────────────────────────────────────


def test_set_template_checks_the_grammar_and_sends_the_kind(token: FakeSecretsApi) -> None:
    text = "postgres://app@${DB_HOST}:${staging.api.DB_PORT}/app"

    result = invoke("set", "DB_URL", "--template", "--stdin", *SELECT, input=text)

    assert result.exit_code == 0, result.output
    assert paths(token) == [META, CHANGE_SETS]
    [body] = bodies(token, CHANGE_SETS)
    assert body["items"] == [
        {"op": "secret.set", "path": "/", "key": "DB_URL", "value": text, "kind": "template"}
    ]
    assert f"Created DB_URL in {PROJECT_REF} / dev : / (version 1, template)." in result.stdout


def test_an_invalid_template_is_refused_before_it_is_sent(token: FakeSecretsApi) -> None:
    result = invoke("set", "DB_URL", "--template", "--stdin", *SELECT, input=f"{PLANTED}${{A:-b}}")

    assert result.exit_code == 1
    assert one_line(result.stderr).endswith(
        "DB_URL is not a valid template (a character a reference cannot hold, such as a "
        "default or a function, at character 26). Fix the reference, or store the value as "
        "a literal."
    )
    assert CHANGE_SETS not in paths(token)
    assert PLANTED not in result.output


def test_template_with_keep_value_exits_2_before_any_request(token: FakeSecretsApi) -> None:
    result = invoke(
        "set", "DB_URL", "--template", "--keep-value", "--comment", "c", *SELECT, json_output=True
    )

    assert result.exit_code == 2
    assert stderr_json(result)["code"] == "UsageInvalid"
    assert token.requests == []


@pytest.mark.parametrize("flag", [False, None])
def test_templates_need_composition_on_the_server(token: FakeSecretsApi, flag: bool | None) -> None:
    token.composition_enabled = flag

    result = invoke(
        "set", "DB_URL", "--template", "--stdin", *SELECT, input="${A}", json_output=True
    )

    assert result.exit_code == 1
    error = stderr_json(result)
    assert (error["code"], error["message"]) == ("CompositionNotEnabled", NOT_ENABLED)
    # The server's features are read before anything else.
    assert paths(token) == [META]


def test_a_new_literal_value_says_the_template_became_a_literal(token: FakeSecretsApi) -> None:
    token.composition_enabled = False
    token.store("DB_URL", "${DB_HOST}")
    token.kinds[("/", "db_url")] = "template"

    result = invoke("set", "DB_URL", "--stdin", *SELECT, input="postgres://db/app")

    assert result.exit_code == 0, result.output
    assert paths(token) == [CHANGE_SETS]
    assert "kind" not in bodies(token, CHANGE_SETS)[0]["items"][0]
    assert one_line(result.stderr) == (
        "-> DB_URL was a template; this version is a literal. Pass --template to keep it a "
        "template."
    )


def test_the_literal_notice_reaches_json_output(token: FakeSecretsApi) -> None:
    token.store("DB_URL", "${DB_HOST}")
    token.kinds[("/", "db_url")] = "template"

    result = invoke("set", "DB_URL", "--stdin", *SELECT, input="plain", json_output=True)

    assert result.exit_code == 0, result.output
    [item] = stdout_json(result)["items"]
    assert (item["before_kind"], item["after_kind"]) == ("template", "literal")
    assert "Pass --template to keep it a template." in result.stderr


def test_a_template_kept_as_a_template_needs_no_notice(token: FakeSecretsApi) -> None:
    token.store("DB_URL", "${DB_HOST}")
    token.kinds[("/", "db_url")] = "template"

    result = invoke("set", "DB_URL", "--template", "--stdin", *SELECT, input="${DB_PORT}")

    assert result.exit_code == 0, result.output
    assert "literal" not in result.stderr


def test_a_refused_template_names_its_missing_target_by_slug(token: FakeSecretsApi) -> None:
    token.replies += [
        api_error(
            422,
            "ReferenceTargetMissing",
            ordinals=[0],
            targets=[{"environment_ref": STAGING_REF, "path": "/api", "key": "DB_HOST"}],
        ),
    ]

    result = invoke("set", "DB_URL", "--template", "--stdin", *SELECT, input="${PLANTED}")

    assert result.exit_code == 1
    assert one_line(result.stderr).endswith(
        "DB_URL references staging:/api DB_HOST, which does not exist."
    )


# ── --no-expand and --no-includes ─────────────────────────────────────────────


def _run_without_a_child(monkeypatch) -> None:
    monkeypatch.setattr(commands, "_start", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(subprocesses, "exit_like", lambda _status: None)


READS = {
    "get": ["get", "A", "--plain"],
    "export": ["export", "-o", "out.env", "--yes"],
    "run": ["run", "--", "program"],
}


@pytest.mark.parametrize("command", sorted(READS))
def test_reads_expand_and_include_by_default(
    monkeypatch, token: FakeSecretsApi, command: str
) -> None:
    _run_without_a_child(monkeypatch)
    token.entries = [("A", "1", "/")]
    words = READS[command]
    split = words.index("--") if "--" in words else len(words)

    result = invoke(*words[:split], *SELECT, *words[split:])

    assert result.exit_code == 0, result.output
    [body] = bodies(token, "/v0/secrets/bundle")
    assert (body["includes"], body["expand"]) == (True, True)


@pytest.mark.parametrize("command", sorted(READS))
@pytest.mark.parametrize(
    ("flags", "includes", "expand"),
    [
        (["--no-expand"], True, False),
        (["--no-includes"], False, True),
        (["--no-expand", "--no-includes"], False, False),
    ],
)
def test_reads_send_the_flags(
    monkeypatch,
    token: FakeSecretsApi,
    command: str,
    flags: list[str],
    includes: bool,
    expand: bool,
) -> None:
    _run_without_a_child(monkeypatch)
    token.entries = [("A", "1", "/")]
    words = READS[command]
    split = words.index("--") if "--" in words else len(words)

    result = invoke(*words[:split], *flags, *SELECT, *words[split:])

    assert result.exit_code == 0, result.output
    [body] = bodies(token, "/v0/secrets/bundle")
    assert (body["includes"], body["expand"]) == (includes, expand)


def test_no_expand_needs_plain(token: FakeSecretsApi) -> None:
    result = invoke("get", "A", "--no-expand", *SELECT, json_output=True)

    assert result.exit_code == 2
    assert stderr_json(result)["code"] == "UsageInvalid"
    assert token.requests == []


@pytest.mark.parametrize("no_expand", [[], ["--no-expand"]])
def test_an_earlier_version_is_printed_as_stored(token: FakeSecretsApi, no_expand) -> None:
    token.versions = {2: "${A}"}

    result = invoke("get", "A", "--plain", "--version", "2", *no_expand, *SELECT)

    assert result.exit_code == 0, result.output
    assert result.stdout == "${A}"
    # The service expands only the current version; an earlier one is sent as stored.
    assert "expand" not in bodies(token, "/v0/secrets/versions/value")[0]


def test_list_and_masked_get_send_no_includes(token: FakeSecretsApi) -> None:
    token.secret = secret()

    assert invoke("list", "--no-includes", *SELECT).exit_code == 0
    assert invoke("get", "DB_URL", "--no-includes", *SELECT).exit_code == 0
    assert invoke("list", *SELECT).exit_code == 0

    first, second = bodies(token, "/v0/secrets/listing")
    assert first["includes"] is False
    assert "includes" not in second
    assert bodies(token, "/v0/secrets/describe")[0]["includes"] is False


def test_a_read_refusal_names_the_environments_by_slug(token: FakeSecretsApi) -> None:
    token.replies.append(api_error(403, "ReferenceNotReadable", environment_refs=[STAGING_REF]))

    result = invoke("export", *SELECT)

    assert result.exit_code == 1
    assert one_line(result.stderr).endswith(
        "This selection reads from environments you cannot read: staging."
    )


def test_a_crossing_link_at_read_time_says_to_remove_it(token: FakeSecretsApi) -> None:
    token.replies.append(
        api_error(
            409,
            "IncludeCrossesProtection",
            links=[
                {
                    "kind": "include",
                    "environment_ref": DEV_REF,
                    "path": "/",
                    "source_environment_ref": PROD_REF,
                    "source_path": "/shared",
                }
            ],
        )
    )

    result = invoke("get", "A", "--plain", *SELECT)

    assert result.exit_code == 1
    assert one_line(result.stderr).endswith(
        "References and includes never connect protected and unprotected environments "
        "(dev, prod). Remove the link to read this selection."
    )


def test_an_expansion_over_budget_suggests_no_expand(token: FakeSecretsApi) -> None:
    token.replies.append(
        api_error(409, "ReferenceExpansionTooLarge", limit="reference_resolutions")
    )

    result = invoke("run", *SELECT, "--", "program")

    assert result.exit_code == 1
    assert one_line(result.stderr).endswith(
        "Expanding this selection exceeds the 1,000-reference limit. Narrow --path, or use "
        "--no-expand."
    )


# ── list and get ──────────────────────────────────────────────────────────────


@pytest.fixture
def composed(token: FakeSecretsApi) -> FakeSecretsApi:
    token.listed_secrets = [
        secret_row("DB_URL", kind="template", overrides=True),
        secret_row(
            "LOG_LEVEL",
            origin="include",
            source={"environment_ref": STAGING_REF, "path": "/shared"},
        ),
        secret_row("API_KEY"),
    ]
    token.listed_includes = [include_row(STAGING_REF, "/shared", 1)]
    return token


def test_list_marks_kinds_and_origins(composed: FakeSecretsApi) -> None:
    result = invoke("list", *SELECT)

    assert result.exit_code == 0, result.output
    text = one_line(result.stdout)
    assert "KIND" in text
    assert "template" in text
    assert "included from staging:/shared" in text
    assert "overrides staging:/shared" in text


def test_list_without_templates_has_no_kind_column(token: FakeSecretsApi) -> None:
    token.listed_secrets = [secret_row("API_KEY")]

    result = invoke("list", *SELECT)

    assert result.exit_code == 0, result.output
    assert "KIND" not in result.stdout
    assert RESOLVE not in paths(token)


def test_an_override_among_several_includes_is_not_attributed(composed: FakeSecretsApi) -> None:
    composed.listed_includes.append(include_row(DEV_REF, "/common", 2))

    result = invoke("list", *SELECT)

    assert result.exit_code == 0, result.output
    assert "overrides an include" in one_line(result.stdout)


BLOCKED_NOTE = (
    "Reading a secret marked 'blocked' fails while a reference or an include connects a "
    "protected and an unprotected environment: change the template, or remove the include."
)


def test_list_marks_secrets_whose_reads_fail_across_the_protected_boundary(
    token: FakeSecretsApi,
) -> None:
    token.listed_secrets = [
        secret_row("DB_URL", kind="template", references_cross_protection=True),
        secret_row("LOCAL_URL", kind="template", references_cross_protection=False),
        secret_row(
            "PROD_URL",
            kind="template",
            origin="include",
            source={"environment_ref": PROD_REF, "path": "/shared"},
            references_cross_protection=True,
        ),
        secret_row("API_KEY"),
    ]
    token.listed_includes = [include_row(PROD_REF, "/shared", 1, crosses_protection=True)]

    result = invoke("list", *SELECT)

    assert result.exit_code == 0, result.output
    rows = {
        one_line(line).split()[0]: one_line(line)
        for line in result.stdout.splitlines()
        if one_line(line).split()[:1] in (["DB_URL"], ["LOCAL_URL"], ["PROD_URL"], ["API_KEY"])
    }
    assert "blocked: a reference crosses the protected boundary" in rows["DB_URL"]
    # The include is refused first, so the row names it rather than the references.
    assert "blocked: its include crosses the protected boundary" in rows["PROD_URL"]
    assert "a reference crosses" not in rows["PROD_URL"]
    assert "blocked" not in rows["LOCAL_URL"]
    assert "blocked" not in rows["API_KEY"]
    assert BLOCKED_NOTE in one_line(result.stderr)


def test_list_without_blocked_secrets_has_no_blocked_note(composed: FakeSecretsApi) -> None:
    result = invoke("list", *SELECT)

    assert result.exit_code == 0, result.output
    assert "blocked" not in result.output


def test_list_json_carries_the_reference_crossing(token: FakeSecretsApi) -> None:
    token.listed_secrets = [
        secret_row("DB_URL", kind="template", references_cross_protection=True),
        secret_row("API_KEY"),
    ]

    result = invoke("list", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    shown = {item["key"]: item for item in stdout_json(result)["secrets"]}
    assert shown["DB_URL"]["references_cross_protection"] is True
    assert shown["API_KEY"]["references_cross_protection"] is False


def test_include_results_pass_on_the_keys_a_change_removes() -> None:
    from rvs.secrets import changes

    include = {
        "source": {"environment": STAGING_REF, "path": "/shared"},
        "before_position": 0,
        "keys_visible": [],
        "keys_visible_count": 0,
        "keys_winner_changed": ["SHARED"],
        "keys_winner_changed_count": 1,
        "keys_removed": ["ONLY_THERE"],
        "keys_removed_count": 3,
    }
    item = {
        "ordinal": 0,
        "op": "include.remove",
        "path": "/",
        "outcome": "include_removed",
        "include": include,
        "future_field": 1,
    }

    shown = changes.item_json(item)

    assert shown["outcome"] == "include_removed"
    assert shown["include"] == include
    assert "future_field" not in shown


def test_list_json_names_sources_and_includes(composed: FakeSecretsApi) -> None:
    result = invoke("list", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    by_key = {item["key"]: item for item in shown["secrets"]}
    assert by_key["LOG_LEVEL"]["origin"] == "include"
    assert by_key["LOG_LEVEL"]["source"] == {
        "environment": {"ref": STAGING_REF, "slug": "staging"},
        "path": "/shared",
    }
    assert (by_key["DB_URL"]["kind"], by_key["DB_URL"]["overrides"]) == ("template", True)
    assert by_key["API_KEY"]["source"] is None
    assert shown["includes"] == [
        {
            "path": "/",
            "position": 1,
            "source": {"environment": {"ref": STAGING_REF, "slug": "staging"}, "path": "/shared"},
            "protected": False,
            "crosses_protection": False,
            "keys_hidden": False,
        }
    ]
    assert paths(composed).count(RESOLVE) == 1


def test_masked_get_shows_kind_references_and_users_never_text(token: FakeSecretsApi) -> None:
    token.secret = secret(
        kind="template",
        references=[{"kind": "reference", "environment_ref": DEV_REF, "path": "/", "key": "A"}],
        references_total=1,
        used_by=[{"kind": "include", "environment_ref": STAGING_REF, "path": "/api", "key": None}],
        used_by_total=3,
    )

    result = invoke("get", "DB_URL", *SELECT)

    assert result.exit_code == 0, result.output
    text = one_line(result.stdout)
    assert "Kind template" in text
    assert "Origin own" in text
    assert "References dev:/ A" in text
    assert "Used by staging:/api (include), +2 more" in text
    assert "Value not shown" in text


def test_masked_get_json_lists_links_by_slug(token: FakeSecretsApi) -> None:
    token.secret = secret(
        kind="template",
        references=[{"kind": "reference", "environment_ref": DEV_REF, "path": "/", "key": "A"}],
        references_total=1,
    )

    result = invoke("get", "DB_URL", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown["kind"] == "template"
    assert shown["references"] == [
        {
            "kind": "reference",
            "environment": {"ref": DEV_REF, "slug": "dev"},
            "path": "/",
            "key": "A",
        }
    ]
    assert (shown["references_total"], shown["used_by"], shown["used_by_total"]) == (1, [], 0)


INCLUDED = {"origin": "include", "source": {"environment_ref": DEV_REF, "path": "/shared"}}
INCLUDED_HINT = "LOG_LEVEL is included from dev:/shared; change it there, or remove the include."


def test_masked_get_of_an_included_key_names_its_source(token: FakeSecretsApi) -> None:
    token.secret = secret(key="LOG_LEVEL", path="/shared", **INCLUDED)

    result = invoke("get", "LOG_LEVEL", *SELECT)

    assert result.exit_code == 0, result.output
    assert "Origin included from dev:/shared" in one_line(result.stdout)
    assert INCLUDED_HINT in one_line(result.stderr)


@pytest.mark.parametrize(
    "command",
    [
        ["history", "LOG_LEVEL"],
        ["rollback", "LOG_LEVEL", "--to", "1", "--yes"],
        ["delete", "LOG_LEVEL", "--yes"],
    ],
)
def test_own_key_commands_refuse_an_included_key(token: FakeSecretsApi, command: list[str]) -> None:
    token.secret = secret(key="LOG_LEVEL", path="/shared", **INCLUDED)

    result = invoke(*command, *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert (error["code"], error["message"]) == ("KeyIncluded", INCLUDED_HINT)
    assert all(body["dry_run"] is True for body in bodies(token, CHANGE_SETS))


def test_a_missing_key_that_no_include_delivers_keeps_its_copy(token: FakeSecretsApi) -> None:
    result = invoke("history", "NOPE", *SELECT)

    assert result.exit_code == 1
    assert "No secret named NOPE at dev:/." in one_line(result.stderr)


def test_a_delete_blocked_by_dependents_lists_them(token: FakeSecretsApi) -> None:
    token.replies.append(
        preview(
            {
                "ordinal": 0,
                "op": "secret.delete",
                "path": "/",
                "key": "DB_HOST",
                "result": "conflict",
                "code": "DependentsExist",
                "dependents": [
                    {
                        "kind": "reference",
                        "environment_ref": DEV_REF,
                        "path": "/api",
                        "key": "DB_URL",
                    }
                ],
                "dependents_count": 1,
            }
        )
    )

    result = invoke("delete", "DB_HOST", "--yes", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "DependentsExist"
    assert error["message"] == (
        "DB_HOST is used by references or includes: dev:/api DB_URL. Remove them in the same "
        "change, or first."
    )
    [item] = error["details"]["items"]
    assert (item["outcome"], item["problem"]["dependents_count"]) == ("rejected", 1)


def test_a_folder_delete_blocked_by_dependents_names_the_folder(token: FakeSecretsApi) -> None:
    token.replies.append(
        preview(
            {
                "ordinal": 0,
                "op": "folder.delete",
                "path": "/api",
                "key": None,
                "result": "conflict",
                "code": "DependentsExist",
                "dependents": [{"kind": "include", "environment_ref": STAGING_REF, "path": "/"}],
                "dependents_count": 1,
            }
        )
    )

    result = invoke("folder", "delete", "/api", "--yes", *SELECT)

    assert result.exit_code == 1
    assert one_line(result.stderr).endswith(
        "Folder /api is used by references or includes: staging:/. Remove them in the same "
        "change, or first."
    )


# ── import --references template ──────────────────────────────────────────────


@pytest.fixture
def template_file(secrets_home: Path) -> Path:
    file = secrets_home / "secrets.env"
    file.write_text("DB_URL=postgres://${DB_HOST}/app\nDB_HOST=db.internal\n", encoding="utf-8")
    return file


def test_values_with_references_need_a_policy(token: FakeSecretsApi, template_file: Path) -> None:
    result = invoke("import", "secrets.env", "--yes", *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "ReferencesPolicyRequired"
    assert error["message"] == (
        "1 value contains ${ (DB_URL); pass --references literal or --references template."
    )
    assert token.requests == []


def test_import_references_template_sends_templates_only_for_references(
    token: FakeSecretsApi, template_file: Path
) -> None:
    result = invoke("import", "secrets.env", "--references", "template", "--yes", *SELECT)

    assert result.exit_code == 0, result.output
    assert paths(token) == [META, CHANGE_SETS, CHANGE_SETS]
    for body in bodies(token, CHANGE_SETS):
        assert body["items"] == [
            {
                "op": "secret.set",
                "path": "/",
                "key": "DB_URL",
                "value": "postgres://${DB_HOST}/app",
                "kind": "template",
            },
            {"op": "secret.set", "path": "/", "key": "DB_HOST", "value": "db.internal"},
        ]
    assert "Stored as templates (1): DB_URL" in result.stderr


def test_import_references_literal_sends_no_kind(
    token: FakeSecretsApi, template_file: Path
) -> None:
    token.composition_enabled = False

    result = invoke("import", "secrets.env", "--references", "literal", "--yes", *SELECT)

    assert result.exit_code == 0, result.output
    assert RESOLVE not in paths(token)
    assert META not in paths(token)
    assert all("kind" not in item for item in bodies(token, CHANGE_SETS)[0]["items"])


def test_import_references_template_needs_composition(
    token: FakeSecretsApi, template_file: Path
) -> None:
    token.composition_enabled = False

    result = invoke("import", "secrets.env", "--references", "template", "--yes", *SELECT)

    assert result.exit_code == 1
    assert NOT_ENABLED in result.stderr
    assert paths(token) == [META]


def test_invalid_templates_are_listed_and_nothing_is_applied(
    token: FakeSecretsApi, secrets_home: Path
) -> None:
    keys = [f"K{number:02d}" for number in range(22)]
    (secrets_home / "secrets.env").write_text(
        "".join(f"{key}=${{MISSING}}\n" for key in keys), encoding="utf-8"
    )
    items = [
        {
            "ordinal": ordinal,
            "op": "secret.set",
            "path": "/",
            "key": key,
            "result": "invalid",
            "type": "reference",
            "code": "ReferenceTargetMissing",
            "targets": [{"environment_ref": DEV_REF, "path": "/", "key": "MISSING"}],
        }
        for ordinal, key in enumerate(keys)
    ]
    token.replies += [preview(*items)]

    result = invoke("import", "secrets.env", "--references", "template", "--dry-run", *SELECT)

    assert result.exit_code == 1
    assert "K00 at /: ReferenceTargetMissing" in result.stderr
    assert "K19 at /: ReferenceTargetMissing" in result.stderr
    assert "K20 at /" not in result.stderr
    assert "+2 more" in result.stderr
    assert len(bodies(token, CHANGE_SETS)) == 1


def test_one_invalid_template_gets_its_copy(token: FakeSecretsApi, template_file: Path) -> None:
    token.replies += [
        preview(
            {
                "ordinal": 0,
                "op": "secret.set",
                "path": "/",
                "key": "DB_URL",
                "result": "invalid",
                "type": "reference",
                "code": "ReferenceCycle",
                "cycle": [
                    {"environment_ref": DEV_REF, "path": "/", "key": "DB_URL"},
                    {"environment_ref": DEV_REF, "path": "/", "key": "DB_HOST"},
                    {"environment_ref": DEV_REF, "path": "/", "key": "DB_URL"},
                ],
            },
            {"ordinal": 1, "op": "secret.set", "path": "/", "key": "DB_HOST", "result": "create"},
        ),
    ]

    result = invoke(
        "import", "secrets.env", "--references", "template", "--yes", *SELECT, json_output=True
    )

    assert result.exit_code == 1
    error = stderr_json(result)
    assert error["code"] == "ReferenceCycle"
    assert error["message"] == (
        "These references form a cycle: dev:/ DB_URL, dev:/ DB_HOST, dev:/ DB_URL."
    )


def test_entries_delivered_by_includes_get_a_note() -> None:
    data = (FIXTURES / "import" / "array-included-entries.json").read_bytes()

    parsed = importers.parse(data, importers.JSON)

    assert [entry.key for entry in parsed.entries] == ["DB_HOST", "LOG_LEVEL", "LOG_FORMAT"]
    assert parsed.notes == [
        "2 entries were delivered by an include in the exported folder (LOG_LEVEL, LOG_FORMAT); "
        "they become own keys of this folder. To share them instead, keep them in their own "
        "folder and run rvs secrets include add."
    ]


def test_an_export_without_included_entries_has_no_note() -> None:
    data = (FIXTURES / "import" / "array-shared.json").read_bytes()

    assert importers.parse(data, importers.JSON).notes == []


def test_import_prints_the_included_entries_note(token: FakeSecretsApi, secrets_home: Path) -> None:
    source = FIXTURES / "import" / "array-included-entries.json"
    (secrets_home / "export.json").write_bytes(source.read_bytes())

    result = invoke("import", "export.json", "--dry-run", *SELECT)

    assert result.exit_code == 0, result.output
    assert "rvs secrets include add" in one_line(result.stderr)


# ── include commands ──────────────────────────────────────────────────────────


def test_include_add_applies_one_change_set_without_a_question(token: FakeSecretsApi) -> None:
    result = invoke(
        "include",
        "add",
        "--source-env",
        "staging",
        "--source-path",
        "shared/",
        "--path",
        "/api",
        "--message",
        "share logging",
        *SELECT,
    )

    assert result.exit_code == 0, result.output
    assert paths(token) == [META, CHANGE_SETS]
    [body] = bodies(token, CHANGE_SETS)
    assert body["dry_run"] is False
    assert body["message"] == "share logging"
    assert body["items"] == [
        {
            "op": "include.add",
            "path": "/api",
            "source": {"environment": "staging", "path": "/shared"},
        }
    ]
    assert "dev:/api now includes staging:/shared at position 1 (change set sc_" in result.stdout
    assert token.includes["/api"] == [("staging", "/shared")]


def test_include_add_takes_a_position_and_a_source_reference(token: FakeSecretsApi) -> None:
    token.includes["/"] = [("dev", "/common")]

    result = invoke("include", "add", "--source-env", STAGING_REF, "--position", "1", *SELECT)

    assert result.exit_code == 0, result.output
    [body] = bodies(token, CHANGE_SETS)
    assert body["items"] == [
        {
            "op": "include.add",
            "path": "/",
            "source": {"environment": STAGING_REF, "path": "/"},
            "position": 1,
        }
    ]
    assert "dev:/ now includes staging:/ at position 1" in result.stdout
    assert token.includes["/"] == [(STAGING_REF, "/"), ("dev", "/common")]


def test_include_move_and_remove(token: FakeSecretsApi) -> None:
    token.includes["/"] = [("dev", "/common"), ("staging", "/shared")]

    moved = invoke(
        "include",
        "move",
        "--source-env",
        "staging",
        "--source-path",
        "/shared",
        "--to",
        "1",
        *SELECT,
    )
    removed = invoke(
        "include", "remove", "--source-env", "dev", "--source-path", "/common", *SELECT
    )

    assert moved.exit_code == 0, moved.output
    assert "Moved staging:/shared at position 1 in dev:/" in moved.stdout
    assert removed.exit_code == 0, removed.output
    assert "dev:/ no longer includes dev:/common" in removed.stdout
    assert token.includes["/"] == [("staging", "/shared")]
    assert bodies(token, CHANGE_SETS)[0]["items"][0]["position"] == 1


@pytest.mark.parametrize(
    "command",
    [
        ["include", "add", "--source-env", "staging"],
        ["include", "move", "--source-env", "staging", "--to", "1"],
    ],
)
def test_include_add_and_move_need_composition(token: FakeSecretsApi, command: list[str]) -> None:
    token.composition_enabled = None

    result = invoke(*command, *SELECT, json_output=True)

    assert result.exit_code == 1
    assert stderr_json(result)["code"] == "CompositionNotEnabled"
    assert CHANGE_SETS not in paths(token)


def test_include_remove_and_list_work_while_composition_is_off(token: FakeSecretsApi) -> None:
    token.composition_enabled = False
    token.includes["/"] = [("staging", "/shared")]
    token.listed_includes = [include_row(STAGING_REF, "/shared", 1)]

    listed = invoke("include", "list", *SELECT)
    removed = invoke(
        "include", "remove", "--source-env", "staging", "--source-path", "/shared", *SELECT
    )

    assert listed.exit_code == 0, listed.output
    assert removed.exit_code == 0, removed.output
    assert token.includes["/"] == []


@pytest.mark.parametrize(
    ("command", "stored", "message"),
    [
        (["add", "--source-env", "dev"], [], "A folder cannot include itself."),
        (
            ["add", "--source-env", "staging", "--source-path", "/shared"],
            [("staging", "/shared")],
            "dev:/ already includes staging:/shared.",
        ),
        (
            ["remove", "--source-env", "staging", "--source-path", "/shared"],
            [],
            "dev:/ does not include staging:/shared.",
        ),
        (
            ["add", "--source-env", "staging", "--position", "4"],
            [],
            "Position 4 is out of range.",
        ),
        (
            ["move", "--source-env", "staging", "--source-path", "/shared", "--to", "3"],
            [("staging", "/shared")],
            "Position 3 is out of range.",
        ),
    ],
)
def test_include_refusals_have_their_copy(
    token: FakeSecretsApi, command: list[str], stored: list, message: str
) -> None:
    token.includes["/"] = list(stored)

    result = invoke("include", *command, *SELECT, json_output=True)

    assert result.exit_code == 1
    error = stderr_json(result)
    assert (error["code"], error["message"]) == ("IncludeInvalid", message)


def test_a_missing_source_folder_is_named(token: FakeSecretsApi) -> None:
    token.replies += [
        # The project, to name the source environment by its slug.
        httpx.Response(200, json=resolved()),
        api_error(422, "IncludeInvalid", ordinals=[0], reason="source_not_found"),
    ]

    result = invoke(
        "include", "add", "--source-env", STAGING_REF, "--source-path", "/gone", *SELECT
    )

    assert result.exit_code == 1
    assert one_line(result.stderr).endswith("staging:/gone does not exist in this project.")


def test_an_unreadable_source_environment_is_named(token: FakeSecretsApi) -> None:
    token.replies += [
        api_error(403, "IncludeSourceNotReadable", ordinals=[0], environment_refs=[PROD_REF]),
    ]

    result = invoke("include", "add", "--source-env", "prod", *SELECT)

    assert result.exit_code == 1
    assert one_line(result.stderr).endswith(
        "Including a folder needs read access to its environment: prod."
    )


@pytest.mark.parametrize(
    "command",
    [
        ["add", "--source-env", "Prod"],
        ["add", "--source-env", "dev", "--source-path", "a/../b"],
        ["add", "--source-env", "dev", "--position", "0"],
        ["move", "--source-env", "dev", "--to", "0"],
        ["move", "--source-env", "dev"],
        ["add"],
    ],
)
def test_include_usage_errors_exit_2_before_any_request(
    token: FakeSecretsApi, command: list[str]
) -> None:
    result = invoke("include", *command, *SELECT)

    assert result.exit_code == 2
    assert token.requests == []


def test_include_list_shows_positions_sources_and_markers(token: FakeSecretsApi) -> None:
    token.listed_includes = [
        include_row(STAGING_REF, "/shared", 1, keys_hidden=True),
        include_row(PROD_REF, "/shared", 2, crosses_protection=True),
        include_row(DEV_REF, "/other", 1, path="/api"),
    ]

    result = invoke("include", "list", *SELECT)

    assert result.exit_code == 0, result.output
    text = one_line(result.stdout)
    assert "POSITION SOURCE NOTE" in text
    assert "staging:/shared keys hidden" in text
    assert "prod:/shared protected; crosses the protected boundary" in text
    assert "/other" not in text
    assert one_line(result.stderr) == "-> Own keys win; later includes win over earlier ones."


def test_include_list_json(token: FakeSecretsApi) -> None:
    token.listed_includes = [include_row(STAGING_REF, "/shared", 1)]

    result = invoke("include", "list", *SELECT, json_output=True)

    assert result.exit_code == 0, result.output
    shown = stdout_json(result)
    assert shown["path"] == "/"
    assert shown["environment"] == {"ref": DEV_REF, "slug": "dev"}
    assert shown["includes"] == [
        {
            "path": "/",
            "position": 1,
            "source": {"environment": {"ref": STAGING_REF, "slug": "staging"}, "path": "/shared"},
            "protected": False,
            "crosses_protection": False,
            "keys_hidden": False,
        }
    ]


def test_an_empty_include_list_says_so(token: FakeSecretsApi) -> None:
    result = invoke("include", "list", *SELECT)

    assert result.exit_code == 0, result.output
    assert f"{PROJECT_REF} / dev : / includes no folders." in one_line(result.stdout)


# ── error copy ────────────────────────────────────────────────────────────────

SLUGS = {DEV_REF: "dev", STAGING_REF: "staging", PROD_REF: "prod"}


def describe(status: int, code: str, *, key: str | None = None, **details: object) -> str:
    exc = client_mod.ApiError(status, {"code": code, "message": "Refused.", **details})
    context = ErrorContext(key=key, environment="dev", path="/api", environment_slug=SLUGS.get)
    return describe_api_error(exc, context)


@pytest.mark.parametrize(
    ("status", "code", "key", "details", "expected"),
    [
        (
            403,
            "ReferenceNotReadable",
            "DB_URL",
            {"ordinals": [0], "environment_refs": [PROD_REF]},
            "DB_URL references environments you cannot read: prod.",
        ),
        (
            403,
            "IncludeSourceNotReadable",
            None,
            {"environment_refs": [STAGING_REF, PROD_REF]},
            "This selection reads from environments you cannot read: staging, prod.",
        ),
        (
            422,
            "ReferenceSyntaxInvalid",
            "DB_URL",
            {"ordinals": [0], "reason": "unclosed"},
            "DB_URL is not a valid template (a ${ without a closing }). Fix the reference, or "
            "store the value as a literal.",
        ),
        (
            409,
            "ReferenceTargetMissing",
            None,
            {"targets": [{"environment_ref": STAGING_REF}]},
            "A template in this selection references a secret in staging that does not exist.",
        ),
        (
            422,
            "ReferenceDepthExceeded",
            "DB_URL",
            {"ordinals": [0], "limit": "reference_depth"},
            "DB_URL is more than 10 references deep.",
        ),
        (
            409,
            "ReferenceDepthExceeded",
            None,
            {"limit": "reference_depth"},
            "A template in this selection is more than 10 references deep.",
        ),
        (
            422,
            "ReferenceCrossesProtection",
            "DB_URL",
            {
                "ordinals": [0],
                "links": [
                    {
                        "kind": "reference",
                        "environment_ref": STAGING_REF,
                        "path": "/",
                        "key": "DB_URL",
                        "target_environment_ref": PROD_REF,
                        "target_path": "/",
                        "target_key": "DB_HOST",
                    }
                ],
            },
            "References and includes never connect protected and unprotected environments "
            "(staging, prod).",
        ),
        (
            409,
            "DependentsExist",
            "DB_HOST",
            {
                "dependents": [
                    {"kind": "reference", "environment_ref": DEV_REF, "path": "/api", "key": "A"},
                    {"kind": "include", "environment_ref": STAGING_REF, "path": "/"},
                ],
                "dependents_count": 25,
            },
            "DB_HOST is used by references or includes: dev:/api A, staging:/, +23 more. Remove "
            "them in the same change, or first.",
        ),
        (
            409,
            "IncludeInvalid",
            None,
            {"reason": "source_not_found"},
            "An include of this selection names a folder that no longer exists. Remove the "
            "include with rvs secrets include remove.",
        ),
        (
            422,
            "ValidationFailed",
            None,
            {"reason": "composition_disabled", "ordinals": [0]},
            NOT_ENABLED,
        ),
        (
            422,
            "LimitExceeded",
            None,
            {"name": "includes_per_folder", "limit": 20, "ordinals": [0]},
            "A folder includes at most 20 other folders.",
        ),
        (
            409,
            "ReferenceExpansionTooLarge",
            None,
            {"name": "expanded_value_bytes", "limit": 1_048_576},
            "Expanding this selection exceeds the 1 MiB expanded-value limit. Narrow --path, or "
            "use --no-expand.",
        ),
        (
            409,
            "DuplicateKey",
            None,
            {"keys": ["LOG_LEVEL"], "paths": ["/api", "/api/v2"]},
            "Two secrets in /api and /api/v2 have the same name ignoring case (LOG_LEVEL). "
            "Narrow --path or rename one of them.",
        ),
    ],
)
def test_composition_error_copy(
    status: int, code: str, key: str | None, details: dict, expected: str
) -> None:
    assert describe(status, code, key=key, **details) == expected


def test_an_unknown_environment_is_named_by_its_reference() -> None:
    exc = client_mod.ApiError(
        403, {"code": "ReferenceNotReadable", "message": "x", "environment_refs": [PROD_REF]}
    )

    def broken(_ref: str) -> str:
        raise RuntimeError("lookup failed")

    assert describe_api_error(exc, ErrorContext(environment_slug=broken)) == (
        f"This selection reads from environments you cannot read: {PROD_REF}."
    )
    assert describe_api_error(exc, ErrorContext()) == (
        f"This selection reads from environments you cannot read: {PROD_REF}."
    )
