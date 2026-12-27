"""The Go part of `rvs art package publish`: a module's directory, or its ZIP file."""

import re
import zipfile
from typing import TYPE_CHECKING

from .go_module import (
    GO_MOD,
    MAX_BYTES,
    ModuleSums,
    check_files,
    check_version,
    escaped,
    module_files,
    module_path,
    read_zip,
    write_zip,
)
from .model import PackageError, PackagePublisher, PreparedPackage
from .source_files import is_tracked, source_files


if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

# Every member of a module's ZIP file is below `MODULE@VERSION/`.
_MEMBER = re.compile(r"([^@]+)@(v[^/@]+)/")
_LICENSE = "LICENSE"


class GoPublisher(PackagePublisher):
    kind = "go"
    manifest = GO_MOD

    def recognizes_archive(self, names: Sequence[str]) -> bool:
        return bool(names) and all(_MEMBER.match(name) for name in names)

    def prepare(self, source: Path, version: str | None, temp_dir: Path) -> PreparedPackage:
        if source.is_dir():
            return _from_directory(source, version, temp_dir)
        return _from_archive(source, version)


def _from_directory(source: Path, version: str | None, temp_dir: Path) -> PreparedPackage:
    if not (source / GO_MOD).is_file():
        raise PackageError(f"{source} has no go.mod, so it is not the directory of a module.")
    if version is None:
        raise PackageError("Pass the version to publish, such as --version v1.0.0.")
    found = source_files(source)
    if GO_MOD not in found.files:
        raise PackageError(f"Git does not track go.mod of {source}. Run `git add go.mod` first.")
    manifest = found.files[GO_MOD].read_text(encoding="utf-8", errors="replace")
    module = module_path(manifest)
    check_version(module, version, has_go_mod=True)
    files = module_files(found.files, manifest)
    # A module below the top of its repository gets the license of the repository, as the go
    # command gives it to one that it reads from Git.
    if _LICENSE not in files and found.git_root not in {None, source.resolve()}:
        assert found.git_root is not None
        if is_tracked(found.git_root, _LICENSE):
            files[_LICENSE] = found.git_root / _LICENSE
    check_files({path: file.stat().st_size for path, file in files.items()})
    archive = temp_dir / "module.zip"
    sums = write_zip(archive, module, version, files)
    return _prepared(sums, archive, len(files), found.notes)


def _from_archive(source: Path, version: str | None) -> PreparedPackage:
    try:
        with zipfile.ZipFile(source) as archive:
            members = archive.infolist()
            identity = _MEMBER.match(members[0].filename) if members else None
            if identity is None:
                raise PackageError(
                    f"The files in {source} must be below a directory MODULE@VERSION/, such as "
                    "corp.example/lib@v1.0.0/."
                )
            module, packed_version = identity.groups()
            if version not in {None, packed_version}:
                raise PackageError(f"{source} is version {packed_version}, and not {version}.")
            sizes = _sizes(source, members, identity[0])
            check_version(module, packed_version, has_go_mod=GO_MOD in sizes)
            check_files(sizes)
            sums = read_zip(archive, module, packed_version)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
        raise PackageError(f"{source} is not a ZIP file that rvs can read: {exc}") from exc
    return _prepared(sums, source, len(sizes))


def _sizes(source: Path, members: Sequence[zipfile.ZipInfo], prefix: str) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for member in members:
        name = member.filename
        if not name.startswith(prefix):
            raise PackageError(f"{name!r} in {source} is not below {prefix}.")
        if member.is_dir():
            # The checksum in go.sum would count it, and `go mod verify` would fail.
            raise PackageError(
                f"{source} has entries for directories, which Go does not pack. Publish the "
                "module's directory instead, or remove them with: "
                f"zip -d {source.name} '*/'"
            )
        path = name.removeprefix(prefix)
        if path in sizes:
            raise PackageError(f"{source} has {path!r} twice.")
        if "/" in path and path.rpartition("/")[2].lower() == GO_MOD:
            raise PackageError(f"{path!r} in {source} belongs to another module; leave it out.")
        sizes[path] = member.file_size
    if source.stat().st_size > MAX_BYTES:
        raise PackageError(f"{source} is larger than 500 MiB.")
    return sizes


def _prepared(
    sums: ModuleSums, archive: Path, file_count: int, notes: tuple[str, ...] = ()
) -> PreparedPackage:
    return PreparedPackage(
        name=sums.module,
        version=sums.version,
        archive=archive,
        upload_path=f"{escaped(sums.module)}/@v/{escaped(sums.version)}.zip",
        file_count=file_count,
        notes=notes,
        published_lines=sums.lines,
    )
