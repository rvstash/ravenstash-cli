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
"""

import hashlib
import mimetypes
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

import httpx2

from .. import output
from ..client import ApiError
from . import errors
from .errors import CodeError, UsageError


if TYPE_CHECKING:
    from collections.abc import Callable

    from .selectors import RepoContext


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


def _storage_failure(exc: Exception) -> str:
    """Describe a storage failure without echoing the signed address."""
    if isinstance(exc, httpx2.HTTPStatusError):
        return f"the storage service answered HTTP {exc.response.status_code}"
    if isinstance(exc, httpx2.HTTPError):
        return f"{type(exc).__name__} while talking to the storage service"
    return str(exc)


def assets_path(context: RepoContext, release: dict[str, Any], *parts: str | int) -> str:
    return context.path("releases", release["id"], "assets", *parts)


# ── Upload ───────────────────────────────────────────────────────────────────


def _put(upload: dict[str, Any], path: Path) -> None:
    """Send the file with the granted request: its method, address, and headers only."""
    headers = {str(name): str(value) for name, value in (upload.get("headers") or {}).items()}
    with (
        path.open("rb") as stream,
        httpx2.Client(timeout=STORAGE_TIMEOUT, follow_redirects=False) as storage,
    ):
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
        if exc.status_code == 409:
            translated.hint = (
                "Pass --clobber to replace a file of the same name, or check that the "
                "release can hold another file."
            )
        raise translated from exc
    asset = reservation["asset"]
    try:
        _put(reservation["upload"], local.path)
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


def safe_name(name: str) -> str:
    """Refuse a file name that would leave the download directory."""
    if not name or name in {".", ".."} or Path(name).name != name or "\\" in name:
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


def _copy(response: httpx2.Response, target: BinaryIO) -> tuple[int, str]:
    sha = hashlib.sha256()
    size = 0
    for chunk in response.iter_bytes(CHUNK_SIZE):
        sha.update(chunk)
        size += len(chunk)
        target.write(chunk)
    return size, sha.hexdigest()


def _fetch(url: str, target: BinaryIO) -> tuple[int, str]:
    """GET a signed address without any Ravenstash credential, following storage redirects."""
    with (
        httpx2.Client(timeout=STORAGE_TIMEOUT, follow_redirects=True) as storage,
        storage.stream("GET", url) as response,
    ):
        response.raise_for_status()
        return _copy(response, target)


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
    label: str,
    check: Callable[[int, str], None] | None = None,
    allow_escape_sequences: bool = False,
) -> None:
    """Fetch the signed address *url* into *destination*, or to stdout for ``None``.

    A file appears only complete: the bytes go to a hidden partial file first,
    which *check* (given the size and SHA-256) can refuse. Errors never name
    *url*. On a terminal, stdout gets terminal controls neutralized unless
    *allow_escape_sequences*; the check still sees the bytes as sent.
    """
    try:
        if destination is None:
            stdout: Any = sys.stdout.buffer
            if not allow_escape_sequences and getattr(sys.stdout, "isatty", lambda: False)():
                stdout = _TerminalSafe(stdout)
            size, sha256 = _fetch(url, stdout)
            stdout.flush()
            if check is not None:
                check(size, sha256)
            return
        partial = destination.with_name(f".{destination.name}.rvs-download")
        try:
            with partial.open("wb") as target:
                size, sha256 = _fetch(url, target)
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
        label=str(asset.get("name")),
        check=lambda size, sha256: _check(asset, size, sha256),
        allow_escape_sequences=allow_escape_sequences,
    )
