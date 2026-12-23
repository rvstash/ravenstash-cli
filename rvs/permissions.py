"""Permission in the browser for one use from a signed-in device.

The API can refuse a request of a signed-in CLI session until the person allows
it in the browser: 403 ``CliPermissionRequired`` names a request
(``permission_code``), the page that answers it (``permission_url``), and when
the request expires (``expires_at``). :func:`with_permission` handles that
refusal for any product: it prints what is asked and the address on standard
error, follows the request through the API, and sends the refused request again
when it is allowed. One request can need several permissions in turn, such as
changing one environment and then reading another that its templates reference.

With a terminal on standard input, rvs opens the page in the browser and waits
until the request expires. Without one it waits at most
:data:`UNATTENDED_WAIT_SECONDS` and exits with status 75 (``EX_TEMPFAIL``): the
request stays open, and the same command works once it is allowed. Standard
input is never read, because it can hold the command's data.
"""

import math
import os
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .identity import COMMAND


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .client import ApiClient, ApiError


# The server's refusal, and the code of the error when nobody answered in time.
PERMISSION_REQUIRED = "CliPermissionRequired"
PERMISSION_DENIED = "CliPermissionDenied"
PERMISSION_EXPIRED = "CliPermissionExpired"
PERMISSION_ENDED = "CliPermissionEnded"
INVALID_RESPONSE = "InvalidResponse"

# sysexits EX_TEMPFAIL: the same command can work later.
EXIT_PENDING = 75
# How long rvs waits when nobody is at a terminal.
UNATTENDED_WAIT_SECONDS = 90.0
# How many different permissions one request may ask for, one after another.
MAX_QUESTIONS = 3
# The server expires a request after ten minutes and says so. This only ends the
# wait when the server cannot be reached; it does not depend on this clock.
_ATTENDED_WAIT_SECONDS = 15 * 60.0
_POLL_TIMEOUT_SECONDS = 10.0
_POLL_MIN_SECONDS = 2.0
_POLL_MAX_SECONDS = 30.0

PENDING = "pending"
ALLOWED = "allowed"
DENIED = "denied"
EXPIRED = "expired"
ENDED = "ended"

_CODE = re.compile(r"[A-Z0-9]{4}(?:-[A-Z0-9]{4}){1,7}")
_HOST = re.compile(r"[a-z0-9.-]+|\[[0-9a-f:.]+\]")
# Browsers that would draw in this terminal instead of opening a window.
_TERMINAL_BROWSERS = frozenset({"www-browser", "links", "elinks", "lynx", "w3m"})


@dataclass(frozen=True)
class PermissionRequest:
    """What the API asks the person to allow, checked."""

    code: str
    url: str
    expires_at: str | None
    interval: float
    actions: tuple[str, ...]

    def fields(self) -> dict[str, object]:
        """What JSON output says about the request."""
        return {
            "permission_code": self.code,
            "permission_url": self.url,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class PermissionStatus:
    """The answer to a request: one of the statuses above, and until when it is allowed."""

    status: str
    allowed_until: str | None = None


@dataclass(frozen=True)
class PermissionPrompt:
    """What a product says about a request.

    ``subject`` is a sentence, such as "platform is a protected environment.";
    ``use`` completes "Allow this device to ...", such as "read it".
    """

    subject: str
    use: str


class CliPermissionError(Exception):
    """The use was not allowed: denied, expired, ended, or not answered yet."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        request: PermissionRequest | None = None,
        exit_code: int = 1,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.request = request
        self.exit_code = exit_code

    def error_fields(self) -> dict[str, object]:
        return {"code": self.code, **(self.request.fields() if self.request else {})}


# ── the request ───────────────────────────────────────────────────────────────


def _invalid() -> CliPermissionError:
    return CliPermissionError(
        "Ravenstash asked for a permission in the browser, but its answer is not one this "
        f"release can use. Update {COMMAND}, then run the command again.",
        code=INVALID_RESPONSE,
    )


def _page_address(value: object, code: str, api_url: str) -> str:
    """The address of the page that answers *code*, refused unless it is Ravenstash's.

    It follows the rules of every service address of a profile (HTTPS, except
    on this computer; no user information, query, or fragment), and it must be
    the page of this request on a host of the domain the profile's API is in,
    as ``app.ravenstash.com`` is for ``api.ravenstash.com``.
    """
    from . import config as cfg_mod

    if not isinstance(value, str):
        raise _invalid()
    try:
        address = cfg_mod.validate_service_url(value, label="The permission address")
    except ValueError:
        raise _invalid() from None
    page, api = urlsplit(address), urlsplit(api_url)
    host, api_host = page.hostname or "", (api.hostname or "").lower()
    if page.path != f"/allow/{code}" or _HOST.fullmatch(host) is None:
        raise _invalid()
    if cfg_mod.is_loopback_host(api_host):
        ours = cfg_mod.is_loopback_host(host)
    else:
        domain = api_host.partition(".")[2]
        ours = "." in domain and host.partition(".")[2] == domain
    if not ours:
        raise _invalid()
    return address


def permission_request(exc: BaseException, client: ApiClient) -> PermissionRequest | None:
    """The request a refusal names, or ``None`` when *exc* is another failure."""
    from .client import ApiError

    if not isinstance(exc, ApiError) or exc.code != PERMISSION_REQUIRED:
        return None
    details: dict[str, Any] = exc.detail if isinstance(exc.detail, dict) else {}
    code = details.get("permission_code")
    if not isinstance(code, str) or _CODE.fullmatch(code) is None:
        raise _invalid()
    interval = details.get("poll_interval_seconds")
    if not isinstance(interval, (int, float)) or isinstance(interval, bool):
        interval = _POLL_MIN_SECONDS
    actions = details.get("actions")
    return PermissionRequest(
        code=code,
        url=_page_address(details.get("permission_url"), code, client.api_url),
        expires_at=_timestamp(details.get("expires_at")),
        interval=min(max(float(interval), _POLL_MIN_SECONDS), _POLL_MAX_SECONDS),
        actions=tuple(item for item in actions if isinstance(item, str))
        if isinstance(actions, list)
        else (),
    )


def _parsed(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _timestamp(value: object) -> str | None:
    """*value* when it is a time with an offset, else ``None``."""
    return value if isinstance(value, str) and _parsed(value) is not None else None


# ── following it ──────────────────────────────────────────────────────────────


def permission_status(
    client: ApiClient, request: PermissionRequest, *, timeout: float = _POLL_TIMEOUT_SECONDS
) -> PermissionStatus:
    """Ask the API once how a request stands; a status rvs does not know is pending.

    The API no longer knows a request some time after it is over: that is expired.
    """
    from .api import platform_path
    from .client import ApiError

    try:
        answer = client.poll(platform_path(f"auth/cli-permissions/{request.code}"), timeout=timeout)
    except ApiError as exc:
        if exc.status_code == 404:
            return PermissionStatus(EXPIRED)
        raise
    try:
        payload = answer.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return PermissionStatus(PENDING)
    status = payload.get("status")
    if status not in {ALLOWED, DENIED, EXPIRED, ENDED}:
        return PermissionStatus(PENDING)
    return PermissionStatus(status, _timestamp(payload.get("allowed_until")))


def _follow(client: ApiClient, request: PermissionRequest, limit: float) -> PermissionStatus:
    """Poll until the request is answered, for at most *limit* seconds."""
    import httpx2 as httpx

    from .client import ApiError

    deadline = time.monotonic() + limit
    delay = request.interval
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(delay, remaining))
        delay = request.interval
        remaining = max(deadline - time.monotonic(), 1.0)
        try:
            found = permission_status(
                client, request, timeout=min(_POLL_TIMEOUT_SECONDS, remaining)
            )
        except httpx.TransportError:
            continue
        except ApiError as exc:
            if exc.status_code not in {408, 429} and exc.status_code < 500:
                raise
            delay = min(max(exc.retry_after or 0.0, request.interval * 2), _POLL_MAX_SECONDS)
            continue
        if found.status != PENDING:
            return found
    return PermissionStatus(PENDING)


def not_allowed(status: str, request: PermissionRequest) -> CliPermissionError:
    """The error for a request that is over, or (``pending``) not answered yet."""
    if status == DENIED:
        return CliPermissionError(
            "The request was denied in the browser.", code=PERMISSION_DENIED, request=request
        )
    if status == ENDED:
        return CliPermissionError(
            "The permission was ended in the browser. Run the command again to ask for a new one.",
            code=PERMISSION_ENDED,
            request=request,
        )
    if status == EXPIRED:
        return CliPermissionError(
            "The request expired before anyone allowed it. Run the command again to ask for a "
            "new one.",
            code=PERMISSION_EXPIRED,
            request=request,
        )
    return CliPermissionError(
        f"Allow it at {request.url}, then run the same command again.",
        code=PERMISSION_REQUIRED,
        request=request,
        exit_code=EXIT_PENDING,
    )


def allowed_message(status: PermissionStatus) -> str:
    """``Allowed until 15:32.``, in this computer's time zone."""
    until = _parsed(status.allowed_until)
    return f"Allowed until {until.astimezone():%H:%M}." if until is not None else "Allowed."


# ── asking ────────────────────────────────────────────────────────────────────


def _stdin_is_terminal() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except ValueError:  # closed
        return False


@contextmanager
def _detached_streams() -> Iterator[None]:
    """Give what starts here the null device for standard input, output, and error.

    A browser's launcher writes to the output it inherits, which can be the
    file or the pipe that receives this command's result.
    """
    saved: list[tuple[int, int]] = []
    null = os.open(os.devnull, os.O_RDWR)
    try:
        for stream in (0, 1, 2):
            saved.append((stream, os.dup(stream)))
            os.dup2(null, stream)
        yield
    finally:
        for stream, copy in saved:
            os.dup2(copy, stream)
            os.close(copy)
        os.close(null)


def _open_browser(url: str) -> None:
    """Open *url* in a browser window when there is one; the address is printed anyway."""
    import webbrowser

    try:
        browser = webbrowser.get()
        if os.path.basename(str(getattr(browser, "name", ""))) in _TERMINAL_BROWSERS:
            return
        with _detached_streams():
            browser.open(url)
    except webbrowser.Error, OSError:
        return


def _announce(
    request: PermissionRequest, prompt: PermissionPrompt, *, attended: bool, limit: float
) -> None:
    from . import output

    ask = f"Allow this device to {prompt.use}: {request.url}"
    waiting = "Waiting…" if attended else f"Waiting for at most {math.ceil(limit)} seconds…"
    if output.is_json():
        output.status(f"{prompt.subject} {ask}", fields=request.fields())
        return
    for line in (prompt.subject, ask, waiting):
        output.status(line)


def ask_permission(
    client: ApiClient,
    request: PermissionRequest,
    prompt: PermissionPrompt,
    *,
    unattended_wait: float = UNATTENDED_WAIT_SECONDS,
) -> None:
    """Show *request*, wait until it is answered, and return only when it is allowed.

    Without a terminal the wait ends after *unattended_wait* seconds.
    """
    from . import output

    attended = _stdin_is_terminal()
    limit = _ATTENDED_WAIT_SECONDS if attended else unattended_wait
    _announce(request, prompt, attended=attended, limit=limit)
    if attended and not output.is_json():
        _open_browser(request.url)
    try:
        found = _follow(client, request, limit)
    except KeyboardInterrupt:
        # The entry point ends rvs as Ctrl-C ends any command.
        output.status(
            f"Stopped waiting. Allow it at {request.url}, then run the same command again.",
            fields=request.fields(),
        )
        raise
    if found.status != ALLOWED:
        over = attended and found.status == PENDING
        raise not_allowed(EXPIRED if over else found.status, request)
    output.status(allowed_message(found))


def with_permission[Answer](
    client: ApiClient,
    send: Callable[[], Answer],
    describe: Callable[[ApiError, PermissionRequest], PermissionPrompt],
) -> Answer:
    """Return ``send()``, after asking for the permission the API requires, if any.

    *send* runs again only when the permission was given. It must send the same
    request again, with the same idempotency key: the API refused the earlier
    ones before it did anything. Each new permission it then needs is asked for
    too, up to :data:`MAX_QUESTIONS`; one that was already asked for is not.
    Without a terminal, all the questions share one wait.
    """
    from .client import ApiError

    asked: set[str] = set()
    unattended_wait = UNATTENDED_WAIT_SECONDS
    while True:
        try:
            return send()
        except ApiError as exc:
            request = permission_request(exc, client)
            if request is None:
                raise
            if request.code in asked or len(asked) >= MAX_QUESTIONS:
                break
            prompt = describe(exc, request)
        asked.add(request.code)
        started = time.monotonic()
        ask_permission(client, request, prompt, unattended_wait=unattended_wait)
        unattended_wait = max(unattended_wait - (time.monotonic() - started), 0.0)
    raise not_allowed(PENDING, request)


__all__ = [
    "ALLOWED",
    "EXIT_PENDING",
    "MAX_QUESTIONS",
    "PENDING",
    "PERMISSION_DENIED",
    "PERMISSION_ENDED",
    "PERMISSION_EXPIRED",
    "PERMISSION_REQUIRED",
    "UNATTENDED_WAIT_SECONDS",
    "CliPermissionError",
    "PermissionPrompt",
    "PermissionRequest",
    "PermissionStatus",
    "allowed_message",
    "ask_permission",
    "not_allowed",
    "permission_request",
    "permission_status",
    "with_permission",
]
