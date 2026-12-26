"""The workflow files of the current checkout, as `rvs ci check` reads them.

CI reads ``.ravenstash/workflows/``, or ``.github/workflows/`` when the first
holds no workflow file; never both.
"""

from typing import TYPE_CHECKING

from ..code import gitlocal
from .context import WORKFLOW_FOLDERS


if TYPE_CHECKING:
    from pathlib import Path


SUFFIXES = (".yml", ".yaml")


def workflow_folder(root: Path) -> Path | None:
    """The folder of *root* whose workflow files count, or ``None`` when there is none."""
    for name in WORKFLOW_FOLDERS:
        folder = root / name
        if _files(folder):
            return folder
    return None


def _files(folder: Path) -> list[Path]:
    """The workflow files of *folder*; CI does not follow a link, which could also leave the checkout."""
    if folder.is_symlink() or folder.parent.is_symlink():
        return []
    try:
        found = [
            path
            for path in folder.iterdir()
            if path.suffix in SUFFIXES and path.is_file() and not path.is_symlink()
        ]
    except OSError:
        return []
    return sorted(found)


def workflow_files(root: Path) -> list[Path]:
    folder = workflow_folder(root)
    return _files(folder) if folder is not None else []


def checkout_files() -> list[str]:
    """The names of the current checkout's workflow files; empty outside of one."""
    root = gitlocal.checkout_root()
    return [path.name for path in workflow_files(root)] if root is not None else []
