"""`rvs ci run`: list, follow, repeat, stop, and delete runs, with `gh run`'s words.

A run is named by its number (``databaseId``, the ``github.run_id`` of its
jobs) or its ``wr_...`` reference. What only a person in the browser may do,
approving or rejecting, opens the page (``run review``).
"""

import contextlib
from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..code import diffs, fields
from ..code import errors as code_errors
from ..code.browse import show_web, web_address
from ..code.cli import (
    CodeTyper,
    account_option,
    choice,
    confirm,
    only_one,
    profile_option,
    repo_option,
    yes_option,
)
from ..code.discussion import listing, print_line, time_cell
from ..code.paging import filtered_items, limit_option, list_items
from ..identity import COMMAND
from . import context as ci_context
from . import downloads, logs, render
from .completion import words
from .context import JOB_HELP, RUN_HELP, CiContext
from .errors import LOG_EXPIRED, NOT_FOUND, CodeError, UsageError, ci_command
from .fields import RUN_FIELDS, RUN_VIEW_FIELDS, STARTED_FIELDS
from .watch import Watcher


app = CodeTyper(name="run", help="List, follow, repeat, and stop runs.")

STATUSES = (
    "queued",
    "completed",
    "in_progress",
    "requested",
    "waiting",
    "pending",
    "action_required",
    "cancelled",
    "failure",
    "neutral",
    "skipped",
    "stale",
    "startup_failure",
    "success",
    "timed_out",
)
EVENTS = (
    "push",
    "pull_request",
    "workflow_dispatch",
    "schedule",
    "release",
    "repository_dispatch",
    "create",
    "delete",
)
# Jobs whose annotations `run view` reads; a run may have hundreds with some.
_ANNOTATED_JOBS = 10
_SHOWN_ANNOTATIONS = 20
# Checks of the commit that are read to learn which jobs have annotations.
_COUNTED_CHECKS = 200


def run_argument() -> Any:
    return typer.Argument(None, metavar="[RUN]", help=RUN_HELP)


def job_option(help: str = JOB_HELP) -> Any:
    return typer.Option(None, "--job", "-j", metavar="JOB", help=help)


# ── list ─────────────────────────────────────────────────────────────────────


def _state_cells(run: dict[str, Any]) -> list[str]:
    """One word in a terminal; for a script the status and the conclusion, as gh prints them."""
    if diffs.stdout_is_terminal():
        return [render.state(run) + (" (outside)" if run.get("trust") == "outside" else "")]
    return [str(run.get("status") or ""), str(run.get("conclusion") or "")]


@app.command("list")
@ci_command
def run_list(
    branch: str | None = typer.Option(None, "--branch", "-b", help="Filter by branch."),
    commit: str | None = typer.Option(
        None, "--commit", "-c", metavar="SHA", help="Filter by the commit of the run."
    ),
    created: str | None = typer.Option(
        None,
        "--created",
        metavar="DATE",
        help="Filter by the date it was created: 2026-12-24, >=2026-12-01, or 2026-12-01..2026-12-24.",
    ),
    event: str | None = typer.Option(
        None,
        "--event",
        "-e",
        help="Filter by the event that started it, such as push.",
        autocompletion=words(EVENTS),
    ),
    status: str | None = typer.Option(
        None,
        "--status",
        "-s",
        help=f"Filter by status or result: {', '.join(STATUSES)}.",
        autocompletion=words(STATUSES),
    ),
    user: str | None = typer.Option(
        None, "--user", "-u", metavar="HANDLE", help="Filter by who started it; @me for yourself."
    ),
    workflow: str | None = typer.Option(
        None,
        "--workflow",
        "-w",
        help="Filter by workflow: its file name, name, or wf_... reference.",
    ),
    show_all: bool = typer.Option(
        False, "--all", "-a", hidden=True, help="Accepted for gh's scripts; changes nothing."
    ),
    limit: int = limit_option(default=20, noun="runs"),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List runs, newest first."""
    del show_all  # gh's flag; the runs of disabled workflows are always listed.
    selection = fields.selection(json_fields, RUN_FIELDS)
    if status is not None:
        choice(status, "--status", STATUSES)
    sha = ci_context.full_commit(commit) if commit else None
    ci = ci_context.select(repo, account, profile)
    filters = {
        "branch": branch,
        "head_sha": sha,
        "created": created,
        "event": event,
        "status": status,
        "actor": ci_context.principal(ci, user) if user else None,
        "workflow": ci_context.workflow_id(ci, workflow) if workflow else None,
    }
    # The server says only that something does not exist.
    with ci.naming("workflows", *filter(None, [filters["workflow"]])):
        runs = ci.items("runs", params=filters, limit=limit)
    if selection.active:
        selection.emit_list(runs)
        return
    if not runs:
        output.note(f"No runs found in {ci.full_name}.")
        return
    listing(
        ["STATUS", "TITLE", "WORKFLOW", "BRANCH", "EVENT", "ID", "ELAPSED", "AGE"],
        [
            [
                *_state_cells(run),
                render.run_title(run),
                str(run.get("name") or ""),
                str(run.get("head_branch") or ""),
                str(run.get("event") or ""),
                str(run.get("id")),
                render.run_elapsed(run),
                time_cell(run.get("created_at")),
            ]
            for run in runs
        ],
        optional=("ELAPSED", "EVENT", "AGE", "BRANCH"),
    )


app.command("ls", hidden=True)(run_list)


# ── view ─────────────────────────────────────────────────────────────────────


def _exit_with_result(item: dict[str, Any]) -> None:
    """Exit 1 for a run or job that ended without passing; an unfinished one is no failure."""
    if render.finished(item) and not render.passed(item):
        raise typer.Exit(code_errors.EXIT_FAILURE)


def _annotated(
    ci: CiContext, run: dict[str, Any], jobs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The jobs with annotations, the failed ones first.

    One call for the checks of the commit says how many each job has. A job that is not
    among them, as in an older attempt, counts only when it failed.
    """
    ran = [job for job in jobs if job.get("started_at") or render.failed(job)]
    if len(ran) == 1:
        return ran
    counts: dict[str, Any] = {}
    if ran:
        # Without the counts, the failed jobs are still asked for.
        with contextlib.suppress(ApiError):
            checks = list_items(
                ci.client,
                ci.repo.path("commits", str(run.get("head_sha")), "check-runs"),
                None,
                limit=_COUNTED_CHECKS,
            )
            counts = {
                str(check.get("ref")): check["output"].get("annotations_count")
                for check in checks
                if check.get("output")
            }
    having = [job for job in ran if counts.get(str(job["ref"]), render.failed(job))]
    return sorted(having, key=render.failed, reverse=True)


def _annotations(ci: CiContext, run: dict[str, Any], jobs: list[dict[str, Any]]) -> list[str]:
    """The annotations of the jobs, which Code keeps with the checks of the commit."""
    lines: list[str] = []
    annotated = _annotated(ci, run, jobs)
    for job in annotated[:_ANNOTATED_JOBS]:
        try:
            answer = ci.client.get(
                ci.repo.path("check-runs", job["ref"], "annotations"),
                params={"limit": _SHOWN_ANNOTATIONS},
            ).json()
        except ApiError:
            # They explain a result; without them, the run is still shown.
            continue
        lines += render.annotation_lines(job, answer.get("items") or [])
        if answer.get("next_cursor"):
            lines.append(f"  {job.get('name')} has more than these {_SHOWN_ANNOTATIONS}.")
    if (left := len(annotated) - _ANNOTATED_JOBS) > 0:
        lines.append(f"{left} more {'job has' if left == 1 else 'jobs have'} annotations.")
    return lines


def _logs(ci: CiContext, run: dict[str, Any], jobs: list[dict[str, Any]], *, failed: bool) -> None:
    """Print the logs of *jobs* as ``job TAB step TAB line``, as gh does; follow running ones."""
    # A run without jobs, such as one of an invalid workflow file, says itself how it ended.
    if failed and all(render.finished(one) and not render.failed(one) for one in jobs or [run]):
        output.note("Nothing here failed, so there is no log to print.")
        return
    wanted = [job for job in jobs if job.get("started_at") and (not failed or render.failed(job))]
    for job in jobs:
        if not job.get("started_at") and not render.finished(job):
            output.note(f"{render.name(job)} has not started, so it has no log yet.")
    if not wanted:
        what = "failed jobs with a log" if failed else "jobs with a log"
        raise CodeError(f"Run {run.get('id')} has no {what}.", code=NOT_FOUND)
    gone: list[str] = []
    cut = False
    for job in wanted:
        name = render.name(job)
        if failed and not any(render.failed(step) for step in job.get("steps") or []):
            # Its machine was lost, or its time ran out: no step says so.
            output.note(
                f"No step of {name} failed: "
                f"{job.get('status_message') or f'the job ended as {render.state(job)}.'} "
                f"For its whole log, run `{COMMAND} ci run view --job {job.get('id')} --log`."
            )
            continue
        reader = logs.LogReader(ci, job)
        left_out = 0
        for lines in reader.follow():
            left_out += sum(line.skipped for line in lines)
            if failed:
                lines = [line for line in lines if render.failed(reader.step(line.step) or {})]
            logs.write([f"{name}\t{reader.step_name(line.step)}\t{line.text}" for line in lines])
            cut = cut or any(line.may_be_cut for line in lines)
        if left_out:
            output.warn(
                f"{left_out:,} lines of {name} are missing here, because they came "
                "too fast to follow. Run the command again now that the job has ended."
            )
        if reader.gone:
            gone.append(name)
        if reader.truncated:
            output.warn(f"{name}: {logs.CUT}.")
        if not reader.complete:
            output.warn(
                f"The end of the log of {name} has not arrived yet. "
                "Run the command again in a few minutes."
            )
    if cut:
        output.note(f"{logs.SHORTENED}. Run the command again to see them whole.")
    if gone:
        message = f"The log of {', '.join(gone)} was deleted."
        if len(gone) == len(wanted):
            raise CodeError(message, code=LOG_EXPIRED)
        output.warn(message)


def _load(ci: CiContext, run: dict[str, Any], *parts: str | int) -> list[dict[str, Any]]:
    """The jobs of a run's latest attempt, or of the attempt that *parts* names."""
    return ci.items("runs", run["ref"], *parts, "jobs")


def _job_and_run(ci: CiContext, job: str, run: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """The job and its run, which must be *run* when that is given."""
    one = ci.get("jobs", ci_context.job_id(job))
    found = ci.get("runs", one["run_ref"])
    if run is not None and ci_context.run_id(run) not in {found["ref"], str(found["id"])}:
        raise UsageError(f"Job {job} belongs to run {found['id']}, not to {run}.")
    return one, found


@app.command("view")
@ci_command
def run_view(
    run: str | None = run_argument(),
    attempt: int | None = typer.Option(
        None, "--attempt", "-a", min=1, help="Show this attempt instead of the latest."
    ),
    job: str | None = job_option("Show one job and its steps: its number or wj_... reference."),
    log: bool = typer.Option(
        False, "--log", help="Print the log of the run or the job, and follow a running one."
    ),
    log_failed: bool = typer.Option(
        False, "--log-failed", help="Print the log of the failed steps only."
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show the steps of every job."),
    exit_status: bool = typer.Option(
        False, "--exit-status", help="Exit with status 1 if the run ended without passing."
    ),
    web: bool = typer.Option(False, "--web", "-w", help="Open the run in the browser."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show a run: its state, jobs, errors, artifacts, and what it waits for.

    --log prints every line as JOB, STEP, and LINE, separated by tabs.
    """
    only_one(("--log", log), ("--log-failed", log_failed), ("--web", web))
    if attempt is not None and job is not None:
        raise UsageError("Pass either --attempt or --job, not both.")
    selection = fields.selection(json_fields, RUN_VIEW_FIELDS)
    if selection.active and (log or log_failed or web):
        raise UsageError("--log, --log-failed, and --web cannot be combined with --json.")
    ci = ci_context.select(repo, account, profile)
    one: dict[str, Any] | None = None
    if job is not None:
        one, found = _job_and_run(ci, job, run)
    else:
        found = ci.get("runs", ci_context.pick_run(ci, run, describe=render.run_choice))
    parts: tuple[str | int, ...] = ()
    if attempt is not None:
        parts = ("attempts", attempt)
        found = ci.get("runs", found["ref"], *parts)
    if web:
        page = one if one is not None else found
        show_web(web_address(page, what=f"run {found['id']}"))
        return
    if selection.active:
        names = selection.fields or tuple(RUN_VIEW_FIELDS.names())
        if "jobs" in names:
            found["_jobs"] = [one] if one is not None else _load(ci, found, *parts)
        if "artifacts" in names:
            found["_artifacts"] = ci.items("runs", found["ref"], "artifacts")
        if "pendingDeployments" in names:
            found["_pending"] = ci.items("runs", found["ref"], "pending-deployments")
        selection.emit(found)
    elif log or log_failed:
        jobs = [one] if one is not None else _load(ci, found, *parts)
        _logs(ci, found, jobs, failed=log_failed)
    else:
        jobs = [one] if one is not None else _load(ci, found, *parts)
        _print_run(ci, found, jobs, one_job=one is not None, verbose=verbose)
    if exit_status:
        _exit_with_result(one if one is not None else found)


def _print_run(
    ci: CiContext,
    run: dict[str, Any],
    jobs: list[dict[str, Any]],
    *,
    one_job: bool,
    verbose: bool,
) -> None:
    for line in render.run_lines(run):
        print_line(line)
    render.section("ERRORS", render.problems(run, "errors"))
    steps = one_job or verbose
    render.section("JOBS", [line for job in jobs for line in render.job_lines(job, steps=steps)])
    render.section("ANNOTATIONS", _annotations(ci, run, jobs))
    if not one_job:
        render.section("NOTES", render.problems(run, "notes"))
        if run.get("waiting_reason") == "approval":
            pending = ci.items("runs", run["ref"], "pending-deployments")
            render.section("WAITS FOR APPROVAL", render.pending_lines(run, pending))
        artifacts = ci.items("runs", run["ref"], "artifacts")
        render.section(
            "ARTIFACTS",
            [
                f"{item.get('name')} ({render.size(item.get('size_bytes'))}"
                f"{', expired' if item.get('expired') else ''})"
                for item in artifacts
            ],
        )
    print_line()
    number = run["id"]
    if any(render.failed(job) for job in jobs):
        print_line(f"To see what failed, run `{COMMAND} ci run view {number} --log-failed`.")
    elif not render.finished(run):
        print_line(f"To follow it, run `{COMMAND} ci run watch {number}`.")
    if run.get("html_url"):
        print_line(f"View this run on Ravenstash: {run['html_url']}")


# ── watch ────────────────────────────────────────────────────────────────────


@app.command("watch")
@ci_command
def run_watch(
    run: str | None = run_argument(),
    interval: int = typer.Option(
        3, "--interval", "-i", min=1, help="Seconds between two looks at the state of the run."
    ),
    compact: bool = typer.Option(
        False, "--compact", help="Show jobs and their failed steps only, without the log."
    ),
    exit_status: bool = typer.Option(
        False, "--exit-status", help="Exit with status 1 if the run ends without passing."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Follow a run until it ends: its jobs and their logs as they happen.

    Every line names its job, because jobs run at the same time. Ctrl+C stops
    watching; the run goes on.
    """
    ci = ci_context.select(repo, account, profile)
    chosen = ci_context.pick_run(
        ci,
        run,
        describe=render.run_choice,
        wanted=lambda item: not render.finished(item),
        none="No runs in progress",
    )
    found = ci.get("runs", chosen)
    if not output.is_json():
        for line in render.run_lines(found):
            print_line(line)
        print_line()
    watcher = Watcher(ci, str(found["ref"]), interval, compact=compact, silent=output.is_json())
    if not render.finished(found):
        found = watcher.follow()
    if output.is_json():
        fields.JsonSelection(RUN_FIELDS).emit(found)
    else:
        took = render.run_elapsed(found)
        print_line()
        print_line(
            f"{render.mark(found)} Run {found['id']} ended: {render.state(found)}"
            f"{f' after {took}' if took else ''}"
        )
        for line in render.problems(found, "errors"):
            print_line(line)
        if watcher.cut:
            output.note(
                f"{logs.SHORTENED}. `{COMMAND} ci run view {found['id']} --log` has them whole."
            )
    if exit_status:
        _exit_with_result(found)


# ── rerun, cancel, delete ────────────────────────────────────────────────────


def show_started(started: dict[str, Any], message: str) -> None:
    """Say what was started and how to follow it; standard output is only its address."""
    if output.is_json():
        fields.JsonSelection(STARTED_FIELDS).emit(started)
        return
    output.note(message)
    if started.get("html_url"):
        print_line(str(started["html_url"]))
    output.note(f"Follow it with `{COMMAND} ci run watch {started.get('workflow_run_id')}`.")


@app.command("rerun")
@ci_command
def run_rerun(
    run: str | None = run_argument(),
    failed: bool = typer.Option(
        False, "--failed", help="Repeat only the failed jobs and the jobs that need them."
    ),
    job: str | None = job_option("Repeat this job and the jobs that need it."),
    debug: bool = typer.Option(False, "--debug", "-d", help="Write debug logs."),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Repeat a run, its failed jobs, or one job, with the same commit."""
    only_one(("--failed", failed), ("--job", job is not None))
    ci = ci_context.select(repo, account, profile, changes=True)
    body = {"enable_debug_logging": True} if debug else {}
    if job is not None:
        if run is not None:
            _job_and_run(ci, job, run)
        started = ci.start("jobs", ci_context.job_id(job), "rerun", body=body)
        what = f"job {job}"
    else:
        chosen = ci_context.pick_run(
            ci,
            run,
            describe=render.run_choice,
            wanted=lambda item: render.finished(item) and (not failed or not render.passed(item)),
            none="No finished runs",
        )
        started = ci.start("runs", chosen, "rerun-failed-jobs" if failed else "rerun", body=body)
        what = f"the failed jobs of run {chosen}" if failed else f"run {chosen}"
    show_started(started, f"Repeating {what} as attempt {started.get('run_attempt')}")


@app.command("cancel")
@ci_command
def run_cancel(
    run: str | None = run_argument(),
    force: bool = typer.Option(
        False, "--force", help="Stop the jobs at once, without their clean-up steps."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Stop a run."""
    ci = ci_context.select(repo, account, profile, changes=True)
    chosen = ci_context.pick_run(
        ci,
        run,
        describe=render.run_choice,
        wanted=lambda item: not render.finished(item),
        none="No runs in progress",
    )
    ci.post("runs", chosen, "force-cancel" if force else "cancel")
    output.success(f"Asked run {chosen} of {ci.full_name} to stop")


@app.command("delete")
@ci_command
def run_delete(
    run: str | None = run_argument(),
    only_logs: bool = typer.Option(False, "--logs", help="Delete only its logs, and keep the run."),
    yes: bool = yes_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Delete a finished run with its logs and artifacts; a record of it stays.

    Only an Admin of the Git repository can, as a signed-in person: no token can.
    """
    ci = ci_context.select(repo, account, profile, changes=True)
    chosen = ci_context.pick_run(
        ci,
        run,
        describe=render.run_choice,
        wanted=render.finished,
        none="No finished runs",
    )
    what = f"the logs of run {chosen}" if only_logs else f"run {chosen}"
    confirm(f"Delete {what} of {ci.full_name}?", yes=yes, what="Deleting a run or its logs")
    ci.delete("runs", chosen, *(("logs",) if only_logs else ()))
    output.success(f"Deleted {what} of {ci.full_name}")


# ── review ───────────────────────────────────────────────────────────────────


@app.command("review")
@ci_command
def run_review(
    run: str | None = run_argument(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Open the page where a person approves or rejects what a run waits for.

    Only a person can decide, and only there: no command and no token can.
    """
    ci = ci_context.select(repo, account, profile)
    chosen = ci_context.pick_run(
        ci,
        run,
        describe=render.run_choice,
        wanted=lambda item: item.get("waiting_reason") == "approval",
        none="No runs that wait for an approval",
    )
    found = ci.get("runs", chosen)
    pending = ci.items("runs", chosen, "pending-deployments")
    if not pending and found.get("waiting_reason") != "approval":
        raise CodeError(f"Run {found['id']} does not wait for an approval.", code="NothingToReview")
    url = render.review_url(found, pending)
    show_web(url or web_address(found, what=f"run {found['id']}"))


# ── download ─────────────────────────────────────────────────────────────────


def _not_outside(artifact: dict[str, Any]) -> bool:
    return artifact.get("trust") != "outside"


def _newest(ci: CiContext, name: str) -> list[dict[str, Any]]:
    """The newest artifact called *name* that has not expired, or else the newest one."""
    ours: list[dict[str, Any]] = []

    def keep(item: dict[str, Any]) -> bool:
        if _not_outside(item):
            ours.append(item)
        return _not_outside(item) and not item.get("expired")

    # The first is enough: a name can have thousands.
    found = filtered_items(ci.client, ci.path("artifacts"), {"name": name}, limit=1, keep=keep)
    return found or ours[:1]


@app.command("download")
@ci_command
def run_download(
    run: str | None = run_argument(),
    names: list[str] | None = typer.Option(
        None, "--name", "-n", help="Download the artifact of this name; repeat for several."
    ),
    patterns: list[str] | None = typer.Option(
        None, "--pattern", "-p", help="Download artifacts whose name matches a glob pattern."
    ),
    directory: str = typer.Option(
        ".", "--dir", "-D", help="The directory to download into; it is made if needed."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Download and unpack the artifacts of a run.

    One artifact named with --name goes straight into the directory; several
    each get a folder with their name. Without a run, --name and --pattern take
    the newest artifact of each name in the Git repository that has not expired,
    but never one from a run that came from outside.
    """
    ci = ci_context.select(repo, account, profile)
    if run is None and (names or patterns):
        if patterns:
            found = filtered_items(ci.client, ci.path("artifacts"), limit=None, keep=_not_outside)
        else:
            found = [item for name in dict.fromkeys(names or []) for item in _newest(ci, name)]
        where = ci.full_name
    else:
        chosen = ci_context.pick_run(
            ci, run, describe=render.run_choice, wanted=render.finished, none="No finished runs"
        )
        found = ci.items("runs", chosen, "artifacts")
        where = f"run {chosen}"
    downloads.download(
        ci, found, names=names or [], patterns=patterns or [], directory=directory, where=where
    )
