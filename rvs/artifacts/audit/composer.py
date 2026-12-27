"""Read the Composer packages of a project: its lock file, or what is installed."""

import json
import re
from typing import TYPE_CHECKING, Any

from .model import Package, ReaderError, ReadResult, Skipped


if TYPE_CHECKING:
    from pathlib import Path


COMPOSER_LOCKFILE = "composer.lock"
MANIFEST = "composer.json"
_INSTALLED = "composer/installed.json"
# `dev-main` and `2.x-dev` are the names of branches: their content changes, and no
# repository of Ravenstash has them.
_BRANCH = re.compile(r"dev-.*|.*[.-]?dev", re.IGNORECASE)


def is_branch(version: str) -> bool:
    return _BRANCH.fullmatch(version.strip()) is not None


def read_lock(path: Path) -> ReadResult:
    data = _load(path)
    if not isinstance(data.get("packages"), list):
        raise ReaderError(f"{path} is not a Composer lockfile.")
    direct = _direct_names(path.with_name(MANIFEST))
    result = ReadResult(str(path))
    _add(result, data["packages"], direct)
    _add(result, data.get("packages-dev"), direct, dev=True)
    return result


def installed_file(directory: Path) -> Path | None:
    """The list of the packages that Composer installed for the project in *directory*."""
    try:
        config = _load(directory / MANIFEST).get("config")
    except ReaderError:
        config = None
    vendor = config.get("vendor-dir") if isinstance(config, dict) else None
    path = directory / (vendor if isinstance(vendor, str) and vendor else "vendor") / _INSTALLED
    return path if path.is_file() else None


def read_installed(path: Path, directory: Path | None = None) -> ReadResult:
    """Read `installed.json`; *directory* is the project, when it is known."""
    data = _load(path)
    if not isinstance(data.get("packages"), list):
        raise ReaderError(f"{path} was not written by Composer 2. Install the project with it.")
    dev_names = data.get("dev-package-names")
    dev = {str(name).lower() for name in dev_names} if isinstance(dev_names, list) else set()
    result = ReadResult(str(path))
    direct = _direct_names(directory / MANIFEST) if directory is not None else set()
    _add(result, data["packages"], direct, dev_names=dev)
    return result


def is_installed_package(directory: Path) -> bool:
    """Whether *directory* belongs to a package that Composer installed, not to the project."""
    return any((parent / _INSTALLED).is_file() for parent in directory.parents)


def _add(
    result: ReadResult,
    packages: object,
    direct: set[str],
    *,
    dev: bool = False,
    dev_names: set[str] | None = None,
) -> None:
    for entry in packages if isinstance(packages, list) else []:
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name:
            continue
        version = entry.get("version")
        dist = entry.get("dist")
        if isinstance(dist, dict) and dist.get("type") == "path":
            result.not_from_registry.append(Skipped(name, "local path"))
        elif not isinstance(version, str) or not version:
            result.not_pinned.append(Skipped(name, "no version"))
        elif is_branch(version):
            result.not_from_registry.append(Skipped(name, f"branch {version}"))
        else:
            result.packages.append(
                Package(
                    name,
                    version,
                    direct=name.lower() in direct,
                    dev=dev or name.lower() in (dev_names or ()),
                )
            )


def _direct_names(manifest: Path) -> set[str]:
    """The packages that *manifest* names itself, in lower case."""
    try:
        data = _load(manifest)
    except ReaderError:
        # The lockfile alone says which versions there are.
        return set()
    sections = [data.get("require"), data.get("require-dev")]
    return {name.lower() for section in sections if isinstance(section, dict) for name in section}


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReaderError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ReaderError(f"{path} is not a JSON object.")
    return data
