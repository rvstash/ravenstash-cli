"""`rvs secrets run --watch`: restart the program when its secrets change.

Values are never polled. Every bundle read is an audited read of the values,
so the watch polls metadata instead: the project's ``resolve`` answer, which
writes no audit row, lists the revision of each environment. A bundle answer
names the revision of every environment the read visited: the selected one,
the sources of its includes, and the environments its templates reference, at
any depth. Every change set in one of them raises its revision, so a newer
revision is the signal; only then is the bundle read again, as one audited
read, and the program restarts only when the variables it would receive
differ.

A change set anywhere in a visited environment raises its revision, also in a
folder the selection does not read; that costs one bundle read and no restart.
An access or policy change raises no revision: it only decides whether the
next read succeeds.

The program keeps its values when a read fails or the new values would be
refused; the next revision change tries again. A stop request (Ctrl-C,
SIGTERM, a hangup) ends the watch, and rvs exits with the program's status.
"""

import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

# The signal rules of `spawn_and_wait`, shared rather than copied.
from ..subprocesses import (
    _FORWARDED_SIGNALS,
    _SIGHUP,
    _TERMINAL_SIGNALS,
    _WINDOWS,
    ChildStatus,
    _send,
    _SignalHandlers,
    _signals,
    _start,
    _terminal_state,
)
from .errors import ErrorContext, SecretsError, invalid_response


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from .api import Bundle, SecretsApi
    from .envpolicy import ChildEnvironment


# How long a program has to exit after SIGTERM before a restart kills it.
STOP_TIMEOUT_SECONDS = 10.0
# As PID 1, how often orphans are reaped while the program runs.
_REAP_SECONDS = 0.1
# Signals that end the watch: the program is not started again after them.
_STOP_SIGNALS = frozenset(_signals("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT", "SIGBREAK"))


# ── change detection ──────────────────────────────────────────────────────────


def read_revisions(bundle: Bundle) -> dict[str, int]:
    """The revision of every environment a bundle read visited; refused when absent."""
    revisions = {
        ref: value
        for ref, value in bundle.revision.items()
        if isinstance(ref, str) and ref and isinstance(value, int) and not isinstance(value, bool)
    }
    if not revisions or len(revisions) != len(bundle.revision) or bundle.project_ref is None:
        raise invalid_response("bundle")
    return revisions


def listed_revisions(resolved: Mapping[str, Any]) -> dict[str, int]:
    """The revision of every environment a ``resolve`` answer lists, by reference."""
    entries = resolved.get("environments")
    if not isinstance(entries, list):
        raise invalid_response("project")
    listed: dict[str, int] = {}
    for entry in entries:
        environment = entry.get("environment") if isinstance(entry, dict) else None
        if not isinstance(environment, dict):
            continue
        ref, revision = environment.get("ref"), environment.get("revision")
        if isinstance(ref, str) and isinstance(revision, int) and not isinstance(revision, bool):
            listed[ref] = revision
    return listed


class Revisions:
    """The revisions the running program's values were read at, by environment.

    Revisions only grow, so only a newer one is a change: an answer that lags
    behind the read, or an environment the project no longer lists, is not.
    """

    def __init__(self, read: Mapping[str, int]) -> None:
        self.baseline = dict(read)

    def read_at(self, read: Mapping[str, int]) -> None:
        """Record a successful read, which may have visited other environments."""
        self.baseline = dict(read)

    def changed(self, listed: Mapping[str, int]) -> bool:
        return any(listed.get(ref, revision) > revision for ref, revision in self.baseline.items())

    def seen(self, listed: Mapping[str, int]) -> None:
        """Wait for the next change after a read that failed."""
        self.baseline = {
            ref: max(revision, listed.get(ref, revision)) for ref, revision in self.baseline.items()
        }


def _problem(exc: Exception, context: ErrorContext) -> str:
    """What went wrong, in the copy `rvs secrets` uses; never a response body."""
    import httpx2 as httpx

    from ..auth.control import FederationError
    from ..auth.stores import StoreError
    from ..client import ApiError, RequestTooLargeError
    from .errors import describe_api_error

    if isinstance(exc, ApiError):
        return describe_api_error(exc, context)
    if isinstance(exc, httpx.TransportError):
        return f"Could not reach the Ravenstash API ({type(exc).__name__})."
    if isinstance(exc, (SecretsError, RequestTooLargeError, FederationError, StoreError)):
        return str(exc)
    return f"Unexpected {type(exc).__name__}."


@dataclass
class SecretsWatch:
    """Polls the revisions of the visited environments; reads values only after a change.

    Every failure keeps the program running with the values it has: a watch
    that stopped rvs would leave the program without its supervisor.
    """

    api: SecretsApi
    project_ref: str
    context: ErrorContext
    read: Callable[[], Bundle]
    prepare: Callable[[Bundle], ChildEnvironment]
    current: ChildEnvironment
    revisions: Revisions
    interval: float
    delay: float = field(init=False)
    failing: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self.delay = self.interval

    def check(self) -> ChildEnvironment | None:
        """Poll once; return the program's new environment when it must restart."""
        from .. import output

        self.delay = self.interval
        try:
            listed = listed_revisions(self.api.resolve(self.project_ref))
        except Exception as exc:
            retry_after = getattr(exc, "retry_after", None)
            if isinstance(retry_after, (int, float)) and retry_after > self.interval:
                self.delay = float(retry_after)
            if not self.failing:
                output.warn(
                    f"Cannot check the secrets for changes: {_problem(exc, self.context)} The "
                    f"program keeps running; rvs tries again every {self.delay:g} seconds."
                )
            self.failing = True
            return None
        if self.failing:
            output.note("Checking the secrets for changes again.")
            self.failing = False
        if not self.revisions.changed(listed):
            return None
        try:
            bundle = self.read()
            read_at = read_revisions(bundle)
        except Exception as exc:
            self.revisions.seen(listed)
            output.warn(
                f"The secrets changed, but reading them failed: {_problem(exc, self.context)} "
                "The program keeps its values."
            )
            return None
        self.revisions.read_at(read_at)
        try:
            child = self.prepare(bundle)
        except SecretsError as exc:
            output.warn(f"The secrets changed, but the program is not restarted: {exc}")
            return None
        if child.variables == self.current.variables:
            return None
        self.current = child
        return child


# ── the program ───────────────────────────────────────────────────────────────


def start_program(
    argv: Sequence[str], env: Mapping[str, str] | Mapping[bytes, bytes]
) -> subprocess.Popen[bytes]:
    """Start *argv* without waiting; `SpawnError` when it cannot start (127 or 126)."""
    return _start(argv, env)


class Watch[Environment](Protocol):
    """What `supervise` asks between waits: how long to wait, and whether to restart."""

    @property
    def delay(self) -> float: ...

    def check(self) -> Environment | None: ...


@dataclass
class _State:
    process: subprocess.Popen[bytes] | None = None
    pending: list[int] = field(default_factory=list[int])
    stopping: bool = False


def _wait(process: subprocess.Popen[bytes], timeout: float, *, as_init: bool) -> int | None:
    """The program's return code once it exits within *timeout* seconds, else ``None``.

    As PID 1, orphans re-parented to rvs are reaped while it waits.
    """
    if not as_init:
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
    deadline = time.monotonic() + timeout
    while process.returncode is None:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return process.wait()
        if pid == process.pid:
            process.returncode = os.waitstatus_to_exitcode(status)
        elif pid == 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(_REAP_SECONDS, remaining))
    return process.returncode


def _stop(process: subprocess.Popen[bytes], *, as_init: bool, timeout: float) -> int:
    """Stop the program for a restart: SIGTERM, then SIGKILL after *timeout* seconds.

    Windows has no signal a console program can handle without its own process
    group, which would cut it off from Ctrl-C, so the program is ended at once.
    """
    if _WINDOWS:
        if process.poll() is None:
            process.terminate()
        return process.wait()
    _send(process, signal.SIGTERM, as_init=as_init)
    returncode = _wait(process, timeout, as_init=as_init)
    if returncode is None:
        _send(process, signal.SIGKILL, as_init=as_init)
        returncode = _wait(process, float("inf"), as_init=as_init)
    assert returncode is not None
    return returncode


def supervise[Environment](
    start: Callable[[Environment], subprocess.Popen[bytes]],
    first: Environment,
    watch: Watch[Environment],
    *,
    restarting: Callable[[], None],
    stop_timeout: float = STOP_TIMEOUT_SECONDS,
) -> ChildStatus:
    """Run the program, restarting it with each environment *watch* returns.

    Signals follow the rules of `spawn_and_wait`: what the terminal already
    delivered is not sent again, SIGTERM, SIGUSR1 and SIGUSR2 are forwarded,
    and as PID 1 rvs reaps orphans. A stop request also ends the watch: the
    program is not started again, and rvs returns its status once it exits,
    as it does when the program exits on its own.
    """
    state = _State()
    as_init = not _WINDOWS and os.getpid() == 1
    had_terminal = not _WINDOWS and _terminal_state() is not None
    leads_session = not _WINDOWS and os.getsid(0) == os.getpid()

    def relay(signum: int, _frame: object) -> None:
        if signum in _STOP_SIGNALS:
            state.stopping = True
        if _WINDOWS:
            return  # The console delivers Ctrl-C and Ctrl-Break to the program too.
        if signum in _TERMINAL_SIGNALS and not (signum == _SIGHUP and leads_session):
            terminal = _terminal_state()
            if terminal == "foreground":
                return  # The terminal already delivered it to the program.
            if terminal is None and had_terminal and signum == _SIGHUP:
                return  # A hangup, which the shell or the kernel passes on.
        if state.process is None:
            state.pending.append(signum)
        else:
            _send(state.process, signum, as_init=as_init)

    def launch(environment: Environment) -> subprocess.Popen[bytes]:
        process = start(environment)
        state.process = process
        for signum in state.pending:
            _send(process, signum, as_init=as_init)
        state.pending.clear()
        return process

    handled = (
        _signals("SIGINT", "SIGBREAK") if _WINDOWS else (*_TERMINAL_SIGNALS, *_FORWARDED_SIGNALS)
    )
    with _SignalHandlers(handled, relay):
        process = launch(first)
        while True:
            returncode = _wait(process, watch.delay, as_init=as_init)
            if returncode is not None:
                return ChildStatus.from_returncode(returncode)
            if state.stopping:
                continue
            environment = watch.check()
            if environment is None or state.stopping:
                continue
            returncode = _wait(process, 0, as_init=as_init)
            if returncode is not None:
                return ChildStatus.from_returncode(returncode)
            restarting()
            returncode = _stop(process, as_init=as_init, timeout=stop_timeout)
            state.process = None
            if state.stopping:
                return ChildStatus.from_returncode(returncode)
            process = launch(environment)


__all__ = [
    "STOP_TIMEOUT_SECONDS",
    "Revisions",
    "SecretsWatch",
    "listed_revisions",
    "read_revisions",
    "start_program",
    "supervise",
]
