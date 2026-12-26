"""The Git repository a `rvs ci` command acts on, its API paths, and what its arguments name.

``-R``, ``--account``, and ``--profile`` work as in `rvs code`
(:mod:`rvs.code.selectors`). A run is named by its number or its ``wr_...``
reference, a job by its number or ``wj_...``, a workflow by its file name, its
name, or ``wf_...``, and an environment by its name or ``we_...``. Every write
that starts something carries an ``idempotency_key``, so a retried request
never starts it twice.
"""

import contextlib
import re
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .. import output
from ..api import ci_path
from ..client import ApiError
from ..code import discussion, gitlocal
from ..code.cli import can_choose, choose
from ..code.paging import list_items
from ..code.selectors import RepoContext, select_repository
from ..identity import COMMAND
from .errors import BETA_HINT, NOT_FOUND, CodeError, UsageError


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from ..client import ApiClient


_ALPHABET = "[23456789abcdefghijkmnpqrstuvwxyz]"
RUN_REF_RE = re.compile(rf"wr_{_ALPHABET}{{8,12}}", re.ASCII)
JOB_REF_RE = re.compile(rf"wj_{_ALPHABET}{{8,12}}", re.ASCII)
WORKFLOW_REF_RE = re.compile(rf"wf_{_ALPHABET}{{8,12}}", re.ASCII)
ENVIRONMENT_REF_RE = re.compile(rf"we_{_ALPHABET}{{8,12}}", re.ASCII)
_NUMBER_RE = re.compile(r"[1-9][0-9]{0,15}", re.ASCII)
_WORKFLOW_FILE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9 ._()+-]{0,250}\.ya?ml", re.ASCII)
WORKFLOW_FOLDERS = (".ravenstash/workflows", ".github/workflows")
ACTIVE = "active"

# What the first part of a path names, and the command that lists those that exist.
_NAMED = {
    "runs": ("run", "run list"),
    "jobs": ("job", "run view"),
    "caches": ("cache", "cache list"),
    "workflows": ("workflow", "workflow list --all"),
}

# How many runs a question in the terminal offers, and among how many it looks for them.
_CHOICES = 20
_NEWEST = 100
# How often one of many requests waits until the account may ask again.
_WAITS = 3

RUN_HELP = "The run: its number or wr_... reference. Without one, you choose in the terminal."
JOB_HELP = "The job: its number or wj_... reference."
WORKFLOW_HELP = (
    "The workflow: its file name, its name, or its wf_... reference. Without one, "
    "you choose in the terminal."
)


@dataclass(frozen=True)
class CiContext:
    """The API client and the Git repository of one command."""

    repo: RepoContext

    @property
    def client(self) -> ApiClient:
        return self.repo.client

    @property
    def full_name(self) -> str:
        return self.repo.full_name

    def path(self, *parts: str | int) -> str:
        """``/v0/ci/repositories/<ref>/<parts...>``; each part is one encoded segment."""
        return ci_path("repositories", self.repo.ref, *parts)

    def get(self, *parts: str | int, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """The object at :meth:`path`."""
        with self.naming(*parts):
            answer = self.client.get(self.path(*parts), params=params).json()
        if not isinstance(answer, dict):
            raise ValueError("the CI answer is not an object")
        return answer

    def items(
        self,
        *parts: str | int,
        params: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Up to *limit* items of the listing at :meth:`path` (all without one)."""
        with self.naming(*parts):
            return list_items(self.client, self.path(*parts), params, limit=limit)

    def start(self, *parts: str | int, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """POST a write that starts a run or an attempt, with a new idempotency key."""
        payload = {**(body or {}), "idempotency_key": str(uuid.uuid4())}
        with self.naming(*parts):
            answer = self.client.post(self.path(*parts), json=payload, idempotent=True).json()
        if not isinstance(answer, dict):
            raise ValueError("the CI answer is not an object")
        return answer

    def post(self, *parts: str | int) -> None:
        with self.naming(*parts):
            self.client.post(self.path(*parts))

    def delete(self, *parts: str | int) -> None:
        with self.naming(*parts):
            self.client.delete(self.path(*parts))

    @contextlib.contextmanager
    def naming(self, kind: str | int, *parts: str | int) -> Iterator[None]:
        """Say which run, job, or workflow does not exist; the API only says that something does not."""
        try:
            yield
        except ApiError as exc:
            if exc.code != NOT_FOUND or not parts or kind not in _NAMED:
                raise
            what, command = _NAMED[str(kind)]
            name = f"{what} {parts[0]}"
            if parts[1:2] == ("attempts",):
                name = f"attempt {parts[2]} of {name}"
            raise CodeError(
                f"No {name} in {self.full_name}, or you may not see it.",
                code=NOT_FOUND,
                hint=f"`{COMMAND} ci {command}` shows what there is. {BETA_HINT}",
                http_status=exc.status_code,
            ) from exc


def not_blank(**given: str | None) -> None:
    """Refuse options whose value is blank, as an unset variable of a shell leaves it.

    Where a command only reads, a blank option counts as not given, as in gh. One that
    changes something would do it in another place than the person named.
    """
    for option, value in given.items():
        if value is not None and not value.strip():
            raise UsageError(f"The value of --{option} is empty.")


def select(
    repo: str | None, account: str | None, profile: str | None, *, changes: bool = False
) -> CiContext:
    """The Git repository of a command; one that *changes* something takes no blank option."""
    if changes:
        not_blank(repo=repo, account=account, profile=profile)
    return CiContext(select_repository(repo, account=account, profile=profile))


def patiently[T](request: Callable[[], T]) -> T:
    """The answer to one of many requests; a rate limit is waited for.

    A command can have more to store or to delete than an account may in a minute.
    """
    waits = 0
    while True:
        try:
            return request()
        except ApiError as exc:
            if exc.status_code != 429 or not exc.retry_after or waits == _WAITS:
                raise
            waits += 1
            output.note(f"Too many requests; going on in {exc.retry_after:g} seconds.")
            time.sleep(exc.retry_after)


# ── Runs and jobs ────────────────────────────────────────────────────────────


def _id_or_ref(value: str, pattern: re.Pattern[str], what: str, example: str) -> str:
    text = value.strip()
    if _NUMBER_RE.fullmatch(text) or pattern.fullmatch(text):
        return text
    # "#18" is what a workflow counts: another run than the one with the number 18.
    raise UsageError(
        f'Invalid {what} "{value}": use its number or its {example} reference.',
        hint=f"Run `{COMMAND} ci run list` to see the runs of the Git repository and their IDs.",
    )


def run_id(value: str) -> str:
    """The path segment of a run: its number or its ``wr_...`` reference."""
    return _id_or_ref(value, RUN_REF_RE, "run", "wr_...")


def job_id(value: str) -> str:
    """The path segment of a job: its number or its ``wj_...`` reference."""
    return _id_or_ref(value, JOB_REF_RE, "job", "wj_...")


def pick_run(
    ci: CiContext,
    value: str | None,
    *,
    describe: Callable[[dict[str, Any]], str],
    wanted: Callable[[dict[str, Any]], bool] = lambda run: True,
    none: str = "No runs found",
) -> str:
    """The run *value* names, or in a terminal the one the person chooses.

    Only the newest runs that *wanted* accepts are offered; *none* is the
    message when there is none.
    """
    if value is not None:
        return run_id(value)
    if not can_choose():
        raise UsageError(
            "Without a terminal, pass the run's number.",
            hint=f"Run `{COMMAND} ci run list` to see the runs of the Git repository.",
        )
    newest = ci.items("runs", limit=_NEWEST)
    runs = [run for run in newest if wanted(run)]
    if not runs:
        among = f" among the newest {_NEWEST}" if len(newest) == _NEWEST else ""
        raise CodeError(f"{none}{among} in {ci.full_name}.", code=NOT_FOUND)
    question = "Which run?"
    if len(runs) > _CHOICES:
        question += f" These are the newest {_CHOICES}; for an older one, pass its number."
    return str(runs[choose([describe(run) for run in runs[:_CHOICES]], question)]["id"])


def full_commit(value: str) -> str:
    """A full commit ID, given as one or found by git in the current checkout."""
    found = gitlocal.full_commit(value.strip())
    if found:
        return found
    raise UsageError(
        f"{value} is not a full commit ID, and git cannot find it here.",
        hint="Pass the commit's full ID (40 or 64 hexadecimal digits).",
    )


def principal(ci: CiContext, login: str) -> str:
    """The ``principal_id`` of a handle or ``@me``."""
    return discussion.People(ci.repo).principal(login)


# ── Workflows ────────────────────────────────────────────────────────────────


def workflow_file(workflow: dict[str, Any]) -> str:
    """The file name of a workflow, which also names it in a path."""
    return str(workflow.get("path") or "").rsplit("/", 1)[-1]


def _exists(workflow: dict[str, Any]) -> bool:
    return workflow.get("state") != "deleted"


def _by_name(
    ci: CiContext, name: str, wanted: Callable[[dict[str, Any]], bool] = _exists
) -> dict[str, Any]:
    """The workflow called *name*; of several, one that *wanted* accepts, and an active one."""
    known = [item for item in ci.items("workflows") if _exists(item)]
    # A file name that no path of the API can hold comes here too.
    matches = [item for item in known if workflow_file(item) == name] or [
        item for item in known if str(item.get("name") or "").casefold() == name.casefold()
    ]
    if not matches:
        raise CodeError(
            f"No workflow {name} in {ci.full_name}.",
            code=NOT_FOUND,
            hint=f"Run `{COMMAND} ci workflow list --all` to see them.",
        )
    for preferred in (wanted, lambda item: item.get("state") == ACTIVE):
        if len(matches) > 1:
            matches = [item for item in matches if preferred(item)] or matches
    if len(matches) > 1:
        raise UsageError(
            f"Several workflows of {ci.full_name} are called {name}; pass the file name of one:",
            code="AmbiguousWorkflow",
            lines=[str(item.get("path")) for item in matches],
            details={"matches": [item.get("path") for item in matches]},
        )
    return matches[0]


def workflow_id(
    ci: CiContext, value: str, wanted: Callable[[dict[str, Any]], bool] = _exists
) -> str:
    """The path segment of a workflow: ``wf_...``, its file name, or what its name stands for."""
    text = value.strip()
    for folder in WORKFLOW_FOLDERS:
        text = text.removeprefix("./").removeprefix(f"{folder}/")
    if WORKFLOW_REF_RE.fullmatch(text) or _WORKFLOW_FILE_RE.fullmatch(text):
        return text
    if not text:
        raise UsageError("The workflow cannot be empty.")
    return str(_by_name(ci, text, wanted)["ref"])


def pick_workflow(
    ci: CiContext,
    value: str | None,
    *,
    wanted: Callable[[dict[str, Any]], bool] = _exists,
    none: str = "No workflows found",
) -> str:
    """The workflow *value* names, or in a terminal the one the person chooses."""
    if value is not None:
        return workflow_id(ci, value, wanted)
    if not can_choose():
        raise UsageError(
            "Without a terminal, pass the workflow's file name.",
            hint=f"Run `{COMMAND} ci workflow list` to see them.",
        )
    workflows = [item for item in ci.items("workflows") if wanted(item)]
    if not workflows:
        raise CodeError(f"{none} in {ci.full_name}.", code=NOT_FOUND)
    names = [f"{item.get('name')} ({workflow_file(item)})" for item in workflows]
    return str(workflows[choose(names, "Which workflow?")]["ref"])


# ── Environments ─────────────────────────────────────────────────────────────


def find_environment(ci: CiContext, value: str) -> dict[str, Any]:
    """The environment *value* names: its ``we_...`` reference or its name, in any case."""
    name = value.strip()
    if not name:
        raise UsageError("The environment cannot be empty.")
    if ENVIRONMENT_REF_RE.fullmatch(name):
        return ci.get("environments", name)
    matches = ci.items("environments", params={"name": name}, limit=2)
    for item in matches:
        if str(item.get("name") or "").casefold() == name.casefold():
            return item
    raise CodeError(
        f"No environment {name} in {ci.full_name}.",
        code=NOT_FOUND,
        hint=(
            f"Run `{COMMAND} ci env list` to see them. An environment is made in the web app, "
            "or by the first job that names it."
        ),
    )
