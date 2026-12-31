"""Find what to audit in project folders: lockfiles first, then installed packages."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ...native.lockfiles import NPM_LOCKFILES
from ..formats import OPTIONAL_FORMATS
from . import cargo, composer, go, npm, nuget, pypi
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
_LOCKFILE_NAMES: dict[str, AuditFormat] = {
    **dict.fromkeys(NPM_LOCKFILE_NAMES, "npm"),
    **dict.fromkeys((*pypi.PYPI_LOCKFILES, pypi.REQUIREMENTS_FILE), "pypi"),
    cargo.CARGO_LOCKFILE: "cargo",
    go.GO_MOD: "go",
    nuget.ASSETS: "nuget",
    nuget.PACKAGES_CONFIG: "nuget",
    composer.COMPOSER_LOCKFILE: "composer",
}


@dataclass(frozen=True)
class Failure:
    """An input that could not be read, in the folder of its project."""

    folder: Path
    message: str


@dataclass
class FormatInputs:
    results: list[ReadResult] = field(default_factory=list)
    failures: list[Failure] = field(default_factory=list)
    # Named with --format, or by the path of a file, and not only discovered.
    requested: bool = False

    @property
    def found(self) -> bool:
        return bool(self.results or self.failures)

    @property
    def errors(self) -> list[str]:
        return [failure.message for failure in self.failures]

    def add(self, folder: Path, result: ReadResult) -> None:
        result.folder = folder
        self.results.append(result)

    def fail(self, folder: Path, message: str) -> None:
        self.failures.append(Failure(folder, message))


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
    if name == cargo.CARGO_LOCKFILE:
        return "cargo", lambda: cargo.read_lock(path)
    if _lockfile_format(name) == "nuget":
        return "nuget", lambda: nuget.read(path)
    if name == go.GO_MOD:
        return "go", lambda: go.read_mod(path)
    if name == composer.COMPOSER_LOCKFILE:
        return "composer", lambda: composer.read_lock(path)
    if name == "installed.json" and path.parent.name == "composer":
        return "composer", lambda: composer.read_installed(path)
    if path.suffix.lower() in _REQUIREMENTS_SUFFIXES:
        return "pypi", lambda: pypi.read_requirements(path)
    raise ReaderError(
        f"Cannot tell what {path} is. Pass a lockfile (package-lock.json, pnpm-lock.yaml, "
        "yarn.lock, uv.lock, poetry.lock, pylock.toml, Cargo.lock, packages.lock.json, go.mod, "
        "composer.lock) or a pip requirements file ending in .txt or .in."
    )


def _lockfile_format(name: str) -> AuditFormat | None:
    """The format of the lockfiles with this name; none for `--lockfile`-only names."""
    if name.lower() == nuget.PACKAGES_CONFIG or nuget.is_lockfile_name(name):
        return "nuget"
    return _LOCKFILE_NAMES.get(name)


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
        _read_into(found[lockfile_kind], _project_folder(path), read)
    remaining: tuple[AuditFormat, ...] = tuple(
        item for item in options.formats if item not in from_lockfiles
    )
    read_environments: set[str] = set()
    for folder in folders if remaining else []:
        if not folder.is_dir():
            for kind in remaining:
                found[kind].fail(folder, f"{folder} is not a folder or file.")
            continue
        for index, directory in enumerate(_directories(folder, options.recursive)):
            top = index == 0
            for kind in remaining:
                if kind == "npm":
                    _read_npm(directory, found["npm"], options, top=top)
                elif kind == "pypi":
                    _read_pypi(directory, found["pypi"], options, read_environments, top=top)
                else:
                    _READERS[kind](directory, found[kind], options, top=top)
    return found


def _project_folder(lockfile: Path) -> Path:
    """Where the project of a file named with ``--lockfile`` is."""
    if lockfile.name == "installed.json":
        # vendor/composer/installed.json: only composer.json's own folder names a registry.
        return lockfile.absolute().parents[2]
    return lockfile.parent


def _read_into(
    inputs: FormatInputs, directory: Path, read: Callable[[], ReadResult | None]
) -> None:
    try:
        result = read()
    except ReaderError as exc:
        inputs.fail(directory, str(exc))
        return
    if result is not None:
        inputs.add(directory, result)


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
        # The output of a build, such as Cargo's, with copies of packages.
        or (folder / "CACHEDIR.TAG").is_file()
    )


# ── npm ──


def _read_npm(directory: Path, inputs: FormatInputs, options: Options, *, top: bool) -> None:
    node_modules = directory / "node_modules"
    plug_n_play = (directory / ".pnp.cjs").is_file() or (directory / ".pnp.js").is_file()
    manifest = (directory / "package.json").is_file()
    if options.env:
        if node_modules.is_dir():
            _read_into(inputs, directory, lambda: npm.read_installed(directory))
        elif top and plug_n_play:
            inputs.fail(
                directory,
                f"{directory} uses Yarn Plug'n'Play and has no node_modules; "
                "audit its yarn.lock instead (without --env).",
            )
        elif top and (manifest or options.explicit_formats):
            inputs.fail(
                directory,
                f"--env: {directory} has no node_modules folder. Install the project first.",
            )
        return
    locks = [name for name in NPM_LOCKFILES if (directory / name).is_file()]
    pnpm_lock = directory / npm.PNPM_LOCKFILE
    yarn_lock = directory / npm.YARN_LOCKFILE
    others = [path.name for path in (pnpm_lock, yarn_lock) if path.is_file()]
    if locks and others:
        inputs.fail(
            directory,
            f"{directory} has several npm lockfiles ({', '.join([locks[0], *others])}); "
            "pass the one the project installs with as --lockfile PATH.",
        )
        return
    if locks:
        _read_into(inputs, directory, lambda: npm.read_package_lock(directory / locks[0]))
    elif pnpm_lock.is_file():
        _read_into(inputs, directory, lambda: npm.read_pnpm_lock(pnpm_lock))
        if yarn_lock.is_file() and inputs.results:
            inputs.results[-1].notes.append(
                f"{yarn_lock} was ignored; pass --lockfile to audit it instead."
            )
    elif yarn_lock.is_file():
        _read_into(inputs, directory, lambda: npm.read_yarn_lock(yarn_lock))
    elif not top:
        return
    elif plug_n_play:
        inputs.fail(
            directory,
            f"{directory} uses Yarn Plug'n'Play, which has no node_modules; "
            "rvs reads only its yarn.lock, which is missing.",
        )
    elif node_modules.is_dir() and (manifest or options.explicit_formats):
        _read_into(inputs, directory, lambda: npm.read_installed(directory))
    elif manifest or options.explicit_formats:
        inputs.fail(
            directory,
            f"{directory} has no npm lockfile and no node_modules. Lock the project "
            "(npm install --package-lock-only, pnpm install --lockfile-only, or "
            "yarn install --mode=update-lockfile) or install it, then run the audit again.",
        )


# ── Cargo ──


def _read_cargo(directory: Path, inputs: FormatInputs, options: Options, *, top: bool) -> None:
    lock = directory / cargo.CARGO_LOCKFILE
    if options.env:
        if top and options.explicit_formats:
            inputs.fail(
                directory,
                "--env: Cargo installs no packages into a project. Audit its Cargo.lock instead "
                "(without --env).",
            )
    elif lock.is_file():
        if top or not cargo.is_vendored(directory):
            _read_into(inputs, directory, lambda: cargo.read_lock(lock))
    elif top and options.explicit_formats:
        inputs.fail(
            directory,
            f"{directory} has no Cargo.lock. Lock the project (cargo generate-lockfile), then run "
            "the audit again. In a workspace, the file is in its first folder.",
        )


# ── NuGet ──


def _read_nuget(directory: Path, inputs: FormatInputs, options: Options, *, top: bool) -> None:
    locks = [] if options.env else nuget.lockfiles(directory)
    for lock in locks:
        _read_into(inputs, directory, lambda lock=lock: nuget.read(lock))
    if locks:
        return
    # Few .NET projects have a lockfile. What the last restore chose is as exact, and it is in
    # the project itself, so it counts in a subfolder too.
    restored = nuget.restored_file(directory)
    if restored is not None:
        _read_into(inputs, directory, lambda: nuget.read(restored))
    elif top and options.explicit_formats:
        inputs.fail(
            directory,
            f"{directory} has no restored NuGet packages. Restore the project (dotnet restore), "
            "then run the audit again. For a solution, add --recursive."
            if options.env
            else f"{directory} has no packages.lock.json, no packages.config, and no restored "
            "packages. Restore the project (dotnet restore), then run the audit again. For a "
            "solution, add --recursive.",
        )


# ── Go ──


def _read_go(directory: Path, inputs: FormatInputs, options: Options, *, top: bool) -> None:
    mod = directory / go.GO_MOD
    if options.env:
        if top and options.explicit_formats:
            inputs.fail(
                directory,
                "--env: Go installs no modules into a project. Audit its go.mod instead "
                "(without --env).",
            )
    elif mod.is_file():
        if not top and "testdata" in directory.parts:
            # Go itself leaves these folders out.
            return
        _read_into(inputs, directory, lambda: go.read_mod(mod))
    elif top and options.explicit_formats:
        inputs.fail(
            directory,
            f"{directory} has no go.mod. Run the audit in the folder of the module, or add "
            "--recursive.",
        )


# ── Composer ──


def _read_composer(directory: Path, inputs: FormatInputs, options: Options, *, top: bool) -> None:
    lock = directory / composer.COMPOSER_LOCKFILE
    if not options.env and lock.is_file():
        if top or not composer.is_installed_package(directory):
            _read_into(inputs, directory, lambda: composer.read_lock(lock))
        return
    if not top:
        return
    installed = composer.installed_file(directory)
    if installed is not None:
        _read_into(inputs, directory, lambda: composer.read_installed(installed, directory))
    elif options.explicit_formats:
        inputs.fail(
            directory,
            f"--env: {directory} has no installed Composer packages. Install the project first."
            if options.env
            else f"{directory} has no composer.lock and no installed packages. Lock the project "
            "(composer update --no-install) or install it, then run the audit again.",
        )


_READERS: dict[AuditFormat, Callable[..., None]] = {
    "cargo": _read_cargo,
    "nuget": _read_nuget,
    "go": _read_go,
    "composer": _read_composer,
}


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
            _read_into(inputs, directory, lambda: _read_pypi_lock(directory / locks[0]))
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
                inputs.fail(directory, str(exc))
                return
            if result.packages:
                inputs.add(directory, result)
                _note_python_ignored(inputs, options, top=top)
                return
            unpinned_requirements = requirements
            if not top:
                # A subfolder's environment is never read: list what it leaves out.
                inputs.add(directory, result)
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
        inputs.fail(directory, str(exc))
        return
    if environment is not None:
        if environment.label not in read_environments:
            read_environments.add(environment.label)
            _read_into(inputs, directory, lambda: pypi.read_environment(environment))
        return
    if options.env and (python_project or options.explicit_formats):
        inputs.fail(
            directory,
            f"--env: no Python environment for {directory}. Pass --python, activate the "
            "virtual environment, or create .venv in the project.",
        )
    elif unpinned_requirements is not None:
        inputs.fail(
            directory,
            f"{unpinned_requirements} pins no versions with ==, and no installed environment "
            "was found. Pin it (pip freeze > requirements.txt), lock the project, or install "
            "it into .venv, then run the audit again.",
        )
    elif python_project or options.explicit_formats:
        inputs.fail(
            directory,
            f"{directory} has no Python lockfile and no installed environment. Lock the "
            "project (uv lock, poetry lock, or pip freeze > requirements.txt) or install it "
            "into .venv, then run the audit again.",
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
    found: list[Path] = []

    def named(name: str) -> bool:
        kind = _lockfile_format(name)
        # Not every account has the optional formats.
        return kind is not None and (kind in formats or kind not in OPTIONAL_FORMATS)

    for current, subfolders, files in os.walk(root):
        base = Path(current)
        depth = len(base.relative_to(root).parts)
        subfolders[:] = [
            name
            for name in sorted(subfolders)
            if depth < _MAX_HINT_DEPTH and not _skipped(base / name)
        ]
        if base != root:
            found.extend(base / name for name in sorted(files) if named(name))
        if len(found) >= _MAX_HINTS:
            break
    return found[:_MAX_HINTS]


def optional_formats_in(folders: list[Path], lockfiles: list[Path]) -> set[AuditFormat]:
    """The optional formats of folders without anything to audit, and of the *lockfiles* below."""
    manifests: dict[AuditFormat, str] = {"cargo": cargo.MANIFEST, "composer": composer.MANIFEST}
    found: set[AuditFormat] = {
        kind
        for kind, name in manifests.items()
        if any((folder / name).is_file() for folder in folders)
    }
    if any(nuget.has_project(folder) for folder in folders):
        found.add("nuget")
    found.update(kind for path in lockfiles if (kind := _lockfile_format(path.name)))
    return found & OPTIONAL_FORMATS
