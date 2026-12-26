"""`rvs ci run download`: fetch artifacts, check them, and unpack them safely.

Ravenstash gives a signed address for one artifact, which is fetched without
a Ravenstash credential and checked against its size and, when its job
reported one, its SHA-256 (:mod:`rvs.code.release_files`). An artifact is a
zip archive, or one file as it is when its job uploaded it without an archive:
the file name of the answer is then the name of the artifact.

A workflow wrote the archive, so nothing in it is trusted: a file outside the
folder, a link, a Git folder under any name, or a file that would replace
another ends the command before anything is written. The same holds for a link
that already lies on the way: a checkout can bring one.
"""

import contextlib
import fnmatch
import os
import shutil
import stat
import tempfile
import zipfile
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import output
from ..client import ApiError
from ..code import fields, release_files
from ..identity import COMMAND
from . import render
from .errors import NOT_FOUND, CodeError, UsageError


if TYPE_CHECKING:
    from collections.abc import Iterator

    from .context import CiContext


FILE_EXISTS = "FileExists"
WRITE_FAILED = "WriteFailed"
UNSAFE_ARCHIVE = "UnsafeArchive"
# The methods gh reads too; damage in another one ends in errors of its own module.
_METHODS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
# Beyond what any build writes: a small archive could keep a computer busy with more.
_MOST_LEVELS = 100
_MOST_FOLDERS = 200_000


def download(
    ci: CiContext,
    artifacts: list[dict[str, Any]],
    *,
    names: list[str],
    patterns: list[str],
    directory: str,
    where: str,
) -> None:
    """Fetch the artifacts of *where* that *names* or *patterns* choose into *directory*.

    One name alone goes straight into *directory*; otherwise each artifact
    gets a folder with its name.
    """
    chosen = _choose(artifacts, names, patterns, where)
    base = Path(directory)
    if base.exists() and not base.is_dir():
        raise UsageError(f"{directory} is not a directory.")
    alone = len(names) == 1 and not patterns
    written: list[dict[str, Any]] = []
    try:
        with _open_base(base) as handle:
            for item in chosen:
                name = str(item["name"])
                folder = "" if alone else release_files.safe_name(name)
                files = _fetch(ci, item, base, handle, folder)
                written.append({"files": files, "name": name, "path": str(base / folder)})
                if not output.is_json():
                    count = f"{files} file{'' if files == 1 else 's'}"
                    output.success(f"Downloaded {name} to {base / folder} ({count})")
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise CodeError(f"Could not write to {directory} ({reason}).", code=WRITE_FAILED) from exc
    if output.is_json():
        fields.print_json(written)


def _choose(
    artifacts: list[dict[str, Any]], names: list[str], patterns: list[str], where: str
) -> list[dict[str, Any]]:
    """The newest artifact of each wanted name; a name whose artifacts all expired gets a note."""
    newest: dict[str, dict[str, Any]] = {}
    for item in artifacts:
        name = str(item.get("name"))
        if name not in newest or (newest[name].get("expired") and not item.get("expired")):
            newest[name] = item
    missing = [name for name in names if name not in newest]
    if missing:
        raise CodeError(
            f"No artifact {', '.join(missing)} in {where}.",
            code=NOT_FOUND,
            lines=[f"It has: {', '.join(newest)}"] if newest else [],
        )
    wanted = [
        item
        for name, item in newest.items()
        if (not names and not patterns)
        or name in names
        or any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)
    ]
    if not wanted:
        what = f"artifacts that match {', '.join(patterns)}" if patterns else "artifacts"
        raise CodeError(f"No {what} in {where}.", code=NOT_FOUND)
    kept = [item for item in wanted if not item.get("expired")]
    if not kept:
        raise CodeError(f"The artifacts of {where} expired.", code="ArtifactExpired")
    for item in wanted:
        if item.get("expired"):
            output.warn(f"{item['name']} expired and is left out.")
    return kept


def _checker(item: dict[str, Any]) -> Any:
    expected = str(item.get("digest") or "").lower().removeprefix("sha256:")

    def check(size: int, sha256: str) -> None:
        if (expected and expected != sha256) or size != item.get("size_bytes", size):
            raise CodeError(
                f"The downloaded bytes of {item['name']} do not match what its job reported.",
                code="ChecksumMismatch",
                hint="Download it again.",
            )

    return check


def _fetch(ci: CiContext, item: dict[str, Any], base: Path, handle: int | None, folder: str) -> int:
    """Download one artifact and put its files into *folder* of *base*; return how many it holds.

    They are unpacked beside their target under their own names first. So a name that this
    computer does not take ends the command before anything is written.
    """
    name = str(item["name"])
    output.note(f"Downloading {name} ({render.size(item.get('size_bytes'))})")
    # Beside its target, because the system's temporary folder may be small or in memory.
    with tempfile.TemporaryDirectory(prefix=".rvs-", dir=base) as work:
        archive = Path(work) / "artifact"
        staged = Path(work) / "files"
        (staged / folder).mkdir(parents=True)
        if item.get("size_bytes") == 0:
            # One empty file: there is nothing in storage, and an archive is never empty.
            archive.touch()
            file_name = name
        else:
            grant = _grant(ci, item)
            release_files.save(
                str(grant["url"]),
                archive,
                api_url=ci.client.api_url,
                label=name,
                expected=item.get("size_bytes"),
                check=_checker(item),
            )
            file_name = grant.get("file_name")
        if file_name == name:
            archive.replace(staged / folder / release_files.safe_name(name))
            files = 1
        else:
            files = _unpack(archive, staged / folder, name)
        _place(staged, base, handle)
        return files


def _grant(ci: CiContext, item: dict[str, Any]) -> dict[str, Any]:
    """The signed address of an artifact."""
    try:
        return ci.get("artifacts", item["id"], "zip")
    except ApiError as exc:
        if exc.code == "ArtifactExpired":
            raise CodeError(
                f"{item['name']} expired.",
                code="ArtifactExpired",
                hint=f"Repeat its run with `{COMMAND} ci run rerun`.",
                http_status=exc.status_code,
            ) from exc
        raise


# ── Writing ──────────────────────────────────────────────────────────────────

# Folders are opened, never by way of a link, and what is written goes into the open folder:
# a link that takes the place of one meanwhile leads nothing away. On Windows, Python cannot
# open a folder, so each one is looked at right before its use, and a moment is left.
_OPENS_FOLDERS = hasattr(os, "O_NOFOLLOW")
_FOLDER = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
_NO_LINK = getattr(os, "O_NOFOLLOW", 0)


@contextlib.contextmanager
def _open_base(base: Path) -> Iterator[int | None]:
    """Make and open the folder that the person named."""
    release_files.make_folder(base)
    if not _OPENS_FOLDERS:
        yield None
        return
    handle = os.open(base, _FOLDER)
    try:
        # Once more: this says of the open folder what the first look said of a path.
        release_files.check_folder(base)
        if not os.path.samestat(os.fstat(handle), base.stat()):
            raise CodeError(
                f"{base} was replaced meanwhile; nothing was written.", code=WRITE_FAILED
            )
        yield handle
    finally:
        os.close(handle)


@contextlib.contextmanager
def _open_folder(path: Path, parent: int | None) -> Iterator[int | None]:
    """Make *path* where it is missing, in the open folder *parent*, and open it."""
    if parent is None:
        path.mkdir(exist_ok=True)
        _refuse_link(path)
        yield None
        return
    with contextlib.suppress(FileExistsError):
        os.mkdir(path.name, dir_fd=parent)
    handle = os.open(path.name, _FOLDER | _NO_LINK, dir_fd=parent)
    try:
        yield handle
    finally:
        os.close(handle)


def _refuse_link(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise CodeError(
            f"{path} is a link; nothing was written through it.",
            code=UNSAFE_ARCHIVE,
            hint="Choose another directory with --dir.",
        )


def _place(staged: Path, base: Path, handle: int | None) -> None:
    """Move what lies in *staged* into *base*, once nothing is in the way."""
    present: list[Path] = []
    for folder, folders, files in staged.walk():
        target = base / folder.relative_to(staged)
        if folder != staged:
            _refuse_link(target)
        names = {release_files.folded_name(name) for name in (*folders, *files)}
        if release_files.holds_git_folder(
            lambda name, target=target, names=names: (
                name.casefold() in names or os.path.lexists(target / name)
            )
        ):
            raise CodeError(
                f"{target} would be a Git folder, whose settings the next git command there "
                "follows; nothing was written.",
                code=UNSAFE_ARCHIVE,
                hint="Choose another directory with --dir." if target == base else None,
            )
        if target.exists() and not target.is_dir():
            present.append(target)
        present += [target / name for name in files if os.path.lexists(target / name)]
    if present:
        more = f" and {len(present) - 1} more" if len(present) > 1 else ""
        raise CodeError(
            f"{min(present)}{more} already exists; nothing was replaced.",
            code=FILE_EXISTS,
            hint="Choose another directory with --dir.",
        )
    _move(staged, base, handle)


def _move(staged: Path, target: Path, handle: int | None) -> None:
    for path in list(staged.iterdir()):
        inside = target / path.name
        if path.is_dir():
            with _open_folder(inside, handle) as opened:
                _move(path, inside, opened)
        else:
            os.replace(path, inside if handle is None else path.name, dst_dir_fd=handle)


# ── Archives ─────────────────────────────────────────────────────────────────


def _unsafe(name: str, what: str) -> CodeError:
    return CodeError(f"{name} holds {what}; nothing was unpacked.", code=UNSAFE_ARCHIVE)


def _parts(member: zipfile.ZipInfo, name: str) -> tuple[str, ...]:
    """The path of *member* below the folder; refuse one that leaves it or goes into ``.git``."""
    parts = tuple(member.filename.rstrip("/").split("/"))
    if len(parts) > _MOST_LEVELS:
        raise _unsafe(name, f"folders more than {_MOST_LEVELS} deep")
    kind = stat.S_IFMT(member.external_attr >> 16)
    if any(
        # Windows drops dots and spaces at the end of a name: ".. " is a parent there.
        not part.strip(". ")
        or "\\" in part
        or ":" in part
        or release_files.is_git_folder(part)
        or release_files.is_reserved(part)
        for part in parts
    ) or kind not in {0, stat.S_IFREG, stat.S_IFDIR}:
        raise _unsafe(name, f"{member.filename!r}, which is never written")
    return parts


def _check_names(members: list[tuple[zipfile.ZipInfo, tuple[str, ...]]], name: str) -> None:
    """Refuse an archive that holds one name twice, or far more folders than any artifact has.

    Names count as one where they differ only in upper and lower case, as on many computers.
    """
    files: set[str] = set()
    folders: set[str] = set()
    for info, parts in members:
        path = "/".join(parts).casefold()
        if not info.is_dir():
            if path in files:
                raise _unsafe(name, "one name twice")
            files.add(path)
            path = path.rpartition("/")[0]
        while path and path not in folders:
            folders.add(path)
            path = path.rpartition("/")[0]
        if len(folders) > _MOST_FOLDERS:
            raise _unsafe(name, f"more than {_MOST_FOLDERS:,} folders")
    if files & folders:
        raise _unsafe(name, "one name twice")


def _unpack(archive: Path, staged: Path, name: str) -> int:
    """Unpack *archive* into the empty folder *staged*; return how many files it holds."""
    try:
        with zipfile.ZipFile(archive) as opened:
            members = [(info, _parts(info, name)) for info in opened.infolist()]
            if any(info.compress_type not in _METHODS for info, _ in members):
                raise NotImplementedError
            _check_names(members, name)
            files = [(info, parts) for info, parts in members if not info.is_dir()]
            needed = sum(info.file_size for info, _ in files)
            if needed > shutil.disk_usage(archive.parent).free:
                raise CodeError(
                    f"{name} needs {output.decimal_bytes(needed)} once unpacked, more than is free.",
                    code="NoSpace",
                )
            for path in {parts if info.is_dir() else parts[:-1] for info, parts in members}:
                staged.joinpath(*path).mkdir(parents=True, exist_ok=True)
            for info, parts in files:
                target = staged.joinpath(*parts)
                with opened.open(info) as source, target.open("xb") as written:
                    shutil.copyfileobj(source, written)
                if (info.external_attr >> 16) & stat.S_IXUSR:
                    target.chmod(target.stat().st_mode | 0o111)
            return len(files)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
        raise CodeError(
            f"{name} is not a zip archive that can be read.", code="InvalidArchive"
        ) from exc
