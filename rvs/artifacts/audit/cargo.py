"""Read the crates of a Cargo project from its `Cargo.lock`."""

import tomllib
from typing import TYPE_CHECKING, Any

from .model import Package, ReaderError, ReadResult, Skipped, classify_scopes


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


CARGO_LOCKFILE = "Cargo.lock"
MANIFEST = "Cargo.toml"
# `cargo vendor` writes this beside a crate, which may bring a lockfile of its own.
_VENDORED = ".cargo-checksum.json"
_REGISTRIES = ("registry+", "sparse+")
_SECTIONS = ("dependencies", "build-dependencies", "dev-dependencies")

type _Node = tuple[str, str, str]


def read_lock(path: Path) -> ReadResult:
    data = _load(path)
    entries = [item for item in data.get("package") or [] if isinstance(item, dict)]
    if not isinstance(data.get("package", []), list) or not (entries or "version" in data):
        raise ReaderError(f"{path} is not a Cargo lockfile.")
    by_name: dict[str, list[_Node]] = {}
    for entry in entries:
        by_name.setdefault(_node(entry)[0], []).append(_node(entry))

    def targets(entry: dict[str, Any]) -> list[_Node]:
        # "NAME", "NAME VERSION", or "NAME VERSION (SOURCE)": as much as tells it from others.
        found: list[_Node] = []
        for value in entry.get("dependencies") or []:
            name, version, source = [*str(value).split(" ", 2), "", ""][:3]
            found.extend(
                node
                for node in by_name.get(name, [])
                if version in ("", node[1])
                # Only the package itself has the commit of a Git source behind `#`.
                and source.strip("()") in ("", node[2].partition("#")[0])
            )
        return found

    crates = _own_crates(path.parent)
    result = ReadResult(str(path))
    prod: set[_Node] = set()
    dev: set[_Node] = set()
    for entry in entries:
        if entry.get("source"):
            continue
        # The project itself, a member of its workspace, or a crate in another folder.
        name = _node(entry)[0]
        folder, only_dev = crates.get(name, (None, frozenset()))
        if crates and (folder is None or not folder.is_relative_to(path.parent.resolve())):
            result.not_from_registry.append(Skipped(name, "local path"))
        for node in targets(entry):
            (dev if node[0] in only_dev else prod).add(node)
    edges = {_node(entry): targets(entry) if entry.get("source") else [] for entry in entries}
    flags = classify_scopes(edges, edges, prod_roots=prod, dev_roots=dev)
    for entry in entries:
        node = _node(entry)
        name, version, source = node
        if not name or not source:
            continue
        if not source.startswith(_REGISTRIES):
            reason = "Git" if source.startswith("git+") else "local path"
            result.not_from_registry.append(Skipped(name, reason))
        elif not version:
            result.not_pinned.append(Skipped(name, "no version"))
        else:
            result.packages.append(
                Package(name, version, direct=node in prod | dev, dev=flags[node][0])
            )
    return result


def is_vendored(directory: Path) -> bool:
    """Whether `cargo vendor` put the crate in *directory* there."""
    return (directory / _VENDORED).is_file()


def _node(entry: dict[str, Any]) -> _Node:
    return (
        str(entry.get("name") or ""),
        str(entry.get("version") or ""),
        str(entry.get("source") or ""),
    )


def _own_crates(root: Path) -> dict[str, tuple[Path, frozenset[str]]]:
    """The crates without a registry: name -> (folder, crates only its development needs).

    `Cargo.lock` does not say which dependencies are for development. Empty when the project
    has no readable `Cargo.toml`: then no dependency counts as one.
    """
    try:
        top = _load(root / MANIFEST)
    except ReaderError:
        return {}
    found: dict[str, tuple[Path, frozenset[str]]] = {}
    workspace = _table(top, "workspace")
    shared = _table(workspace, "dependencies")
    folders = [root, *_workspace_members(root, workspace)]
    folders += [root / path for path in _paths(shared)]
    seen: set[Path] = set()
    while folders:
        folder = folders.pop().resolve()
        if folder in seen:
            continue
        seen.add(folder)
        try:
            manifest = _load(folder / MANIFEST)
        except ReaderError:
            continue
        needs: dict[str, set[str]] = {section: set() for section in _SECTIONS}
        targets = [item for item in _table(manifest, "target").values() if isinstance(item, dict)]
        for tables in (manifest, *targets):
            for section in _SECTIONS:
                # Cargo also reads the older spelling with an underscore.
                own = _table(tables, section) or _table(tables, section.replace("-", "_"))
                needs[section].update(_crate(key, value, shared) for key, value in own.items())
                folders += [folder / path for path in _paths(own)]
        name = _table(manifest, "package").get("name")
        if isinstance(name, str):
            always = needs["dependencies"] | needs["build-dependencies"]
            found[name] = (folder, frozenset(needs["dev-dependencies"] - always))
    return found


def in_workspace(root: Path, crate: Path) -> bool:
    """Whether the crate in the folder *crate* shares the `Cargo.lock` of the workspace at *root*.

    A crate is a member when the workspace names it, or when another member has it as a path.
    """
    try:
        workspace = _load(root / MANIFEST).get("workspace")
    except ReaderError:
        return False
    if not isinstance(workspace, dict):
        return False
    root, crate = root.resolve(), crate.resolve()
    if crate == root:
        return True

    def named(key: str) -> bool:
        paths = workspace.get(key)
        return any(
            crate.is_relative_to(root / str(path))
            for path in (paths if isinstance(paths, list) else [])
        )

    if named("exclude") and not named("members"):
        return False
    return crate in {folder for folder, _only_dev in _own_crates(root).values()}


def _workspace_members(root: Path, workspace: dict[str, Any]) -> Iterator[Path]:
    members = workspace.get("members")
    for pattern in members if isinstance(members, list) else []:
        try:
            yield from root.glob(str(pattern))
        except NotImplementedError, OSError, ValueError:
            continue


def _paths(dependencies: dict[str, Any]) -> Iterator[str]:
    for value in dependencies.values():
        path = value.get("path") if isinstance(value, dict) else None
        if isinstance(path, str):
            yield path


def _crate(key: str, value: object, shared: dict[str, Any]) -> str:
    """The name of the crate that a project calls *key*."""
    if isinstance(value, dict) and value.get("workspace") is True:
        value = shared.get(key)
    name = value.get("package") if isinstance(value, dict) else None
    return name if isinstance(name, str) else key


def _table(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _load(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReaderError(f"Cannot read {path}: {exc}") from exc
