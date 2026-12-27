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

A program that cannot be started raises `SpawnError` with the shell's status:
127 when it is not found, 126 when it cannot be executed.
"""

import errno
import os
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, NoReturn


if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
    from pathlib import Path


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

COMMAND_NOT_FOUND = "CommandNotFound"
COMMAND_NOT_EXECUTABLE = "CommandNotExecutable"
ENVIRONMENT_TOO_LARGE = "EnvironmentTooLarge"
# The statuses a POSIX shell reports for a command it cannot find or execute.
COMMAND_NOT_FOUND_EXIT_CODE = 127
COMMAND_NOT_EXECUTABLE_EXIT_CODE = 126


class SpawnError(Exception):
    """A program could not be started, so nothing ran.

    ``code`` is ``CommandNotFound`` (exit status 127), ``CommandNotExecutable``
    (126), or ``EnvironmentTooLarge`` (1, the kernel's ``E2BIG``). ``program``
    is the name the caller asked for.
    """

    def __init__(self, code: str, exit_code: int, message: str, *, program: str) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.program = program

    def error_fields(self) -> dict[str, object]:
        return {"code": self.code}


def command_not_found(program: str) -> SpawnError:
    return SpawnError(
        COMMAND_NOT_FOUND,
        COMMAND_NOT_FOUND_EXIT_CODE,
        f"Command not found: {program}",
        program=program,
    )


def _spawn_error(exc: OSError, program: str) -> SpawnError:
    """Map an exec failure to a `SpawnError` with a shell's status."""
    if isinstance(exc, FileNotFoundError):
        return command_not_found(program)
    if exc.errno == errno.E2BIG:
        return SpawnError(
            ENVIRONMENT_TOO_LARGE,
            1,
            f"The environment and arguments are too large to start {program}.",
            program=program,
        )
    if isinstance(exc, (PermissionError, IsADirectoryError, NotADirectoryError)):
        reason = "permission denied"
    elif exc.errno == errno.ENOEXEC:
        reason = "not an executable format"
    else:
        # ENAMETOOLONG, ETXTBSY, ELOOP, ENOMEM: a shell reports 126 for these too.
        reason = exc.strerror or type(exc).__name__
    return SpawnError(
        COMMAND_NOT_EXECUTABLE,
        COMMAND_NOT_EXECUTABLE_EXIT_CODE,
        f"Command not executable: {program} ({reason})",
        program=program,
    )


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
    excluded, wrapped = _auth_variables()
    env = dict(os.environ)
    for variable in excluded:
        env.pop(variable, None)
    env[wrapped] = "1"
    _restore_library_path(env, "LD_LIBRARY_PATH", "LD_LIBRARY_PATH_ORIG")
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
    _restore_library_path(env, "LD_LIBRARY_PATH", "LD_LIBRARY_PATH_ORIG")
    return env


def child_environment_bytes(remove: Collection[str] = ()) -> dict[bytes, bytes]:
    """POSIX: copy the process environment for a child process, as bytes.

    The same rules as `child_environment`, built from `os.environb`, so every
    inherited variable reaches the child byte for byte whatever its encoding.
    The names in *remove* are dropped as well; names are ASCII and compared
    exactly, as the kernel does.
    """
    if _WINDOWS:
        raise NotImplementedError("Windows environments are text; use child_environment")
    excluded, wrapped = _auth_variables()
    env = dict(os.environb)
    for variable in excluded:
        env.pop(variable.encode("ascii"), None)
    env[wrapped.encode("ascii")] = b"1"
    _restore_library_path(env, b"LD_LIBRARY_PATH", b"LD_LIBRARY_PATH_ORIG")
    for variable in remove:
        env.pop(variable.encode("ascii"), None)
    return env


def _auth_variables() -> tuple[tuple[str, ...], str]:
    """Return the variables a child never inherits and the wrapped-tool marker."""
    # Imported here: the auth package launches programs through this module, and
    # the entry point loads this module before the CLI.
    from .auth.control import CHILD_EXCLUDED_VARIABLES, ENV_WRAPPED

    return CHILD_EXCLUDED_VARIABLES, ENV_WRAPPED


def _restore_library_path[Name: (str, bytes)](
    env: dict[Name, Name], name: Name, original_name: Name
) -> None:
    # The PyInstaller bootloader prepends the bundle to LD_LIBRARY_PATH and keeps
    # the caller's value, when there was one, in LD_LIBRARY_PATH_ORIG.
    if not getattr(sys, "frozen", False) or sys.platform in {"win32", "darwin"}:
        return
    original = env.pop(original_name, None)
    if original:
        env[name] = original
    else:
        env.pop(name, None)


def environment_value(env: Mapping[str, str], name: str) -> str | None:
    """Return *name* from a text environment; on Windows names ignore case."""
    if not _WINDOWS:
        return env.get(name)
    wanted = name.upper()
    return next((value for key, value in env.items() if key.upper() == wanted), None)


def find_program(name: str, env: Mapping[str, str] | None = None) -> str | None:
    """Return the absolute path of the program *name*, or ``None``.

    A name with a path separator is used as given. A bare name is tried in each
    absolute ``PATH`` entry of *env* (the process environment by default) in
    turn, with ``PATHEXT`` on Windows. Empty and relative entries are skipped,
    so a bare name never runs a program from the working directory, as in
    PowerShell. ``shutil.which(name)`` is not used: on Windows it tries the
    working directory first, also when given ``path=``.
    """
    separators = [os.sep, *([os.altsep] if os.altsep else [])]
    if any(separator in name for separator in separators):
        path = os.path.abspath(name)
        return shutil.which(path) or path
    if not name:
        return None
    search = environment_value(os.environ if env is None else env, "PATH")
    for entry in (os.defpath if search is None else search).split(os.pathsep):
        if _WINDOWS:
            # cmd.exe accepts quoted entries such as "C:\Program Files\Tool".
            entry = entry.strip('"')
        if not os.path.isabs(entry):
            continue
        found = shutil.which(os.path.join(entry, name))
        if found is not None:
            return os.path.abspath(found)
    return None


def _on_search_path(program: str, env: Mapping[str, str] | Mapping[bytes, bytes]) -> bool:
    """Whether a ``PATH`` entry of *env* holds a file named *program*, as exec searches."""
    entries = os.get_exec_path(dict(env))  # type: ignore[arg-type]
    return any(os.path.isfile(os.path.join(entry or os.curdir, program)) for entry in entries)


def _start(
    argv: Sequence[str],
    env: Mapping[str, str] | Mapping[bytes, bytes],
    stdout: int | None = None,
    directory: Path | None = None,
) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(list(argv), env=dict(env), stdout=stdout, cwd=directory)
    except OSError as exc:
        program = argv[0] if argv else ""
        error = _spawn_error(exc, program)
        bare = not any(separator and separator in program for separator in (os.sep, os.altsep))
        found = _on_search_path(program, env) if bare else os.path.isfile(program)
        if error.code == COMMAND_NOT_EXECUTABLE and bare and not found:
            # exec reports a PATH directory it may not search as EACCES; a shell
            # only says that for a file it found, and "not found" otherwise.
            error = command_not_found(program)
        elif error.code == COMMAND_NOT_FOUND and found:
            # The program exists, so ENOENT names its `#!` interpreter.
            error = SpawnError(
                COMMAND_NOT_EXECUTABLE,
                COMMAND_NOT_EXECUTABLE_EXIT_CODE,
                f"Command not executable: {program} (bad interpreter)",
                program=program,
            )
        raise error from exc


def spawn_and_wait(
    argv: Sequence[str],
    env: Mapping[str, str] | Mapping[bytes, bytes],
    *,
    stdout: int | None = None,
    directory: Path | None = None,
) -> ChildStatus:
    """Start *argv*, wait for it with the signal rules above, and return its status.

    *env* is text, or on POSIX bytes (see `child_environment_bytes`). The program
    writes to rvs's own standard output, or to the file descriptor *stdout*, and
    starts in *directory*, if there is one. A program that cannot be started raises
    `SpawnError`. It never exits: callers clean up, print their hints, then call
    `exit_like`.
    """
    if _WINDOWS:
        return _spawn_and_wait_windows(argv, env, stdout, directory)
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
        process = _start(argv, env, stdout, directory)
        for signum in pending:
            _send(process, signum, as_init=as_init)
        returncode = _wait_as_init(process) if as_init else process.wait()
    return ChildStatus.from_returncode(returncode)


def _spawn_and_wait_windows(
    argv: Sequence[str],
    env: Mapping[str, str] | Mapping[bytes, bytes],
    stdout: int | None,
    directory: Path | None,
) -> ChildStatus:
    # The console delivers Ctrl-C and Ctrl-Break to every process attached to
    # it, so rvs only has to survive them while the child decides.
    with _SignalHandlers(_signals("SIGINT", "SIGBREAK"), lambda _signum, _frame: None):
        process = _start(argv, env, stdout, directory)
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
    "COMMAND_NOT_EXECUTABLE",
    "COMMAND_NOT_FOUND",
    "ENVIRONMENT_TOO_LARGE",
    "ChildStatus",
    "SignalExit",
    "SpawnError",
    "child_environment",
    "child_environment_bytes",
    "command_not_found",
    "die_from_signal",
    "environment_value",
    "exit_like",
    "find_program",
    "interrupted_by_keyboard",
    "spawn_and_wait",
    "terminate_after_cleanup",
]
