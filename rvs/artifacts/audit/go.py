"""Read the modules of a Go project from its `go.mod`.

Since Go 1.17 a `go.mod` names every module that the project builds with, at the version that
Go chooses. `go.sum` also has modules and versions that Go only looked at, so it is read for an
older `go.mod` alone.
"""

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .model import Package, ReaderError, ReadResult, Skipped


if TYPE_CHECKING:
    from pathlib import Path


GO_MOD = "go.mod"
_GO_SUM = "go.sum"
_WORD = re.compile(r'"((?:[^"\\]|\\.)*)"|`([^`]*)`|(\(|\)|=>|[^\s()]+)')
_VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?")
_GO_VERSION = re.compile(r"(\d+)\.(\d+)")
# The first Go whose `go.mod` names the indirect modules too.
_COMPLETE_SINCE = (1, 17)


@dataclass
class _GoMod:
    module: str = ""
    go: tuple[int, int] = (0, 0)
    # Module -> (version, whether the project uses it itself).
    required: dict[str, tuple[str, bool]] = field(default_factory=dict)
    # (module, version, or "" for all) -> (module or folder, version or "" for a folder).
    replaced: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)


def read_mod(path: Path) -> ReadResult:
    mod = _parse(path)
    result = ReadResult(str(path))
    required = dict(mod.required)
    if mod.go < _COMPLETE_SINCE:
        others = _from_sum(path.with_name(_GO_SUM), known={mod.module, *required})
        # A replacement is in go.sum under its own name.
        for name, _version in mod.replaced.values():
            others.pop(name, None)
        required.update(others)
        result.notes.append(
            f"{path} is for a Go older than 1.17, so it does not name every module. The others "
            f"are the newest versions in {_GO_SUM}. `go mod tidy -go=1.17` completes {GO_MOD}."
        )
    for name, (version, direct) in required.items():
        target = mod.replaced.get((name, version)) or mod.replaced.get((name, ""))
        if target is not None and not target[1]:
            result.not_from_registry.append(Skipped(name, "local path"))
            continue
        name, version = target or (name, version)
        result.packages.append(Package(name, version, direct=direct))
    return result


def _parse(path: Path) -> _GoMod:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ReaderError(f"Cannot read {path}: {exc}") from exc
    mod = _GoMod()
    block = ""
    for number, line in enumerate(text.splitlines(), start=1):
        code, _, comment = line.partition("//")
        words = [next(filter(None, found), "") for found in _WORD.findall(code)]
        if block and words == [")"]:
            block = ""
            continue
        if not words:
            continue
        if not block and words[1:] == ["("]:
            block = words[0]
            continue
        verb, *values = [block, *words] if block else words
        try:
            _add(mod, verb, values, indirect=comment.split(";")[0].strip() == "indirect")
        except ValueError:
            # The line itself is not shown: it may be from any file.
            raise ReaderError(f"Cannot read line {number} of {path}.") from None
    if not mod.module:
        raise ReaderError(f"{path} names no module.")
    return mod


def _add(mod: _GoMod, verb: str, values: list[str], *, indirect: bool) -> None:
    if verb == "module":
        (mod.module,) = values
    elif verb == "go":
        found = _GO_VERSION.match(values[0]) if values else None
        if found is None:
            raise ValueError
        mod.go = (int(found[1]), int(found[2]))
    elif verb == "require":
        name, version = values
        known = mod.required.get(name)
        # Go takes the highest version that anything requires.
        if known is None or _order(version) > _order(known[0]):
            mod.required[name] = (version, not indirect)
    elif verb == "replace":
        arrow = values.index("=>")
        name, version = [*values[:arrow], ""][:2]
        target, target_version = [*values[arrow + 1 :], ""][:2]
        if not name or not target:
            raise ValueError
        mod.replaced[name, version] = (target, target_version)


def _from_sum(path: Path, *, known: set[str]) -> dict[str, tuple[str, bool]]:
    """The newest version of each module in `go.sum` that Go downloaded whole."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError, UnicodeError:
        return {}
    found: dict[str, tuple[str, bool]] = {}
    for line in lines:
        name, version, *_ = [*line.split(), "", ""]
        if not version or version.endswith(f"/{GO_MOD}") or name in known:
            continue
        if name not in found or _order(version) > _order(found[name][0]):
            found[name] = (version, False)
    return found


def _order(version: str) -> tuple[Any, ...]:
    """The key that orders versions as Go does; a text that is no version is the lowest."""
    parts = _VERSION.fullmatch(version)
    if parts is None:
        return (-1,)
    before = [
        (0, int(item), "") if item.isdigit() else (1, 0, item)
        for item in (parts[4] or "").split(".")
        if item
    ]
    return (int(parts[1]), int(parts[2]), int(parts[3]), not before, before)
