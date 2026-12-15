"""Read pinned Python dependencies from lockfiles, requirements files, and environments.

Nothing here runs package code or resolves a range. An installed environment
is read from its ``*.dist-info`` and ``*.egg-info`` metadata directly; only an
interpreter outside a virtual environment is run, once, with ``-I -S``, to
print where its packages are installed.
"""

import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from email.parser import HeaderParser
from pathlib import Path
from typing import TYPE_CHECKING, Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from .model import Package, ReaderError, ReadResult, Skipped, classify_scopes


if TYPE_CHECKING:
    from collections.abc import Container


PYPI_LOCKFILES = ("uv.lock", "poetry.lock", "pylock.toml")
REQUIREMENTS_FILE = "requirements.txt"
_PYLOCK_NAME = re.compile(r"^pylock\.([^.]+\.)?toml$")
_INTERPRETER_TIMEOUT_SECONDS = 30
# Prints the interpreter's own install folders; `-S` keeps `site` (and .pth code) from running.
_SITE_PACKAGES_PROBE = (
    "import json, sysconfig; p = sysconfig.get_paths(); "
    "print(json.dumps(sorted({p['purelib'], p['platlib']})))"
)


def is_pylock_name(name: str) -> bool:
    return _PYLOCK_NAME.fullmatch(name) is not None


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ReaderError(f"Cannot read {path}: {exc}") from exc


def _requirement_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return canonicalize_name(Requirement(value).name)
    except InvalidRequirement:
        return None


@dataclass(frozen=True)
class ProjectRoots:
    """Canonical names a project declares, by scope."""

    prod: frozenset[str] = frozenset()
    optional: frozenset[str] = frozenset()
    dev: frozenset[str] = frozenset()

    @property
    def all(self) -> frozenset[str]:
        return self.prod | self.optional | self.dev


def project_roots(directory: Path) -> ProjectRoots:
    """Read the dependencies ``pyproject.toml`` declares, without resolving them."""
    path = directory / "pyproject.toml"
    if not path.is_file():
        return ProjectRoots()
    try:
        data = _load_toml(path)
    except ReaderError:
        return ProjectRoots()
    prod: set[str] = set()
    optional: set[str] = set()
    dev: set[str] = set()
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    assert isinstance(project, dict)
    prod.update(filter(None, map(_requirement_name, project.get("dependencies") or [])))
    for values in (project.get("optional-dependencies") or {}).values():
        optional.update(filter(None, map(_requirement_name, values or [])))
    for values in (data.get("dependency-groups") or {}).values():
        dev.update(filter(None, map(_requirement_name, values or [])))
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    assert isinstance(tool, dict)
    uv = tool.get("uv") if isinstance(tool.get("uv"), dict) else {}
    assert isinstance(uv, dict)
    dev.update(filter(None, map(_requirement_name, uv.get("dev-dependencies") or [])))
    poetry = tool.get("poetry") if isinstance(tool.get("poetry"), dict) else {}
    assert isinstance(poetry, dict)
    prod.update(canonicalize_name(name) for name in poetry.get("dependencies") or {})
    dev.update(canonicalize_name(name) for name in poetry.get("dev-dependencies") or {})
    for group in (poetry.get("group") or {}).values():
        if isinstance(group, dict):
            dev.update(canonicalize_name(name) for name in group.get("dependencies") or {})
    prod.discard("python")
    return ProjectRoots(frozenset(prod), frozenset(optional - prod), frozenset(dev - prod))


# ── uv.lock ──


def read_uv_lock(path: Path) -> ReadResult:
    """Read a uv lockfile, auditing every version it lists for a package."""
    data = _load_toml(path)
    if data.get("version") != 1:
        raise ReaderError(
            f"{path} has lockfile version {data.get('version')!r}; rvs reads version 1."
        )
    entries = [item for item in data.get("package") or [] if isinstance(item, dict)]
    manifest = data.get("manifest") if isinstance(data.get("manifest"), dict) else {}
    assert isinstance(manifest, dict)
    members = {canonicalize_name(str(name)) for name in manifest.get("members") or []}
    result = ReadResult(str(path))

    by_name: dict[str, list[tuple[str, str]]] = {}
    for entry in entries:
        name = canonicalize_name(str(entry.get("name", "")))
        by_name.setdefault(name, []).append((name, str(entry.get("version", ""))))

    requested_extras: dict[str, set[str]] = {}

    def targets(dependencies: object) -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        for dependency in dependencies if isinstance(dependencies, list) else []:
            if not isinstance(dependency, dict) or not dependency.get("name"):
                continue
            name = canonicalize_name(str(dependency["name"]))
            version = dependency.get("version")
            choices = by_name.get(name, [])
            found.extend(item for item in choices if version is None or item[1] == str(version))
            for extra in dependency.get("extra") or []:
                requested_extras.setdefault(name, set()).add(str(extra))
        return found

    projects: list[dict[str, Any]] = []
    roots: dict[str, set[tuple[str, str]]] = {"prod": set(), "optional": set(), "dev": set()}
    for entry in entries:
        source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
        assert isinstance(source, dict)
        name = canonicalize_name(str(entry.get("name", "")))
        if _is_uv_project(name, source, members):
            projects.append(entry)
            roots["prod"].update(targets(entry.get("dependencies")))
            for values in (entry.get("optional-dependencies") or {}).values():
                roots["optional"].update(targets(values))
            for values in (entry.get("dev-dependencies") or {}).values():
                roots["dev"].update(targets(values))

    edges: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for entry in entries:
        node = (canonicalize_name(str(entry.get("name", ""))), str(entry.get("version", "")))
        edges[node] = targets(entry.get("dependencies"))
    # Extras requested anywhere add their dependencies to the package's edges.
    for entry in entries:
        name = canonicalize_name(str(entry.get("name", "")))
        node = (name, str(entry.get("version", "")))
        optional_deps = entry.get("optional-dependencies") or {}
        for extra in requested_extras.get(name, ()):
            edges[node].extend(targets(optional_deps.get(extra)))

    flags = classify_scopes(
        edges,
        edges,
        prod_roots=roots["prod"],
        optional_roots=roots["optional"],
        dev_roots=roots["dev"],
    )
    direct = roots["prod"] | roots["optional"] | roots["dev"]
    project_ids = {id(item) for item in projects}
    for entry in entries:
        if id(entry) in project_ids:
            continue
        display = str(entry.get("name", ""))
        source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
        assert isinstance(source, dict)
        reason = _uv_source_reason(source)
        version = entry.get("version")
        if reason is None and not isinstance(version, str):
            reason = "no version"
        if reason is not None:
            result.not_from_registry.append(Skipped(display, reason))
            continue
        assert isinstance(version, str)
        node = (canonicalize_name(display), version)
        dev, optional = flags.get(node, (False, False))
        result.packages.append(
            Package(display, version, direct=node in direct, dev=dev, optional=optional)
        )
    return result


def _is_uv_project(name: str, source: dict[str, Any], members: Container[str]) -> bool:
    if not ("editable" in source or "virtual" in source):
        return False
    if members:
        return name in members
    return str(source.get("editable") or source.get("virtual")) == "."


def _uv_source_reason(source: dict[str, Any]) -> str | None:
    if "registry" in source:
        return None
    if "git" in source:
        return "Git"
    if "editable" in source:
        return "editable install"
    if "path" in source or "directory" in source or "virtual" in source:
        return "local path"
    if "url" in source:
        return "URL"
    return "unknown source"


# ── poetry.lock ──


def read_poetry_lock(path: Path) -> ReadResult:
    data = _load_toml(path)
    roots = project_roots(path.parent)
    result = ReadResult(str(path))
    for entry in data.get("package") or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        name = str(entry["name"])
        source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
        assert isinstance(source, dict)
        source_type = source.get("type")
        # `legacy` is a package index other than PyPI: still a registry.
        if source_type not in (None, "legacy"):
            reason = {"git": "Git", "url": "URL"}.get(str(source_type), "local path")
            result.not_from_registry.append(Skipped(name, reason))
            continue
        version = entry.get("version")
        if not isinstance(version, str) or not version:
            result.not_from_registry.append(Skipped(name, "no version"))
            continue
        groups = entry.get("groups")
        if isinstance(groups, list):
            dev = "main" not in groups
        else:
            dev = entry.get("category") == "dev"
        result.packages.append(
            Package(
                name,
                version,
                direct=canonicalize_name(name) in roots.all,
                dev=dev,
                optional=entry.get("optional") is True,
            )
        )
    return result


# ── pylock.toml (PEP 751) ──


def read_pylock(path: Path) -> ReadResult:
    data = _load_toml(path)
    lock_version = str(data.get("lock-version", ""))
    if lock_version.split(".", 1)[0] != "1":
        raise ReaderError(
            f"{path} has lock-version {lock_version or 'unknown'}; rvs reads version 1."
        )
    roots = project_roots(path.parent)
    result = ReadResult(str(path))
    for entry in data.get("packages") or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        name = str(entry["name"])
        if "vcs" in entry:
            result.not_from_registry.append(Skipped(name, "Git"))
            continue
        if "directory" in entry:
            directory = entry["directory"] if isinstance(entry["directory"], dict) else {}
            editable = directory.get("editable") is True
            result.not_from_registry.append(
                Skipped(name, "editable install" if editable else "local path")
            )
            continue
        if "archive" in entry:
            result.not_from_registry.append(Skipped(name, "URL"))
            continue
        version = entry.get("version")
        if not isinstance(version, str) or not version:
            result.not_from_registry.append(Skipped(name, "no version"))
            continue
        result.packages.append(Package(name, version, direct=canonicalize_name(name) in roots.all))
    return result


# ── requirements.txt ──

_COMMENT = re.compile(r"(^|\s)#.*$")
_INLINE_OPTION = re.compile(r"\s--?[A-Za-z]")
_ARCHIVE_SUFFIXES = (".whl", ".tar.gz", ".tgz", ".zip", ".tar.bz2", ".tar")
_INCLUDE_OPTIONS = ("-r", "--requirement")
_CONSTRAINT_OPTIONS = ("-c", "--constraint")
_EDITABLE_OPTIONS = ("-e", "--editable")
_ALL_LINE_OPTIONS = (*_INCLUDE_OPTIONS, *_CONSTRAINT_OPTIONS, *_EDITABLE_OPTIONS)


def _logical_lines(text: str) -> list[tuple[int, str]]:
    """Return each logical line with the number of the physical line it starts on."""
    lines: list[tuple[int, str]] = []
    pending = ""
    start = 0
    for number, raw in enumerate(text.splitlines(), start=1):
        if not pending:
            start = number
        if raw.endswith("\\"):
            pending += raw[:-1] + " "
            continue
        line = _COMMENT.sub("", pending + raw).strip()
        pending = ""
        if line:
            lines.append((start, line))
    if pending.strip():
        lines.append((start, _COMMENT.sub("", pending).strip()))
    return lines


def _split_option(line: str) -> tuple[str, str]:
    """Split ``-r file``, ``-rfile``, ``--requirement=file``, or ``--requirement file``."""
    if line.startswith("--"):
        option, separator, value = line.partition("=")
        if separator and " " not in option:
            return option, value.strip()
        option, _, value = line.partition(" ")
        return option, value.strip()
    for short in _ALL_LINE_OPTIONS:
        if len(short) == 2 and line.startswith(short):
            return short, line[2:].strip().removeprefix("=").strip()
    option, _, value = line.partition(" ")
    return option, value.strip()


def _location_name(value: str) -> str:
    """Name a URL or path dependency without repeating its address."""
    egg = re.search(r"[#&]egg=([A-Za-z0-9._-]+)", value)
    if egg:
        return egg.group(1)
    tail = value.split("#", 1)[0].split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return tail.removesuffix(".git") or "(unnamed)"


def read_requirements(path: Path, *, _seen: set[Path] | None = None) -> ReadResult:
    """Read a requirements file; only ``==`` pins without wildcards are audited."""
    seen = _seen if _seen is not None else set()
    try:
        resolved = path.resolve()
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReaderError(f"Cannot read {path}: {exc}") from exc
    seen.add(resolved)
    result = ReadResult(str(path))
    for number, line in _logical_lines(text):
        if line.startswith("-"):
            option, value = _split_option(line)
            if option in _INCLUDE_OPTIONS:
                _include(path, value, result, seen)
            elif option in _EDITABLE_OPTIONS:
                result.not_from_registry.append(Skipped(_location_name(value), "editable install"))
            # Constraint files, index and find-links options, and other pip
            # options are not dependencies: ignored and never sent.
            continue
        requirement_text = _INLINE_OPTION.split(f" {line}", maxsplit=1)[0].strip()
        lowered = requirement_text.lower()
        if (
            "://" in lowered.split("@", 1)[0]
            or lowered.startswith((".", "/", "~", "\\"))
            or (lowered.endswith(_ARCHIVE_SUFFIXES) and "==" not in lowered and "@" not in lowered)
        ):
            reason = "Git" if lowered.startswith(("git+", "git:")) else "URL or local path"
            result.not_from_registry.append(Skipped(_location_name(requirement_text), reason))
            continue
        try:
            requirement = Requirement(requirement_text)
        except InvalidRequirement:
            # The line is not echoed: an unreadable line may hold anything, even a secret.
            result.not_pinned.append(
                Skipped(f"{path.name} line {number}", "not a readable requirement")
            )
            continue
        if requirement.url:
            reason = "Git" if requirement.url.lower().startswith("git+") else "URL or local path"
            result.not_from_registry.append(Skipped(requirement.name, reason))
            continue
        specifiers = list(requirement.specifier)
        pinned = (
            len(specifiers) == 1
            and specifiers[0].operator in ("==", "===")
            and "*" not in specifiers[0].version
        )
        if not pinned:
            result.not_pinned.append(
                Skipped(requirement.name, str(requirement.specifier) or "no version")
            )
            continue
        result.packages.append(Package(requirement.name, specifiers[0].version, direct=True))
    return result


def _include(parent: Path, value: str, result: ReadResult, seen: set[Path]) -> None:
    if not value:
        return
    if "://" in value:
        result.notes.append(f"{parent}: the remote requirements file {value!r} was not read.")
        return
    included = Path(value).expanduser()
    if not included.is_absolute():
        included = parent.parent / included
    if included.resolve() in seen:
        return
    nested = read_requirements(included, _seen=seen)
    result.packages.extend(nested.packages)
    result.not_from_registry.extend(nested.not_from_registry)
    result.not_pinned.extend(nested.not_pinned)
    result.notes.extend(nested.notes)


# ── installed environments ──


@dataclass(frozen=True)
class Environment:
    """An installed Python environment and the folders its packages are in."""

    label: str
    site_packages: tuple[Path, ...]


def virtual_environment_site_packages(root: Path) -> tuple[Path, ...]:
    """Return the site-packages folders of a virtual environment, POSIX or Windows."""
    candidates = [
        *sorted(root.glob("lib/python*/site-packages")),
        *sorted(root.glob("lib/pypy*/site-packages")),
        *sorted(root.glob("lib64/python*/site-packages")),
        root / "Lib" / "site-packages",
        root / "lib" / "site-packages",
    ]
    found: list[Path] = []
    identities: set[Path] = set()
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        identity = candidate.resolve()
        if identity in identities:
            continue
        identities.add(identity)
        found.append(candidate)
    return tuple(found)


def _venv_root_of_interpreter(interpreter: Path) -> Path | None:
    """Return the virtual environment an interpreter path belongs to, if any.

    The path is not resolved: a virtual environment's interpreter is often a
    link to the base interpreter.
    """
    for root in (interpreter.parent.parent, interpreter.parent):
        if (root / "pyvenv.cfg").is_file():
            return root
    return None


def environment_from_python(value: str) -> Environment:
    """Return the environment ``--python`` names: a venv folder or an interpreter."""
    from ...runtime.tools import find_program

    separators = [os.sep, *([os.altsep] if os.altsep else [])]
    if any(separator in value for separator in separators) or Path(value).exists():
        path = Path(value).expanduser().absolute()
    else:
        found = find_program(value)
        if found is None:
            raise ReaderError(f"--python: '{value}' was not found on PATH.")
        path = Path(found)
    if path.is_dir():
        site_packages = virtual_environment_site_packages(path)
        if not site_packages:
            raise ReaderError(f"--python: {path} has no site-packages folder.")
        return Environment(str(path), site_packages)
    if os.name == "nt" and not path.is_file() and path.with_suffix(".exe").is_file():
        path = path.with_suffix(".exe")
    if not path.is_file():
        raise ReaderError(f"--python: '{value}' is not a file or folder.")
    root = _venv_root_of_interpreter(path)
    if root is not None:
        site_packages = virtual_environment_site_packages(root)
        if site_packages:
            return Environment(str(root), site_packages)
    return Environment(str(path), _interpreter_site_packages(path))


def _interpreter_site_packages(interpreter: Path) -> tuple[Path, ...]:
    from ...subprocesses import child_environment

    try:
        completed = subprocess.run(
            [str(interpreter), "-I", "-S", "-c", _SITE_PACKAGES_PROBE],
            capture_output=True,
            text=True,
            timeout=_INTERPRETER_TIMEOUT_SECONDS,
            env=child_environment(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReaderError(f"--python: could not run {interpreter}: {exc}") from exc
    try:
        paths = json.loads(completed.stdout.strip().splitlines()[-1])
    except IndexError, ValueError:
        paths = None
    if completed.returncode != 0 or not isinstance(paths, list):
        raise ReaderError(f"--python: {interpreter} did not report its site-packages folders.")
    return tuple(Path(str(item)) for item in paths if Path(str(item)).is_dir())


def project_environment(directory: Path, *, use_virtual_env: bool) -> Environment | None:
    """Return the active (``VIRTUAL_ENV``) or project (``.venv``) environment, if any."""
    if use_virtual_env and (virtual_env := os.environ.get("VIRTUAL_ENV")):
        root = Path(virtual_env)
        site_packages = virtual_environment_site_packages(root)
        if site_packages:
            return Environment(f"{root} (VIRTUAL_ENV)", site_packages)
    root = directory / ".venv"
    if root.is_dir():
        site_packages = virtual_environment_site_packages(root)
        if site_packages:
            return Environment(str(root), site_packages)
    return None


def read_environment(environment: Environment) -> ReadResult:
    """Read every distribution installed in *environment*, by its metadata folders."""
    result = ReadResult(f"{environment.label} (installed packages)")
    for folder in environment.site_packages:
        try:
            entries = sorted(folder.iterdir())
        except OSError as exc:
            raise ReaderError(f"Cannot read {folder}: {exc}") from exc
        for entry in entries:
            _read_distribution(entry, result)
    return result


def _read_distribution(entry: Path, result: ReadResult) -> None:
    name = entry.name
    if name.endswith(".egg-link"):
        result.not_from_registry.append(Skipped(name.removesuffix(".egg-link"), "editable install"))
        return
    if name.endswith(".dist-info") and entry.is_dir():
        metadata = entry / "METADATA"
    elif name.endswith(".egg-info"):
        metadata = entry / "PKG-INFO" if entry.is_dir() else entry
    else:
        return
    try:
        headers = HeaderParser().parsestr(metadata.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return
    stem = name.rsplit(".", 1)[0]
    fallback_name, _, rest = stem.partition("-")
    project = headers.get("Name") or fallback_name
    version = headers.get("Version") or rest.split("-", 1)[0]
    if not project or not version:
        return
    reason = _direct_url_reason(entry / "direct_url.json") if entry.is_dir() else None
    if reason is not None:
        result.not_from_registry.append(Skipped(str(project), reason))
        return
    # Installers write REQUESTED when the user asked for the package (PEP 376).
    direct = entry.is_dir() and (entry / "REQUESTED").is_file()
    result.packages.append(Package(str(project), str(version), direct=direct))


def _direct_url_reason(path: Path) -> str | None:
    """Return why a PEP 610 ``direct_url.json`` marks a package as not from a registry."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError, ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if "vcs_info" in data:
        return "Git" if (data["vcs_info"] or {}).get("vcs") in (None, "git") else "version control"
    if "dir_info" in data:
        editable = isinstance(data["dir_info"], dict) and data["dir_info"].get("editable")
        return "editable install" if editable else "local path"
    if "archive_info" in data:
        return "URL or local archive"
    return None
