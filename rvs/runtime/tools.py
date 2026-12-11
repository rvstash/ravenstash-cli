"""Resolve rvs-managed runtimes before falling back to PATH."""

import os
import shutil
from pathlib import Path


def find_program(name: str) -> str | None:
    """Return the absolute path of the program that the bare *name* runs, or None.

    Each absolute PATH entry is tried in turn, with PATHEXT on Windows. Empty and
    relative entries are skipped, so a bare name never runs a program from the
    working directory, as in PowerShell. `shutil.which(name)` is not used: on
    Windows it tries the working directory first, also when given `path=`.
    """
    separators = [os.sep, *([os.altsep] if os.altsep else [])]
    if not name or any(separator in name for separator in separators):
        return None
    for directory in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if os.name == "nt":
            # cmd.exe accepts quoted entries such as "C:\Program Files\Tool".
            directory = directory.strip('"')
        if not os.path.isabs(directory):
            continue
        found = shutil.which(os.path.join(directory, name))
        if found is not None:
            return os.path.abspath(found)
    return None


def _managed_node_dir() -> Path | None:
    from .node import find
    from .selection import selected_version

    base = find(selected_version("node") or "")
    return (base if os.name == "nt" else base / "bin") if base else None


def _managed_python_dir() -> Path | None:
    from .python import find
    from .selection import selected_version

    base = find(selected_version("python") or "")
    return (base if os.name == "nt" else base / "bin") if base else None


def resolve(name: str) -> str | None:
    """Return an absolute path to *name*, preferring rvs-managed runtimes."""
    if name in ("npm", "npx", "node"):
        node_dir = _managed_node_dir()
        if node_dir:
            candidates = (f"{name}.cmd", f"{name}.exe") if os.name == "nt" else (name,)
            for candidate_name in candidates:
                candidate = node_dir / candidate_name
                if candidate.exists():
                    return str(candidate)

    if name in ("pip", "pip3", "python", "python3"):
        py_dir = _managed_python_dir()
        if py_dir:
            if os.name == "nt":
                candidates = (
                    (py_dir / "python.exe",)
                    if name in {"python", "python3"}
                    else (py_dir / "Scripts" / "pip.exe", py_dir / "pip.exe")
                )
            else:
                candidates = tuple(
                    py_dir / candidate_name
                    for candidate_name in (name, "pip3", "pip", "python3", "python")
                )
            for candidate in candidates:
                if candidate.exists():
                    return str(candidate)

    return find_program(name)


def require(name: str, *, install_kind: str) -> str:
    """Return a tool path or exit with a clear install hint."""
    path = resolve(name)
    if path:
        return path

    from .. import output

    hint = (
        f"  Install it via rvs: rvs runtime install {install_kind} <version>\n"
        if install_kind in {"python", "node", "java"}
        else "  Install it system-wide and ensure it is on your PATH.\n"
    )
    output.fatal(f"'{name}' is not installed and was not found on PATH.\n{hint}")


def npm() -> str:
    return require("npm", install_kind="node")


def pip_cmd() -> list[str]:
    pip_path = resolve("pip") or resolve("pip3")
    if pip_path:
        return [pip_path]
    require("pip", install_kind="python")
    return ["pip"]


def interpreter(value: str) -> str:
    """Return the Python interpreter that `--rvs-python VALUE` names.

    As in a shell, a bare name such as `python3` is looked up on PATH, and a
    value with a path separator is a path, relative to the current directory.
    """
    from .. import output

    separators = [os.sep, *([os.altsep] if os.altsep else [])]
    if not any(separator in value for separator in separators):
        found = find_program(value)
        if found is None:
            output.fatal(f"--rvs-python: '{value}' was not found on PATH.")
        return found
    path = Path(value).expanduser().absolute()
    if os.name == "nt" and not path.is_file():
        # As in cmd and PowerShell, `.venv\Scripts\python` names python.exe.
        for suffix in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";"):
            if suffix and path.with_name(path.name + suffix.lower()).is_file():
                path = path.with_name(path.name + suffix.lower())
                break
    if not path.is_file() or not os.access(path, os.X_OK):
        output.fatal(f"--rvs-python: '{value}' is not an executable file.")
    return str(path)


def python() -> str:
    """Return the interpreter that `python` runs here, preferring the active virtualenv."""
    virtual_env = os.environ.get("VIRTUAL_ENV")
    if virtual_env:
        name = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        candidate = Path(virtual_env) / name
        if candidate.exists():
            return str(candidate)
    return resolve("python") or resolve("python3") or require("python", install_kind="python")
