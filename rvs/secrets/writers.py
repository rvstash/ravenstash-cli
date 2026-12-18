"""Byte writers for `rvs secrets` results.

Results are written as bytes, never through Rich, ``click.echo`` or ``print``,
so nothing in them is reinterpreted as markup or emoji, and no character is
replaced: a value reaches its destination exactly as it is stored.
"""

import json
import os
import sys
import tempfile
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from pathlib import Path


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
    stream.write(data)
    stream.flush()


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


def write_file(
    target: Path, data: bytes, *, mode: int = 0o600, prefix: str = ".rvs-export-"
) -> None:
    """Replace *target* with *data* atomically.

    The bytes go to a temporary file in the same directory, created private
    and set to *mode* on POSIX (on Windows it inherits the directory's access
    list), are flushed to disk, then renamed over *target*. Readers see the old
    file or the new one, never a part; on any failure, or a signal that unwinds
    rvs, the temporary file is removed.
    """
    directory = target.parent
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=prefix)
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
    "fsync_directory",
    "is_terminal",
    "json_bytes",
    "stdout_file_mode",
    "stdout_is_pipe",
    "stdout_is_terminal",
    "write_file",
    "write_json",
    "write_stdout",
]
