"""The ``[secrets]`` table of ``rvs.toml``: a committed link from a directory to a project.

A link holds references only (a project, an environment, a folder path) and two
display caches. It never holds hosts, profiles, accounts, tokens, values, or
allow lists, and rvs never takes its API host from it. A link is used only after
the person trusted that exact file (see :mod:`rvs.secrets.trust`).

Files are read defensively: a symbolic link, a non-regular file, a file larger
than 64 KiB, or (on POSIX) a file another user owns, that others can write, or
that a group other than the user's private group can write is refused before it
is parsed.
"""

import codecs
import errno
import hashlib
import os
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..identity import COMMAND
from ..paths import NOT_OWNED, SHARED_WRITE, write_access_problem
from .errors import LINK_INVALID, SecretsError
from .selection import (
    ENVIRONMENT_SLUG_RE,
    ROOT_PATH,
    is_environment_ref,
    is_project_ref,
    normalize_path,
)


LINK_FILE_NAME = "rvs.toml"
TABLE = "secrets"
MAX_LINK_BYTES = 65_536
MAX_LEVELS = 64
MAX_PROJECT_NAME_LENGTH = 129
# Committed and shared by every channel's CLI, so it names no command: a link
# written by one channel stays byte-identical when another rewrites it.
LINK_HEADER = "# Ravenstash Secrets link. Safe to commit: it holds no secrets."
ALLOWED_KEYS = frozenset({"project", "project_name", "environment", "environment_slug", "path"})
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_REGULAR_ONLY = f"{COMMAND} reads only regular files."


def _invalid(directory: Path, problem: str) -> SecretsError:
    return SecretsError(f"rvs.toml in {directory} {problem}", code=LINK_INVALID)


@dataclass(frozen=True)
class LinkFile:
    """One ``rvs.toml`` read safely: its bytes, their SHA-256, and the parsed document."""

    path: Path
    sha256: str
    document: dict[str, Any]

    @property
    def directory(self) -> Path:
        return self.path.parent

    @property
    def only_secrets(self) -> bool:
        """Whether the file holds nothing but a ``[secrets]`` table and comments."""
        return set(self.document) <= {TABLE}


@dataclass(frozen=True)
class Link:
    """A parsed ``[secrets]`` table and the file it came from."""

    file: Path
    sha256: str
    project: str
    environment: str
    path: str
    project_name: str | None = None
    environment_slug: str | None = None
    only_secrets: bool = True

    @property
    def directory(self) -> Path:
        return self.file.parent


def _is_reparse_point(status: os.stat_result) -> bool:
    attributes = getattr(status, "st_file_attributes", 0)
    return bool(attributes & _REPARSE_POINT)


def _private_group(gid: int) -> bool:
    """Whether *gid* is the user's own private group, so its write bit adds no writer.

    With user private groups (the default of most Linux distributions) every
    user's primary group carries the user's name and has no other member, and
    the umask is 002, so a freshly cloned rvs.toml is 0664. The group counts as
    private only when it is the user's effective group, is named after the
    user, and lists no other member. The member list alone proves nothing: it
    names supplementary members only, so a primary group that many users
    share, such as ``users``, often lists none. A failed lookup counts as
    shared. The trust pin still catches any change to the file's bytes.
    """
    getegid = getattr(os, "getegid", None)
    geteuid = getattr(os, "geteuid", None)
    if getegid is None or geteuid is None or gid != getegid():
        return False
    try:
        import grp
        import pwd

        user = pwd.getpwuid(geteuid()).pw_name
        group = grp.getgrgid(gid)
    except ImportError, KeyError, OSError:
        return False
    return group.gr_name == user and set(group.gr_mem) <= {user}


def _require_private(directory: Path, status: os.stat_result) -> None:
    problem = write_access_problem(status, private_group=_private_group)
    if problem == NOT_OWNED:
        raise _invalid(
            directory, f"is not owned by you; {COMMAND} reads only rvs.toml files you own."
        )
    if problem == SHARED_WRITE:
        raise _invalid(
            directory, "is writable by group or others; make it private with chmod go-w rvs.toml."
        )


def _read_descriptor(directory: Path, descriptor: int) -> bytes:
    opened = os.fstat(descriptor)
    if not stat.S_ISREG(opened.st_mode):
        raise _invalid(directory, f"is not a regular file; {_REGULAR_ONLY}")
    if opened.st_size > MAX_LINK_BYTES:
        raise _invalid(directory, "is larger than 64 KiB.")
    _require_private(directory, opened)
    chunks: list[bytes] = []
    remaining = MAX_LINK_BYTES + 1
    while remaining > 0:
        chunk = os.read(descriptor, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > MAX_LINK_BYTES:
        raise _invalid(directory, "is larger than 64 KiB.")
    return data


def _parse_document(directory: Path, data: bytes) -> dict[str, Any]:
    if data.startswith(codecs.BOM_UTF8):
        raise _invalid(directory, "starts with a byte order mark; save it as UTF-8 without one.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _invalid(directory, "is not UTF-8 text.") from None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        line = getattr(exc, "lineno", None)
        where = f" (line {line})" if isinstance(line, int) else ""
        raise _invalid(directory, f"is not valid TOML{where}.") from None


def read_link_file(path: Path) -> LinkFile | None:
    """Read ``rvs.toml`` at *path* once, or return ``None`` when there is none.

    The file is checked with ``lstat``, opened without following links, and
    checked again on the open descriptor; the same buffer is hashed and parsed.
    """
    directory = path.parent
    try:
        status = os.lstat(path)
    except FileNotFoundError, NotADirectoryError:
        return None
    except OSError as exc:
        raise _invalid(
            directory, f"cannot be read ({exc.strerror or type(exc).__name__})."
        ) from None
    if stat.S_ISLNK(status.st_mode) or _is_reparse_point(status):
        raise _invalid(directory, f"is a symbolic link; {_REGULAR_ONLY}")
    if not stat.S_ISREG(status.st_mode):
        raise _invalid(directory, f"is not a regular file; {_REGULAR_ONLY}")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _invalid(directory, f"is a symbolic link; {_REGULAR_ONLY}") from None
        raise _invalid(
            directory, f"cannot be read ({exc.strerror or type(exc).__name__})."
        ) from None
    try:
        data = _read_descriptor(directory, descriptor)
    finally:
        os.close(descriptor)
    return LinkFile(
        path=path,
        sha256=hashlib.sha256(data).hexdigest(),
        document=_parse_document(directory, data),
    )


def _optional_text(directory: Path, table: dict[str, Any], key: str, limit: int) -> str | None:
    value = table.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > limit:
        raise _invalid(directory, f"has an invalid {key} in [secrets]; run {COMMAND} secrets init.")
    return value


def parse_link(file: LinkFile) -> Link | None:
    """Return the link in *file*, ``None`` without a ``[secrets]`` table, or stop with ``LinkInvalid``."""
    directory = file.directory
    table = file.document.get(TABLE)
    if table is None:
        return None
    if not isinstance(table, dict):
        raise _invalid(directory, "has a secrets entry that is not a [secrets] table.")
    if set(table) - ALLOWED_KEYS:
        raise _invalid(
            directory,
            "has keys that [secrets] does not allow; it takes project, project_name, "
            "environment, environment_slug and path.",
        )
    project = table.get("project")
    if not isinstance(project, str) or not is_project_ref(project):
        raise _invalid(directory, 'needs project = "sp_..." (a project reference) in [secrets].')
    environment = table.get("environment")
    if not isinstance(environment, str) or not is_environment_ref(environment):
        if isinstance(environment, str) and ENVIRONMENT_SLUG_RE.fullmatch(environment):
            raise _invalid(
                directory,
                "names its environment by slug; a link names it by reference "
                f'(environment = "se_..."). Run {COMMAND} secrets init.',
            )
        raise _invalid(
            directory, 'needs environment = "se_..." (an environment reference) in [secrets].'
        )
    path = table.get("path", ROOT_PATH)
    if not isinstance(path, str):
        raise _invalid(directory, "has an invalid path in [secrets].")
    try:
        normalized = normalize_path(path)
    except SecretsError:
        raise _invalid(directory, "has an invalid path in [secrets].") from None
    return Link(
        file=file.path,
        sha256=file.sha256,
        project=project,
        environment=environment,
        path=normalized,
        project_name=_optional_text(directory, table, "project_name", MAX_PROJECT_NAME_LENGTH),
        environment_slug=_optional_text(directory, table, "environment_slug", 64),
        only_secrets=file.only_secrets,
    )


def working_directory() -> Path:
    """Return the physical working directory, through no symbolic link or junction.

    POSIX ``getcwd()`` already returns it. Windows returns the path the
    directory was entered by, so it is resolved there: discovery then walks up
    the same parents, and a link is written and trusted at the same path, on
    every system.
    """
    cwd = os.getcwd()
    return Path(os.path.realpath(cwd) if os.name == "nt" else cwd)


def discover(start: Path | None = None) -> Link | None:
    """Return the nearest link, walking up from the physical working directory.

    The first ``rvs.toml`` with a ``[secrets]`` table wins. The walk stops after
    a directory that contains ``.git``, at the file-system root, or after 64
    levels. An unsafe or malformed ``rvs.toml`` on the way stops the command.
    """
    directory = start if start is not None else working_directory()
    for _ in range(MAX_LEVELS):
        file = read_link_file(directory / LINK_FILE_NAME)
        if file is not None and (link := parse_link(file)) is not None:
            return link
        if os.path.lexists(directory / ".git"):
            return None
        parent = directory.parent
        if parent == directory:
            return None
        directory = parent
    return None


def _toml_string(value: str) -> str:
    import tomli_w

    return tomli_w.dumps({"v": value}).removeprefix("v = ").rstrip("\n")


def render(
    *,
    project: str,
    environment: str,
    path: str,
    project_name: str | None = None,
    environment_slug: str | None = None,
) -> bytes:
    """Return the bytes of a secrets-only ``rvs.toml`` for this selection."""
    entries: list[tuple[str, str | None] | None] = [
        (f"project = {_toml_string(project)}", None),
        (f"project_name = {_toml_string(project_name)}", "display only") if project_name else None,
        (f"environment = {_toml_string(environment)}", None),
        (f"environment_slug = {_toml_string(environment_slug)}", "display only")
        if environment_slug
        else None,
        (f"path = {_toml_string(path)}", None),
    ]
    present = [entry for entry in entries if entry is not None]
    width = max((len(line) for line, comment in present if comment), default=0)
    lines = [LINK_HEADER, f"[{TABLE}]"]
    for line, comment in present:
        lines.append(f"{line.ljust(width)}   # {comment}" if comment else line)
    return ("\n".join(lines) + "\n").encode("utf-8")


def write_link(directory: Path, content: bytes) -> Path:
    """Write ``rvs.toml`` in *directory* atomically, readable by everyone (0644)."""
    from .writers import write_file

    target = directory / LINK_FILE_NAME
    write_file(target, content, mode=0o644)
    return target


__all__ = [
    "LINK_FILE_NAME",
    "Link",
    "LinkFile",
    "discover",
    "parse_link",
    "read_link_file",
    "render",
    "write_link",
]
