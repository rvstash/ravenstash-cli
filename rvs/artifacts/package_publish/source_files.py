"""The files of a package's directory: in a Git work tree, those that Git tracks.

What is ignored or untracked there, such as a `.env` file, is never published.
"""

import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ...subprocesses import child_environment, find_program
from .model import PackageError


CHANGED = "the directory has uncommitted changes"
UNTRACKED = "untracked files are left out"
_VCS_DIRECTORIES = frozenset({".bzr", ".git", ".hg", ".svn"})


@dataclass(frozen=True)
class SourceFiles:
    """The regular files below a directory, with their paths in it."""

    files: dict[str, Path]
    # The top of the Git work tree; None for a directory outside of one.
    git_root: Path | None = None
    # What a person should know before the question, such as uncommitted changes.
    notes: tuple[str, ...] = ()
    # The symbolic links that Git tracks. They are no files, and a format decides about them.
    links: frozenset[str] = frozenset()


def source_files(directory: Path) -> SourceFiles:
    directory = directory.resolve()
    git_root = next(
        (parent for parent in (directory, *directory.parents) if (parent / ".git").exists()), None
    )
    if git_root is None:
        return SourceFiles(_walk(directory))
    files, links = _tracked(directory)
    return SourceFiles(files, git_root, _changes(directory), links)


def commit_time(directory: Path) -> int | None:
    """When the commit of *directory* was made, in seconds; None before the first commit."""
    if not _git(directory, "rev-parse", "--quiet", "--verify", "--short", "HEAD", check=False):
        return None
    return int(_git(directory, "log", "-1", "--format=%ct", "HEAD"))


def is_tracked(git_root: Path, name: str) -> bool:
    """Whether Git tracks the regular file *name* at the top of its work tree."""
    path = git_root / name
    return _is_regular(path) and bool(
        _git(git_root, "ls-files", "-z", "--", f":(top,literal){name}")
    )


def _walk(directory: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for base, directories, names in os.walk(directory):
        directories[:] = sorted(set(directories) - _VCS_DIRECTORIES)
        for name in sorted(names):
            path = Path(base, name)
            if _is_regular(path):
                found[path.relative_to(directory).as_posix()] = path
    return found


def _tracked(directory: Path) -> tuple[dict[str, Path], frozenset[str]]:
    found: dict[str, Path] = {}
    links: set[str] = set()
    left_out = 0
    # Each entry is `TAG MODE OBJECT STAGE<tab>PATH`, and the path is relative to the directory.
    for entry in _git(directory, "ls-files", "-z", "-s", "-t").split("\0"):
        facts, _, name = entry.partition("\t")
        if not facts:
            continue
        tag, mode = facts.split()[:2]
        # Neither a symbolic link nor a submodule: they are no files of the package.
        if not mode.startswith("100"):
            if mode == "120000":
                links.add(name)
            continue
        if tag == "S":
            left_out += 1
        elif _is_regular(directory / name):
            found[name] = directory / name
    if left_out:
        raise PackageError(
            f"A sparse checkout leaves out {left_out} files of {directory}. Check out all of its "
            "files (`git sparse-checkout disable`), and run the command again."
        )
    if not found:
        raise PackageError(f"Git tracks no file of {directory}. Run `git add` first.")
    return found, frozenset(links)


def _changes(directory: Path) -> tuple[str, ...]:
    entries = [
        entry[:2]
        for entry in _git(
            directory,
            "status",
            "--porcelain",
            "--untracked-files=normal",
            "--no-renames",
            "--",
            ".",
        ).splitlines()
    ]
    untracked = entries.count("??")
    notes: list[str] = []
    if len(entries) > untracked:
        notes.append(CHANGED)
    if untracked:
        notes.append(UNTRACKED)
    return tuple(notes)


def _is_regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _git(directory: Path, *arguments: str, check: bool = True) -> str:
    program = find_program("git")
    if program is None:
        raise PackageError(
            f"{directory} is in a Git work tree, and git is not on your PATH. rvs asks it which "
            "files belong to the package."
        )
    completed = subprocess.run(
        [program, *arguments],
        cwd=directory,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
        env=child_environment(),
    )
    if completed.returncode and check:
        reason = completed.stderr.strip() or f"exit status {completed.returncode}"
        raise PackageError(f"Git cannot list the files of {directory}:\n{reason}")
    return completed.stdout


__all__ = [
    "CHANGED",
    "UNTRACKED",
    "SourceFiles",
    "commit_time",
    "is_tracked",
    "source_files",
]
