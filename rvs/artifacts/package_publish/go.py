"""The Go part of `rvs art package publish`: it knows a module, but cannot pack one yet."""

import re
from typing import TYPE_CHECKING, NoReturn

from .model import PackageError, PackagePublisher


if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

# Every member of a module's ZIP file is below `MODULE@VERSION/`.
_MEMBER = re.compile(r"[^@]+@v[^/@]+/.")


class GoPublisher(PackagePublisher):
    kind = "go"
    manifest = "go.mod"

    def recognizes_archive(self, names: Sequence[str]) -> bool:
        return bool(names) and all(_MEMBER.match(name) for name in names)

    def prepare(self, source: Path, version: str | None, temp_dir: Path) -> NoReturn:
        del source, version, temp_dir
        raise PackageError("Publishing Go modules does not work yet in this build of rvs.")
