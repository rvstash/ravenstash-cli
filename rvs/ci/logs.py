"""Reading a job's log with the call that waits for new lines.

``GET .../jobs/{job}/log?after=&wait=`` answers at once when it has lines, and
otherwise after at most ``wait`` seconds. A line may come twice: first from
the live stream (``final: false``), which may have gaps, then from the stored
log. :class:`LogReader` gives each line once, in the order of its step, and
says how many lines the live stream left out before one.

A log is text that a workflow wrote, so a terminal gets no escape sequences
from it other than colors.
"""

import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..client import ApiError
from ..code import diffs
from ..safe_text import without_commands
from . import render
from .errors import LOG_EXPIRED


if TYPE_CHECKING:
    from collections.abc import Iterator

    from .context import CiContext


# The longest wait the API takes; it answers before a proxy would give up.
MAX_WAIT_SECONDS = 8
# The log of one job is read at most this often: a call answers at once when
# there are lines, and an account's API requests are counted.
ROUND_SECONDS = 1.0
# Empty answers that end the log of a job which itself has ended.
_EMPTY_ANSWERS_AT_END = 3
# The runner's time at the start of a stored line; the live stream has none, and a message
# of several lines has it only before its first.
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ?", re.ASCII)
_COMMANDS = {
    "##[group]": "",
    "##[command]": "$ ",
    "##[section]": "",
    "##[debug]": "debug: ",
    "##[notice]": "notice: ",
    "##[warning]": "warning: ",
    "##[error]": "error: ",
}
_END_GROUP = "##[endgroup]"
UNKNOWN_STEP = "UNKNOWN STEP"
# A live line ends after 1,024 characters of two bytes; the stored log has all of it.
_LIVE_BYTES = 2048
SHORTENED = "Long lines are cut here, because they came while their job ran"
# The API does not say which of the two it was.
CUT = "the end of this log is missing: the log reached its limit, or its machine was lost"


def sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


@dataclass(frozen=True)
class LogLine:
    """One line of a job's log; *skipped* lines before it never arrived."""

    step: str
    text: str
    final: bool
    skipped: int = 0

    @property
    def may_be_cut(self) -> bool:
        """Whether this is a live line of the greatest length, which is counted in UTF-16."""
        return not self.final and len(self.text.encode("utf-16-le", "replace")) >= _LIVE_BYTES


@dataclass
class LogReader:
    """The log of one job, read forward from its start."""

    ci: CiContext
    job: dict[str, Any]
    complete: bool = False
    truncated: bool = False
    # Whether the log was deleted, as that of a job from an earlier attempt can be.
    gone: bool = False
    _after: str | None = None
    # The highest line number given of each step, and the highest that came again.
    _shown: dict[str, int] = field(default_factory=dict)
    _repeated: dict[str, int] = field(default_factory=dict)
    _steps: dict[str, dict[str, Any]] = field(init=False)
    _asked_again: bool = False
    # Whether the last answer brought a new line, or one that had not come again yet.
    _advanced: bool = False

    def __post_init__(self) -> None:
        self._steps = steps_by_id(self.job)

    def read(self, wait: int = 0) -> list[LogLine]:
        """The lines that came since the last call, after at most *wait* seconds without any."""
        params: dict[str, Any] = {"wait": min(max(wait, 0), MAX_WAIT_SECONDS)}
        if self._after is not None:
            params["after"] = self._after
        try:
            answer = self.ci.get("jobs", self.job["ref"], "log", params=params)
        except ApiError as exc:
            if exc.code != LOG_EXPIRED:
                raise
            self.gone = self.complete = True
            return []
        items = answer.get("items")
        if not isinstance(items, list):
            raise ValueError("the log answer has no items")
        self._advanced = False
        lines = [line for item in items for line in self._new_lines(item)]
        following = answer.get("next")
        if following == self._after:
            self._advanced = False
        elif isinstance(following, str) and following:
            self._after = following
        self.complete = bool(answer.get("complete"))
        self.truncated = self.truncated or bool(answer.get("truncated"))
        self._asked_again = False
        return lines

    def _new_lines(self, item: dict[str, Any]) -> list[LogLine]:
        step = str(item.get("step") or "")
        final = bool(item.get("final"))
        found: list[LogLine] = []
        for number, text in enumerate(item.get("lines") or [], start=int(item["first_line"])):
            shown = self._shown.get(step, 0)
            if number <= shown:
                if number > self._repeated.get(step, 0):
                    self._repeated[step] = number
                    self._advanced = True
                continue
            self._shown[step] = number
            self._advanced = True
            found.append(LogLine(step, str(text), final, skipped=number - shown - 1))
        return found

    def rest(self, wait: int = MAX_WAIT_SECONDS) -> Iterator[list[LogLine]]:
        """Every line up to the end of a job that has ended, answer by answer.

        A log whose end does not come stops after a few answers without anything
        new. A log that is stored meanwhile is read once more from its start: that
        counts as new as long as it goes on.
        """
        empty = 0
        while not self.complete and empty < _EMPTY_ANSWERS_AT_END:
            lines = self.read(wait)
            empty = 0 if self._advanced else empty + 1
            yield lines

    def follow(self) -> Iterator[list[LogLine]]:
        """Every line of a job that may still run, answer by answer, up to its end."""
        while not self.complete and not render.finished(self.job):
            began = time.monotonic()
            yield self.read(MAX_WAIT_SECONDS)
            self._refresh()
            if not render.finished(self.job):
                sleep(ROUND_SECONDS - (time.monotonic() - began))
        yield from self.rest()

    def _refresh(self) -> None:
        """Read the job again, with the state and the steps it has by now."""
        self.job = self.ci.get("jobs", self.job["ref"])
        self._steps = steps_by_id(self.job)

    # ── Steps ────────────────────────────────────────────────────────────────

    def step(self, step: str) -> dict[str, Any] | None:
        """The step *step* of the job, or ``None`` when the job does not list it.

        For a step the job did not have yet, the job is read again, at most
        once for each answer of the log.
        """
        if step not in self._steps and not self._asked_again:
            self._asked_again = True
            self._refresh()
        return self._steps.get(step)

    def step_name(self, step: str) -> str:
        found = self.step(step)
        return str(found.get("name")) if found is not None else UNKNOWN_STEP


def steps_by_id(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(item["id"]): item
        for item in job.get("steps") or []
        if isinstance(item, dict) and item.get("id")
    }


def readable(line: LogLine) -> str | None:
    """A line without the runner's time and marks, for `run watch`; ``None`` for a bare mark."""
    text = _TIME.sub("", line.text, count=1) if line.final else line.text
    if text.startswith(_END_GROUP):
        return None
    for command, shown in _COMMANDS.items():
        if text.startswith(command):
            return shown + text[len(command) :]
    return text


def write(lines: list[str]) -> None:
    """Write log lines to stdout as they are; a terminal gets no escapes other than colors."""
    if not lines:
        return
    text = "".join(line.rstrip("\r\n").replace("\n", " ") + "\n" for line in lines)
    if diffs.stdout_is_terminal():
        # A progress bar rewrites its line with carriage returns.
        text = text.replace("\r", " ")
    diffs.write_text(without_commands(text))
