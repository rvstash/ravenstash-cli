"""Read the NuGet packages of a .NET project: its lock file, or what was restored."""

import json
import re
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET

from .model import Package, ReaderError, ReadResult, Skipped


if TYPE_CHECKING:
    from pathlib import Path


NUGET_LOCKFILE = "packages.lock.json"
PACKAGES_CONFIG = "packages.config"
ASSETS = "project.assets.json"
_LOCKFILE = re.compile(r"packages(\..+)?\.lock\.json", re.IGNORECASE)
# Not a C++ project, which may be the native part of an npm package.
_PROJECT = re.compile(r".+\.((?!vcxproj)\w+proj|slnx?)", re.IGNORECASE)


def is_lockfile_name(name: str) -> bool:
    """`packages.lock.json`, or `packages.PROJECT.lock.json` for projects in one folder."""
    return _LOCKFILE.fullmatch(name) is not None


def lockfiles(directory: Path) -> list[Path]:
    """What pins the versions of the projects in *directory*."""
    found = sorted(path for path in _files(directory) if is_lockfile_name(path.name))
    return found or [path for path in _files(directory) if path.name.lower() == PACKAGES_CONFIG]


def restored_file(directory: Path) -> Path | None:
    """What `dotnet restore` wrote for the project in *directory*."""
    if directory.name == "obj":
        # Read with the project above it.
        return None
    # One folder for the output of all projects has no `obj` in each of them.
    for path in (directory / "obj" / ASSETS, directory / ASSETS):
        if path.is_file():
            return path
    return None


def has_project(directory: Path) -> bool:
    return any(_PROJECT.fullmatch(path.name) for path in _files(directory))


def read(path: Path) -> ReadResult:
    """Read any of the files that this module names."""
    if path.name == ASSETS:
        return _read_assets(path)
    if path.name.lower() == PACKAGES_CONFIG:
        return _read_packages_config(path)
    return _read_lock(path)


def _read_lock(path: Path) -> ReadResult:
    data = _load(path)
    frameworks = data.get("dependencies")
    if not isinstance(frameworks, dict):
        raise ReaderError(f"{path} is not a NuGet lockfile.")
    result = ReadResult(str(path))
    for packages in frameworks.values():
        for name, entry in packages.items() if isinstance(packages, dict) else ():
            kind = str(entry.get("type", "")).lower() if isinstance(entry, dict) else ""
            if kind == "project":
                # Another project of the same solution.
                continue
            version = entry.get("resolved") if isinstance(entry, dict) else None
            _add(result, name, version, direct=kind == "direct")
    return result


def _read_assets(path: Path) -> ReadResult:
    data = _load(path)
    libraries = data.get("libraries")
    if not isinstance(libraries, dict):
        raise ReaderError(f"{path} was not written by a NuGet restore.")
    project = data.get("project")
    frameworks = project.get("frameworks") if isinstance(project, dict) else None
    direct = {
        name.lower()
        for framework in (frameworks.values() if isinstance(frameworks, dict) else ())
        if isinstance(framework, dict) and isinstance(framework.get("dependencies"), dict)
        for name in framework["dependencies"]
    }
    result = ReadResult(str(path))
    for key, entry in libraries.items():
        if isinstance(entry, dict) and entry.get("type") == "package":
            name, _, version = key.partition("/")
            _add(result, name, version, direct=name.lower() in direct)
    return result


def _read_packages_config(path: Path) -> ReadResult:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise ReaderError(f"Cannot read {path}: {exc}") from exc
    result = ReadResult(str(path))
    # The file has every package, and does not say which of them the project itself uses.
    for item in root.iter("package"):
        dev = str(item.get("developmentDependency")).lower() == "true"
        _add(result, item.get("id") or "", item.get("version"), dev=dev)
    return result


def _add(
    result: ReadResult, name: str, version: object, *, direct: bool = False, dev: bool = False
) -> None:
    if not name:
        return
    if isinstance(version, str) and version:
        result.packages.append(Package(name, version, direct=direct, dev=dev))
    else:
        result.not_pinned.append(Skipped(name, "no version"))


def _files(directory: Path) -> list[Path]:
    try:
        return [path for path in directory.iterdir() if path.is_file()]
    except OSError:
        return []


def _load(path: Path) -> dict[str, Any]:
    try:
        # Visual Studio may write a byte order mark.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ReaderError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ReaderError(f"{path} is not a JSON object.")
    return data
