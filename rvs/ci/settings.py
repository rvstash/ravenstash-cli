"""`rvs ci enable`, `disable`, and `status`: CI of one Git repository, on or off.

Turning CI on starts with a report: Ravenstash reads the workflow files of the
default branch and says what each would do and what it needs.
"""

from typing import TYPE_CHECKING, Any

import typer

from .. import output
from ..client import ApiError
from ..code import fields
from ..code.cli import account_option, choice, confirm, profile_option, repo_option, yes_option
from ..code.discussion import print_line, split_values
from ..identity import COMMAND
from . import context as ci_context
from . import render
from .completion import words, workflow_files
from .errors import CI_DISABLED, NOT_FOUND, CodeError, UsageError, ci_command, problem_line
from .fields import REPORT_FIELDS, SETTINGS_FIELDS, STATUS_FIELDS
from .workflows import state as workflow_state


if TYPE_CHECKING:
    from .context import CiContext


_NEW_WORKFLOWS = ("enabled", "ask")
_LATEST_RUNS = 5


# ── The report ───────────────────────────────────────────────────────────────


def _needs(workflow: dict[str, Any]) -> list[str]:
    needs = workflow.get("needs") or {}
    secrets = [str(name) for name in needs.get("secrets") or []]
    if needs.get("all_secrets"):
        secrets.append("any secret, by a name known only when it runs")
    found = (
        ("Runs on", needs.get("labels")),
        ("Secrets", secrets),
        ("Variables", needs.get("variables")),
        ("Environments", needs.get("environments")),
        ("Actions", needs.get("actions")),
    )
    return [f"{label}: {', '.join(str(name) for name in names)}" for label, names in found if names]


def print_report(report: dict[str, Any]) -> None:
    workflows = report.get("workflows") or []
    if report.get("commit_sha"):
        print_line(f"Workflow files at commit {str(report['commit_sha'])[:7]}:")
    for workflow in workflows:
        does = [
            word
            for key, word in (
                ("deploys", "deploys"),
                ("publishes", "publishes"),
                ("scheduled", "runs on a schedule"),
                ("uses_secrets", "uses secrets"),
            )
            if workflow.get(key)
        ]
        print_line()
        word = "" if workflow.get("valid") else ": not valid"
        print_line(
            f"{'✓' if workflow.get('valid') else 'X'} {workflow.get('name') or 'No name'} - "
            f"{workflow.get('path')}{word}"
        )
        if workflow.get("events"):
            print_line(f"  Events: {', '.join(str(event) for event in workflow['events'])}")
        if does:
            print_line(f"  It {', '.join(does)}.")
        for line in _needs(workflow):
            print_line(f"  {line}")
        for item in workflow.get("errors") or []:
            print_line(f"  error: {problem_line(item, path=workflow.get('path'))}")
        for item in workflow.get("notes") or []:
            print_line(f"  note: {problem_line(item, path=workflow.get('path'))}")


def _choose(
    report: dict[str, Any], wanted: list[str], switched_off: set[str]
) -> list[dict[str, Any]]:
    """Which workflows run: those *wanted*, else all but those a person had switched off."""
    paths = [str(item["path"]) for item in report.get("workflows") or []]
    chosen: set[str] = set()
    for value in wanted:
        name = value.strip().removeprefix("./")
        matches = [path for path in paths if name in {path, path.rsplit("/", 1)[-1]}]
        if not matches:
            raise CodeError(
                f"No workflow file {value} on the default branch.",
                code=NOT_FOUND,
                lines=[f"It has: {', '.join(paths)}"] if paths else [],
            )
        chosen.update(matches)
    return [
        {"enabled": path in chosen if wanted else path not in switched_off, "path": path}
        for path in paths
    ]


def _switched_off(ci: CiContext, settings: dict[str, Any]) -> set[str]:
    """The workflows that were disabled when CI was on before."""
    if not settings.get("updated_at"):
        return set()
    try:
        workflows = ci.items("workflows")
    except ApiError as exc:
        if exc.code == CI_DISABLED:
            return set()
        raise
    return {str(item["path"]) for item in workflows if item.get("state") == "disabled_manually"}


# ── enable, disable ──────────────────────────────────────────────────────────


@ci_command
def enable(
    wanted: list[str] | None = typer.Option(
        None,
        "--workflow",
        "-w",
        metavar="FILE",
        help=(
            "Let only this workflow run, and turn the others off; repeat or separate with "
            "commas. Default: all of them."
        ),
        autocompletion=workflow_files,
    ),
    new_workflows: str | None = typer.Option(
        None,
        "--new-workflows",
        help="Workflows added later: enabled, or ask, so that a Maintainer turns each on once.",
        autocompletion=words(_NEW_WORKFLOWS),
    ),
    fork_pull_requests: bool | None = typer.Option(
        None,
        "--fork-pull-requests/--no-fork-pull-requests",
        help="Run workflows for pull requests from forks. In a private repository: Admin only.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the report and change nothing."),
    yes: bool = yes_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Turn CI on for a Git repository, after a report of its workflow files.

    Only a Maintainer can, as a signed-in person: no token can. Run it again to
    change the same settings later. Pushes from before start nothing.
    """
    names = split_values(wanted)
    if wanted and not names:
        # Without a name, every workflow would be turned on.
        raise UsageError("The value of --workflow is empty.")
    if new_workflows is not None:
        choice(new_workflows, "--new-workflows", _NEW_WORKFLOWS)
    ci = ci_context.select(repo, account, profile, changes=True)
    settings = ci.get("permissions")
    is_on = bool(settings.get("enabled"))
    changes: dict[str, Any] = {"enabled": True}
    if new_workflows is not None:
        changes["new_workflows"] = new_workflows
    if fork_pull_requests is not None:
        changes["run_fork_pull_requests"] = fork_pull_requests
    if is_on and not names and len(changes) == 1 and not dry_run:
        _show(settings, f"CI is already on for {ci.full_name}")
        return
    if dry_run or names or not is_on:
        report = ci.client.post(ci.path("report"), json={}).json()
        if dry_run and output.is_json():
            fields.JsonSelection(REPORT_FIELDS).emit(report)
            return
        if not output.is_json():
            print_report(report)
        if not report.get("workflows"):
            output.note("The default branch has no workflow file yet; CI starts with the first.")
        if dry_run:
            return
        workflows = _choose(report, names, _switched_off(ci, settings))
        changes["workflows"] = workflows
        if not output.is_json():
            render.section(
                "AFTER THIS",
                [f"{'on ' if item['enabled'] else 'off'} {item['path']}" for item in workflows],
            )
            print_line()
    question = "Change the CI settings of" if is_on else "Turn CI on for"
    confirm(f"{question} {ci.full_name}?", yes=yes, what="Turning CI on or changing its settings")
    try:
        answer = ci.client.put(ci.path("permissions"), json=changes).json()
    except ApiError as exc:
        if exc.code == CI_DISABLED:
            # The Git repository is archived; the hint of this code is this very command.
            raise CodeError(
                str(exc.server_message or exc), code=CI_DISABLED, http_status=exc.status_code
            ) from None
        raise
    _show(answer, f"{'Changed the CI settings of' if is_on else 'CI is on for'} {ci.full_name}")


def _show(settings: dict[str, Any], message: str) -> None:
    if output.is_json():
        fields.JsonSelection(SETTINGS_FIELDS).emit(settings)
    else:
        output.success(message)


@ci_command
def disable(
    yes: bool = yes_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Turn CI off for a Git repository: no event starts a run.

    Runs, artifacts, secrets, and variables stay. Only a Maintainer can, as a
    signed-in person: no token can.
    """
    ci = ci_context.select(repo, account, profile, changes=True)
    confirm(f"Turn CI off for {ci.full_name}?", yes=yes, what="Turning CI off")
    answer = ci.client.put(ci.path("permissions"), json={"enabled": False}).json()
    _show(answer, f"CI is off for {ci.full_name}")


# ── status ───────────────────────────────────────────────────────────────────


@ci_command
def status(
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show whether CI is on, its settings, its workflows, and the latest runs."""
    selection = fields.selection(json_fields, STATUS_FIELDS)
    ci = ci_context.select(repo, account, profile)
    found = ci.get("permissions")
    # Runs and workflows of before stay readable while CI is off.
    try:
        found["_workflows"] = [
            item for item in ci.items("workflows") if item.get("state") != "deleted"
        ]
        found["_runs"] = ci.items("runs", limit=_LATEST_RUNS)
        found["_usage"] = ci.get("cache", "usage")
    except ApiError as exc:
        if exc.code != CI_DISABLED:
            raise
    if selection.active:
        selection.emit(found)
        return
    print_line(f"CI is {'on' if found.get('enabled') else 'off'} for {ci.full_name}")
    if found.get("account_enabled") is False:
        print_line("An administrator turned CI off for the whole organization. Nothing starts.")
    stop = found.get("stop")
    if isinstance(stop, dict) and stop.get("message"):
        print_line(str(stop["message"]))
    if found.get("enabled"):
        asks = found.get("new_workflows") == "ask"
        forks = bool(found.get("run_fork_pull_requests"))
        print_line(f"New workflows: {'a Maintainer turns each on once' if asks else 'on'}")
        print_line(f"Pull requests from forks: {'run' if forks else 'do not run'}")
        _print_usage(found.get("_usage") or {})
    else:
        print_line(f"Turn it on with `{COMMAND} ci enable`.")
    render.section(
        "WORKFLOWS",
        [
            f"{item.get('name')} ({ci_context.workflow_file(item)}): {workflow_state(item)}"
            for item in found.get("_workflows") or []
        ],
    )
    render.section(
        "LATEST RUNS",
        [render.run_choice(run) for run in found.get("_runs") or []],
    )


def _print_usage(usage: dict[str, Any]) -> None:
    if not usage.get("active_caches_count"):
        return
    limit = render.size(usage.get("limit_bytes"))
    print_line(
        f"Caches: {usage['active_caches_count']}, "
        f"{render.size(usage.get('active_caches_size_bytes'))}{f' of {limit}' if limit else ''}"
    )
