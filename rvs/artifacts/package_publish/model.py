"""What `rvs art package publish` and its formats agree on.

A format turns a directory or a ZIP file into one archive that follows its rules, and says
where the archive goes below the repository's publish address. `command.py` does the rest:
the target, the question, the upload, and the answer.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar


if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from ..targets import PackageFormat


class PackageError(Exception):
    """The package cannot be published as it is; the text says what to change."""


class UploadError(Exception):
    """The registry did not take the package."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(message)

    def error_fields(self) -> dict[str, object]:
        return {} if self.status_code is None else {"status_code": self.status_code}


@dataclass(frozen=True)
class PreparedPackage:
    """One version, ready to upload."""

    name: str
    version: str
    archive: Path
    # Relative to the repository's publish address, already escaped for a URL.
    upload_path: str
    # The files in the archive.
    file_count: int
    # Shown with the question, such as uncommitted changes in the directory.
    notes: tuple[str, ...] = ()
    # Printed after the upload, such as the lines for go.sum.
    published_lines: tuple[str, ...] = ()


class PackagePublisher:
    kind: ClassVar[PackageFormat]
    # The file in the package's directory that tells the format.
    manifest: ClassVar[str]

    def recognizes_archive(self, names: Sequence[str]) -> bool:
        """Whether a ZIP file with the members *names* looks like a package of this format."""
        raise NotImplementedError

    def prepare(self, source: Path, version: str | None, temp_dir: Path) -> PreparedPackage:
        """Check *source*, a directory or a ZIP file, and return its archive.

        A directory is packed into *temp_dir*, which is private to this run and removed
        after it. Raise `PackageError` for a package that breaks a rule. Nothing has been
        asked of the server yet, so this must not need it.
        """
        raise NotImplementedError
