"""`rvs ci workflow`: the workflows of a Git repository, with `gh workflow`'s words.

A workflow is one file, so its file name names it (``ci.yml``); its name and
its ``wf_...`` reference do too.
"""

import base64
import json
import math
import shlex
import sys
from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..code import cli as code_cli
from ..code import diffs, fields
from ..code.browse import show_web, web_address
from ..code.cli import (
    CodeTyper,
    account_option,
    ask,
    choose,
    only_one,
    profile_option,
    repo_option,
)
from ..code.discussion import fuzzy_ago, listing, print_line, read_text_file
from ..code.paging import limit_option
from ..identity import COMMAND
from . import context as ci_context
from . import render
from .completion import workflow_files
from .context import ACTIVE, WORKFLOW_HELP, CiContext
from .errors import NOT_FOUND, CodeError, UsageError, ci_command
from .fields import WORKFLOW_FIELDS, WORKFLOW_VIEW_FIELDS
from .runs import show_started


app = CodeTyper(name="workflow", help="List, start, and switch workflows.")

_RECENT_RUNS = 5
# Far more than any workflow file has, and than anybody reads in questions: aliases in a
# small file can stand for a text without end.
_MOST_FILE_TEXT = 256 * 1024
_MOST_INPUT_TEXT = 64 * 1024


def workflow_argument() -> Any:
    return typer.Argument(
        None, metavar="[WORKFLOW]", help=WORKFLOW_HELP, autocompletion=workflow_files
    )


def state(workflow: dict[str, Any]) -> str:
    if workflow.get("waits_for_maintainer"):
        return "waits for a Maintainer"
    return str(workflow.get("state") or "unknown").replace("_", " ")


@app.command("list")
@ci_command
def workflow_list(
    show_all: bool = typer.Option(False, "--all", "-a", help="Show disabled workflows too."),
    limit: int = limit_option(default=50, noun="workflows"),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List workflows; those that wait for a Maintainer are always shown."""
    selection = fields.selection(json_fields, WORKFLOW_FIELDS)
    ci = ci_context.select(repo, account, profile)
    found = ci.items("workflows")
    shown = [
        item
        for item in found
        if show_all or item.get("state") == ACTIVE or item.get("waits_for_maintainer")
    ][:limit]
    if selection.active:
        selection.emit_list(shown)
        return
    if not shown:
        off = sum(item.get("state") != "deleted" for item in found)
        others = f" {off} {'is' if off == 1 else 'are'} disabled; pass --all to see them."
        output.note(f"No active workflows found in {ci.full_name}.{others if off else ''}")
        return
    listing(
        ["NAME", "STATE", "ID", "FILE"],
        [
            [str(item.get("name")), state(item), str(item.get("ref")), str(item.get("path"))]
            for item in shown
        ],
        optional=("ID",),
    )


app.command("ls", hidden=True)(workflow_list)


def _file_text(ci: CiContext, workflow: dict[str, Any], ref: str | None) -> str:
    """The workflow file at *ref*, or on the default branch."""
    params = {"path": workflow["path"], "ref": ref or ci.repo.repository.get("default_branch")}
    try:
        found = ci.client.get(ci.repo.path("contents"), params=params).json()
    except ApiError as exc:
        if exc.status_code != 404:
            raise
        raise CodeError(
            f"{ci.full_name} has no {workflow['path']} at {params['ref']}.",
            code=NOT_FOUND,
            hint="Check that this branch, tag, or commit exists and has the file.",
            http_status=404,
        ) from exc
    if found.get("type") != "file" or found.get("content") is None:
        raise CodeError(
            f"{workflow['path']} is not a file that can be shown here.",
            code="NotAFile",
            # Its name may hold what a shell would run.
            hint=f"Open it with `{COMMAND} code browse {shlex.quote(str(workflow['path']))}`.",
        )
    return base64.b64decode(str(found["content"])).decode("utf-8", "replace")


@app.command("view")
@ci_command
def workflow_view(
    workflow: str | None = workflow_argument(),
    ref: str | None = typer.Option(
        None, "--ref", "-r", help="With --yaml, the branch, tag, or commit to read the file at."
    ),
    yaml: bool = typer.Option(False, "--yaml", "-y", help="Print the workflow file."),
    web: bool = typer.Option(False, "--web", "-w", help="Open the workflow in the browser."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show a workflow: its events, its inputs, and its latest runs."""
    only_one(("--web", web), ("--yaml", yaml))
    selection = fields.selection(json_fields, WORKFLOW_VIEW_FIELDS)
    if selection.active and (web or yaml):
        raise UsageError("--web and --yaml cannot be combined with --json.")
    if ref is not None and not yaml:
        raise UsageError("--ref needs --yaml.")
    ci = ci_context.select(repo, account, profile)
    found = ci.get("workflows", ci_context.pick_workflow(ci, workflow))
    if web:
        show_web(web_address(found, what=f"workflow {found['name']}"))
        return
    if yaml:
        diffs.write_text(_file_text(ci, found, ref))
        return
    if selection.active:
        selection.emit(found)
        return
    print_line(f"{found['name']} - {found['path']}")
    print_line(f"ID: {found['ref']}")
    print_line(f"State: {state(found)}")
    if found.get("events"):
        print_line(f"Events: {', '.join(str(event) for event in found['events'])}")
    render.section("INPUTS", [_input_line(item) for item in _inputs(found)])
    runs = ci.items("workflows", found["ref"], "runs", limit=_RECENT_RUNS)
    render.section(
        "RECENT RUNS",
        [
            f"{render.mark(run)} {render.state(run)}  {render.run_title(run)}  "
            f"{run.get('head_branch') or ''}  {run.get('event')}  {run.get('id')}  "
            f"{fuzzy_ago(run.get('created_at'))}"
            for run in runs
        ],
    )
    if found.get("html_url"):
        print_line()
        print_line(f"View this workflow on Ravenstash: {found['html_url']}")


# ── run ──────────────────────────────────────────────────────────────────────


def _inputs(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    dispatch = workflow.get("dispatch")
    return list(dispatch.get("inputs") or []) if isinstance(dispatch, dict) else []


def _inputs_at(ci: CiContext, workflow: dict[str, Any], ref: str) -> list[dict[str, Any]]:
    """The inputs in the version of the file at *ref*; the API knows those of the default branch.

    A file that is not valid has none here, and the API says why it does not start.
    """
    import yaml

    content = _file_text(ci, workflow, ref)
    left = _MOST_INPUT_TEXT

    def text(value: object) -> str | None:
        """*value* when it is a string; each one counts every time that an alias repeats it."""
        nonlocal left
        left -= 1 + (len(value) if isinstance(value, str) else 0)
        if left < 0:
            raise _too_long(workflow, ref)
        return value if isinstance(value, str) else None

    if len(content) > _MOST_FILE_TEXT:
        raise _too_long(workflow, ref)
    try:
        # Only strings, lists, and mappings, so that a default stays as it is written.
        found = yaml.load(content, Loader=yaml.BaseLoader)
    except yaml.YAMLError, ValueError, RecursionError:
        return []
    for key in ("on", "workflow_dispatch", "inputs"):
        found = found.get(key) if isinstance(found, dict) else None
    inputs: list[dict[str, Any]] = []
    for name, value in found.items() if isinstance(found, dict) else ():
        about = value if isinstance(value, dict) else {}
        options = about.get("options")
        inputs.append(
            {
                "default": text(about.get("default")),
                "description": text(about.get("description")),
                "name": text(name),
                "options": [
                    option
                    for option in map(text, options if isinstance(options, list) else [])
                    if option is not None
                ],
                "required": about.get("required") == "true",
                "type": text(about.get("type")),
            }
        )
    return inputs


def _too_long(workflow: dict[str, Any], ref: str) -> CodeError:
    return CodeError(
        f"{workflow['path']} at {ref} is too long to ask for its inputs.",
        code="FileTooLarge",
        hint="Name the workflow, and pass its inputs with --field.",
    )


def _input_line(item: dict[str, Any]) -> str:
    facts = [str(item.get("type") or "string")]
    if item.get("options"):
        facts = [" | ".join(str(option) for option in item["options"])]
    if item.get("required"):
        facts.append("required")
    if item.get("default") not in {None, ""}:
        default = item["default"]
        facts.append(f"default: {str(default).lower() if isinstance(default, bool) else default}")
    text = f"{item.get('name')} ({', '.join(facts)})"
    return f"{text}: {item['description']}" if item.get("description") else text


def _pairs(values: list[str] | None, option: str, *, files: bool) -> dict[str, str]:
    found: dict[str, str] = {}
    for value in values or []:
        name, equals, text = value.partition("=")
        if not equals or not name:
            raise UsageError(f'Invalid value "{value}" for {option}: use NAME=VALUE.')
        if files and text.startswith("@"):
            text = read_text_file(text[1:], what=f"{name} input")
        found[name] = text
    return found


def _inputs_from_stdin() -> dict[str, Any]:
    if code_cli.stdin_is_terminal():
        raise UsageError(
            "--json reads the inputs as a JSON object from standard input; pipe one, "
            "or use --field."
        )
    try:
        found = json.loads(sys.stdin.read())
    except (ValueError, UnicodeDecodeError) as exc:
        raise UsageError(f"The inputs on standard input are not valid JSON: {exc}") from None
    # Python's reader takes NaN and numbers too large for it, which JSON does not have.
    if not isinstance(found, dict) or not all(
        isinstance(value, str | int) or (isinstance(value, float) and math.isfinite(value))
        for value in found.values()
    ):
        raise UsageError(
            "The inputs on standard input must be a JSON object of texts, numbers, and booleans."
        )
    return found


def _ask_inputs(inputs: list[dict[str, Any]]) -> dict[str, Any]:
    """Ask for each input of ``workflow_dispatch``, as gh does when no workflow was named."""
    answers: dict[str, Any] = {}
    for item in inputs:
        name = str(item["name"])
        about = f"{name} ({item['description']})" if item.get("description") else name
        # A description may have several lines, which could look like other questions.
        about = " ".join(output.plain(about).split())
        default = item.get("default")
        text = "" if default is None else str(default)
        options = [str(option) for option in item.get("options") or []]
        if options:
            start = options.index(text) if text in options else 0
            answers[name] = options[choose(options, f"{about}:", initial=start)]
        elif item.get("type") == "boolean":
            answers[name] = typer.confirm(about, default=text.lower() == "true", err=True)
        else:
            required = bool(item.get("required")) and not text
            answer = ask(about, default=None if required else text)
            if answer or text:
                answers[name] = answer
    return answers


@app.command("run")
@ci_command
def workflow_run(
    workflow: str | None = workflow_argument(),
    ref: str | None = typer.Option(
        None,
        "--ref",
        "-r",
        help="The branch or tag to run, with its version of the file. Default: the default branch.",
    ),
    raw_fields: list[str] | None = typer.Option(
        None, "--raw-field", "-f", metavar="NAME=VALUE", help="An input, taken as it is."
    ),
    field: list[str] | None = typer.Option(
        None,
        "--field",
        "-F",
        metavar="NAME=VALUE",
        help="An input; a VALUE of @FILE is read from a file, and @- from standard input.",
    ),
    json_input: bool = typer.Option(
        False, "--json", help="Read the inputs as a JSON object from standard input."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Start a workflow that has `workflow_dispatch` among its events."""
    given = bool(raw_fields or field)
    only_one(("--json", json_input), ("--raw-field or --field", given))
    inputs: dict[str, Any] = {
        **_pairs(raw_fields, "--raw-field", files=False),
        **_pairs(field, "--field", files=True),
    }
    if json_input:
        inputs = _inputs_from_stdin()
    ci_context.not_blank(ref=ref)
    ci = ci_context.select(repo, account, profile, changes=True)
    chosen = ci_context.pick_workflow(
        ci, workflow, wanted=lambda item: item.get("state") == ACTIVE, none="No active workflows"
    )
    if workflow is None and not given:
        found = ci.get("workflows", chosen)
        inputs = _ask_inputs(_inputs(found) if ref is None else _inputs_at(ci, found, ref))
    target = ref or str(ci.repo.repository.get("default_branch") or "")
    if not target:
        raise UsageError("Pass --ref: the Git repository has no default branch yet.")
    body: dict[str, Any] = {"ref": target}
    if inputs:
        body["inputs"] = inputs
    started = ci.start("workflows", chosen, "dispatches", body=body)
    show_started(started, f"Started {workflow or chosen} at {target} in {ci.full_name}")


# ── enable, disable ──────────────────────────────────────────────────────────


def _switch(ci: CiContext, chosen: str, *, on: bool, named: str) -> None:
    with ci.naming("workflows", chosen):
        ci.client.put(ci.path("workflows", chosen, "enable" if on else "disable"))
    output.success(f"{'Enabled' if on else 'Disabled'} {named} in {ci.full_name}")


@app.command("enable")
@ci_command
def workflow_enable(
    workflow: str | None = workflow_argument(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Turn a workflow on. A new one that waits needs a Maintainer the first time."""
    ci = ci_context.select(repo, account, profile, changes=True)
    chosen = ci_context.pick_workflow(
        ci,
        workflow,
        wanted=lambda item: (
            item.get("state") not in {ACTIVE, "deleted"} or bool(item.get("waits_for_maintainer"))
        ),
        none="No disabled workflows",
    )
    _switch(ci, chosen, on=True, named=workflow or chosen)


@app.command("disable")
@ci_command
def workflow_disable(
    workflow: str | None = workflow_argument(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Turn a workflow off: no event starts it. Runs that already started go on."""
    ci = ci_context.select(repo, account, profile, changes=True)
    chosen = ci_context.pick_workflow(
        ci, workflow, wanted=lambda item: item.get("state") == ACTIVE, none="No active workflows"
    )
    _switch(ci, chosen, on=False, named=workflow or chosen)
