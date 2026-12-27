"""Send one package archive to the repository's publish address.

The protocol is one `PUT` with the SHA-256 of the file. The registry answers `201` for a new
version and `200` when it already has this very file, so a repeated upload does no harm.
"""

import hashlib
import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, BinaryIO, Literal

import httpx2

from ... import output
from ...api import retry_after_seconds
from ...client import rvs_user_agent
from ...publishing import clean_display
from .model import UploadError


if TYPE_CHECKING:
    from collections.abc import Iterator

CHUNK_SIZE = 1024 * 1024
# The registry checks and stores the whole file before it answers.
TIMEOUT = httpx2.Timeout(60.0, read=300.0)
BUSY_STATUSES = frozenset({429, 503})
MAX_ATTEMPTS = 4
# A longer Retry-After is reported to the user instead of blocking the command.
MAX_RETRY_WAIT_SECONDS = 30.0
DEFAULT_RETRY_WAIT_SECONDS = 2.0
# The registry answers with a few lines; anything longer comes from something else.
MAX_ANSWER_BYTES = 16 * 1024

UploadResult = Literal["published", "already_published"]


@dataclass(frozen=True)
class Digest:
    size: int
    sha256: str


def digest(stream: BinaryIO) -> Digest:
    sha = hashlib.sha256()
    size = 0
    for chunk in _chunks(stream):
        sha.update(chunk)
        size += len(chunk)
    return Digest(size, sha.hexdigest())


def _chunks(stream: BinaryIO) -> Iterator[bytes]:
    stream.seek(0)
    while chunk := stream.read(CHUNK_SIZE):
        yield chunk


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _client() -> httpx2.Client:
    # A redirect would send the package and its credential somewhere else.
    return httpx2.Client(timeout=TIMEOUT, follow_redirects=False)


def upload(url: str, token: str, stream: BinaryIO, checked: Digest) -> UploadResult:
    """Send *stream*, whose size and SHA-256 are *checked*, to *url*."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/zip",
        "Content-Length": str(checked.size),
        "X-Checksum-Sha256": checked.sha256,
        "User-Agent": rvs_user_agent(),
    }
    with _client() as client:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                with client.stream(
                    "PUT", url, headers=headers, content=_chunks(stream)
                ) as response:
                    answer = _answer(response)
            except httpx2.HTTPError as exc:
                raise UploadError(
                    f"The upload did not finish ({type(exc).__name__}). Run the command again: "
                    "it does no harm if the version was already published."
                ) from None
            if response.status_code == 201:
                return "published"
            if response.status_code == 200:
                return "already_published"
            wait = retry_after_seconds(response.headers)
            if response.status_code not in BUSY_STATUSES:
                break
            wait = DEFAULT_RETRY_WAIT_SECONDS if wait is None else wait
            if attempt == MAX_ATTEMPTS or wait > MAX_RETRY_WAIT_SECONDS:
                break
            output.note(f"The registry is busy; trying again in {wait:g} seconds.")
            _sleep(wait)
    raise UploadError(_refusal(response, answer), status_code=response.status_code)


def _answer(response: httpx2.Response) -> bytes:
    body = b""
    for chunk in response.iter_bytes():
        body += chunk
        if len(body) >= MAX_ANSWER_BYTES:
            break
    return body[:MAX_ANSWER_BYTES]


def _refusal(response: httpx2.Response, body: bytes) -> str:
    message = _server_text(response, body)
    status = f"HTTP {response.status_code}"
    text = f"The registry refused the package ({status})" + (f":\n{message}" if message else ".")
    if (wait := retry_after_seconds(response.headers)) is not None:
        text += f"\nTry again in {wait:g} seconds."
    return text


def _server_text(response: httpx2.Response, body: bytes) -> str | None:
    """Return the reason the registry gives, never the page of a proxy in front of it."""
    media_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    text = body.decode("utf-8", errors="replace")
    if media_type == "application/json":
        try:
            text = _json_message(json.loads(text))
        except ValueError:
            return None
    elif media_type != "text/plain":
        return None
    lines = [clean_display(line.rstrip()) for line in text.strip().splitlines()]
    return "\n".join(lines) or None


def _json_message(payload: object) -> str:
    """Return the message of an error envelope: `{"detail": "..."}` or `{"detail": {"message": ...}}`."""
    if isinstance(payload, dict):
        for key in ("detail", "error", "message"):
            found = payload.get(key)
            if isinstance(found, str):
                return found
            if isinstance(found, dict):
                return _json_message(found)
    return ""
