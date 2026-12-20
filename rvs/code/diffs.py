"""Unified diffs of changed files sent by Code, written safely to a terminal.

A pull request's files, a commit's, and a comparison's share one shape: a
``path``, an ``old_path`` for a rename, a ``status``, ``binary``, and a
unified ``patch`` (``null`` for a binary file or past Code's size limit).
"""

import fnmatch
import re
import sys
from typing import TYPE_CHECKING, Any

from .. import output


if TYPE_CHECKING:
    from collections.abc import Sequence


def _header(item: dict[str, Any]) -> str:
    old = item.get("old_path") or item.get("path")
    new = item.get("path")
    status = item.get("status")
    header = f"diff --git a/{old} b/{new}\n"
    if item.get("binary"):
        left = "/dev/null" if status == "added" else f"a/{old}"
        right = "/dev/null" if status == "deleted" else f"b/{new}"
        return header + f"Binary files {left} and {right} differ\n"
    left = "/dev/null" if status == "added" else f"a/{old}"
    right = "/dev/null" if status == "deleted" else f"b/{new}"
    return header + f"--- {left}\n+++ {right}\n"


def path_excluded(path: str, patterns: Sequence[str]) -> bool:
    """gh's ``--exclude``: a glob matches the path (with ``/``) or the file's name."""
    name = path.rsplit("/", 1)[-1]
    return any(
        fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(name, pattern)
        for pattern in patterns
    )


def excluded(item: dict[str, Any], patterns: Sequence[str]) -> bool:
    """Whether a changed file (new path, or old path of a rename) matches a pattern."""
    if not patterns:
        return False
    paths = [str(item.get(key)) for key in ("path", "old_path") if item.get(key)]
    return any(path_excluded(path, patterns) for path in paths)


def remote_diff(files: list[dict[str, Any]], *, name_only: bool, color: bool) -> str:
    """The files' patches as one unified diff (or their paths, with *name_only*)."""
    if name_only:
        return "".join(f"{item.get('path')}\n" for item in files)
    parts: list[str] = []
    for item in files:
        patch = item.get("patch")
        if patch:
            text = patch if patch.endswith("\n") else patch + "\n"
            # A patch of hunks alone gets git's file header.
            parts.append(text if text.startswith("diff --git") else _header(item) + text)
            continue
        old = item.get("old_path") or item.get("path")
        header = f"diff --git a/{old} b/{item.get('path')}\n"
        parts.append(_header(item) if item.get("binary") else header)
    text = "".join(parts)
    return colorize(text) if color else text


def colorize(text: str) -> str:
    colored: list[str] = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\n")
        end = line[len(body) :]
        if body.startswith(("diff --git", "index ", "--- ", "+++ ", "new file", "deleted file")):
            colored.append(f"\x1b[1m{body}\x1b[m{end}")
        elif body.startswith("@@"):
            colored.append(f"\x1b[36m{body}\x1b[m{end}")
        elif body.startswith("+"):
            colored.append(f"\x1b[32m{body}\x1b[m{end}")
        elif body.startswith("-"):
            colored.append(f"\x1b[31m{body}\x1b[m{end}")
        else:
            colored.append(line)
    return "".join(colored)


def stdout_is_terminal() -> bool:
    return bool(getattr(sys.stdout, "isatty", lambda: False)())


# Select Graphic Rendition: the color sequences git and :func:`colorize` write.
_SGR = re.compile(r"(\x1b\[[0-9;]*m)")


def neutralize(text: str) -> str:
    """*text* with every terminal control made harmless except colors (SGR sequences).

    Repository content can hold escape sequences that move the cursor, set the
    title, or write to the clipboard; gh neutralizes them too.
    """
    return "".join(
        part if _SGR.fullmatch(part) else output.plain(part) for part in _SGR.split(text)
    )


def write_text(text: str, *, allow_escape_sequences: bool = False) -> None:
    """Write *text*; on a terminal, its escape sequences other than colors are neutralized."""
    stream = sys.stdout
    if not allow_escape_sequences and getattr(stream, "isatty", lambda: False)():
        text = neutralize(text)
    stream.write(text)
    stream.flush()
