"""Child processes launched by rvs: their environment, signals, and exit status.

Every wrapped tool runs through `spawn_and_wait`, and its status reaches the
shell through `exit_like`:

- The child stays in rvs's process group, so the terminal delivers Ctrl-C and
  Ctrl-\\ to both processes once. rvs ignores those signals while it is in the
  terminal's foreground process group, and a hangup after its terminal has
  gone; it forwards them otherwise (CI, containers, supervisors, background
  jobs). When rvs leads the session, the kernel sends a hangup's SIGHUP to rvs
  alone, so rvs always forwards SIGHUP.
- SIGTERM, SIGUSR1 and SIGUSR2 are always forwarded. As PID 1, rvs reaps every
  orphan while it waits, so `docker stop` reaches the tool.
- A tool that dies from a signal makes rvs die from the same signal, after the
  caller's cleanup has run, so shells and scripts see what they would have seen
  without rvs (a Ctrl-C ends a shell loop).

Wrappers that keep credentials on disk run inside `terminate_after_cleanup`, so a
SIGTERM or hangup before the tool starts also removes them before rvs dies.
"""

import os
import signal
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, NoReturn


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence


_WINDOWS = os.name == "nt"
_STATUS_CONTROL_C_EXIT = 0xC000013A


def _signals(*names: str) -> tuple[int, ...]:
    return tuple(getattr(signal, name) for name in names if hasattr(signal, name))


# Delivered by the terminal to its whole foreground process group.
_TERMINAL_SIGNALS = _signals("SIGINT", "SIGQUIT", "SIGHUP")
# Sent to one process, so the child only receives them through rvs.
_FORWARDED_SIGNALS = _signals("SIGTERM", "SIGUSR1", "SIGUSR2")
# Signals whose default action writes a core file: rvs exits 128+N instead of
# dumping its own core next to the tool's.
_CORE_SIGNALS = frozenset(
    _signals(
        "SIGQUIT",
        "SIGILL",
        "SIGTRAP",
        "SIGABRT",
        "SIGBUS",
        "SIGFPE",
        "SIGSEGV",
        "SIGSYS",
        "SIGXCPU",
        "SIGXFSZ",
    )
)
# Their disposition cannot change; the kernel delivers them as they are.
_UNCATCHABLE_SIGNALS = frozenset(_signals("SIGKILL", "SIGSTOP"))
# Signals that end a wrapper through `SignalExit`, so its cleanup runs first.
_TERMINATING_SIGNALS = _signals("SIGTERM", "SIGHUP")
_SIGHUP = getattr(signal, "SIGHUP", None)


@dataclass(frozen=True)
class ChildStatus:
    """How a child process ended: an exit code, or the signal that killed it."""

    exit_code: int | None = None
    signal: int | None = None

    @property
    def succeeded(self) -> bool:
        return self.signal is None and self.exit_code == 0

    @property
    def stopped_by_signal(self) -> bool:
        """A signal killed the child; on Windows, it ended with Ctrl-C's status."""
        return self.signal is not None or (_WINDOWS and self.exit_code == _STATUS_CONTROL_C_EXIT)

    @classmethod
    def from_returncode(cls, returncode: int) -> ChildStatus:
        if returncode < 0 and not _WINDOWS:
            return cls(signal=-returncode)
        return cls(exit_code=returncode)


class SignalExit(SystemExit):
    """Unwind rvs, running every cleanup, then die from *signum*.

    The exit code is the shell's 128+N, which is what remains when nothing
    turns the exception into the signal (see `die_from_signal`).
    """

    def __init__(self, signum: int) -> None:
        super().__init__(128 + signum)
        self.signum = signum


def child_environment(updates: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy the process environment without anything that can authenticate as rvs.

    The access token, the CI provider's OIDC token, and GitHub's token-request
    variables are removed, so install scripts, tests, and `npm exec` cannot sign
    in through rvs. Wrapped tools receive only their short-lived registry token.
    In the frozen Linux build the library path the bundle's bootloader set for
    rvs itself is undone, so tools never load rvs's bundled libraries.
    """
    # Imported here: the auth package launches programs through this module, and
    # the entry point loads this module before the CLI.
    from .auth.control import CHILD_EXCLUDED_VARIABLES, ENV_WRAPPED

    env = dict(os.environ)
    for variable in CHILD_EXCLUDED_VARIABLES:
        env.pop(variable, None)
    env[ENV_WRAPPED] = "1"
    _restore_library_path(env)
    if updates:
        env.update(updates)
    return env


def credential_consumer_environment() -> dict[str, str]:
    """Copy the process environment for git, which calls rvs back as its credential helper.

    Unlike `child_environment`, the credentials stay: git runs the rvs Git
    credential helper, which needs the same `RVS_TOKEN` or CI sign-in as a plain
    `git clone` in the same shell. Only the frozen build's library path is undone.
    """
    env = dict(os.environ)
    _restore_library_path(env)
    return env


def _restore_library_path(env: dict[str, str]) -> None:
    # The PyInstaller bootloader prepends the bundle to LD_LIBRARY_PATH and keeps
    # the caller's value, when there was one, in LD_LIBRARY_PATH_ORIG.
    if not getattr(sys, "frozen", False) or sys.platform in {"win32", "darwin"}:
        return
    original = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if original:
        env["LD_LIBRARY_PATH"] = original
    else:
        env.pop("LD_LIBRARY_PATH", None)


def spawn_and_wait(argv: Sequence[str], env: Mapping[str, str]) -> ChildStatus:
    """Start *argv*, wait for it with the signal rules above, and return its status.

    It never exits: callers clean up, print their hints, then call `exit_like`.
    """
    if _WINDOWS:
        return _spawn_and_wait_windows(argv, env)
    process: subprocess.Popen[bytes] | None = None
    pending: list[int] = []
    as_init = os.getpid() == 1
    had_terminal = _terminal_state() is not None
    leads_session = os.getsid(0) == os.getpid()

    def relay(signum: int, _frame: object) -> None:
        # On hangup the kernel signals only the session leader. A leading shell
        # then signals its jobs, or exits and the kernel signals the foreground
        # job, the child included. When rvs leads the session (after a shell's
        # `exec`), nobody else tells the child, so its SIGHUP is always passed on.
        if signum in _TERMINAL_SIGNALS and not (signum == _SIGHUP and leads_session):
            state = _terminal_state()
            if state == "foreground":
                return  # The terminal already delivered it to the child.
            if state is None and had_terminal and signum == _SIGHUP:
                return  # A hangup, which the shell or the kernel passes on.
        if process is None:
            pending.append(signum)
        else:
            _send(process, signum, as_init=as_init)

    with _SignalHandlers((*_TERMINAL_SIGNALS, *_FORWARDED_SIGNALS), relay):
        process = subprocess.Popen(list(argv), env=dict(env))
        for signum in pending:
            _send(process, signum, as_init=as_init)
        returncode = _wait_as_init(process) if as_init else process.wait()
    return ChildStatus.from_returncode(returncode)


def _spawn_and_wait_windows(argv: Sequence[str], env: Mapping[str, str]) -> ChildStatus:
    # The console delivers Ctrl-C and Ctrl-Break to every process attached to
    # it, so rvs only has to survive them while the child decides.
    with _SignalHandlers(_signals("SIGINT", "SIGBREAK"), lambda _signum, _frame: None):
        process = subprocess.Popen(list(argv), env=dict(env))
        returncode = process.wait()
    return ChildStatus(exit_code=returncode)


def _send(process: subprocess.Popen[bytes], signum: int, *, as_init: bool) -> None:
    if not as_init:
        if process.poll() is None:
            process.send_signal(signum)
        return
    # As PID 1 only `_wait_as_init` reaps, so the pid cannot be reused while
    # returncode is unset, and polling here would steal the status it waits for.
    if process.returncode is None:
        try:
            os.kill(process.pid, signum)
        except ProcessLookupError:
            pass


def _wait_as_init(process: subprocess.Popen[bytes]) -> int:
    """Reap orphans re-parented to rvs as PID 1 until the child itself exits."""
    while True:
        try:
            pid, status = os.waitpid(-1, 0)
        except ChildProcessError:
            return process.wait()
        if pid == process.pid:
            process.returncode = os.waitstatus_to_exitcode(status)
            return process.returncode


def _terminal_state() -> str | None:
    """'foreground' or 'background' for rvs's controlling terminal; None without one.

    After a hangup the terminal can no longer be opened, so it reads as None.
    """
    try:
        terminal = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
    except OSError:
        return None
    try:
        return "foreground" if os.tcgetpgrp(terminal) == os.getpgrp() else "background"
    except OSError:
        return None
    finally:
        os.close(terminal)


class _SignalHandlers:
    """Install *handler* for each signal, keeping any that the caller ignores.

    An ignored signal stays ignored: `nohup` and background jobs rely on the
    child inheriting that disposition through exec, which a handler would reset.
    """

    def __init__(self, signums: Sequence[int], handler: Callable[[int, object], None]) -> None:
        self._signums = signums
        self._handler = handler
        self._previous: dict[int, object] = {}

    def __enter__(self) -> None:
        for signum in self._installable(self._signums):
            self._previous[signum] = signal.signal(signum, self._handler)

    def __exit__(self, *_exc: object) -> None:
        for signum, previous in self._previous.items():
            signal.signal(signum, previous)  # type: ignore[arg-type]

    @staticmethod
    def _installable(signums: Sequence[int]) -> Iterator[int]:
        for signum in dict.fromkeys(signums):
            current = signal.getsignal(signum)
            if current is not signal.SIG_IGN and current is not None:
                yield signum


def exit_like(status: ChildStatus) -> NoReturn:
    """Leave rvs with the child's status; `SignalExit` carries a death by signal."""
    if status.signal is not None:
        raise SignalExit(status.signal)
    code = status.exit_code or 0
    if _WINDOWS and code >= 2**31:
        # NTSTATUS codes such as STATUS_CONTROL_C_EXIT keep their value only as
        # the signed number the C runtime passes to ExitProcess.
        code -= 2**32
    raise SystemExit(code)


@contextmanager
def terminate_after_cleanup() -> Iterator[None]:
    """Inside the block, SIGTERM and SIGHUP raise `SignalExit`, so cleanup runs.

    Without it, a signal that arrives before a wrapper's tool starts (for example
    during an API call) ends rvs at once and leaves its temporary credentials
    behind. It is scoped to the wrappers on purpose: an exception inside
    `subprocess.run` makes Python kill the child with SIGKILL, which must never
    reach a package manager that `rvs update` runs. `spawn_and_wait` replaces
    these handlers while the tool runs.
    """
    if _WINDOWS:
        yield
        return

    terminating = False

    def terminate(signum: int, _frame: object) -> None:
        nonlocal terminating
        if terminating:
            return  # A repeated signal must not interrupt the cleanup it started.
        terminating = True
        raise SignalExit(signum)

    with _SignalHandlers(_TERMINATING_SIGNALS, terminate):
        yield


def die_from_signal(signum: int) -> NoReturn:
    """End the process by *signum*, as the default action would have.

    Shells stop a loop only when the interrupted command died from SIGINT, and
    report 128+N for a command killed by signal N. A core-dumping signal, or
    PID 1 (which the kernel shields from its own signals), exits 128+N instead.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except OSError, ValueError, AttributeError:
            pass
    if _WINDOWS and signum == signal.SIGINT:
        # What a console program interrupted by Ctrl-C reports on Windows.
        raise SystemExit(_STATUS_CONTROL_C_EXIT - 2**32)
    if not _WINDOWS and os.getpid() != 1 and signum not in _CORE_SIGNALS:
        try:
            if signum not in _UNCATCHABLE_SIGNALS:
                signal.signal(signum, signal.SIG_DFL)
                signal.pthread_sigmask(signal.SIG_UNBLOCK, {signum})
            os.kill(os.getpid(), signum)
        except OSError, ValueError:
            pass
    raise SystemExit(128 + signum)


def interrupted_by_keyboard(exc: BaseException) -> bool:
    """Whether *exc* is Typer's exit status 130 for a Ctrl-C (`KeyboardInterrupt`)."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, KeyboardInterrupt):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


__all__ = [
    "ChildStatus",
    "SignalExit",
    "child_environment",
    "die_from_signal",
    "exit_like",
    "interrupted_by_keyboard",
    "spawn_and_wait",
    "terminate_after_cleanup",
]
