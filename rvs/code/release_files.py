"""Release files: uploads through Code's signed grants, downloads from signed addresses.

Upload: reserve the file with its name, size, and SHA-256; send its bytes
with the ``PUT`` the answer grants, streamed from disk, with exactly the
headers the grant names and no Ravenstash credential; then complete it. Code
reads a large file back before it is ``ready`` (``verifying``); rvs waits.

Download: ask Ravenstash for a signed address of one file (each request counts
one download), fetch it with a client that carries no Ravenstash credential,
and check the bytes against the file's SHA-256. ``rvs code repo download``
fetches a source archive the same way, from the signed address Code gives
for one ref.

Signed addresses are credentials: rvs never prints them, also not in errors.

A download is written neither into a Git folder nor through a link of a
checkout (:func:`check_folder`): a stranger's repository can bring such a link.
"""

import errno
import hashlib
import mimetypes
import ntpath
import os
import secrets
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

import httpx2

from .. import output
from ..client import ApiError
from ..identity import COMMAND
from . import errors
from .errors import CodeError, UsageError


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .selectors import RepoContext


UNSAFE_FOLDER = "UnsafeFolder"
CHUNK_SIZE = 1024 * 1024
STORAGE_TIMEOUT = httpx2.Timeout(60.0)
# How long rvs waits for Code to check a large file before leaving it checking.
VERIFY_TIMEOUT_SECONDS = 600.0
VERIFY_FIRST_DELAY = 1.0
VERIFY_MAX_DELAY = 10.0


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


@dataclass(frozen=True)
class LocalFile:
    """A file to upload, the name it gets, and an optional display label (``FILE#LABEL``)."""

    path: Path
    name: str
    label: str | None = None


def local_files(arguments: list[str]) -> list[LocalFile]:
    """Parse ``FILE`` and ``FILE#LABEL`` arguments; every file must exist."""
    files: list[LocalFile] = []
    for argument in arguments:
        path = Path(argument)
        label = None
        if not path.is_file() and "#" in argument:
            base, _, label = argument.rpartition("#")
            path = Path(base)
            label = label or None
        if not path.is_file():
            raise UsageError(f"{argument} is not a file.")
        files.append(LocalFile(path, path.name, label))
    names = [item.name for item in files]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise UsageError(f"Several files would be named {', '.join(repeated)}.")
    return files


def digest(path: Path) -> tuple[int, str]:
    """The size and SHA-256 (hexadecimal) of *path*, read in chunks."""
    sha = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            sha.update(chunk)
            size += len(chunk)
    return size, sha.hexdigest()


def _storage(api_url: str, *, follow_redirects: bool = False) -> httpx2.Client:
    """A client for signed addresses, which sends no Ravenstash credential.

    It takes only https, also after a redirect, unless the API at *api_url* has none itself.
    """

    def check(request: httpx2.Request) -> None:
        if request.url.scheme != "https" and not api_url.startswith("http://"):
            raise httpx2.UnsupportedProtocol("not https", request=request)

    return httpx2.Client(
        timeout=STORAGE_TIMEOUT,
        follow_redirects=follow_redirects,
        event_hooks={"request": [check]},
    )


def _storage_failure(exc: Exception) -> str:
    """Describe a storage failure without echoing the signed address."""
    if isinstance(exc, httpx2.UnsupportedProtocol):
        return "the address of the storage service is not https"
    if isinstance(exc, httpx2.HTTPStatusError):
        return f"the storage service answered HTTP {exc.response.status_code}"
    if isinstance(exc, httpx2.HTTPError):
        return f"{type(exc).__name__} while talking to the storage service"
    return str(exc)


def assets_path(context: RepoContext, release: dict[str, Any], *parts: str | int) -> str:
    return context.path("releases", release["id"], "assets", *parts)


# ── Upload ───────────────────────────────────────────────────────────────────


def _put(upload: dict[str, Any], path: Path, api_url: str) -> None:
    """Send the file with the granted request: its method, address, and headers only."""
    headers = {str(name): str(value) for name, value in (upload.get("headers") or {}).items()}
    with path.open("rb") as stream, _storage(api_url) as storage:
        response = storage.request(
            str(upload.get("method") or "PUT"), str(upload["url"]), headers=headers, content=stream
        )
        response.raise_for_status()


def _wait_until_ready(
    context: RepoContext, release: dict[str, Any], asset: dict[str, Any]
) -> dict[str, Any]:
    output.note(f"Ravenstash is checking {asset.get('name')}.")
    deadline = time.monotonic() + VERIFY_TIMEOUT_SECONDS
    delay = VERIFY_FIRST_DELAY
    while True:
        _sleep(delay)
        delay = min(delay * 2, VERIFY_MAX_DELAY)
        try:
            asset = context.client.get(assets_path(context, release, asset["id"])).json()
        except ApiError as exc:
            if exc.status_code == 404:
                raise CodeError(
                    f"The uploaded bytes of {asset.get('name')} did not match its size or "
                    "SHA-256, so Ravenstash removed the file.",
                    code="AssetChecksumMismatch",
                    hint="Upload it again.",
                ) from exc
            raise
        if asset.get("state") == "ready":
            return asset
        if time.monotonic() >= deadline:
            output.warn(
                f"Ravenstash is still checking {asset.get('name')}; it becomes available "
                "once the check ends."
            )
            return asset


def upload(context: RepoContext, release: dict[str, Any], local: LocalFile) -> dict[str, Any]:
    """Reserve, send, and complete one release file; return the file as Code shows it."""
    size, sha256 = digest(local.path)
    payload: dict[str, Any] = {"name": local.name, "size": size, "sha256": sha256}
    content_type = mimetypes.guess_type(local.name)[0]
    if content_type:
        payload["content_type"] = content_type
    if local.label:
        payload["label"] = local.label
    output.note(f"Uploading {local.name} ({output.decimal_bytes(size)})")
    try:
        reservation = context.client.post(assets_path(context, release), json=payload).json()
    except ApiError as exc:
        translated = errors.from_api_error(exc)
        if translated.code == errors.NAME_CONFLICT:
            translated.hint = "Pass --clobber to replace it."
        elif translated.code == errors.LIMIT_REACHED:
            translated.hint = (
                "Delete a file the release no longer needs first "
                f"(`{COMMAND} code release delete-asset`)."
            )
        raise translated from exc
    asset = reservation["asset"]
    try:
        _put(reservation["upload"], local.path, context.client.api_url)
    except (OSError, httpx2.HTTPError) as exc:
        _discard(context, release, asset)
        raise CodeError(
            f"Uploading {local.name} failed: {_storage_failure(exc)}.",
            code="UploadFailed",
            hint="Run the command again.",
        ) from None
    try:
        response = context.client.post(assets_path(context, release, asset["id"], "complete"))
    except ApiError as exc:
        translated = errors.from_api_error(exc)
        if exc.status_code == 422:
            translated.hint = "The file changed while it was uploaded; upload it again."
        raise translated from exc
    completed = response.json()
    if response.status_code == 202 or completed.get("state") != "ready":
        completed = _wait_until_ready(context, release, completed)
    return completed


def _discard(context: RepoContext, release: dict[str, Any], asset: dict[str, Any]) -> None:
    """Free the name of a file whose bytes never arrived; Code also expires it later."""
    try:
        context.client.delete(assets_path(context, release, asset["id"]))
    except ApiError, httpx2.HTTPError:
        pass


# ── Download ─────────────────────────────────────────────────────────────────


def folded_name(name: str) -> str:
    """*name* as the least exact file system reads it.

    Some take upper case, dots and spaces at the end, or invisible characters for the same name.
    """
    visible = "".join(char for char in name if unicodedata.category(char) != "Cf")
    return visible.rstrip(". ").casefold()


def is_git_folder(name: str) -> bool:
    """Whether *name* is ``.git`` on some system; what lies there can run with the next git command.

    ``git~1`` is its short name on Windows.
    """
    return folded_name(name) in {".git", "git~1"}


def holds_git_folder(holds: Callable[[str], bool]) -> bool:
    """Whether a folder that *holds* these names is a Git folder, whatever its own name is.

    git also takes a folder that names another one for the objects (``commondir``).
    """
    return holds("HEAD") and (holds("commondir") or (holds("objects") and holds("refs")))


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


# As many links as Linux follows on the way to one file.
_MOST_LINKS = 40


def _links(path: Path) -> Iterator[Path]:
    """Every link on the way to *path*, by its real path."""
    current, *rest = path.absolute().parts
    current, followed = Path(current), 0
    while rest:
        part = rest.pop(0)
        step = current.parent if part == ".." else current / part
        if not _is_link(step):
            current = step
            continue
        yield step
        followed += 1
        if followed > _MOST_LINKS:
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP))
        target = step.readlink()
        if target.anchor:
            current = Path(target.anchor)
        rest = [*target.parts[1 if target.anchor else 0 :], *rest]


def _is_checkout(folder: Path) -> bool:
    return os.path.lexists(folder / ".git")


def check_folder(folder: Path) -> None:
    """Refuse to write into *folder* when it is a Git folder, or a link of a checkout leads there.

    The next git command could run what lies in a Git folder. A link outside of
    any checkout is the person's own.
    """
    for link in _links(folder):
        if any(_is_checkout(parent) for parent in link.parents):
            raise CodeError(
                f"{link} is a link in a Git checkout; nothing was written through it.",
                code=UNSAFE_FOLDER,
                hint="Choose another directory, or name the one that the link leads to.",
            )
    real = folder.resolve()
    for parent in (real, *real.parents):
        if is_git_folder(parent.name) or holds_git_folder(
            lambda name, parent=parent: os.path.lexists(parent / name)
        ):
            raise CodeError(
                f"{parent} is a Git folder; nothing was written there.",
                code=UNSAFE_FOLDER,
                hint="Choose another directory.",
            )
        if _is_checkout(parent):
            return


def make_folder(directory: str | Path) -> Path:
    """The folder to download into, made if needed."""
    folder = Path(directory)
    check_folder(folder)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def is_reserved(name: str) -> bool:
    """Whether Windows keeps *name* for itself: a device such as ``NUL``, or a character such as ``?``."""
    return os.name == "nt" and ntpath.isreserved(name)


def safe_name(name: str) -> str:
    """Refuse a file name that would leave the download directory, or be its Git folder."""
    if (
        not name
        or name in {".", ".."}
        or Path(name).name != name
        or "\\" in name
        or is_git_folder(name)
        or is_reserved(name)
    ):
        raise CodeError(
            f"Ravenstash sent an unusable file name: {name!r}.", code=errors.INVALID_RESPONSE
        )
    return name


def signed_address(context: RepoContext, release: dict[str, Any], asset: dict[str, Any]) -> str:
    grant = context.client.post(
        context.path("releases", "download"),
        json={"tag_name": release["tag_name"], "asset_name": asset["name"]},
    ).json()
    return str(grant["url"])


def _copy(response: httpx2.Response, target: BinaryIO, expected: int | None) -> tuple[int, str]:
    """Write the body to *target*; stop once it is longer than *expected*."""
    sha = hashlib.sha256()
    size = 0
    for chunk in response.iter_bytes(CHUNK_SIZE):
        sha.update(chunk)
        size += len(chunk)
        if expected is not None and size > expected:
            break
        target.write(chunk)
    return size, sha.hexdigest()


def _check(asset: dict[str, Any], size: int, sha256: str) -> None:
    expected = str(asset.get("sha256") or "").lower()
    if (expected and expected != sha256) or size != asset.get("size", size):
        raise CodeError(
            f"The downloaded bytes of {asset.get('name')} do not match its SHA-256.",
            code="ChecksumMismatch",
            hint="Download it again.",
        )


class _TerminalSafe:
    """A binary stream that neutralizes terminal controls (tab, CR, and LF pass).

    gh does this when it writes a release file to a terminal. Each control
    byte becomes ``?``; UTF-8 text keeps its other bytes.
    """

    _TABLE = bytes(
        (ord("?") if (byte < 0x20 and byte not in (0x09, 0x0A, 0x0D)) or byte == 0x7F else byte)
        for byte in range(256)
    )

    def __init__(self, target: BinaryIO) -> None:
        self._target = target

    def write(self, chunk: bytes) -> int:
        self._target.write(chunk.translate(self._TABLE))
        return len(chunk)

    def flush(self) -> None:
        self._target.flush()


def save(
    url: str,
    destination: Path | None,
    *,
    api_url: str,
    label: str,
    expected: int | None = None,
    check: Callable[[int, str], None] | None = None,
    allow_escape_sequences: bool = False,
) -> None:
    """Fetch the signed address *url* into *destination*, or to stdout for ``None``.

    A file appears only complete: the bytes go to a hidden partial file first,
    which *check* (given the size and SHA-256) can refuse. Nothing is read past
    *expected* bytes. *url* comes from the API at *api_url*; errors never name
    it. On a terminal, stdout gets terminal controls neutralized unless
    *allow_escape_sequences*; the check still sees the bytes as sent.
    """

    def fetch(target: BinaryIO) -> tuple[int, str]:
        with (
            _storage(api_url, follow_redirects=True) as storage,
            storage.stream("GET", url) as response,
        ):
            response.raise_for_status()
            return _copy(response, target, expected)

    try:
        if destination is None:
            stdout: Any = sys.stdout.buffer
            if not allow_escape_sequences and getattr(sys.stdout, "isatty", lambda: False)():
                stdout = _TerminalSafe(stdout)
            size, sha256 = fetch(stdout)
            stdout.flush()
            if check is not None:
                check(size, sha256)
            return
        check_folder(destination.parent)
        # Its own name, so that two downloads of one file do not write into each other's.
        partial = destination.with_name(f".rvs-download-{secrets.token_hex(8)}")
        target = partial.open("xb")
        try:
            with target:
                size, sha256 = fetch(target)
            if check is not None:
                check(size, sha256)
            os.replace(partial, destination)
        finally:
            partial.unlink(missing_ok=True)
    except (OSError, httpx2.HTTPError) as exc:
        raise CodeError(
            f"Downloading {label} failed: {_storage_failure(exc)}.",
            code="DownloadFailed",
            hint="Run the command again.",
        ) from None


def download(
    context: RepoContext,
    release: dict[str, Any],
    asset: dict[str, Any],
    destination: Path | None,
    *,
    allow_escape_sequences: bool = False,
) -> None:
    """Save one ready release file at *destination*, or write it to stdout for ``None``."""
    save(
        signed_address(context, release, asset),
        destination,
        api_url=context.client.api_url,
        label=str(asset.get("name")),
        expected=asset.get("size"),
        check=lambda size, sha256: _check(asset, size, sha256),
        allow_escape_sequences=allow_escape_sequences,
    )
