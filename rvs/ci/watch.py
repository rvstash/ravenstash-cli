"""`rvs ci run watch`: a run's jobs and their logs as they happen.

One loop reads the run every few seconds and, in between, the logs of the
jobs that run: the call that waits is the pause of the loop when one job
runs, and the last call of each round waits when several do. Every line
names its job, because jobs run at the same time. Requests that fail for some
minutes do not end the command, since a run can take hours.
"""

import math
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx2

from .. import output
from ..client import ApiError
from ..identity import COMMAND
from . import logs, render


if TYPE_CHECKING:
    from .context import CiContext


# Log requests a second for all jobs together. With the reads of the run, this
# stays well below what an account may ask for in a minute.
_REQUESTS_PER_SECOND = 5
# A change of the network, or a computer that wakes up, passes within this time.
_LOST_MINUTES = 5


@dataclass
class Watcher:
    """Follows one run; :meth:`follow` returns the run once it has ended."""

    ci: CiContext
    run_id: str
    interval: int
    compact: bool = False
    # Under root --json, nothing but the final object goes to stdout.
    silent: bool = False
    # Whether a line was printed that the stored log may have longer.
    cut: bool = False
    _readers: dict[str, logs.LogReader] = field(default_factory=dict)
    _states: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    # The step whose heading stands above the last line of each job, and its name.
    _heading: dict[str, tuple[str, str] | None] = field(default_factory=dict)
    # Lines that came before the job listed their step; they wait one round for its name.
    _held: dict[str, list[logs.LogLine]] = field(default_factory=dict)
    _review: str | None = None

    def follow(self) -> dict[str, Any]:
        lost: float | None = None
        run: dict[str, Any] = {}
        while True:
            started = time.monotonic()
            try:
                run = self.ci.get("runs", self.run_id)
                jobs = self.ci.items("runs", self.run_id, "jobs")
                self._announce(run, jobs)
                if not render.finished(run):
                    # From now, not from the start of the round: on a slow connection, reading
                    # the state could take the whole interval, and no line would ever come.
                    self._read_logs(time.monotonic() + self.interval)
                # Only after a whole round: the run can be there while a log is not.
                if lost is not None:
                    lost = None
                    output.note("Ravenstash answers again.")
                if render.finished(run):
                    return run
            except (ApiError, httpx2.TransportError) as exc:
                if not _transient(exc):
                    raise
                if lost is None:
                    lost = started
                    output.note(
                        f"Ravenstash did not answer; trying again for {_LOST_MINUTES} minutes."
                    )
                elif time.monotonic() - lost >= _LOST_MINUTES * 60:
                    if not render.finished(run):
                        output.note(
                            "The run goes on without this command. To follow it again, run "
                            f"`{COMMAND} ci run watch {self.run_id}`."
                        )
                    raise
                logs.sleep(self.interval)

    # ── States ───────────────────────────────────────────────────────────────

    def _announce(self, run: dict[str, Any], jobs: list[dict[str, Any]]) -> None:
        for job in jobs:
            ref = str(job["ref"])
            state = (job.get("status"), job.get("conclusion"), job.get("waiting_reason"))
            if self._states.get(ref) == state:
                continue
            # A job of an earlier attempt that did not run again: its log is no news.
            kept = _attempt(job) < _attempt(run) and render.finished(job)
            if job.get("started_at") and not (self.compact or self.silent or kept):
                reader = self._readers.setdefault(ref, logs.LogReader(self.ci, job))
                if render.finished(job):
                    for lines in reader.rest():
                        self._print(reader, lines)
                    self._print(reader, [])
                    if not reader.complete:
                        self._say(
                            f"{job.get('name')} | (the end of this log has not arrived yet; "
                            f"read it later with `{COMMAND} ci run view {run.get('id')} --log`)"
                        )
                        # Nothing more is written now.
                        reader.complete = True
                    if reader.gone:
                        self._say(f"{job.get('name')} | (this log was deleted)")
                    if reader.truncated:
                        self._say(f"{job.get('name')} | ({logs.CUT})")
            self._states[ref] = state
            for line in render.job_lines(job, steps=False):
                self._say(line)
        self._announce_run(run)

    def _announce_run(self, run: dict[str, Any]) -> None:
        state = (run.get("status"), run.get("waiting_reason"), run.get("status_message"))
        if self._states.get("run") != state and not render.finished(run):
            self._states["run"] = state
            if run.get("status_message"):
                self._say(f". {run['status_message']}")
        if run.get("waiting_reason") == "approval" and self._review is None:
            pending = self.ci.items("runs", self.run_id, "pending-deployments")
            self._review = render.review_url(run, pending) or ""
            if self._review:
                self._say(f"  Approve or reject it in the browser: {self._review}")

    # ── Logs ─────────────────────────────────────────────────────────────────

    def _read_logs(self, until: float) -> None:
        """Print new lines of the jobs that run, until it is time to read the run again."""
        while (left := until - time.monotonic()) > 0:
            active = [reader for reader in self._readers.values() if not reader.complete]
            if not active:
                logs.sleep(left)
                return
            began = time.monotonic()
            for position, reader in enumerate(active, start=1):
                wait = 0
                if position == len(active) and not self._held.get(str(reader.job["ref"])):
                    wait = max(math.ceil(min(left, self.interval)), 1) if len(active) == 1 else 1
                self._print(reader, reader.read(wait))
            pause = max(logs.ROUND_SECONDS, len(active) / _REQUESTS_PER_SECOND)
            logs.sleep(pause - (time.monotonic() - began))

    def _print(self, reader: logs.LogReader, lines: list[logs.LogLine]) -> None:
        ref = str(reader.job["ref"])
        held = self._held.get(ref, [])
        # They stay here until they are written: asking for the name of a step can fail.
        lines = self._held[ref] = [*held, *lines]
        waiting: list[logs.LogLine] = []
        if not held:
            # The first line of a step can come before the job lists the step: its name
            # comes a moment later, so the lines wait for it, once.
            for position, line in enumerate(lines):
                if reader.step(line.step) is None:
                    lines, waiting = lines[:position], lines[position:]
                    break
        name = str(reader.job.get("name"))
        heading = self._heading.get(ref)
        shown: list[str] = []
        for line in lines:
            # The name, not only the step: a step that just began may have none yet.
            if heading != (now := (line.step, reader.step_name(line.step))):
                heading = now
                shown.append(f"{name} > {now[1]}")
            if line.skipped:
                shown.append(f"{name} | ({line.skipped:,} lines left out; the full log has them)")
            self.cut = self.cut or line.may_be_cut
            text = logs.readable(line)
            if text is not None:
                shown.append(f"{name} | {text}")
        logs.write(shown)
        self._held[ref], self._heading[ref] = waiting, heading

    def _say(self, line: str) -> None:
        if not self.silent:
            logs.write([line])


def _attempt(item: dict[str, Any]) -> int:
    return int(item.get("run_attempt") or 1)


def _transient(exc: Exception) -> bool:
    return not isinstance(exc, ApiError) or exc.status_code == 429 or exc.status_code >= 500
