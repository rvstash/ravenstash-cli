"""`rvs code` and `rvs ci` messages name the command of this build, which an insiders build renames."""

import ast
import re
from pathlib import Path


RVS = Path(__file__).resolve().parent.parent / "rvs"
PACKAGES = (RVS / "ci", RVS / "code")
# The word `rvs` on its own: not `rvs-insiders`, `git-credential-rvs`, `rvs.code`, or a path.
COMMAND_WORD = re.compile(r"(?<![A-Za-z0-9_./-])rvs(?![A-Za-z0-9_/-]|\.code|\.toml|\.py)")


def _docstrings(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


def test_messages_take_the_command_from_the_identity_module() -> None:
    offenders = []
    for path in sorted(path for package in PACKAGES for path in package.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = _docstrings(tree)
        offenders += [
            f"{path.name}:{node.lineno}: {node.value[:60]!r}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and COMMAND_WORD.search(node.value)
        ]

    assert offenders == [], "use identity.COMMAND instead of a literal rvs"


def test_the_pattern_finds_the_command_word_only() -> None:
    assert COMMAND_WORD.search("Run `rvs auth login`.")
    assert COMMAND_WORD.search("Reinstall rvs, or update it.")
    for text in (
        "rvs-insiders",
        "git-credential-rvs",
        "rvs.code.pr",
        "rvs-code-edit.md",
        "rvs.toml",
    ):
        assert not COMMAND_WORD.search(text), text
