"""How `rvs ci` shows runs and jobs: states, durations, and the lines of a run.

A state is always a word, never a mark or a color alone. The sentences that
say why something waits or failed are the server's ``status_message``.
"""

from typing import Any

from .. import output
from ..code.browse import is_web_address
from ..code.discussion import elapsed, fuzzy_ago, login, print_line
from ..identity import COMMAND
from .errors import problem_line


COMPLETED = "completed"
# The conclusions that count as passed, as for a required check.
PASSED = frozenset({"success", "neutral", "skipped"})
_FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
_WAITING = frozenset({"queued", "waiting", "requested", "pending"})


def finished(item: dict[str, Any]) -> bool:
    return item.get("status") == COMPLETED


def passed(item: dict[str, Any]) -> bool:
    return item.get("conclusion") in PASSED


def failed(item: dict[str, Any]) -> bool:
    """Whether a run, job, or step ended with a failure (a cancelled one did not)."""
    return item.get("conclusion") in _FAILED


def state(item: dict[str, Any]) -> str:
    """The word for a run's, job's, or step's state: its conclusion once it has one."""
    value = item.get("conclusion") or item.get("status") or "unknown"
    return str(value).replace("_", " ")


def mark(item: dict[str, Any]) -> str:
    if item.get("conclusion") == "success":
        return "✓"
    if failed(item):
        return "X"
    if item.get("conclusion"):
        return "-"
    return "." if item.get("status") in _WAITING else "*"


def run_elapsed(run: dict[str, Any]) -> str:
    if not run.get("run_started_at"):
        return ""
    return elapsed(run["run_started_at"], run.get("updated_at") if finished(run) else None)


def one_line(value: object) -> str:
    """A name or a title on one line: a workflow or a commit can put breaks into it."""
    return " ".join(str(value or "").split())


def name(item: dict[str, Any]) -> str:
    """The name of a run, a job, or a step, on one line."""
    return one_line(item.get("name"))


def run_title(run: dict[str, Any]) -> str:
    return one_line(run.get("display_title")) or name(run)


def run_choice(run: dict[str, Any]) -> str:
    """One run in a question: state, title, workflow, branch, number."""
    where = f" [{run['head_branch']}]" if run.get("head_branch") else ""
    return (
        f"{mark(run)} {state(run)}  {run_title(run)}, {name(run)}{where} "
        f"{fuzzy_ago(run.get('created_at'))} ({run.get('id')})"
    )


def job_line(job: dict[str, Any]) -> str:
    took = elapsed(job.get("started_at"), job.get("completed_at"))
    time = (f" in {took}" if finished(job) else f", {took}") if took else ""
    word = "" if job.get("conclusion") == "success" else f": {state(job)}"
    return f"{mark(job)} {job.get('name')}{word}{time} (ID {job.get('id')})"


def job_lines(job: dict[str, Any], *, steps: bool) -> list[str]:
    """A job, why it waits or failed, and its steps; without *steps* only the failed ones."""
    lines = [job_line(job)]
    if job.get("status_message"):
        lines.append(f"  {job['status_message']}")
    for step in job.get("steps") or []:
        if not steps and not failed(step):
            continue
        word = "" if step.get("conclusion") == "success" else f": {state(step)}"
        lines.append(f"  {mark(step)} {step.get('name')}{word}")
    return lines


def reviewer(value: object) -> str:
    """The name of an environment's reviewer, a person or a Team."""
    if not isinstance(value, dict):
        return "?"
    who = value.get("reviewer")
    if not isinstance(who, dict):
        return str(who or "?")
    for key in ("handle", "name", "display_label"):
        if who.get(key):
            return str(who[key])
    return login(who)


def run_lines(run: dict[str, Any]) -> list[str]:
    """The head of `run view`: state, title, trigger, commit, and what the server says."""
    actor = run.get("triggering_actor") or run.get("actor")
    trigger = [f"Triggered by {run.get('event')}"]
    if actor:
        trigger.append(f"from {login(actor)}")
    trigger.append(fuzzy_ago(run.get("created_at")))
    where = [
        str(part)
        for part in (
            run.get("head_branch"),
            str(run.get("head_sha") or "")[:7],
            f"attempt {run.get('run_attempt')}" if int(run.get("run_attempt") or 1) > 1 else None,
            run_elapsed(run),
        )
        if part
    ]
    lines = [
        f"{mark(run)} {state(run)}  {run_title(run)}",
        f"{run.get('name')} #{run.get('run_number')} ({run.get('id')})",
        " ".join(part for part in trigger if part),
        " • ".join(where),
    ]
    if run.get("trust") == "outside":
        lines.append("From outside: this run comes from a fork, and its jobs get no secrets.")
    if run.get("status_message"):
        lines.append(str(run["status_message"]))
    return lines


def pending_lines(run: dict[str, Any], pending: list[dict[str, Any]]) -> list[str]:
    """Which environments a run waits for, who can decide, and the page to do it."""
    lines: list[str] = []
    for item in pending:
        environment = item.get("environment") or {}
        names = ", ".join(reviewer(entry) for entry in item.get("reviewers") or [])
        minutes = int(item.get("wait_timer") or 0)
        waits = [
            part
            for part in (
                f"reviewers: {names}" if names else "",
                f"wait time: {minutes} minute{'' if minutes == 1 else 's'}" if minutes else "",
            )
            if part
        ]
        lines.append(f"{environment.get('name')}{f' ({"; ".join(waits)})' if waits else ''}")
    if review_url(run, pending):
        lines.append(f"Approve or reject it in the browser: `{COMMAND} ci run review {run['id']}`")
    return lines


def review_url(run: dict[str, Any], pending: list[dict[str, Any]]) -> str | None:
    """The page where a person decides about a waiting run, when the server names one."""
    for item in (*pending, run):
        url = item.get("review_url")
        if is_web_address(url):
            return url
    return None


def annotation_lines(job: dict[str, Any], annotations: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in annotations:
        level = str(item.get("annotation_level") or "notice")
        title = f"{item['title']}: " if item.get("title") else ""
        message, *more = str(item.get("message") or "").splitlines() or [""]
        lines.append(f"{level}: {title}{message}")
        lines += [f"    {line}" for line in more]
        # One that belongs to no line of a file has the line 0, and a folder as its path.
        place = f" {item.get('path')}:{item['start_line']}" if item.get("start_line") else ""
        lines.append(f"  {job.get('name')}{place}")
    return lines


def section(title: str, lines: list[str]) -> None:
    """Print *lines* under a heading, or nothing without lines."""
    if not lines:
        return
    print_line()
    print_line(title)
    for line in lines:
        print_line(line)


def problems(run: dict[str, Any], kind: str) -> list[str]:
    """The ``errors`` of a workflow file (a run without jobs) or the ``notes`` about it."""
    return [problem_line(item) for item in run.get(kind) or []]


def size(value: object) -> str:
    return output.decimal_bytes(value) if isinstance(value, int) else ""
