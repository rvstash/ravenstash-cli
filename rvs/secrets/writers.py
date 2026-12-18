"""Byte writers for `rvs secrets` results.

Results are written as bytes, never through Rich, ``click.echo`` or ``print``,
so nothing in them is reinterpreted as markup or emoji: a value reaches a file
or a pipe exactly as it is stored. A terminal acts on control characters
instead of showing them, so it is shown them as escapes (see
:func:`terminal_text`).
"""

import json
import os
import re
import sys
import tempfile
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from pathlib import Path


# The bidirectional embeddings, overrides and isolates: a terminal that applies
# them shows the text after them in another order than the one it is stored in.
BIDI_CONTROLS = (*range(0x202A, 0x202F), *range(0x2066, 0x206A))
# The characters a terminal acts on instead of showing: the C0 controls except tab,
# line feed and carriage return, then DEL, the C1 controls, and the bidirectional
# controls. ESC, for one, starts sequences that set the clipboard, retitle the
# window, or hide and rewrite text.
TERMINAL_CONTROLS = (
    *range(0x09),
    0x0B,
    0x0C,
    *range(0x0E, 0x20),
    *range(0x7F, 0xA0),
    *BIDI_CONTROLS,
)
# Each becomes the escape that bash's $'...' reads back: \x1b for ESC, \x7f for
# DEL, \u009b for the C1 control U+009B, whose UTF-8 form is two bytes, and
# \u202e for RIGHT-TO-LEFT OVERRIDE.
_TERMINAL_ESCAPES = {
    code: f"\\x{code:02x}" if code < 0x80 else f"\\u{code:04x}" for code in TERMINAL_CONTROLS
}
# A carriage return before a line feed ends a line; alone, it returns to the start
# of the line, and what follows overwrites what the line showed.
_LONE_CARRIAGE_RETURN = re.compile("\r(?!\n)")


def terminal_text(text: str) -> str:
    """*text* as a terminal is shown it: each control it would act on, as an escape.

    Tabs, line feeds and carriage returns before a line feed stay. An escape is
    longer than the character it replaces, so a result longer than *text*
    means that something was escaped.
    """
    return _LONE_CARRIAGE_RETURN.sub(r"\\x0d", text.translate(_TERMINAL_ESCAPES))


def json_bytes(payload: Any, *, indent: int | None = None) -> bytes:
    """Encode *payload* as UTF-8 JSON with one trailing newline."""
    separators = (",", ":") if indent is None else (",", ": ")
    text = json.dumps(payload, ensure_ascii=False, separators=separators, indent=indent)
    return (text + "\n").encode("utf-8")


def is_terminal(stream: object) -> bool:
    """Whether *stream* is a terminal; a stream without ``isatty`` is not."""
    return bool(getattr(stream, "isatty", lambda: False)())


def stdout_is_terminal() -> bool:
    return is_terminal(sys.stdout)


def _stdout_status() -> os.stat_result | None:
    """The status of standard output's descriptor; ``None`` when it has none."""
    try:
        return os.fstat(sys.stdout.fileno())
    except AttributeError, OSError, ValueError:
        return None


def stdout_file_mode() -> int | None:
    """The permission bits of the regular file standard output writes to, else ``None``.

    ``None`` too on Windows, where access lists, not mode bits, decide who reads it.
    """
    import stat

    if os.name == "nt" or (status := _stdout_status()) is None:
        return None
    return stat.S_IMODE(status.st_mode) if stat.S_ISREG(status.st_mode) else None


def stdout_is_pipe() -> bool:
    """Standard output is neither a terminal nor a regular file, as a runner's pipe is."""
    import stat

    status = _stdout_status()
    return status is not None and not stdout_is_terminal() and not stat.S_ISREG(status.st_mode)


def write_stdout(data: bytes) -> None:
    """Write *data* to standard output unchanged and flush it."""
    sys.stdout.flush()
    stream = getattr(sys.stdout, "buffer", None)
    if stream is None:  # pragma: no cover - every supported stdout has a buffer
        sys.stdout.write(data.decode("utf-8"))
        sys.stdout.flush()
        return
    try:
        stream.write(data)
        stream.flush()
    except BrokenPipeError:
        # The reader stopped early, as `head` does: end quietly, as a program that
        # SIGPIPE ends would, and keep the exit-time flush from failing again.
        _discard_stdout()
        raise SystemExit(141) from None


def _discard_stdout() -> None:
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
    except AttributeError, OSError, ValueError:
        pass


def write_json(payload: Any) -> None:
    """Write one JSON result line to standard output."""
    write_stdout(json_bytes(payload))


def fsync_directory(directory: Path) -> None:
    """Make a rename in *directory* durable; best effort, and nothing on Windows."""
    if os.name == "nt":
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def write_file(target: Path, data: bytes, *, mode: int = 0o600, prefix: str | None = None) -> None:
    """Replace *target* with *data* atomically.

    The bytes go to a temporary file in the same directory (named after the
    target, ``.<name>.<random>``, unless *prefix* is given), created private
    and set to *mode* on POSIX (on Windows it inherits the directory's access
    list), are flushed to disk, then renamed over *target*. Readers see the old
    file or the new one, never a part; on any failure, or a signal that unwinds
    rvs, the temporary file is removed.
    """
    directory = target.parent
    descriptor, temporary = tempfile.mkstemp(
        dir=directory, prefix=f".{target.name}." if prefix is None else prefix
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    fsync_directory(directory)


__all__ = [
    "BIDI_CONTROLS",
    "TERMINAL_CONTROLS",
    "fsync_directory",
    "is_terminal",
    "json_bytes",
    "stdout_file_mode",
    "stdout_is_pipe",
    "stdout_is_terminal",
    "terminal_text",
    "write_file",
    "write_json",
    "write_stdout",
]
