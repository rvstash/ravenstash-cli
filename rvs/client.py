"""HTTPX2-based Ravenstash API client.

All requests go through this module so that auth headers, base URL, and error
handling are consistent everywhere.

Usage
-----
    client = ApiClient.from_profile("default")
    repos = collection_all(client, artifacts_path("repositories"))

Resource paths are built with the group-aware builders in :mod:`rvs.api`,
which also follows collection pages.

Every request of a command goes through one pooled HTTP client
(:func:`http_client`), so a command opens one connection (TCP and TLS) per
origin instead of one per request; it is closed at exit.
"""

import atexit
import importlib.metadata
import json as jsonlib
import random
import time
import uuid
from typing import TYPE_CHECKING, Any

from . import auth as auth_mod
from . import config as cfg_mod
from .api import (
    API_ROUTE_RETIRED,
    ApiVersionMismatchError,
    api_url,
    is_code_path,
    is_mint_token_path,
    is_secrets_path,
    retry_after_seconds,
    route_deprecated,
    route_sunset_date,
    validate_api_version,
)
from .identity import PACKAGE_NAME
from .safe_text import plain


if TYPE_CHECKING:
    from collections.abc import Sequence

    import httpx2 as httpx

    from .config import ProfileConfig


INVALID_CURSOR = "InvalidCursor"
MANIFEST_REFERENCED_BY_INDEX = "ManifestReferencedByIndex"
ARTIFACT_READ_LIMIT_EXCEEDED = "ArtifactReadLimitExceeded"
STORAGE_QUOTA_EXCEEDED = "StorageQuotaExceeded"
REPOSITORY_LIMIT_REACHED = "RepositoryLimitReached"
FEATURE_NOT_AVAILABLE = "FeatureNotAvailable"
NOT_SIGNED_IN = "NotSignedIn"
# Refusals by the account's plan. The server message says which limit applies, when
# it resets, and where to change the plan, so it is shown in full with its code.
PLAN_LIMIT_CODES = frozenset(
    {
        ARTIFACT_READ_LIMIT_EXCEEDED,
        STORAGE_QUOTA_EXCEEDED,
        REPOSITORY_LIMIT_REACHED,
        FEATURE_NOT_AVAILABLE,
    }
)
# Error codes whose message is the complete explanation, shown without the HTTP prefix.
_SELF_EXPLAINING_CODES = frozenset({MANIFEST_REFERENCED_BY_INDEX})
# Internal authorization bookkeeping; never shown even when an older server sends it.
_INTERNAL_DETAIL_KEYS = frozenset(
    {"access_version", "capability_policy_version", "subscription_version"}
)

# Idempotent reads are retried when the server asks the client to back off.
_RETRYABLE_READ_STATUSES = frozenset({429, 503})
_READ_STATUS_ATTEMPTS = 3
_READ_STATUS_BACKOFF_SECONDS = (0.5, 2.0)
# A longer Retry-After is reported to the user instead of blocking the command.
MAX_RETRY_AFTER_SECONDS = 30.0

# Secrets routes follow their own client retry contract: reads, and writes that
# carry an idempotency key, are resent on these statuses and on connection
# errors, at most three times within fifteen seconds. Of the 500s only
# `OutcomeUnknown`: the change may have been made, and its key makes the repeat
# answer with the first result. Other 4xx never.
SECRETS_RETRY_STATUSES = frozenset({429, 502, 503, 504})
OUTCOME_UNKNOWN = "OutcomeUnknown"
SECRETS_MAX_RETRIES = 3
SECRETS_RETRY_BUDGET_SECONDS = 15.0
SECRETS_MAX_RETRY_AFTER_SECONDS = 10.0
SECRETS_REQUEST_TIMEOUT_SECONDS = 15.0
_SECRETS_BACKOFF_SECONDS = (0.5, 1.0, 2.0)
_SECRETS_JITTER_SECONDS = 0.25
# Answered before anything is written, so any request may be resent once
# (`projection_pending_wait`): a 503 with this reason, or the former 409 code that
# a product relayed under its own name still answers outside Secrets.
PLATFORM_PROJECTION_PENDING_REASON = "platform_projection_pending"
PLATFORM_PROJECTION_PENDING = "PlatformProjectionPending"
_PROJECTION_PENDING_MAX_WAIT_SECONDS = 2.0
_PROJECTION_PENDING_DEFAULT_WAIT_SECONDS = 1.0
# The largest encoded JSON body a Secrets route accepts.
MAX_REQUEST_BODY_BYTES = 1_048_576
REQUEST_ID_HEADER = "X-Request-Id"

UPDATE_HINT = "run `rvs update` to check for a newer release"
API_ROUTE_RETIRED_MESSAGE = (
    f"This rvs release is no longer supported by the Ravenstash API. Update rvs: {UPDATE_HINT}."
)
_deprecation_warned = False
DEFAULT_TIMEOUT_SECONDS = 30.0
# The API waits up to 90 seconds for Git (a merge, a large pull request) and then
# answers. Giving up earlier reports a failure for a change that still lands.
CODE_READ_TIMEOUT_SECONDS = 100.0
_http_client: httpx.Client | None = None


def http_client() -> httpx.Client:
    """The HTTP client that every API request of this command shares.

    Its pool keeps each connection open for the next request. A request passes
    its own timeout; :func:`close_http_client` closes the client, at the latest
    at exit. It keeps no cookies, as a client per request did not: a request
    carries its own credentials and nothing that an earlier answer set, also
    when one command uses several profiles.
    """
    global _http_client
    if _http_client is None:
        from http.cookiejar import CookieJar, DefaultCookiePolicy

        import httpx2 as httpx

        _http_client = httpx.Client(
            timeout=DEFAULT_TIMEOUT_SECONDS,
            cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
        )
    return _http_client


@atexit.register
def close_http_client() -> None:
    """Close the shared client and its connections; the next request opens a new one."""
    global _http_client
    client, _http_client = _http_client, None
    if client is not None:
        client.close()


def new_request_id() -> str:
    """Return a request ID: ``rvs-`` and a hyphenated UUID4, 40 characters.

    One ID names one logical request and every retry of it, so the server's
    records and an error report can be matched.
    """
    return f"rvs-{uuid.uuid4()}"


def encode_json_body(payload: Any) -> bytes:
    """Encode a request body as compact UTF-8 JSON, the bytes that are sent."""
    return jsonlib.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


class RequestTooLargeError(Exception):
    """A request body is larger than the API accepts; it was never sent."""

    code = "RequestTooLarge"

    def __init__(self, size: int, limit: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.size = size
        self.limit = limit
        super().__init__(
            f"The request is {size:,} bytes once encoded, above the "
            f"{limit // 1_048_576} MiB request limit."
        )

    def error_fields(self) -> dict[str, object]:
        return {"code": self.code, "details": {"size": self.size, "limit_bytes": self.limit}}


def rvs_user_agent() -> str:
    try:
        return f"rvs/{importlib.metadata.version(PACKAGE_NAME)}"
    except importlib.metadata.PackageNotFoundError:
        return "rvs/dev"


class ApiError(Exception):
    """Raised when the API returns a non-2xx response."""

    def __init__(
        self,
        status_code: int,
        detail: Any,
        *,
        retry_after: float | None = None,
        request_id: str | None = None,
        unreadable: bool = False,
    ) -> None:
        self.status_code = status_code
        self.detail = detail
        self.retry_after = retry_after
        self.request_id = request_id
        # The body was not an API error document, such as a proxy's HTML page;
        # ``detail`` then holds its text.
        self.unreadable = unreadable
        # Server text is data: strip terminal control characters from the message.
        super().__init__(plain(self._message()))

    @property
    def code(self) -> str | None:
        code = self.detail.get("code") if isinstance(self.detail, dict) else None
        return code if isinstance(code, str) else None

    @property
    def server_message(self) -> str | None:
        """The server's human message; ``None`` when absent or only a copy of the code."""
        message = self.detail.get("message") if isinstance(self.detail, dict) else None
        if not isinstance(message, str) or not message.strip() or message == self.code:
            return None
        return message

    def error_fields(self) -> dict[str, object]:
        """Fields added to a ``--json`` error: the status, code, and public details."""
        fields: dict[str, object] = {"http_status": self.status_code}
        if self.code:
            fields["code"] = self.code
        if isinstance(self.detail, dict):
            details = {
                str(key): value
                for key, value in self.detail.items()
                if key not in {"code", "message"} and key not in _INTERNAL_DETAIL_KEYS
            }
            if details:
                fields["details"] = details
        if self.request_id:
            fields["request_id"] = self.request_id
        return fields

    def _message(self) -> str:
        if self.status_code in _RETRYABLE_READ_STATUSES and self.retry_after is not None:
            return f"{self._http_message()} (retry after {self.retry_after:g}s)"
        if self.status_code == 410:
            return API_ROUTE_RETIRED_MESSAGE
        if isinstance(self.detail, dict) and self.detail.get("code") == "RepositoryTargetAmbiguous":
            matches = self.detail.get("matches")
            if isinstance(matches, list):
                choices = ", ".join(
                    str(item.get("account_ref"))
                    for item in matches
                    if isinstance(item, dict) and item.get("account_ref")
                )
                suffix = f" Choose an account with --account: {choices}." if choices else ""
                return f"Repository target is ambiguous.{suffix}"
        if isinstance(self.detail, dict) and self.detail.get("code") == "RepositoryTargetChanged":
            expected = self.detail.get("expected")
            current = self.detail.get("current")
            if isinstance(expected, dict) and isinstance(current, dict):
                expected_name = "/".join(
                    str(expected.get(key) or "?") for key in ("namespace_name", "repository_name")
                )
                current_name = "/".join(
                    str(current.get(key) or "?") for key in ("namespace_name", "repository_name")
                )
                repository_ref = current.get("repository_ref") or expected.get("repository_ref")
                stable = f"in/{repository_ref or '?'}"
                return (
                    "Repository target changed; no package operation was attempted. "
                    f"Expected {expected_name}, current {current_name}, ID-based target {stable}. "
                    "Use `rvs art select` to select the ID-based target or the repository "
                    "currently using the former name."
                )
        if self.code == INVALID_CURSOR:
            return (
                "The --cursor value is invalid or belongs to a different listing; "
                "run the command again without --cursor."
            )
        if self.code in PLAN_LIMIT_CODES:
            return f"{self.server_message or self._plan_limit_fallback()} ({self.code})"
        if self.code in _SELF_EXPLAINING_CODES:
            # These messages name the content and what to do instead, for example
            # the index to delete in place of one of its manifests.
            message = self.detail.get("message") if isinstance(self.detail, dict) else None
            if isinstance(message, str) and message:
                return message
        return self._http_message()

    def _plan_limit_fallback(self) -> str:
        """Explain a plan refusal from a server that sends only the code as its message."""
        detail = self.detail if isinstance(self.detail, dict) else {}
        reason = detail.get("reason")
        capability = detail.get("capability")
        if self.code == ARTIFACT_READ_LIMIT_EXCEEDED:
            from .output import utc_time

            message = "This account has used its monthly artifact read allowance."
            if reset := utc_time(detail.get("reset_at")):
                message += f" Downloads and installs resume on {reset}."
        elif self.code == STORAGE_QUOTA_EXCEEDED:
            from .output import decimal_bytes

            limit = detail.get("limit_bytes")
            size = f"{decimal_bytes(limit)} " if isinstance(limit, int) and limit >= 0 else ""
            # Whether private mirrors count depends on the plan, which the code alone
            # does not say.
            message = f"This account has reached its {size}storage limit."
        elif self.code == REPOSITORY_LIMIT_REACHED:
            message = "This account's plan does not include more repositories."
        elif reason == "plan_required":
            suffix = f" ({capability})" if isinstance(capability, str) and capability else ""
            message = f"This feature is not included in this account's plan{suffix}."
        else:
            suffix = f" ({reason})" if isinstance(reason, str) and reason else ""
            message = f"This feature is not available for this account{suffix}."
        billing_url = detail.get("billing_url")
        if isinstance(billing_url, str) and billing_url:
            message += f" Billing: {billing_url}"
        return message

    def _http_message(self) -> str:
        """Render an API error envelope as ``HTTP status Code: message``."""
        if not isinstance(self.detail, dict):
            return f"HTTP {self.status_code}: {self.detail}"
        message = self.server_message
        if message is None:
            if not self.code:
                return f"HTTP {self.status_code}: {self.detail}"
            # The code is the whole message; name the reason instead of repeating it.
            context = ", ".join(
                f"{key}: {self.detail[key]}"
                for key in ("capability", "reason")
                if isinstance(self.detail.get(key), str) and self.detail[key]
            )
            return f"HTTP {self.status_code} {self.code}" + (f" ({context})" if context else "")
        code = f" {self.code}" if self.code else ""
        errors = self.detail.get("errors")
        if isinstance(errors, list):
            problems = [
                f"{'.'.join(str(part) for part in item.get('location') or [])}: "
                f"{item.get('message')}"
                for item in errors[:3]
                if isinstance(item, dict)
            ]
            if problems:
                message = f"{message} ({'; '.join(problems)})"
        return f"HTTP {self.status_code}{code}: {message}"


class ApiRouteRetiredError(ApiError):
    """The API no longer serves a route this rvs release uses."""

    def __init__(self) -> None:
        super().__init__(410, {"code": API_ROUTE_RETIRED, "message": API_ROUTE_RETIRED_MESSAGE})


def deprecation_message(headers: Any) -> str:
    """Describe a deprecated-route response and how to update rvs."""
    sunset = route_sunset_date(headers)
    when = f"on {sunset}" if sunset else "soon"
    return (
        f"This rvs release uses an API that Ravenstash will retire {when}. "
        f"Update rvs: {UPDATE_HINT}."
    )


def check_route_lifecycle(response: Any) -> None:
    """Stop on a retired API route and warn once about a deprecated one.

    Every API response passes through here. Any ``410`` means this release
    can no longer use the route; a ``Deprecation`` header produces one stderr
    warning per process so machine-readable stdout stays untouched.
    """
    global _deprecation_warned
    if getattr(response, "status_code", None) == 410:
        raise ApiRouteRetiredError
    headers = getattr(response, "headers", None)
    if _deprecation_warned or not route_deprecated(headers):
        return
    _deprecation_warned = True
    from . import output

    output.warn(deprecation_message(headers))


def retry_rate_limited(
    resp: httpx.Response,
    send: Any,
    refresh: Any = lambda _response: False,
    *,
    has_key: bool = False,
) -> httpx.Response:
    """Resend a rate-limited or unavailable request, honoring ``Retry-After``.

    The session can expire while waiting, so a resent request that gets 401
    refreshes once and is sent again. *refresh* receives that 401 response.
    Only requests that are safe to repeat, such as reads or requests carrying
    an idempotency key, may use this. A change of unknown outcome is resent
    only when it carries such a key (*has_key*).
    """
    for attempt in range(_READ_STATUS_ATTEMPTS - 1):
        if resp.status_code not in _RETRYABLE_READ_STATUSES and not (
            has_key and outcome_unknown(resp)
        ):
            break
        delay = retry_after_seconds(resp.headers)
        if delay is None:
            delay = _READ_STATUS_BACKOFF_SECONDS[attempt] + random.uniform(0, 0.1)
        if delay > MAX_RETRY_AFTER_SECONDS:
            break
        time.sleep(delay)
        resp = send()
        if resp.status_code == 401 and refresh(resp):
            resp = send()
    return resp


def projection_pending_wait(resp: httpx.Response, *, legacy_conflict: bool = True) -> float | None:
    """How long to wait before resending a request refused because the account is not ready.

    While the account is still being set up for a product, the API answers 503
    with ``details.reason`` ``platform_projection_pending``, before it writes
    anything, so any request, a write included, may be resent once. A product
    relayed under its own error names answers 409 ``PlatformProjectionPending``
    instead; that counts too unless *legacy_conflict* is false (Secrets, where
    a 409 is final). The wait honors ``Retry-After`` up to two seconds (one
    second without it). ``None`` for every other response.
    """
    if resp.status_code not in {409, 503}:
        return None
    from .auth.control import response_error_code, response_error_details

    if resp.status_code == 503:
        if response_error_details(resp).get("reason") != PLATFORM_PROJECTION_PENDING_REASON:
            return None
    elif not legacy_conflict or response_error_code(resp) != PLATFORM_PROJECTION_PENDING:
        return None
    wait = retry_after_seconds(resp.headers)
    if wait is None:
        wait = _PROJECTION_PENDING_DEFAULT_WAIT_SECONDS
    return min(wait, _PROJECTION_PENDING_MAX_WAIT_SECONDS)


def outcome_unknown(resp: httpx.Response) -> bool:
    """Whether the API could not learn if the change it passed on was made."""
    if resp.status_code != 500:
        return False
    from .auth.control import response_error_code

    return response_error_code(resp) == OUTCOME_UNKNOWN


class ApiClient:
    """Thin wrapper around the versioned Ravenstash API."""

    def __init__(
        self,
        api_url: str,
        token: str,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        profile: str | None = None,
        allow_refresh: bool = True,
        refresh_before_request: bool = False,
        workload: bool = False,
    ) -> None:
        self._base = api_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._profile = profile
        self._allow_refresh = allow_refresh
        self._refresh_before_request = refresh_before_request
        # A workload session is never refreshed; it is exchanged again shortly
        # before it expires, and again if the API reports it expired or stale.
        self._workload = workload

    @classmethod
    def from_profile(cls, profile: str | None = None) -> ApiClient:
        cfg = cfg_mod.load()
        profile_name = profile or cfg_mod.current_profile_name(cfg)
        p: ProfileConfig = cfg.active_profile(profile_name)
        from . import output

        ignored = cfg_mod.ignored_endpoint_overrides(profile_name, cfg)
        if ignored:
            verb = "is" if len(ignored) == 1 else "are"
            output.warn(
                f"{' and '.join(ignored)} {verb} ignored because profile '{profile_name}' is "
                "already saved; environment endpoint overrides only seed a new profile."
            )
        source = auth_mod.credential_source()
        if source == "oidc":
            # Exchanged lazily, once per process, with this profile's API origin.
            session = auth_mod.workload_session(profile_name)
            if session.api_origin != cfg_mod.api_origin(p.api_url):
                output.fatal("The CI workload session was issued for another Ravenstash API.")
            return cls(
                api_url=p.api_url,
                token=session.session,
                profile=profile_name,
                allow_refresh=False,
                workload=True,
            )
        if source == "session" and (origin_error := auth_mod.credential_origin_error(profile_name)):
            output.fatal(origin_error)
        refresh_before_request = auth_mod.credential_needs_refresh(profile_name)
        token = (
            auth_mod.get_token(profile_name, refresh=False)
            if refresh_before_request
            else auth_mod.get_token(profile_name)
        )
        if not token and refresh_before_request:
            token = auth_mod.get_token(profile_name)
            refresh_before_request = False
        if not token:
            output.fatal(
                f"No token for profile '{profile_name}'. Run: rvs auth login --profile {profile_name}",
                fields={
                    "code": NOT_SIGNED_IN,
                    "hint": f"Run `rvs auth login --profile {profile_name}`.",
                },
            )
        return cls(
            api_url=p.api_url,
            token=token,  # type: ignore[arg-type]
            profile=profile_name,
            allow_refresh=source == "session",
            refresh_before_request=refresh_before_request,
        )

    @property
    def api_url(self) -> str:
        """The API this client talks to."""
        return self._base

    # ── internal ──────────────────────────────────────────────────────────────

    def _headers(
        self, request_id: str | None = None, extra: Sequence[tuple[str, str]] = ()
    ) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": rvs_user_agent(),
        }
        if request_id is not None:
            headers[REQUEST_ID_HEADER] = request_id
        for name, value in extra:
            for existing in [key for key in headers if key.casefold() == name.casefold()]:
                del headers[existing]
            headers[name] = value
        if self._workload:
            # A workload session is replaced shortly before it expires; for
            # Kubernetes that reads the rotated token file again.
            self._token = auth_mod.current_session(self._profile, self._token)
        # Last, so that no extra header replaces the credential.
        headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _url(self, path: str) -> str:
        return api_url(self._base, path)

    def _raise(self, resp: httpx.Response, *, sent_request_id: str | None = None) -> None:
        """Raise :class:`ApiError` for an error response.

        The request ID is the one the body or the ``X-Request-Id`` header names,
        else *sent_request_id*, the ID rvs sent.
        """
        if resp.is_success:
            return
        request_id: str | None = None
        try:
            payload = resp.json()
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(payload, dict) and isinstance(payload.get("request_id"), str):
                request_id = payload["request_id"]
            if isinstance(error, dict):
                detail = {"code": error.get("code"), "message": error.get("message")}
                if isinstance(error.get("details"), dict):
                    detail.update(error["details"])
            else:
                detail = payload.get("detail", resp.text)
        except Exception:
            detail = resp.text or resp.reason_phrase
        if request_id is None:
            echoed = resp.headers.get(REQUEST_ID_HEADER)
            request_id = echoed if isinstance(echoed, str) and echoed else sent_request_id
        raise ApiError(
            resp.status_code,
            detail,
            retry_after=retry_after_seconds(resp.headers),
            request_id=request_id,
            unreadable=not isinstance(detail, dict),
        )

    def _validate_contract(self, resp: httpx.Response) -> None:
        try:
            validate_api_version(resp)
        except ApiVersionMismatchError as exc:
            raise ApiError(502, str(exc)) from exc

    def _refresh(self, http_client: httpx.Client, response: httpx.Response | None = None) -> bool:
        if self._workload:
            return self._reexchange(response)
        if not self._profile or not self._allow_refresh:
            return False
        token = auth_mod.refresh_expiring_credential(
            self._profile,
            stale_access_token=self._token,
            http_client=http_client,
        )
        if not token:
            return False
        self._token = token
        return True

    def _reexchange(self, response: httpx.Response | None) -> bool:
        """Exchange again after the API reported the workload session expired or stale.

        ``CredentialStale`` means the API checked the session before the latest
        change to the workload's account, organization, or role reached it; a
        new exchange carries the current access. The callers allow one
        re-exchange per logical request.
        """
        from .auth.control import CREDENTIAL_STALE, WORKLOAD_SESSION_EXPIRED, response_error_code

        if response is None or response_error_code(response) not in {
            WORKLOAD_SESSION_EXPIRED,
            CREDENTIAL_STALE,
        }:
            return False
        self._token = auth_mod.reexchange(self._profile, self._token).session
        return True

    def _request(
        self,
        method: str,
        path: str,
        *,
        retry: bool = True,
        repeat: bool = True,
        idempotent: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        if is_secrets_path(path):
            return self._secrets_request(
                method.upper(),
                path,
                # One ID for this logical request, reused by every retry and resend.
                request_id=new_request_id(),
                retry=retry,
                repeatable=repeat and (method.upper() == "GET" or idempotent),
                **kwargs,
            )
        resp = self._send(method, path, retry=retry, repeat=repeat, idempotent=idempotent, **kwargs)
        check_route_lifecycle(resp)
        self._raise(resp)
        self._validate_contract(resp)
        return resp

    def _request_timeout(self, path: str) -> float | httpx.Timeout:
        if not is_code_path(path):
            return self._timeout
        import httpx2 as httpx

        return httpx.Timeout(self._timeout, read=max(self._timeout, CODE_READ_TIMEOUT_SECONDS))

    def _send(
        self,
        method: str,
        path: str,
        *,
        retry: bool = True,
        repeat: bool = True,
        idempotent: bool = False,
        headers: Sequence[tuple[str, str]] = (),
        **kwargs: Any,
    ) -> httpx.Response:
        """Send one logical request and return the response, whatever its status.

        A read, or a write that is safe to repeat (*idempotent*), is retried on
        connection errors and rate limits. With an idempotency key in its body,
        a write is also resent when the API answers that its outcome is unknown:
        the same body then replays the first answer. A 401 refreshes the session once; a workload session
        is exchanged again at most once per logical request. Any request is
        resent once while the account is still being set up
        (:func:`projection_pending_wait`), unless *repeat* is false. *headers*
        are added to (or replace) rvs's own, except the credential.
        """
        import httpx2 as httpx

        # One ID for this logical request, reused by every retry and resend.
        request_id = new_request_id()
        # ``repeat=False`` sends a read once: no transport retry and no back-off wait.
        idempotent_read = (method.upper() == "GET" or idempotent) and repeat
        transport_attempts = 3 if idempotent_read else 1
        kwargs.setdefault("timeout", self._request_timeout(path))
        hx = http_client()
        reexchanged = False

        def refresh(response: httpx.Response) -> bool:
            nonlocal reexchanged
            if not retry or (self._workload and reexchanged):
                return False
            if not self._refresh(hx, response):
                return False
            reexchanged = self._workload
            return True

        def send() -> httpx.Response:
            for attempt in range(transport_attempts):
                try:
                    return hx.request(
                        method,
                        self._url(path),
                        headers=self._headers(request_id, headers),
                        **kwargs,
                    )
                except httpx.TransportError:
                    if attempt + 1 == transport_attempts:
                        raise
                    time.sleep((0.25, 1.0)[attempt])
            raise RuntimeError("HTTP transport attempt limit exceeded")

        if self._refresh_before_request:
            if not self._refresh(hx):
                raise ApiError(401, "Could not refresh the expired CLI session")
            self._refresh_before_request = False
        resp = send()
        if resp.status_code == 401 and refresh(resp):
            resp = send()
        if idempotent_read:
            body = kwargs.get("json")
            has_key = isinstance(body, dict) and bool(body.get("idempotency_key"))
            resp = retry_rate_limited(resp, send, refresh, has_key=has_key)
        if repeat and (wait := projection_pending_wait(resp)) is not None:
            time.sleep(wait)
            resp = send()
            if resp.status_code == 401 and refresh(resp):
                resp = send()
        return resp

    def _secrets_request(
        self,
        method: str,
        path: str,
        *,
        request_id: str,
        retry: bool,
        repeatable: bool,
        json: Any = None,
        params: dict | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """Send one logical Secrets request under the Secrets client retry contract.

        A *repeatable* request (a read, or a write that carries an idempotency
        key) is resent on 429, 502, 503, 504, a 500 ``OutcomeUnknown``, and
        connection errors, at most three times within fifteen seconds, honouring a ``Retry-After`` of up to
        ten seconds. Any request is resent once after a 503 whose reason is
        ``platform_projection_pending``, which the API answers before writing
        anything, and once after a session refresh or a CI workload re-exchange.
        A 409 is final. Every attempt carries the same
        request ID and the same body bytes, so an idempotency key is reused too.
        """
        import httpx2 as httpx

        content: bytes | None = None
        if json is not None:
            content = encode_json_body(json)
            if len(content) > MAX_REQUEST_BODY_BYTES:
                raise RequestTooLargeError(len(content))
        started = time.monotonic()
        retries = 0
        refreshed = False
        projection_retried = False

        def within_budget(delay: float) -> bool:
            elapsed = time.monotonic() - started
            return elapsed + delay <= SECRETS_RETRY_BUDGET_SECONDS

        def backoff() -> float:
            base = _SECRETS_BACKOFF_SECONDS[min(retries, len(_SECRETS_BACKOFF_SECONDS) - 1)]
            return base + random.uniform(0, _SECRETS_JITTER_SECONDS)

        request_timeout = timeout or SECRETS_REQUEST_TIMEOUT_SECONDS
        hx = http_client()
        if self._refresh_before_request:
            if not self._refresh(hx):
                raise ApiError(401, "Could not refresh the expired CLI session")
            self._refresh_before_request = False
        while True:
            headers = self._headers(request_id)
            if content is not None:
                headers["Content-Type"] = "application/json"
            try:
                resp = hx.request(
                    method,
                    self._url(path),
                    headers=headers,
                    content=content,
                    params=params,
                    timeout=request_timeout,
                )
            except httpx.TransportError:
                delay = backoff()
                if not repeatable or retries >= SECRETS_MAX_RETRIES or not within_budget(delay):
                    raise
                time.sleep(delay)
                retries += 1
                continue
            if resp.status_code == 401 and retry and not refreshed:
                refreshed = True
                if self._refresh(hx, resp):
                    continue
            if (
                repeatable
                and (resp.status_code in SECRETS_RETRY_STATUSES or outcome_unknown(resp))
                and retries < SECRETS_MAX_RETRIES
            ):
                delay = retry_after_seconds(resp.headers)
                if delay is None:
                    delay = backoff()
                if delay <= SECRETS_MAX_RETRY_AFTER_SECONDS and within_budget(delay):
                    time.sleep(delay)
                    retries += 1
                    continue
            if not projection_retried and (
                (wait := projection_pending_wait(resp, legacy_conflict=False)) is not None
            ):
                projection_retried = True
                time.sleep(wait)
                continue
            break
        check_route_lifecycle(resp)
        self._raise(resp, sent_request_id=request_id)
        self._validate_contract(resp)
        return resp

    # ── request methods ───────────────────────────────────────────────────────

    def get(self, path: str, params: dict | None = None) -> httpx.Response:
        return self._request("GET", path, params=params)

    def get_once(self, path: str, params: dict | None = None, *, timeout: float) -> httpx.Response:
        """Send one read with a short timeout and no retry, wait, or session refresh.

        For optional information, such as a hint after a failed command, that must
        never hold up the command. An expired session is not refreshed: a refresh
        rotates the stored credential and must not be cut short.
        """
        if self._refresh_before_request:
            raise ApiError(401, "The CLI session must be refreshed first")
        return self._request("GET", path, params=params, retry=False, repeat=False, timeout=timeout)

    def poll(self, path: str, *, timeout: float) -> httpx.Response:
        """Send one read for a caller that polls on its own schedule.

        An expired session is refreshed, but nothing else is retried or waited
        for: a connection error, a rate limit, or a server error is raised at once.
        """
        return self._request("GET", path, repeat=False, timeout=timeout)

    def put(
        self, path: str, json: Any = None, params: dict | None = None, *, idempotent: bool = False
    ) -> httpx.Response:
        """Send a PUT; ``idempotent=True`` marks a body with an idempotency key (see :meth:`post`)."""
        return self._request("PUT", path, json=json, params=params, idempotent=idempotent)

    def post(
        self, path: str, json: Any = None, *, idempotent: bool = False, **kwargs: Any
    ) -> httpx.Response:
        """Send a POST; ``idempotent=True`` marks a lookup or a write with an idempotency key.

        On Secrets routes such a POST follows the Secrets client retry contract;
        elsewhere it is retried as a read is. Other POSTs are never resent on a
        status or a connection error, except once while the account is still
        being set up, which the API answers before it writes anything.
        """
        return self._request("POST", path, json=json, idempotent=idempotent, **kwargs)

    def issue_native(self, path: str, payload: dict) -> httpx.Response:
        """Bounded retries only for temporary issuance, never arbitrary mutations."""
        import httpx2 as httpx

        if not is_mint_token_path(path):
            raise ValueError(
                "Native issuance requires a repository, private mirror, or Git mint-token path"
            )
        deadline = time.monotonic() + 30
        for attempt in range(3):
            retry_after = None
            try:
                return self.post(
                    path,
                    json=payload,
                    retry=False,
                    timeout=min(5.0, max(0.01, (deadline - time.monotonic()) / 4)),
                )
            except ApiError as exc:
                if exc.status_code not in {429, 502, 503, 504} or attempt == 2:
                    raise
                failure: Exception = exc
                retry_after = exc.retry_after
            except httpx.TransportError as exc:
                if attempt == 2:
                    raise
                failure = exc
            delay = (0.25, 1.0)[attempt] + random.uniform(0, 0.1)
            if retry_after is not None:
                delay = max(delay, retry_after)
            if time.monotonic() + delay >= deadline:
                raise failure
            time.sleep(delay)
        raise RuntimeError("Native issuance retry limit exceeded")

    def patch(
        self,
        path: str,
        json: Any = None,
        params: dict | None = None,
        *,
        idempotent: bool = False,
    ) -> httpx.Response:
        """Send a PATCH; ``idempotent=True`` marks a body with an idempotency key (see :meth:`post`)."""
        return self._request("PATCH", path, json=json, params=params, idempotent=idempotent)

    def delete(
        self,
        path: str,
        params: dict | None = None,
        json: Any = None,
        *,
        timeout: float | None = None,
        idempotent: bool = False,
    ) -> httpx.Response:
        """Send a DELETE; ``idempotent=True`` marks one that is safe to repeat (see :meth:`post`)."""
        extra: dict[str, Any] = {"idempotent": idempotent}
        if timeout is not None:
            extra["timeout"] = timeout
        if json is None:
            return self._request("DELETE", path, params=params, **extra)
        return self._request("DELETE", path, params=params, json=json, **extra)

    def raw(
        self,
        method: str,
        path: str,
        *,
        params: Sequence[tuple[str, str]] = (),
        content: bytes | None = None,
        headers: Sequence[tuple[str, str]] = (),
    ) -> httpx.Response:
        """Send a request as the caller wrote it and return the response, whatever its status.

        For `rvs code api`. Reads are retried and the session is refreshed as for
        every other call; the caller handles the status (see :meth:`raise_for_error`).
        The credential header is always rvs's own. Secrets routes are refused:
        they keep their own client contract.
        """
        if is_secrets_path(path):
            raise ValueError("Secrets routes are not sent as raw requests")
        if any(name.strip().casefold() == "authorization" for name, _ in headers):
            raise ValueError("The Authorization header is rvs's own")
        return self._send(
            method.upper(), path, params=list(params), content=content, headers=headers
        )

    def raise_for_error(self, resp: httpx.Response) -> None:
        """Raise :class:`ApiError` for an error response of :meth:`raw`, as other calls do."""
        self._raise(resp)
