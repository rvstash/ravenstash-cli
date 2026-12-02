"""Cross-process file locks for local credential state."""

import importlib
import os
from contextlib import contextmanager
from typing import IO, TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


def _optional_module(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


fcntl = _optional_module("fcntl")
msvcrt = _optional_module("msvcrt")


@contextmanager
def exclusive_lock(lock_path: Path) -> Iterator[None]:
    """Hold an exclusive OS lock on *lock_path* until the block ends.

    The lock is not reentrant: a second ``exclusive_lock`` on the same path in
    the same process waits for the first one, so callers never nest it.
    """
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path.parent.chmod(0o700)
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    lock_file: IO[bytes] | None = None
    try:
        os.chmod(lock_path, 0o600)
        lock_file = os.fdopen(descriptor, "rb", closefd=True)
        descriptor = -1
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:
            if lock_path.stat().st_size == 0:
                lock_file.close()
                with lock_path.open("wb") as seed:
                    seed.write(b"\0")
                lock_file = lock_path.open("rb")
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        yield
    finally:
        if lock_file is not None:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            lock_file.close()
        elif descriptor >= 0:
            os.close(descriptor)
