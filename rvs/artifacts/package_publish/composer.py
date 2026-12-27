"""The Composer part of `rvs art package publish`: a package's directory, or its ZIP file."""

import json
import re
import shutil
import subprocess
import time
import zipfile
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from ...subprocesses import child_environment, find_program
from .model import PackageError, PackagePublisher, PreparedPackage
from .source_files import CHANGED, UNTRACKED, commit_time, source_files


if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

    from .source_files import SourceFiles


MANIFEST = "composer.json"
MAX_MANIFEST_BYTES = 1024 * 1024
# Composer's own pattern, without an optional separator inside a repetition.
_NAME = re.compile(r"[a-z0-9]+(?:[_.-][a-z0-9]+)*/[a-z0-9]+(?:(?:[_.]|-{1,2})[a-z0-9]+)*")
_NUMBERS = re.compile(r"v?([0-9]+(?:\.[0-9]+)*)", re.IGNORECASE)
_DEVELOPMENT = re.compile(r"dev-.*|.*[.-]?dev", re.IGNORECASE)
# What an operating system leaves in an archive. Composer does not look at it.
_SYSTEM_ENTRY = re.compile(
    r"\._.*|\.DS_Store|__MACOSX|\.AppleDouble|\.fseventsd|\.Spotlight-V100|\.Trashes"
    r"|(?i:thumbs\.db|desktop\.ini)",
    re.DOTALL,
)


class ComposerPublisher(PackagePublisher):
    kind = "composer"
    manifest = MANIFEST

    def recognizes_archive(self, names: Sequence[str]) -> bool:
        return _manifest_member(names) is not None

    def prepare(self, source: Path, version: str | None, temp_dir: Path) -> PreparedPackage:
        if source.is_dir():
            return _from_directory(source, version, temp_dir)
        name, version, files = _read_archive(source, version)
        return _prepared(name, version, source, files)


def _from_directory(source: Path, version: str | None, temp_dir: Path) -> PreparedPackage:
    if not (source / MANIFEST).is_file():
        raise PackageError(f"{source} has no composer.json, so it is not a package's directory.")
    # Before Composer runs, which may run scripts of the package.
    _name, version = _identity(source / MANIFEST, (source / MANIFEST).read_bytes(), version)
    tracked = source_files(source)
    if MANIFEST not in tracked.files:
        raise PackageError(
            f"Git does not track composer.json of {source}. Run `git add composer.json` first."
        )
    archive = _composer_archive(source, version, temp_dir)
    notes = tracked.notes
    if tracked.git_root is not None:
        archive, notes = _tracked_only(source, archive, tracked)
    name, version, files = _read_archive(archive, version)
    if "vendor/composer/installed.json" in files:
        notes += (
            "the directory vendor is in the archive; `archive.exclude` in composer.json "
            "leaves it out",
        )
    return _prepared(name, version, archive, files, notes)


def _composer_archive(source: Path, version: str, temp_dir: Path) -> Path:
    """Let Composer pack *source*: it follows `.gitattributes` and `archive.exclude`."""
    program = find_program("composer")
    if program is None:
        raise PackageError(
            "composer is not on your PATH, and rvs packs a directory with it. Publish a ZIP file "
            "instead, for example the one of: git archive --format=zip -o package.zip HEAD"
        )
    environment = child_environment({"COMPOSER_ROOT_VERSION": version})
    # The archive has `composer.json`, whatever name this gives.
    environment.pop("COMPOSER", None)
    completed = subprocess.run(
        [
            *(program, "archive", "--no-interaction", "--format=zip"),
            *(f"--dir={temp_dir}", "--file=package"),
        ],
        cwd=source,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    archive = temp_dir / "package.zip"
    if completed.returncode or not archive.is_file():
        said = completed.stderr.strip() or completed.stdout.strip() or "It said nothing."
        raise PackageError(f"`composer archive` could not pack {source}:\n{said}")
    return archive


def _tracked_only(
    source: Path, archive: Path, tracked: SourceFiles
) -> tuple[Path, tuple[str, ...]]:
    """Copy *archive* without what Git does not track, such as `.env` and `vendor`.

    Composer packs every file of the directory. The packages of Packagist come from Git, so
    they never have such a file.
    """
    # With the time of the commit, a second run of a CI job gives the same bytes. Never a
    # constant one: PHP keeps the old code of a file whose time did not change in an update.
    committed = None if CHANGED in tracked.notes else commit_time(source)
    left_out: list[str] = []
    result = archive.with_name("tracked.zip")
    with (
        zipfile.ZipFile(archive, metadata_encoding="utf-8") as packed,
        zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as kept,
    ):
        for member in packed.infolist():
            if member.is_dir():
                continue
            if member.filename not in tracked.files and member.filename not in tracked.links:
                left_out.append(member.filename)
                continue
            entry = zipfile.ZipInfo(member.filename, _zip_time(committed) or member.date_time)
            entry.external_attr = member.external_attr
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.file_size = member.file_size
            with packed.open(member) as content, kept.open(entry, "w") as target:
                shutil.copyfileobj(content, target)
    if not left_out:
        return result, tracked.notes
    files = "1 file" if len(left_out) == 1 else f"{len(left_out):,} files"
    example = min(left_out, key=lambda path: (path.count("/"), path))
    note = f"left out, because Git does not track it: {files}, such as {example}"
    return result, (*(item for item in tracked.notes if item != UNTRACKED), note)


def _zip_time(committed: int | None) -> tuple[int, int, int, int, int, int] | None:
    if committed is None:
        return None
    year, month, day, hour, minute, second, *_ = time.gmtime(committed)
    # A ZIP file has no time before 1980.
    return (year, month, day, hour, minute, second) if year >= 1980 else (1980, 1, 1, 0, 0, 0)


def _read_archive(source: Path, version: str | None) -> tuple[str, str, list[str]]:
    """The name, the version and the files of a package's ZIP file."""
    try:
        with zipfile.ZipFile(source) as archive:
            names = archive.namelist()
            member = _manifest_member(names)
            if member is None:
                raise PackageError(
                    f"{source} has no composer.json, neither at its top nor in its only directory."
                )
            if archive.getinfo(member).file_size > MAX_MANIFEST_BYTES:
                raise PackageError(f"composer.json of {source} is larger than 1 MiB.")
            content = archive.read(member)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
        raise PackageError(f"{source} is not a ZIP file that rvs can read: {exc}") from exc
    name, version = _identity(source, content, version)
    return name, version, [path for path in names if not path.endswith("/")]


def _manifest_member(names: Collection[str]) -> str | None:
    """The `composer.json` that Composer reads: at the top, or in the only directory there."""
    if MANIFEST in names:
        return MANIFEST
    top = {name.partition("/")[0] for name in names}
    top = {entry for entry in top if _SYSTEM_ENTRY.fullmatch(entry) is None}
    member = f"{next(iter(top))}/{MANIFEST}" if len(top) == 1 else None
    return member if member in names else None


def _identity(source: Path, content: bytes, version: str | None) -> tuple[str, str]:
    """The name in `composer.json`, and the version: the given one, or the one in the file."""
    try:
        manifest: Any = json.loads(content)
    except ValueError as exc:
        raise PackageError(f"composer.json of {source} is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise PackageError(f"composer.json of {source} is not a JSON object.")
    name = manifest.get("name")
    if not isinstance(name, str) or not name:
        raise PackageError(f"composer.json of {source} has no `name`, such as acme/lib.")
    if _NAME.fullmatch(name) is None:
        raise PackageError(
            f"{name!r} is not a package name: write vendor/package in lower-case letters."
        )
    written = manifest.get("version")
    if version is None:
        if not isinstance(written, str) or not written:
            raise PackageError("Pass the version to publish, such as --version 1.2.0.")
        version = written
    elif isinstance(written, str) and _differ(written, version):
        raise PackageError(f"composer.json of {source} is version {written}, and not {version}.")
    if _DEVELOPMENT.fullmatch(version):
        raise PackageError(f"{version} is a development version. Publish a release, such as 1.2.0.")
    return name, version


def _differ(written: str, given: str) -> bool:
    """Whether two versions are surely not the same; the registry knows every notation."""
    numbers = [_NUMBERS.fullmatch(text) for text in (written, given)]
    left, right = (re.sub(r"(?:\.0+)+$", "", match[1]) if match else None for match in numbers)
    return left is not None and right is not None and left != right


def _prepared(
    name: str, version: str, archive: Path, files: Collection[str], notes: tuple[str, ...] = ()
) -> PreparedPackage:
    return PreparedPackage(
        name=name,
        version=version,
        archive=archive,
        upload_path=f"{name}/{quote(version, safe='')}.zip",
        file_count=len(files),
        notes=notes,
    )
