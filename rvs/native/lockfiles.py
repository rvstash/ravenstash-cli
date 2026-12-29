"""Read npm and uv lockfiles for their sources, and move npm's to a pinned target.

Only `rvs art native init` changes a lockfile, and only npm's: uv relocks by
itself when its index changes. Package files keep their bytes, so integrity
values stay valid when only the address changes.
"""

import json
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .pin import NPMJS_HOST, ravenstash_root


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from ..config import PackageRegistryEndpoints


class LockfileError(ValueError):
    """A lockfile rvs cannot read or change safely."""


# npm ------------------------------------------------------------------------

NPM_LOCKFILES = ("npm-shrinkwrap.json", "package-lock.json")


def npm_lockfile(root: Path) -> Path | None:
    """Return the lockfile npm uses in *root*: the shrinkwrap wins when both exist."""
    return next((root / name for name in NPM_LOCKFILES if (root / name).is_file()), None)


@dataclass
class NpmLock:
    path: Path
    text: str
    data: dict


def read_npm_lock(path: Path) -> NpmLock:
    try:
        # With its own line endings, which `dump_npm_lock` keeps.
        text = path.read_text(encoding="utf-8", newline="")
        data = json.loads(text)
    except (OSError, UnicodeError, ValueError) as exc:
        raise LockfileError(f"Cannot read {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise LockfileError(f"{path.name} is not an npm lockfile.")
    version = data.get("lockfileVersion")
    if version not in {2, 3}:
        raise LockfileError(
            f"{path.name} has lockfileVersion {version}; rvs changes versions 2 and 3 only. "
            "Run `rvs npm install --package-lock-only` with npm 7 or later to upgrade it first."
        )
    return NpmLock(path, text, data)


@dataclass(frozen=True)
class _Holder:
    """A lockfile entry that may carry a `resolved` address."""

    name: str
    entry: dict
    # False for the copy lockfileVersion 2 keeps in the npm 6 layout: it is
    # moved with the rest but counted once, through `packages`.
    counted: bool


def _resolved_holders(data: dict) -> Iterator[_Holder]:
    packages = data.get("packages")
    if isinstance(packages, dict):
        for key, entry in packages.items():
            if key and isinstance(entry, dict):
                name = entry.get("name")
                if not isinstance(name, str):
                    name = key.rsplit("node_modules/", 1)[-1] if "node_modules/" in key else ""
                yield _Holder(name, entry, True)
    counted = not isinstance(packages, dict)

    def legacy(tree: object) -> Iterator[_Holder]:
        if isinstance(tree, dict):
            for name, entry in tree.items():
                if isinstance(entry, dict):
                    yield _Holder(str(name), entry, counted)
                    yield from legacy(entry.get("dependencies"))

    # lockfileVersion 2 repeats the tree in the npm 6 layout.
    yield from legacy(data.get("dependencies"))


def _scope(name: str) -> str | None:
    return name.split("/", 1)[0] if name.startswith("@") and "/" in name else None


def _registry_tail(url: str, endpoints: PackageRegistryEndpoints) -> str | None:
    """Return `/NAME/-/FILE[?QUERY]` of a registry package address, or None.

    Only npm's public registry and Ravenstash targets of this profile count: a
    git, file, or other-host address is not a registry address rvs may move.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or parts.fragment:
        return None
    query = f"?{parts.query}" if parts.query else ""
    if (parts.hostname or "").lower() == NPMJS_HOST and parts.port in {None, 443}:
        tail = parts.path + query
    else:
        root = ravenstash_root(url, endpoints)
        if root is None:
            return None
        tail = url[len(root) :]
    return tail if "/-/" in tail and tail.startswith("/") else None


@dataclass
class NpmRewrite:
    moved: int = 0
    already: int = 0
    # Packages of a scope the project `.npmrc` sends to its own registry.
    scoped: int = 0
    # Addresses rvs leaves as they are: git, file, and other hosts.
    others: Counter[str] = field(default_factory=Counter)


def plan_npm_rewrite(
    lock: NpmLock,
    pin_url: str,
    endpoints: PackageRegistryEndpoints,
    *,
    apply: bool,
    scopes: frozenset[str] = frozenset(),
) -> NpmRewrite:
    """Count (and with *apply*, make) the moves of registry addresses to *pin_url*.

    Packages of *scopes* (`@acme`), which the project `.npmrc` sends to another
    registry, keep their addresses: npm downloads them from there.
    """
    base = pin_url.rstrip("/")
    result = NpmRewrite()
    for holder in _resolved_holders(lock.data):
        entry = holder.entry
        resolved = entry.get("resolved")
        if not isinstance(resolved, str) or entry.get("link") is True:
            continue
        if _scope(holder.name) in scopes:
            result.scoped += holder.counted
            continue
        tail = _registry_tail(resolved, endpoints)
        if tail is None:
            if holder.counted:
                try:
                    host = urlsplit(resolved).hostname
                except ValueError:
                    host = None
                result.others[host or resolved.split(":", 1)[0]] += 1
            continue
        target = base + tail
        if resolved == target:
            result.already += holder.counted
            continue
        result.moved += holder.counted
        if apply:
            entry["resolved"] = target
    return result


def dump_npm_lock(lock: NpmLock) -> str:
    """Serialize like npm does: its indentation, its line ending, a final newline."""
    lines = lock.text.splitlines()
    second = lines[1] if len(lines) > 1 else ""
    leading = second[: len(second) - len(second.lstrip())]
    indent: int | str = leading if leading.startswith("\t") else (len(leading) or 2)
    newline = "\r\n" if "\r\n" in lock.text else "\n"
    body = json.dumps(lock.data, indent=indent, ensure_ascii=False)
    return body.replace("\n", newline) + newline


def npm_repository_hints(lock: NpmLock, endpoints: PackageRegistryEndpoints) -> Counter[str]:
    """Count lockfile entries per Ravenstash repository root (`BASE/in/ar_x`)."""
    hints: Counter[str] = Counter()
    for holder in _resolved_holders(lock.data):
        resolved = holder.entry.get("resolved")
        if holder.counted and isinstance(resolved, str):
            root = ravenstash_root(resolved, endpoints)
            if root is not None and root.rsplit("/", 2)[-2] == "in":
                hints[root] += 1
    return hints


# uv -------------------------------------------------------------------------


def read_uv_lock(path: Path) -> list[dict]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise LockfileError(f"Cannot read {path.name}: {exc}") from exc
    packages = data.get("package")
    return (
        [item for item in packages if isinstance(item, dict)] if isinstance(packages, list) else []
    )


def uv_registry_sources(packages: list[dict]) -> Counter[str]:
    """Count locked packages per index address (`source = { registry = ... }`)."""
    sources: Counter[str] = Counter()
    for package in packages:
        source = package.get("source")
        if isinstance(source, dict) and isinstance(source.get("registry"), str):
            sources[source["registry"]] += 1
    return sources


def uv_versions(packages: list[dict]) -> dict[str, tuple[str, ...]]:
    versions: dict[str, list[str]] = {}
    for package in packages:
        name, version = package.get("name"), package.get("version")
        if isinstance(name, str) and isinstance(version, str):
            versions.setdefault(name, []).append(version)
    return {name: tuple(sorted(items)) for name, items in versions.items()}


def version_changes(
    before: dict[str, tuple[str, ...]], after: dict[str, tuple[str, ...]]
) -> list[str]:
    """Describe each package whose locked versions differ, for the init report."""
    changes = []
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name, ()), after.get(name, ())
        if old != new:
            changes.append(f"{name}: {', '.join(old) or 'none'} -> {', '.join(new) or 'none'}")
    return changes


def same_index(left: str, right: str) -> bool:
    return left.rstrip("/") == right.rstrip("/")
