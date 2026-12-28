"""Find what to audit in project folders: lockfiles first, then installed packages."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ...native.lockfiles import NPM_LOCKFILES
from . import composer, npm, pypi
from .model import AUDIT_FORMATS, AuditFormat, ReaderError, ReadResult


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence


# Folders `--recursive` never enters, besides hidden ones and virtual environments.
SKIPPED_FOLDERS = frozenset(
    {
        "node_modules",
        "bower_components",
        "venv",
        "__pycache__",
        "site-packages",
        "__pypackages__",
    }
)
_PYTHON_PROJECT_FILES = ("pyproject.toml", "setup.py", "setup.cfg", "Pipfile")
_MAX_HINT_DEPTH = 3
_MAX_HINTS = 10

NPM_LOCKFILE_NAMES = (*NPM_LOCKFILES, npm.PNPM_LOCKFILE, npm.YARN_LOCKFILE)
LOCKFILE_NAMES = (
    *NPM_LOCKFILE_NAMES,
    *pypi.PYPI_LOCKFILES,
    pypi.REQUIREMENTS_FILE,
    composer.COMPOSER_LOCKFILE,
)


@dataclass
class FormatInputs:
    results: list[ReadResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Named with --format, or by the path of a file, and not only discovered.
    requested: bool = False

    @property
    def found(self) -> bool:
        return bool(self.results or self.errors)


@dataclass(frozen=True)
class Options:
    formats: tuple[AuditFormat, ...]
    env: bool = False
    python: str | None = None
    recursive: bool = False
    # The user named the format with --format, so an absent input is an error.
    explicit_formats: bool = False


# Suffixes of the files read as pip requirements files, besides requirements.txt.
_REQUIREMENTS_SUFFIXES = (".txt", ".in")


def lockfile_reader(path: Path) -> tuple[AuditFormat, Callable[[], ReadResult]]:
    """Return the format and reader for a file named with ``--lockfile``.

    Other ``.txt`` and ``.in`` files are read as pip requirements files; any other
    name raises ReaderError, since its format cannot be told.
    """
    name = path.name
    if name in NPM_LOCKFILES:
        return "npm", lambda: npm.read_package_lock(path)
    if name == ".package-lock.json":
        return "npm", lambda: npm.read_package_lock(path, hidden=True)
    if name == npm.PNPM_LOCKFILE or (name == "lock.yaml" and path.parent.name == ".pnpm"):
        return "npm", lambda: npm.read_pnpm_lock(path)
    if name == npm.YARN_LOCKFILE:
        return "npm", lambda: npm.read_yarn_lock(path)
    if name == "uv.lock":
        return "pypi", lambda: pypi.read_uv_lock(path)
    if name == "poetry.lock":
        return "pypi", lambda: pypi.read_poetry_lock(path)
    if pypi.is_pylock_name(name):
        return "pypi", lambda: pypi.read_pylock(path)
    if name == composer.COMPOSER_LOCKFILE:
        return "composer", lambda: composer.read_lock(path)
    if name == "installed.json" and path.parent.name == "composer":
        return "composer", lambda: composer.read_installed(path)
    if path.suffix.lower() in _REQUIREMENTS_SUFFIXES:
        return "pypi", lambda: pypi.read_requirements(path)
    raise ReaderError(
        f"Cannot tell what {path} is. Pass an npm, Python, or Composer lockfile "
        "(package-lock.json, pnpm-lock.yaml, yarn.lock, uv.lock, poetry.lock, pylock.toml, "
        "composer.lock) or a pip requirements file ending in .txt or .in."
    )


def collect(
    paths: Sequence[Path], lockfiles: Sequence[Path], options: Options
) -> dict[AuditFormat, FormatInputs]:
    """Read every input for the requested formats.

    Formats named by ``--lockfile`` use only those files; the other formats are
    discovered in *paths*. A path that is a file is treated like ``--lockfile``.
    A file whose format cannot be told raises ReaderError.
    """
    found: dict[AuditFormat, FormatInputs] = {
        kind: FormatInputs(requested=options.explicit_formats) for kind in options.formats
    }
    explicit = [*lockfiles, *(path for path in paths if path.is_file())]
    folders = [path for path in paths if not path.is_file()]
    from_lockfiles: set[AuditFormat] = set()
    for path in explicit:
        lockfile_kind, read = lockfile_reader(path)
        if lockfile_kind not in found:
            continue
        from_lockfiles.add(lockfile_kind)
        found[lockfile_kind].requested = True
        _read_into(found[lockfile_kind], read)
    remaining: tuple[AuditFormat, ...] = tuple(
        item for item in options.formats if item not in from_lockfiles
    )
    read_environments: set[str] = set()
    for folder in folders if remaining else []:
        if not folder.is_dir():
            for kind in remaining:
                found[kind].errors.append(f"{folder} is not a folder or file.")
            continue
        for index, directory in enumerate(_directories(folder, options.recursive)):
            top = index == 0
            for kind in remaining:
                if kind == "npm":
                    _read_npm(directory, found["npm"], options, top=top)
                elif kind == "composer":
                    _read_composer(directory, found["composer"], options, top=top)
                else:
                    _read_pypi(directory, found["pypi"], options, read_environments, top=top)
    return found


def _read_into(inputs: FormatInputs, read: Callable[[], ReadResult | None]) -> None:
    try:
        result = read()
    except ReaderError as exc:
        inputs.errors.append(str(exc))
        return
    if result is not None:
        inputs.results.append(result)


def _directories(root: Path, recursive: bool) -> Iterator[Path]:
    yield root
    if not recursive:
        return
    for current, subfolders, _ in os.walk(root):
        base = Path(current)
        kept = []
        for name in sorted(subfolders):
            candidate = base / name
            if _skipped(candidate):
                continue
            kept.append(name)
        subfolders[:] = kept
        for name in kept:
            yield base / name


def _skipped(folder: Path) -> bool:
    return (
        folder.name.startswith(".")
        or folder.name in SKIPPED_FOLDERS
        or folder.is_symlink()
        or (folder / "pyvenv.cfg").is_file()
    )


# ── npm ──


def _read_npm(directory: Path, inputs: FormatInputs, options: Options, *, top: bool) -> None:
    node_modules = directory / "node_modules"
    plug_n_play = (directory / ".pnp.cjs").is_file() or (directory / ".pnp.js").is_file()
    manifest = (directory / "package.json").is_file()
    if options.env:
        if node_modules.is_dir():
            _read_into(inputs, lambda: npm.read_installed(directory))
        elif top and plug_n_play:
            inputs.errors.append(
                f"{directory} uses Yarn Plug'n'Play and has no node_modules; "
                "audit its yarn.lock instead (without --env)."
            )
        elif top and (manifest or options.explicit_formats):
            inputs.errors.append(
                f"--env: {directory} has no node_modules folder. Install the project first."
            )
        return
    locks = [name for name in NPM_LOCKFILES if (directory / name).is_file()]
    pnpm_lock = directory / npm.PNPM_LOCKFILE
    yarn_lock = directory / npm.YARN_LOCKFILE
    others = [path.name for path in (pnpm_lock, yarn_lock) if path.is_file()]
    if locks and others:
        inputs.errors.append(
            f"{directory} has several npm lockfiles ({', '.join([locks[0], *others])}); "
            "pass the one the project installs with as --lockfile PATH."
        )
        return
    if locks:
        _read_into(inputs, lambda: npm.read_package_lock(directory / locks[0]))
    elif pnpm_lock.is_file():
        _read_into(inputs, lambda: npm.read_pnpm_lock(pnpm_lock))
        if yarn_lock.is_file() and inputs.results:
            inputs.results[-1].notes.append(
                f"{yarn_lock} was ignored; pass --lockfile to audit it instead."
            )
    elif yarn_lock.is_file():
        _read_into(inputs, lambda: npm.read_yarn_lock(yarn_lock))
    elif not top:
        return
    elif plug_n_play:
        inputs.errors.append(
            f"{directory} uses Yarn Plug'n'Play, which has no node_modules; "
            "rvs reads only its yarn.lock, which is missing."
        )
    elif node_modules.is_dir() and (manifest or options.explicit_formats):
        _read_into(inputs, lambda: npm.read_installed(directory))
    elif manifest or options.explicit_formats:
        inputs.errors.append(
            f"{directory} has no npm lockfile and no node_modules. Lock the project "
            "(npm install --package-lock-only, pnpm install --lockfile-only, or "
            "yarn install --mode=update-lockfile) or install it, then run the audit again."
        )


# ── Composer ──


def _read_composer(directory: Path, inputs: FormatInputs, options: Options, *, top: bool) -> None:
    lock = directory / composer.COMPOSER_LOCKFILE
    if not options.env and lock.is_file():
        if top or not composer.is_installed_package(directory):
            _read_into(inputs, lambda: composer.read_lock(lock))
        return
    if not top:
        return
    installed = composer.installed_file(directory)
    if installed is not None:
        _read_into(inputs, lambda: composer.read_installed(installed, directory))
    elif options.explicit_formats:
        inputs.errors.append(
            f"--env: {directory} has no installed Composer packages. Install the project first."
            if options.env
            else f"{directory} has no composer.lock and no installed packages. Lock the project "
            "(composer update --no-install) or install it, then run the audit again."
        )


# ── PyPI ──


def _read_pypi(
    directory: Path,
    inputs: FormatInputs,
    options: Options,
    read_environments: set[str],
    *,
    top: bool,
) -> None:
    unpinned_requirements: Path | None = None
    if not options.env:
        locks = [name for name in pypi.PYPI_LOCKFILES if (directory / name).is_file()]
        if locks:
            _read_into(inputs, lambda: _read_pypi_lock(directory / locks[0]))
            if len(locks) > 1 and inputs.results:
                inputs.results[-1].notes.append(
                    f"{', '.join(locks[1:])} in {directory} ignored; pass --lockfile to "
                    "audit another lockfile."
                )
            _note_python_ignored(inputs, options, top=top)
            return
        requirements = directory / pypi.REQUIREMENTS_FILE
        if requirements.is_file():
            try:
                result = pypi.read_requirements(requirements)
            except ReaderError as exc:
                inputs.errors.append(str(exc))
                return
            if result.packages:
                inputs.results.append(result)
                _note_python_ignored(inputs, options, top=top)
                return
            unpinned_requirements = requirements
            if not top:
                # A subfolder's environment is never read: list what it leaves out.
                inputs.results.append(result)
                return
    if not top:
        return
    python_project = (
        any((directory / name).is_file() for name in _PYTHON_PROJECT_FILES)
        or unpinned_requirements is not None
    )
    try:
        environment = (
            pypi.environment_from_python(options.python)
            if options.python
            else pypi.project_environment(
                directory,
                # An active environment is the project's only when the folder
                # is a Python project or the user asked for Python explicitly.
                use_virtual_env=python_project or options.explicit_formats,
            )
        )
    except ReaderError as exc:
        inputs.errors.append(str(exc))
        return
    if environment is not None:
        if environment.label not in read_environments:
            read_environments.add(environment.label)
            _read_into(inputs, lambda: pypi.read_environment(environment))
        return
    if options.env and (python_project or options.explicit_formats):
        inputs.errors.append(
            f"--env: no Python environment for {directory}. Pass --python, activate the "
            "virtual environment, or create .venv in the project."
        )
    elif unpinned_requirements is not None:
        inputs.errors.append(
            f"{unpinned_requirements} pins no versions with ==, and no installed environment "
            "was found. Pin it (pip freeze > requirements.txt), lock the project, or install "
            "it into .venv, then run the audit again."
        )
    elif python_project or options.explicit_formats:
        inputs.errors.append(
            f"{directory} has no Python lockfile and no installed environment. Lock the "
            "project (uv lock, poetry lock, or pip freeze > requirements.txt) or install it "
            "into .venv, then run the audit again."
        )


def _note_python_ignored(inputs: FormatInputs, options: Options, *, top: bool) -> None:
    if top and options.python and inputs.results:
        inputs.results[-1].notes.append(
            f"--python {options.python} was not read: the lockfile was audited. "
            "Add --env to audit the installed packages instead."
        )


def _read_pypi_lock(path: Path) -> ReadResult:
    return lockfile_reader(path)[1]()


# ── nothing found ──


def lockfiles_below(root: Path, formats: tuple[AuditFormat, ...] = AUDIT_FORMATS) -> list[Path]:
    """Name lockfiles in subfolders, for the message when a folder has nothing to audit."""
    names = set(LOCKFILE_NAMES)
    if "composer" not in formats:
        # Not every account has the format.
        names.remove(composer.COMPOSER_LOCKFILE)
    found: list[Path] = []
    for current, subfolders, files in os.walk(root):
        base = Path(current)
        depth = len(base.relative_to(root).parts)
        subfolders[:] = [
            name
            for name in sorted(subfolders)
            if depth < _MAX_HINT_DEPTH and not _skipped(base / name)
        ]
        if base != root:
            found.extend(base / name for name in sorted(files) if name in names)
        if len(found) >= _MAX_HINTS:
            break
    return found[:_MAX_HINTS]


def has_composer_files(folders: list[Path], lockfiles: list[Path]) -> bool:
    """Whether a folder without anything to audit, or one of the *lockfiles* below, is Composer's."""
    return any((folder / composer.MANIFEST).is_file() for folder in folders) or any(
        path.name == composer.COMPOSER_LOCKFILE for path in lockfiles
    )
