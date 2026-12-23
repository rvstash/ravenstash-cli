"""`rvs secrets run --watch`: restart the program when its secrets change.

Values are never polled. Every bundle read is an audited read of the values,
so the watch polls metadata instead: ``POST /revisions``, which writes no audit
row, lists the revision of each environment it is asked about, and says how
long to wait before the next poll (``poll_after_seconds``, a floor for the
interval). A bundle answer names the revision of every environment the read
visited: the selected one, the sources of its includes, and the environments
its templates reference, at any depth. Every change set in one of them raises
its revision, so a newer revision is the signal; only then is the bundle read
again, as one audited read, and the program restarts only when the variables
it would receive differ. That read sends the previous read's ETag
(``if_none_match``): when nothing it covers changed after all, the service
answers ``not_modified`` without reading or auditing a value.

A change set anywhere in a visited environment raises its revision, also in a
folder the selection does not read; that costs one bundle read and no restart.
An access or policy change raises no revision: it only decides whether the
next read succeeds.

A protected environment can ask for permission in the browser again before that
read. The program never waits for the answer: the watch shows the address once,
without opening a browser, follows the request at each check, and reads the
secrets when it is allowed. That read can need another permission, which is
shown the same way. A request that is denied, expires, or is ended waits for
the next revision change.

The program keeps its values when a read fails or the new values would be
refused. A read that fails for a reason that passes, such as a network error,
a rate limit, a server error, a temporary sign-in failure, or a credential
store that is locked or does not answer, is tried again at the next check; any other
failure waits for the next revision change. While checks fail, they come less
often, up to every five minutes. A stop request (Ctrl-C, SIGTERM, a hangup)
ends the watch, and rvs exits with the program's status.

On Windows a restart ends the program and the processes it started. On POSIX
the program receives SIGTERM, and stopping the processes it started is its
own work, as under any supervisor that signals one process.
"""

import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from ..identity import COMMAND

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
    child_environment,
)
from .errors import NOT_FOUND, ErrorContext, SecretsError, invalid_response


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from ..permissions import PermissionRequest
    from .api import Bundle, SecretsApi
    from .envpolicy import ChildEnvironment


# How long a program has to exit after SIGTERM before a restart kills it.
STOP_TIMEOUT_SECONDS = 10.0
# As PID 1, how often orphans are reaped while the program runs.
_REAP_SECONDS = 0.1
# The longest wait between checks while they fail, Retry-After included.
BACKOFF_MAX_SECONDS = 300.0
_KEEPS_VALUES = "The program keeps its values until the next change."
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


@dataclass(frozen=True)
class Listed:
    """One ``POST /revisions`` answer for the watched project.

    ``revisions`` and ``slugs`` hold the environments it lists by reference;
    ``found`` is false when the project was left out (deleted, or no access).
    """

    revisions: dict[str, int]
    slugs: dict[str, str]
    poll_after: float
    found: bool = True


def listed_revisions(answer: Mapping[str, Any], project_ref: str) -> Listed:
    """The revision of every environment a ``/revisions`` answer lists for *project_ref*."""
    items = answer.get("items")
    if not isinstance(items, list):
        raise invalid_response("revisions answer")
    poll_after = answer.get("poll_after_seconds")
    wait = (
        float(poll_after)
        if isinstance(poll_after, (int, float)) and not isinstance(poll_after, bool)
        else 0.0
    )
    wait = min(max(wait, 0.0), BACKOFF_MAX_SECONDS)
    for item in items:
        project = item.get("project") if isinstance(item, dict) else None
        if not isinstance(project, dict) or project.get("ref") != project_ref:
            continue
        revisions: dict[str, int] = {}
        slugs: dict[str, str] = {}
        environments = item.get("environments")
        for environment in environments if isinstance(environments, list) else []:
            if not isinstance(environment, dict):
                continue
            ref, revision = environment.get("ref"), environment.get("revision")
            if not isinstance(ref, str) or not ref:
                continue
            if isinstance(revision, int) and not isinstance(revision, bool):
                revisions[ref] = revision
            slug = environment.get("slug")
            if isinstance(slug, str) and slug:
                slugs[ref] = slug
        return Listed(revisions, slugs, wait)
    return Listed({}, {}, wait, found=False)


def watched(api: SecretsApi, project_ref: str, environments: Sequence[str]) -> Listed:
    """The revisions of *environments*; refused when the project cannot be watched."""
    listed = listed_revisions(api.revisions(project_ref, environments), project_ref)
    if not listed.found:
        raise SecretsError(
            f"Cannot watch project {project_ref}: it is not visible to this credential any "
            "more, or it was deleted.",
            code=NOT_FOUND,
        )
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


def _passes(exc: Exception) -> bool:
    """Whether a failure may pass by itself.

    These are the network, a rate limit, the server, a temporary sign-in failure
    (a workload exchange that would exit with status 75), and a credential store
    that does not answer or is locked.
    """
    import httpx2 as httpx

    from ..auth.control import FederationError
    from ..auth.stores import StoreError
    from ..client import ApiError

    if isinstance(exc, (httpx.TransportError, StoreError)):
        return True
    if isinstance(exc, FederationError):
        return exc.retryable
    return isinstance(exc, ApiError) and (exc.status_code in {408, 429} or exc.status_code >= 500)


def _problem(exc: Exception, context: ErrorContext) -> str:
    """What went wrong, in the copy `rvs secrets` uses; never a response body."""
    import httpx2 as httpx

    from ..auth.control import FederationError
    from ..auth.stores import StoreError
    from ..client import ApiError, RequestTooLargeError
    from ..permissions import CliPermissionError
    from .errors import describe_api_error

    if isinstance(exc, ApiError):
        return describe_api_error(exc, context)
    if isinstance(exc, httpx.TransportError):
        return f"Could not reach the Ravenstash API ({type(exc).__name__})."
    if isinstance(
        exc, (SecretsError, CliPermissionError, RequestTooLargeError, FederationError, StoreError)
    ):
        return str(exc)
    return f"Unexpected {type(exc).__name__}."


@dataclass
class SecretsWatch:
    """Polls the revisions of the visited environments; reads values only after a change.

    Every failure keeps the program running with the values it has: a watch
    that stopped rvs would leave the program without its supervisor. Each
    failed check in a row doubles the wait before the next, up to
    `BACKOFF_MAX_SECONDS`, and each kind of failure is reported once.
    """

    api: SecretsApi
    project_ref: str
    context: ErrorContext
    # Reads the bundle again; the argument is the ETag of the last read, if any.
    read: Callable[[str | None], Bundle]
    prepare: Callable[[Bundle], ChildEnvironment]
    current: ChildEnvironment
    revisions: Revisions
    interval: float
    etag: str | None = None
    # The service's ``poll_after_seconds``: no check comes sooner.
    poll_after: float = 0.0
    delay: float = field(init=False)
    failing: bool = field(default=False, init=False)
    read_failing: bool = field(default=False, init=False)
    failures: int = field(default=0, init=False)
    unlisted: frozenset[str] = field(default=frozenset(), init=False)
    # The permission a read waits for, and the revisions that read was for.
    permission: PermissionRequest | None = field(default=None, init=False)
    asked_at: dict[str, int] = field(default_factory=dict[str, int], init=False)
    # The permissions asked for since the last read that ended, by their codes.
    asked: set[str] = field(default_factory=set[str], init=False)

    def __post_init__(self) -> None:
        self.delay = self._steady()
        self.api.asks_permission = False

    def _steady(self) -> float:
        return max(self.interval, self.poll_after)

    def _failed(self, exc: Exception) -> None:
        self.failures += 1
        self.delay = min(self._steady() * 2 ** (self.failures - 1), BACKOFF_MAX_SECONDS)
        retry_after = getattr(exc, "retry_after", None)
        if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool):
            self.delay = max(self.delay, min(float(retry_after), BACKOFF_MAX_SECONDS))

    def _succeeded(self) -> None:
        self.failures = 0
        self.delay = self._steady()

    def _give_up(self, listed: Mapping[str, int]) -> None:
        """Wait for a change after *listed*, and ask anew then."""
        self.permission = None
        self.asked.clear()
        self.revisions.seen(listed)

    def _ask(self, exc: Exception, listed: Mapping[str, int]) -> bool:
        """Show the permission a refused read needs; false when *exc* is another failure."""
        from .. import output
        from ..client import ApiError
        from ..permissions import (
            MAX_QUESTIONS,
            PERMISSION_REQUIRED,
            CliPermissionError,
            permission_request,
        )
        from .errors import permission_prompt

        if not isinstance(exc, ApiError) or exc.code != PERMISSION_REQUIRED:
            return False
        try:
            request = permission_request(exc, self.api.client)
        except CliPermissionError as invalid:
            self._give_up(listed)
            output.warn(f"The secrets changed, but reading them failed: {invalid} {_KEEPS_VALUES}")
            return True
        if request is None:
            return False
        if request.code in self.asked or len(self.asked) >= MAX_QUESTIONS:
            self._give_up(listed)
            output.warn(
                f"The secrets changed, but reading them still needs a permission: {request.url} "
                f"{_KEEPS_VALUES}"
            )
            return True
        self.asked.add(request.code)
        prompt = permission_prompt(exc, request, self.context)
        self.permission, self.asked_at = request, dict(listed)
        output.warn("The secrets changed, but reading them needs your permission in the browser.")
        output.status(
            f"{prompt.subject} Allow this device to {prompt.use}: {request.url}",
            fields=request.fields(),
        )
        output.note("The program keeps its values until then.")
        return True

    def _allowed(self, request: PermissionRequest) -> bool:
        """Whether *request* is allowed now; one that is over waits for the next change."""
        from .. import output
        from ..permissions import (
            ALLOWED,
            PENDING,
            allowed_message,
            not_allowed,
            permission_status,
        )

        try:
            found = permission_status(self.api.client, request)
        except Exception as exc:
            # Without an answer the request stands as it did, unless the API refuses to say.
            if _passes(exc):
                self._failed(exc)
                return False
            self._give_up(self.asked_at)
            output.warn(f"{_problem(exc, self.context)} {_KEEPS_VALUES}")
            return False
        self._succeeded()
        if found.status == PENDING:
            return False
        if found.status == ALLOWED:
            self.permission = None
            output.note(allowed_message(found))
            return True
        self._give_up(self.asked_at)
        output.warn(f"{not_allowed(found.status, request)} {_KEEPS_VALUES}")
        return False

    def check(self) -> ChildEnvironment | None:
        """Poll once; return the program's new environment when it must restart."""
        from .. import output

        if self.permission is not None and not self._allowed(self.permission):
            return None
        try:
            answer = listed_revisions(
                self.api.revisions(self.project_ref, sorted(self.revisions.baseline)),
                self.project_ref,
            )
        except Exception as exc:
            self._failed(exc)
            if not self.failing:
                output.warn(
                    f"Cannot check the secrets for changes: {_problem(exc, self.context)} The "
                    f"program keeps running; {COMMAND} tries again in {self.delay:g} seconds, then "
                    "less often while the check fails."
                )
            self.failing = True
            return None
        if self.failing:
            output.note("Checking the secrets for changes again.")
            self.failing = False
        self.poll_after = answer.poll_after
        listed = answer.revisions
        self._warn_unlisted(listed)
        if not self.revisions.changed(listed):
            self._succeeded()
            return None
        try:
            bundle = self.read(self.etag)
            read_at = self._read_at(bundle)
        except Exception as exc:
            if self._ask(exc, listed):
                self._succeeded()
                self.read_failing = False
                return None
            if _passes(exc):
                # The change is still there at the next check, which reads again.
                self._failed(exc)
                if not self.read_failing:
                    output.warn(
                        f"The secrets changed, but reading them failed: "
                        f"{_problem(exc, self.context)} The program keeps its values; "
                        f"{COMMAND} tries again in {self.delay:g} seconds."
                    )
                self.read_failing = True
                return None
            self._give_up(listed)
            self.read_failing = False
            self._succeeded()
            output.warn(
                f"The secrets changed, but reading them failed: {_problem(exc, self.context)} "
                f"{_KEEPS_VALUES}"
            )
            return None
        self._succeeded()
        if self.read_failing:
            output.note("Read the changed secrets.")
            self.read_failing = False
        self.revisions.read_at(read_at)
        self.asked.clear()
        if bundle.not_modified:
            return None
        self.etag = bundle.etag
        try:
            child = self.prepare(bundle)
        except SecretsError as exc:
            output.warn(f"The secrets changed, but the program is not restarted: {exc}")
            return None
        if child.variables == self.current.variables:
            return None
        self.current = child
        return child

    def _read_at(self, bundle: Bundle) -> dict[str, int]:
        """The revisions a read was at; ``not_modified`` keeps those of the last read."""
        if not bundle.not_modified:
            return read_revisions(bundle)
        revisions = {
            ref: value
            for ref, value in bundle.revision.items()
            if isinstance(ref, str) and isinstance(value, int) and not isinstance(value, bool)
        }
        return revisions or dict(self.revisions.baseline)

    def _warn_unlisted(self, listed: Mapping[str, int]) -> None:
        """Warn once when a visited environment drops out of the project's answer."""
        from .. import output

        unlisted = frozenset(ref for ref in self.revisions.baseline if ref not in listed)
        if new := sorted(unlisted - self.unlisted):
            noun = "environment" if len(new) == 1 else "environments"
            output.warn(
                f"The project no longer lists the {noun} {', '.join(new)}: deleted, or your "
                "access changed. The program keeps its values."
            )
        self.unlisted = unlisted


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
    group, which would cut it off from Ctrl-C, so the program is ended at once,
    with the processes it started.
    """
    if _WINDOWS:
        if process.poll() is None:
            _end_tree(process)
        return process.wait()
    _send(process, signal.SIGTERM, as_init=as_init)
    returncode = _wait(process, timeout, as_init=as_init)
    if returncode is None:
        _send(process, signal.SIGKILL, as_init=as_init)
        returncode = _wait(process, float("inf"), as_init=as_init)
    assert returncode is not None
    return returncode


def _end_tree(process: subprocess.Popen[bytes]) -> None:
    """End a Windows program and every process it started.

    TerminateProcess ends one process: `npm start` runs npm.cmd in cmd.exe,
    which starts node, and ending cmd.exe alone leaves node running with the
    old values. taskkill /T follows the parent of each process. rvs holds the
    program's handle, so its process ID is not reused meanwhile.
    """
    root = os.environ.get("SystemRoot") or os.environ.get("windir")
    taskkill = os.path.join(root, "System32", "taskkill.exe") if root else None
    if taskkill is not None and os.path.isfile(taskkill):
        try:
            subprocess.run(
                [taskkill, "/T", "/F", "/PID", str(process.pid)],
                env=child_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        except OSError, subprocess.SubprocessError:
            pass
    if process.poll() is None:
        process.terminate()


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
        try:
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
        except BaseException:
            # rvs is ending unexpectedly, as when writing a note fails: never leave the
            # program running without its supervisor.
            if state.process is not None and state.process.poll() is None:
                _stop(state.process, as_init=as_init, timeout=stop_timeout)
            raise


__all__ = [
    "BACKOFF_MAX_SECONDS",
    "STOP_TIMEOUT_SECONDS",
    "Listed",
    "Revisions",
    "SecretsWatch",
    "listed_revisions",
    "read_revisions",
    "start_program",
    "supervise",
    "watched",
]
