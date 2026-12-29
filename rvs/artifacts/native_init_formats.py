"""What `rvs art native init` reads and writes in Cargo, .NET, and Composer projects."""

import json
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ..native import composer as native_composer
from ..native.adapters import adapter_for
from ..native.common import nearest_named_files
from ..native.dotnet import CONFIG_NAMES, NUGET_ORG_HOSTS, file_package_sources
from ..native.pin import address_host, display_path, ravenstash_root
from ..native.pin_edit import PinEdit, PinEditError
from ..native.pin_edit_formats import edit_cargo_config, edit_composer_json, edit_nuget_config
from .audit.cargo import in_workspace


if TYPE_CHECKING:
    from ..config import PackageRegistryEndpoints
    from ..native.pin import PinSource


FormatTool = Literal["cargo", "dotnet", "composer"]


@dataclass
class ToolProject:
    """The files of a project that a pin concerns."""

    config_path: Path
    source: PinSource | None
    lock: Path | None = None
    # The addresses that the lock file names, with the number of its entries.
    addresses: Counter[str] = field(default_factory=Counter)
    # The sources of other files above the project, which a pin switches off.
    sources_above: dict[Path, list[str]] = field(default_factory=dict)
    # Whether a file above says which packages come from which source.
    mapped_above: bool = False

    @property
    def pins_itself(self) -> bool:
        """Whether the pin is in the project's own file, and not in one of a folder above."""
        return self.source is not None and self.source.path.resolve() == self.config_path.resolve()


def read_project(tool: FormatTool, root: Path) -> ToolProject:
    """Read the project at *root*, which is the working directory."""
    return {"cargo": _cargo, "dotnet": _dotnet, "composer": _composer}[tool](root)


def edit_config(
    tool: FormatTool,
    project: ToolProject,
    text: str,
    *,
    pinned: str | None,
    url: str,
    comment: str,
    replace: bool,
) -> PinEdit:
    """The configuration *text* with *url* as its pin; *pinned* is the address of the present one.

    With the address that is there already, only what keeps the pin from counting alone changes.
    """
    path = project.config_path
    if tool == "cargo":
        if pinned == url:
            return PinEdit(text)
        ours = _replacement_of_crates_io(text) if pinned is not None else None
        return edit_cargo_config(
            path, text, ours=ours, url=url, comment=comment, replace_foreign=replace
        )
    if tool == "composer":
        return edit_composer_json(path, text, ours=pinned, url=url, replace_foreign=replace)
    if pinned is None and project.sources_above and not replace:
        file, sources = next(iter(project.sources_above.items()))
        hosts = ", ".join(sorted({address_host(source) for source in sources}))
        raise PinEditError(
            f"{display_path(file)} names package sources for this project, on {hosts}. Pass "
            "--replace to make Ravenstash the only source of this project instead."
        )
    return edit_nuget_config(
        path,
        text,
        ours=pinned,
        url=url,
        comment=comment,
        replace_foreign=replace,
        clear_mapping=project.mapped_above,
    )


# Cargo ----------------------------------------------------------------------


def _cargo(root: Path) -> ToolProject:
    top = _cargo_workspace(root)
    source = adapter_for("cargo", None).pin_source([])
    if source is not None and not _is_of_a_project(source.path.parent.parent, top):
        source = None
    present = (top / ".cargo" / name for name in ("config", "config.toml"))
    config = next((path for path in present if path.is_file()), top / ".cargo" / "config.toml")
    lock = top / "Cargo.lock"
    project = ToolProject(config, source)
    if lock.is_file():
        project.lock = lock
        packages = _toml(lock).get("package")
        project.addresses.update(
            package["source"].partition("#")[0].removeprefix("registry+").removeprefix("sparse+")
            for package in (packages if isinstance(packages, list) else [])
            if isinstance(package, dict) and isinstance(package.get("source"), str)
        )
    return project


def _cargo_workspace(root: Path) -> Path:
    """The folder of the workspace that the crate at *root* belongs to, or *root*."""
    return next((top for top in (root, *root.parents) if in_workspace(top, root)), root)


def _replacement_of_crates_io(text: str) -> str | None:
    source = tomllib.loads(text).get("source", {}).get("crates-io", {})
    return source.get("replace-with")


def _toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, tomllib.TOMLDecodeError:
        return {}


# .NET -----------------------------------------------------------------------


def _dotnet(root: Path) -> ToolProject:
    source = adapter_for("dotnet", None).pin_source([])
    if source is not None and not _is_of_a_project(source.path.parent, root):
        source = None
    present = (root / name for name in CONFIG_NAMES)
    config = next((path for path in present if path.is_file()), root / "nuget.config")
    project = ToolProject(config, source)
    above = [
        (path, file_package_sources(path))
        for path in nearest_named_files(CONFIG_NAMES, root.parent)
        if _is_of_a_project(path.parent, root)
    ]
    project.mapped_above = any(found.maps for _path, found in above)
    cleared = file_package_sources(config).clears
    for path, found in above:
        if cleared:
            break
        others = [
            address
            for address in found.addresses
            if address_host(address).lower() not in NUGET_ORG_HOSTS
            and (source is None or address != source.address)
        ]
        if others:
            project.sources_above[path] = others
        cleared = found.clears
    return project


def _is_of_a_project(folder: Path, root: Path) -> bool:
    """Whether a file in *folder* belongs to a project: one in the home directory does not.

    Unless the home directory is the project at *root* itself, as in some containers.
    """
    home, folder = Path.home().resolve(), folder.resolve()
    return folder == root.resolve() or (folder != home and folder not in home.parents)


# Composer -------------------------------------------------------------------


def _composer(root: Path) -> ToolProject:
    manifest, lock = native_composer.manifest_and_lock(root)
    project = ToolProject(manifest, adapter_for("composer", None).pin_source([]))
    if lock.is_file():
        project.lock = lock
        project.addresses.update(
            address for package in composer_packages(lock) if (address := _download(package))
        )
    return project


def composer_packages(lock: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(lock.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise PinEditError(f"{lock.name} is not valid JSON: {exc}") from exc
    found = (
        [data.get(key) for key in ("packages", "packages-dev")] if isinstance(data, dict) else []
    )
    return [
        item
        for items in found
        if isinstance(items, list)
        for item in items
        if isinstance(item, dict)
    ]


def composer_outside(lock: Path, url: str, endpoints: PackageRegistryEndpoints) -> int:
    """The packages that a lock file takes from packagist.org or another Ravenstash target.

    What comes from another repository of the project, or from a path, stays there.
    """
    target = ravenstash_root(url, endpoints)
    count = 0
    for package in composer_packages(lock):
        address = _download(package)
        root = ravenstash_root(address, endpoints) if address else None
        notified = str(package.get("notification-url") or "")
        if root != target and (root is not None or address_host(notified) == "packagist.org"):
            count += 1
    return count


def _download(package: dict[str, Any]) -> str | None:
    dist = package.get("dist")
    address = dist.get("url") if isinstance(dist, dict) else None
    return address if isinstance(address, str) else None
