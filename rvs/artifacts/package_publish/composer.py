"""The Composer part of `rvs art package publish`: it knows a package, but cannot pack one yet."""

from typing import TYPE_CHECKING, NoReturn

from .model import PackageError, PackagePublisher


if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


class ComposerPublisher(PackagePublisher):
    kind = "composer"
    manifest = "composer.json"

    def recognizes_archive(self, names: Sequence[str]) -> bool:
        if "composer.json" in names:
            return True
        # Composer also takes an archive whose files are all below one directory.
        top = {name.split("/", 1)[0] for name in names}
        return len(top) == 1 and f"{next(iter(top))}/composer.json" in names

    def prepare(self, source: Path, version: str | None, temp_dir: Path) -> NoReturn:
        del source, version, temp_dir
        raise PackageError("Publishing Composer packages does not work yet in this build of rvs.")
