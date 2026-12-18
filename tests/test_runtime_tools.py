"""Program lookup for the tools rvs starts."""

import ast
import os
from pathlib import Path

import pytest
from rvs import subprocesses
from rvs.runtime import tools


ROOT = Path(__file__).resolve().parents[1]
NAME = "rvs-test-tool"


def _program(directory: Path, name: str = NAME) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    windows = os.name == "nt"
    program = directory / (f"{name}.cmd" if windows else name)
    program.write_text("@echo off\n" if windows else "#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    return program


def test_find_program_searches_only_absolute_path_entries(monkeypatch, tmp_path: Path) -> None:
    work = tmp_path / "work"
    _program(work)
    _program(work / "bin")
    expected = _program(tmp_path / "path-bin")
    monkeypatch.chdir(work)
    entries = ["", os.curdir, "bin", str(tmp_path / "missing"), str(tmp_path / "path-bin")]
    monkeypatch.setenv("PATH", os.pathsep.join(entries))

    found = subprocesses.find_program(NAME)

    assert found is not None and os.path.isabs(found)
    assert os.path.samefile(found, expected)
    resolved = tools.resolve(NAME)
    assert resolved is not None and os.path.samefile(resolved, expected)


def test_find_program_finds_nothing_outside_path(monkeypatch, tmp_path: Path) -> None:
    _program(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    assert subprocesses.find_program(NAME) is None
    assert tools.resolve(NAME) is None


@pytest.mark.skipif(os.name != "nt", reason="PATHEXT and quoted PATH entries are Windows rules")
def test_find_program_applies_pathext_and_quoted_entries(monkeypatch, tmp_path: Path) -> None:
    expected = _program(tmp_path / "Program Files" / "Tool")
    monkeypatch.setenv("PATH", f'"{expected.parent}"')
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")

    found = subprocesses.find_program(NAME)

    assert found is not None and os.path.samefile(found, expected)


def test_programs_are_looked_up_through_find_program() -> None:
    offenders: list[str] = []
    for path in sorted((ROOT / "rvs").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        allowed: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "find_program":
                allowed |= {id(inner) for inner in ast.walk(node)}
        for node in ast.walk(tree):
            uses_which = (
                isinstance(node, ast.Attribute)
                and node.attr == "which"
                and isinstance(node.value, ast.Name)
                and node.value.id == "shutil"
            ) or (
                isinstance(node, ast.ImportFrom)
                and node.module == "shutil"
                and any(alias.name == "which" for alias in node.names)
            )
            if uses_which and id(node) not in allowed:
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == []


def test_find_program_is_imported_from_its_own_module() -> None:
    """``find_program`` lives in rvs.subprocesses; nothing imports it through another module."""
    offenders: list[str] = []
    for path in sorted((ROOT / "rvs").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and any(alias.name == "find_program" for alias in node.names)
                and (node.module or "").rpartition(".")[2] != "subprocesses"
            ):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == []
