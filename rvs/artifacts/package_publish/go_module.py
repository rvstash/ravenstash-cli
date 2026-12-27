"""The rules of the `go` command for a module: its names, its files, and its ZIP file.

They are those of `golang.org/x/mod`. The registry checks them again; here they only save an
upload that it would refuse. The checksums are the ones of `go.sum`.
"""

import base64
import hashlib
import re
import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .model import PackageError


if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path
    from typing import IO


GO_MOD = "go.mod"
# Of the ZIP file, and of its files together.
MAX_BYTES = 500 * 1024 * 1024
_CHUNK = 1024 * 1024
# Every file of an archive has this time, so the same files are the same archive.
_NO_TIME = (1980, 1, 1, 0, 0, 0)

_VERSION = re.compile(
    r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(\+incompatible)?",
    re.ASCII,
)
_MODULE = re.compile(
    r"""^[ \t]*module[ \t]+(?:"([^"\s]+)"|`([^`\s]+)`|([^\s"`/(][^\s"`]*))""", re.M
)
_LANGUAGE = re.compile(r"^[ \t]*go[ \t]+(\d+)\.(\d+)", re.M)
_MAJOR = re.compile(r"/v([2-9]|[1-9]\d+)$")
_GOPKG_MAJOR = re.compile(r"\.v(\d+)(?:-unstable)?$")
_NOT_IN_PATH = re.compile(r"[^0-9A-Za-z._~/-]")
_NOT_IN_FILE = re.compile(r"[^0-9A-Za-z !#$%&()+,.=@\[\]^_{}~/-]")
_WINDOWS_NAMES = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", re.I)


# ── Names ──


def module_path(manifest: str) -> str:
    """The path in the `module` line of a `go.mod`."""
    found = _MODULE.search(manifest)
    if found is None:
        raise PackageError("go.mod has no `module` line with a module path.")
    path = found[1] or found[2] or found[3]
    if _NOT_IN_PATH.search(path) or "." not in path.partition("/")[0]:
        raise PackageError(
            f"{path!r} in go.mod is not a module path that others can install; it must start "
            "with a domain, such as corp.example/lib."
        )
    return path


def check_version(module: str, version: str, *, has_go_mod: bool) -> None:
    found = _VERSION.fullmatch(version)
    if found is None:
        raise PackageError(f"{version!r} is not a version of Go.{_hint(version)}")
    major, incompatible = int(found[1]), found[5] is not None
    if module.startswith("gopkg.in/"):
        expected = _GOPKG_MAJOR.search(module)
        fits = expected is not None and int(expected[1]) == major
        needed = f"a module path that ends in .v{major}"
    elif expected := _MAJOR.search(module):
        fits = int(expected[1]) == major and not incompatible
        needed = f"a module path that ends in /v{major}" if major > 1 else "one without /vN"
    else:
        fits = major < 2 or (incompatible and not has_go_mod)
        needed = f"a module path that ends in /v{major}"
    if not fits:
        raise PackageError(
            f"Version {version} does not fit the module path {module}: it needs {needed}."
        )


def _hint(version: str) -> str:
    last = version.rpartition("/")[2]
    candidate = last if last.startswith("v") else f"v{last}"
    if candidate != version and _VERSION.fullmatch(candidate):
        return f" Pass --version {candidate}."
    return " It looks like v1.2.3 or v1.2.3-rc.1, always with three numbers."


def escaped(text: str) -> str:
    """A module path or a version as addresses have it: `Azure` is `!azure`."""
    return re.sub(r"[A-Z]", lambda letter: f"!{letter[0].lower()}", text)


# ── Files ──


def module_files(files: Mapping[str, Path], manifest: str) -> dict[str, Path]:
    """The files that belong to the module: no nested modules, and no vendored packages."""
    found = _LANGUAGE.search(manifest)
    drops_list = found is not None and (int(found[1]), int(found[2])) >= (1, 24)
    nested = tuple(
        f"{directory}/"
        for directory, _, name in (path.rpartition("/") for path in files)
        if directory and name.lower() == GO_MOD
    )
    return {
        path: file
        for path, file in files.items()
        if not path.startswith(nested)
        and not _is_vendored(path, corrected=drops_list)
        and path != ".hg_archival.txt"
    }


def _is_vendored(path: str, *, corrected: bool) -> bool:
    # `corrected`: from language version 1.24 on, two mistakes of the go command are gone.
    if corrected and path == "vendor/modules.txt":
        return True
    if path.startswith("vendor/"):
        return "/" in path[len("vendor/") :]
    position = path.find("/vendor/")
    if position < 0:
        return False
    return "/" in path[(position if corrected else 0) + len("/vendor/") :]


def check_files(paths: Mapping[str, int]) -> None:
    """Refuse *paths*, with their sizes, that the go command would not unpack."""
    known: dict[str, str] = {}
    for path in paths:
        if (problem := _path_problem(path)) is not None:
            raise PackageError(f"Go does not accept the file name {path!r}: {problem}.")
        parts = path.split("/")
        for count in range(1, len(parts) + 1):
            part = "/".join(parts[:count])
            if (other := known.setdefault(_folded(part), part)) != part:
                raise PackageError(
                    f"{other!r} and {part!r} differ only in upper and lower "
                    "case, which Go does not accept."
                )
        if path.lower() == GO_MOD and path != GO_MOD:
            raise PackageError(f"{path} must be written go.mod.")
    if sum(paths.values()) > MAX_BYTES:
        raise PackageError("The files of the module have more than 500 MiB together.")


def _folded(path: str) -> str:
    # Letter by letter: for Go, `ß` and `ss` are two names.
    folds = ((letter, letter.casefold()) for letter in path)
    return "".join(fold if len(fold) == 1 else letter for letter, fold in folds)


def _path_problem(path: str) -> str | None:
    if (bad := _NOT_IN_FILE.search("".join(c for c in path if c.isascii()))) is not None:
        return f"it has the character {bad[0]!r}"
    if any(not c.isascii() and not c.isalpha() for c in path):
        return "outside of ASCII only letters are allowed"
    for part in path.split("/"):
        if not part.strip(".") or part.endswith("."):
            return f"{part!r} ends with a dot"
        if _WINDOWS_NAMES.fullmatch(part.partition(".")[0]):
            return f"{part!r} is a reserved name on Windows"
    return None


# ── The ZIP file and go.sum ──


@dataclass(frozen=True)
class ModuleSums:
    """The two lines that a project's `go.sum` gets for this version."""

    module: str
    version: str
    content: str
    manifest: str

    @property
    def lines(self) -> tuple[str, str]:
        return (
            f"{self.module} {self.version} {self.content}",
            f"{self.module} {self.version}/go.mod {self.manifest}",
        )


def write_zip(archive: Path, module: str, version: str, files: Mapping[str, Path]) -> ModuleSums:
    prefix = f"{module}@{version}/"
    digests: dict[str, str] = {}
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as packed:
        for path in sorted(files):
            info = zipfile.ZipInfo(prefix + path, _NO_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            with (
                files[path].open("rb") as source,
                packed.open(info, "w", force_zip64=False) as target,
            ):
                digests[prefix + path] = _copy(source, target)
    return _sums(module, version, digests, files[GO_MOD].read_bytes())


def read_zip(archive: zipfile.ZipFile, module: str, version: str) -> ModuleSums:
    digests: dict[str, str] = {}
    manifest = None
    for info in archive.infolist():
        with archive.open(info) as source:
            digests[info.filename] = _copy(source)
    if f"{module}@{version}/{GO_MOD}" in digests:
        manifest = archive.read(f"{module}@{version}/{GO_MOD}")
    # The registry makes the go.mod of a module without one, as the public proxy does.
    return _sums(module, version, digests, manifest or f"module {module}\n".encode())


def _copy(source: IO[bytes], target: IO[bytes] | None = None) -> str:
    digest = hashlib.sha256()
    while chunk := source.read(_CHUNK):
        digest.update(chunk)
        if target is not None:
            target.write(chunk)
    return digest.hexdigest()


def _sums(module: str, version: str, digests: Mapping[str, str], manifest: bytes) -> ModuleSums:
    of_manifest = {GO_MOD: hashlib.sha256(manifest).hexdigest()}
    return ModuleSums(module, version, _hash_1(digests), _hash_1(of_manifest))


def _hash_1(digests: Mapping[str, str]) -> str:
    """`dirhash.Hash1`: the digest of the list of the files' digests."""
    lines = "".join(
        f"{digests[name]}  {name}\n" for name in sorted(digests, key=lambda name: name.encode())
    )
    return f"h1:{base64.b64encode(hashlib.sha256(lines.encode()).digest()).decode()}"
