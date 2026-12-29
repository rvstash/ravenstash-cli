"""Shared `rvs code` machinery: API paths, errors, ``--json`` fields, and Typer classes."""

import json
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
import typer
from code_support import SCHEMA_DIR, error, git_repository, load_schema, validate
from rvs import api, output
from rvs.cli import app as rvs_app
from rvs.client import ApiError, ApiRouteRetiredError
from rvs.code import CODE_COMMANDS_HIDDEN, errors, fields, selectors
from rvs.code.cli import (
    CodeTyper,
    PassthroughCommand,
    confirm,
    confirm_typed_name,
    passthrough,
    repo_option,
)
from rvs.code.client import repository_path
from rvs.code.errors import CodeError, UsageError, code_command
from typer.testing import CliRunner


if TYPE_CHECKING:
    from code_support import CodeEnv


runner = CliRunner()


# ── API paths ────────────────────────────────────────────────────────────────


def test_code_paths_and_mint_routes() -> None:
    assert api.code_path("repositories/resolve") == "/v0/code/repositories/resolve"
    assert api.code_mint_token_path() == "/v0/code/mint-token"
    assert (
        api.code_repository_mint_token_path("cr_7kq2m9xd")
        == "/v0/code/repositories/cr_7kq2m9xd/mint-token"
    )
    assert api.is_mint_token_path("/v0/code/mint-token")
    assert api.is_mint_token_path("/v0/code/repositories/cr_7kq2m9xd/mint-token")
    assert api.is_mint_token_path("/v0/artifacts/repositories/ar_xyzabcde/mint-token")
    assert not api.is_mint_token_path("/v0/code/repositories/cr_7kq2m9xd/pulls")
    assert not api.is_mint_token_path("/v0/code/repositories/a/b/mint-token")
    assert api.api_url("https://api.example.test/", "/v0/code/meta") == (
        "https://api.example.test/v0/code/meta"
    )
    with pytest.raises(ValueError, match="API version"):
        api.code_path("/v0/code/meta")
    with pytest.raises(ValueError, match="code_path"):
        api.platform_path("code/meta")
    with pytest.raises(ValueError, match="required"):
        api.code_path("")


def test_repository_path_encodes_each_part() -> None:
    assert repository_path("cr_7kq2m9xd") == "/v0/code/repositories/cr_7kq2m9xd"
    assert (
        repository_path("cr_7kq2m9xd", "releases", "tags", "v1.0/rc")
        == "/v0/code/repositories/cr_7kq2m9xd/releases/tags/v1.0%2Frc"
    )
    with pytest.raises(ValueError):
        repository_path("cr_7kq2m9xd", "..")


def test_code_is_visible_in_the_git_hosting_panel() -> None:
    assert CODE_COMMANDS_HIDDEN is False
    result = runner.invoke(rvs_app, ["--help"])
    assert "Git hosting" in result.output
    assert "code" in result.output


# ── Error translation ────────────────────────────────────────────────────────


def _api_error(status: int, code: str | None, message: str, **details: Any) -> ApiError:
    detail: dict[str, Any] = {"code": code, "message": message, **details}
    return ApiError(status, detail)


@pytest.mark.parametrize(
    ("status", "server_code", "code", "exit_code"),
    [
        (401, "Unauthorized", "NotSignedIn", 1),
        (403, "CodeBetaAccessRequired", "CodeBetaAccessRequired", 1),
        (404, "NotFound", "NotFound", 1),
        (403, "Forbidden", "PermissionDenied", 1),
        (403, None, "PermissionDenied", 1),
        (422, "ValidationFailed", "ValidationFailed", 1),
        (429, "RateLimited", "RateLimited", 1),
        (429, "RunLimitReached", "RunLimitReached", 1),
        (429, None, "RateLimited", 1),
        (409, "NameConflict", "NameConflict", 1),
        (403, "DeveloperSessionRequired", "DeveloperSessionRequired", 1),
        (500, None, "HTTP500", 1),
    ],
)
def test_server_errors_map_to_the_exit_table(
    status: int, server_code: str | None, code: str, exit_code: int
) -> None:
    translated = errors.from_api_error(_api_error(status, server_code, "Server says no"))

    assert translated.code == code
    assert translated.exit_code == exit_code
    assert translated.http_status == status


def test_beta_access_shows_the_server_message_and_link() -> None:
    message = "Code is in private beta and is not turned on for this account."
    translated = errors.from_api_error(
        _api_error(
            403,
            "CodeBetaAccessRequired",
            message,
            capability="code",
            request_access_url="https://ravenstash.com/code/",
        )
    )

    assert translated.message == message
    assert translated.hint == "Request access: https://ravenstash.com/code/"
    assert translated.details == {
        "capability": "code",
        "request_access_url": "https://ravenstash.com/code/",
    }
    no_link = errors.from_api_error(_api_error(403, "CodeBetaAccessRequired", message))
    assert no_link.hint is None


def test_validation_problems_and_retry_after_are_shown() -> None:
    invalid = errors.from_api_error(
        _api_error(
            422,
            "ValidationFailed",
            "Invalid request",
            errors=[{"location": ["body", "name"], "message": "too long"}],
        )
    )
    limited = errors.from_api_error(
        ApiError(429, {"code": "RateLimited", "message": "Too many requests"}, retry_after=12)
    )

    assert invalid.message == "Invalid request (body.name: too long)"
    assert limited.message == "Too many requests. Try again in 12 seconds."


def test_retired_route_and_plain_errors_pass_through() -> None:
    unknown = errors.from_api_error(_api_error(500, "OutcomeUnknown", "Nothing confirmed it."))
    assert unknown.code == "OutcomeUnknown"
    assert "may have been made" in unknown.message
    assert unknown.hint == "Look whether it was made before you run the command again."

    retired = errors.from_api_error(ApiRouteRetiredError())
    plain = errors.from_api_error(ApiError(502, "Bad gateway"))

    assert retired.code == "ApiRouteRetired"
    assert "rvs update" in retired.message
    assert plain.code == "HTTP502"
    assert "Bad gateway" in plain.message


def test_translate_covers_transport_and_invalid_answers() -> None:
    offline = errors.translate(httpx2.ConnectError("offline"))
    invalid = errors.translate(KeyError("repository"))

    assert offline is not None and offline.code == "ConnectionFailed"
    assert invalid is not None and invalid.code == "InvalidResponse"
    assert errors.translate(RuntimeError("bug")) is None
    from rvs.config import ConfigError

    assert errors.translate(ConfigError("broken")) is None


# ── A small command group exercising the shared classes ───────────────────────

demo = CodeTyper(name="demo", help="Demo.")


@demo.command("show")
@code_command
def _show(
    repo: str | None = repo_option(),
    json_fields: str | None = fields.json_option(),
    fail: str | None = typer.Option(None, "--fail"),
) -> None:
    selection = fields.selection(json_fields, fields.REPOSITORY_FIELDS)
    if fail == "usage":
        raise UsageError("bad usage", hint="try again")
    if fail == "api":
        raise ApiError(404, {"code": "NotFound", "message": "Git repository not found"})
    if fail == "beta":
        raise ApiError(
            403,
            {
                "code": "CodeBetaAccessRequired",
                "message": "Code is in private beta.",
                "request_access_url": "https://ravenstash.com/code/",
            },
        )
    if fail == "bug":
        raise RuntimeError("a bug")
    repository = git_repository()
    if selection.active:
        selection.emit(repository)
        return
    output.console.print(repository["name"])


@demo.command("list")
@code_command
def _list(json_fields: str | None = fields.json_option()) -> None:
    selection = fields.selection(json_fields, fields.REPOSITORY_FIELDS)
    selection.emit_list([git_repository(), git_repository("gadget", ref="cr_8kq2m9xd")])


@demo.command("clone", cls=PassthroughCommand)
@code_command
def _clone(
    ctx: typer.Context,
    repository: str = typer.Argument(...),
    directory: str | None = typer.Argument(None),
) -> None:
    output.console.print(json.dumps([repository, directory, passthrough(ctx)]))


root = typer.Typer()


@root.callback()
def _root(json_output: bool = typer.Option(False, "--json")) -> None:
    output.set_json(json_output)


root.add_typer(demo, name="demo")


def _run(*args: str, root_json: bool = False, input: str | None = None) -> Any:
    result = runner.invoke(root, [*(["--json"] if root_json else []), "demo", *args], input=input)
    output.set_json(False)
    return result


def test_bare_json_lists_the_fields_and_exits_2() -> None:
    result = _run("show", "--json")

    assert result.exit_code == 2
    assert "Specify one or more comma-separated fields for `--json`:" in result.stderr
    assert "  nameWithOwner" in result.stderr
    assert result.stdout == ""

    as_json = _run("show", "--json", root_json=True)
    envelope = json.loads(as_json.stderr)
    assert as_json.exit_code == 2
    assert envelope["code"] == "UsageInvalid"
    assert "nameWithOwner" in envelope["details"]["fields"]


def test_bare_json_before_another_option_is_still_bare() -> None:
    result = _run("show", "--json", "-R", "acme/widget")

    assert result.exit_code == 2
    assert "Specify one or more comma-separated fields" in result.stderr


def test_unknown_and_gh_only_fields_are_refused() -> None:
    for name in ("nope", "milestones", "assignableUsers"):
        result = _run("show", "--json", f"name,{name}")
        assert result.exit_code == 2
        assert f'Unknown JSON field: "{name}"' in result.stderr
        assert "Available fields:" in result.stderr


def test_selected_fields_in_requested_order() -> None:
    result = _run("show", "--json", "url,name,nameWithOwner,name")

    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert list(data) == ["url", "name", "nameWithOwner"]
    assert data == {
        "url": "https://app.ravenstash.com/code/in/acme/widget",
        "name": "widget",
        "nameWithOwner": "acme/widget",
    }


def test_root_json_prints_whole_objects_and_lists_print_arrays() -> None:
    whole = _run("show", root_json=True)
    listed = _run("list", "--json", "name")

    assert set(json.loads(whole.stdout)) == set(fields.REPOSITORY_FIELDS.names())
    assert json.loads(listed.stdout) == [{"name": "widget"}, {"name": "gadget"}]


def test_errors_use_the_envelope_with_code_and_hint() -> None:
    usage = _run("show", "--fail", "usage", root_json=True)
    not_found = _run("show", "--fail", "api", root_json=True)
    beta = _run("show", "--fail", "beta")

    assert usage.exit_code == 2
    assert json.loads(usage.stderr) == {
        "level": "error",
        "message": "bad usage",
        "code": "UsageInvalid",
        "hint": "try again",
    }
    assert not_found.exit_code == 1
    envelope = json.loads(not_found.stderr)
    assert envelope["code"] == "NotFound"
    assert envelope["http_status"] == 404
    assert "hint" not in envelope
    assert beta.exit_code == 1
    assert "Error: Code is in private beta." in beta.stderr
    assert "Request access: https://ravenstash.com/code/" in beta.stderr


def test_unexpected_exceptions_are_not_hidden() -> None:
    result = _run("show", "--fail", "bug")

    assert isinstance(result.exception, RuntimeError)


def test_click_usage_errors_use_the_envelope_under_root_json() -> None:
    plain = _run("show", "--nope")
    as_json = _run("show", "--nope", root_json=True)
    unknown_command = _run("nope", root_json=True)

    assert plain.exit_code == 2
    assert "No such option" in plain.stderr
    assert as_json.exit_code == 2
    assert json.loads(as_json.stderr) == {
        "level": "error",
        "message": "No such option: --nope. Run `root demo show --help` for usage.",
        "code": "UsageInvalid",
    }
    assert unknown_command.exit_code == 2
    assert json.loads(unknown_command.stderr) == {
        "level": "error",
        "message": "No such command 'nope'. Run `root demo --help` for usage.",
        "code": "UsageInvalid",
    }


def test_passthrough_takes_everything_after_the_double_dash() -> None:
    both = _run("clone", "acme/widget", "dir", "--", "--depth", "1")
    only_flags = _run("clone", "acme/widget", "--", "--depth", "1")
    none = _run("clone", "acme/widget")

    assert json.loads(both.stdout) == ["acme/widget", "dir", ["--depth", "1"]]
    assert json.loads(only_flags.stdout) == ["acme/widget", None, ["--depth", "1"]]
    assert json.loads(none.stdout) == ["acme/widget", None, []]


def test_confirmation_needs_yes_without_a_terminal(code_env: CodeEnv) -> None:
    confirm("Delete?", yes=True)
    confirm_typed_name("acme/widget", action="delete", yes=True)
    with pytest.raises(CodeError) as plain:
        confirm("Delete?", yes=False, what="Deleting a label")
    with pytest.raises(CodeError) as typed:
        confirm_typed_name("acme/widget", action="delete", yes=False)

    # Exit status 1, as gh does: the command line is valid, the confirmation is missing.
    for raised in (plain.value, typed.value):
        assert not isinstance(raised, UsageError)
        assert (raised.code, raised.exit_code) == ("ConfirmationRequired", 1)
    assert plain.value.message == (
        "Deleting a label needs confirmation; pass --yes to confirm without a terminal."
    )
    assert typed.value.message == "To delete acme/widget without a terminal, pass --yes."


def test_a_missing_confirmation_under_root_json(code_env: CodeEnv) -> None:
    code_env.interactive()
    code_env.resolve("acme/widget")

    result = code_env.invoke("repo", "delete", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr) == {
        "level": "error",
        "message": "To delete acme/widget without a terminal, pass --yes.",
        "code": "ConfirmationRequired",
    }
    assert code_env.requests("DELETE") == []


def test_confirmation_in_a_terminal(code_env: CodeEnv, monkeypatch) -> None:
    code_env.interactive()
    monkeypatch.setattr(typer, "confirm", lambda *args, **kwargs: True)
    confirm("Delete?", yes=False)
    monkeypatch.setattr(typer, "confirm", lambda *args, **kwargs: False)
    with pytest.raises(typer.Exit):
        confirm("Delete?", yes=False)
    monkeypatch.setattr(typer, "prompt", lambda *args, **kwargs: " acme/widget ")
    confirm_typed_name("acme/widget", action="delete", yes=False)
    monkeypatch.setattr(typer, "prompt", lambda *args, **kwargs: "acme/other")
    with pytest.raises(typer.Exit) as raised:
        confirm_typed_name("acme/widget", action="delete", yes=False)
    assert raised.value.exit_code == 1


def test_code_error_lines_are_printed_after_the_message(capsys) -> None:
    with pytest.raises(SystemExit) as raised:
        errors.report(
            CodeError("Several matches.", code="X", hint="Pick one.", lines=["one", "two"])
        )

    assert raised.value.code == 1
    err = capsys.readouterr().err
    assert err.index("Several matches.") < err.index("  one") < err.index("Pick one.")


# ── Field mappings and schema snapshots ──────────────────────────────────────


def test_repository_fields_use_gh_names_and_values() -> None:
    fork = git_repository(
        "widget",
        "me",
        is_fork=True,
        visibility="public",
        state="archived",
        parent={
            "default_branch": "main",
            "deleted": False,
            "name": "widget",
            "namespace_name": "acme",
            "readable": True,
            "realm": "internal",
            "ref": "cr_8kq2m9xd",
            "visibility": "private",
            "html_url": "https://app.ravenstash.com/code/in/acme/widget",
        },
    )

    data = fields.REPOSITORY_FIELDS.project(fork)

    assert data["nameWithOwner"] == "me/widget"
    assert data["owner"] == {"id": "in_abcdefgh", "login": "me"}
    assert data["visibility"] == "PUBLIC"
    assert data["isPrivate"] is False
    assert data["isArchived"] is True
    assert data["state"] == "ARCHIVED"
    assert data["defaultBranchRef"] == {"name": "main"}
    assert data["repositoryTopics"] == [{"name": "cli"}]
    assert data["viewerCanAdminister"] is True
    assert data["parent"] == {
        "id": "cr_8kq2m9xd",
        "name": "widget",
        "nameWithOwner": "acme/widget",
        "owner": {"login": "acme"},
        "realm": "internal",
        "url": "https://app.ravenstash.com/code/in/acme/widget",
    }
    hidden_parent = fields.REPOSITORY_FIELDS.project(
        {**fork, "parent": {**fork["parent"], "name": None, "namespace_name": None}}, ("parent",)
    )
    assert hidden_parent["parent"]["nameWithOwner"] is None
    unknown_visibility = fields.REPOSITORY_FIELDS.project(
        {**fork, "visibility": "internal-only"}, ("visibility",)
    )
    assert unknown_visibility == {"visibility": "INTERNAL-ONLY"}


def test_person_mapping_follows_gh_author() -> None:
    assert fields.person({"handle": "ada", "display_label": "Ada", "principal_id": "p1"}) == {
        "handle": "ada",
        "id": "p1",
        "is_bot": False,
        "login": "ada",
        "name": "Ada",
    }
    bot = fields.person({"handle": None, "display_label": "ci-bot", "principal_id": "p2"})
    assert bot is not None and bot["login"] == "app/ci-bot" and bot["handle"] is None
    assert (
        fields.person({"handle": None, "display_label": None, "principal_id": "p3"})["login"]
        == "p3"
    )
    assert fields.person(None) is None
    assert fields.upper("open") == "OPEN"
    assert fields.upper(None) is None


def test_a_mapped_field_set_maps_each_object_once() -> None:
    calls: list[dict[str, Any]] = []

    def mapping(item: dict[str, Any]) -> dict[str, Any]:
        calls.append(item)
        return {"name": item.get("name"), "size": item.get("size", 0)}

    fieldset = fields.mapped_field_set("test-mapped-once", mapping)
    try:
        assert fieldset.names() == ["name", "size"]
        calls.clear()
        assert fieldset.project({"name": "a", "size": 2}, ("size", "name")) == {
            "size": 2,
            "name": "a",
        }
        assert fieldset.project({"name": "b"}) == {"name": "b", "size": 0}
        assert fieldset.extractors["name"]({"name": "c"}) == "c"
        assert len(calls) == 3
    finally:
        del fields.REGISTRY["test-mapped-once"]


def test_every_field_set_has_a_matching_schema_snapshot() -> None:
    # Importing the command tree and the top-level key commands registers every field set.
    import rvs.ci.commands  # noqa: F401
    from rvs.code import commands, gpg_keys, ssh_keys  # noqa: F401

    snapshots = {path.name.removesuffix(".schema.json") for path in SCHEMA_DIR.glob("*.json")}
    assert set(fields.REGISTRY) == snapshots
    for name, fieldset in fields.REGISTRY.items():
        schema = load_schema(name)
        assert schema["additionalProperties"] is False, name
        assert sorted(schema["properties"]) == sorted(fieldset.names()), name
        assert sorted(schema["required"]) == sorted(fieldset.names()), name


def test_repository_snapshot_accepts_full_and_sparse_objects() -> None:
    schema = load_schema("repository")
    validate(fields.REPOSITORY_FIELDS.project(git_repository()), schema)
    sparse = git_repository(
        clone_ssh_url=None,
        html_url=None,
        forks_count=None,
        allow_merge_commit=None,
        import_state="importing",
        fork_state="copying",
        description="",
        website="https://example.test",
        topics=[],
    )
    sparse.pop("html_url")
    validate(fields.REPOSITORY_FIELDS.project(sparse), schema)
    with pytest.raises(AssertionError):
        validate({**fields.REPOSITORY_FIELDS.project(git_repository()), "extra": 1}, schema)


def test_field_sets_are_registered_once() -> None:
    with pytest.raises(ValueError, match="already registered"):
        fields.field_set("repository", {})


# ── rvs art refuses Git repositories ─────────────────────────────────────────


@pytest.mark.parametrize("target", ["in/cr_7kq2m9xd", "gn/cr_7kq2m9xd", "cr_7kq2m9xd"])
def test_art_targets_refuse_git_repositories(target: str, capsys) -> None:
    from rvs.artifacts import targets

    with pytest.raises(SystemExit) as raised:
        targets.parse_target(target)

    assert raised.value.code == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "is a Git repository, not a package repository; use `rvs code`" in err
    assert targets.is_git_repository_reference(f"repo:{target}")
    assert not targets.is_git_repository_reference("in/ar_xyzabcde")
    assert not targets.is_git_repository_reference("acme/cr-tools")


def test_art_repo_commands_refuse_a_bare_git_reference(capsys) -> None:
    result = runner.invoke(rvs_app, ["art", "repo", "show", "cr_7kq2m9xd"])

    assert result.exit_code == 1
    assert "use `rvs code`" in " ".join(result.output.split())


def test_art_names_cannot_embed_git_references(capsys) -> None:
    from rvs.artifacts import targets

    with pytest.raises(SystemExit):
        targets.parse_target("acme/cr_7kq2m9xd")
    assert "Permanent IDs cannot be substituted" in " ".join(capsys.readouterr().err.split())


def test_selector_module_reference_pattern_matches_the_server() -> None:
    assert selectors.GIT_REPOSITORY_REF_RE.match("cr_7kq2m9xd")
    assert not selectors.GIT_REPOSITORY_REF_RE.match("cr_7kq2m9x0")
    assert error("X", "y")["error"]["code"] == "X"


# ── Paging ───────────────────────────────────────────────────────────────────


def test_list_items_follows_cursors_up_to_the_limit(code_env: CodeEnv) -> None:
    from code_support import page
    from rvs.code import paging
    from rvs.code.client import code_client

    path = "/v0/code/repositories"
    first = [git_repository(f"r{index}") for index in range(2)]
    code_env.add("GET", path, params={"state": "active", "limit": 3}, json=page(first, "c1"))
    code_env.add(
        "GET",
        path,
        params={"state": "active", "limit": 1, "cursor": "c1"},
        json=page([git_repository("r2")], "c2"),
    )

    items = paging.list_items(
        code_client(), path, {"state": "active", "account_ref": None}, limit=3
    )

    assert [item["name"] for item in items] == ["r0", "r1", "r2"]
    assert paging.DEFAULT_LIMIT == 30


# ── Options shared by every command ──────────────────────────────────────────


def _code_commands() -> list[tuple[str, Any]]:
    from typer.core import TyperGroup
    from typer.main import get_command

    found: list[tuple[str, Any]] = []

    def walk(command: Any, path: str) -> None:
        if isinstance(command, TyperGroup):
            context = command.make_context(path, [], resilient_parsing=True)
            for name in command.list_commands(context):
                walk(command.get_command(context, name), f"{path} {name}")
        else:
            found.append((path, command))

    root = get_command(rvs_app)
    assert isinstance(root, TyperGroup)
    context = root.make_context("rvs", [], resilient_parsing=True)
    walk(root.get_command(context, "code"), "code")
    return found


def test_every_command_that_takes_a_git_repository_takes_account_and_profile() -> None:
    commands = _code_commands()
    assert len(commands) > 50
    for path, command in commands:
        options = {opt for param in command.params for opt in param.opts}
        if "--repo" in options:
            assert {"--account", "--profile"} <= options, path
        # No short form: gh uses -p for other options, such as `release create --prerelease`.
        for param in command.params:
            if "--profile" in param.opts:
                assert [*param.opts, *param.secondary_opts] == ["--profile"], path


def test_choices_and_exclusive_options_share_their_messages() -> None:
    from rvs.code.cli import alternatives, choice, only_one

    assert alternatives(["a"]) == "a"
    assert alternatives(["a", "b"]) == "a or b"
    assert alternatives(["completed", "not planned"]) == 'completed or "not planned"'
    assert alternatives(["a", "b", "c"]) == "a, b, or c"
    assert choice("b", "--x", ("a", "b")) == "b"
    with pytest.raises(UsageError) as invalid:
        choice("z", "--x", ("a", "b"))
    assert invalid.value.message == 'Invalid value "z" for --x: use a or b.'
    assert invalid.value.exit_code == 2
    assert invalid.value.details == {"option": "--x", "values": ["a", "b"]}

    only_one(("--a", True), ("--b", False))
    with pytest.raises(UsageError, match=r"^Pass either --a or --c, not both\.$"):
        only_one(("--a", True), ("--b", False), ("--c", True))
    with pytest.raises(UsageError, match=r"^Pass only one of --a, --b, and --c\.$"):
        only_one(("--a", True), ("--b", True), ("--c", True))
