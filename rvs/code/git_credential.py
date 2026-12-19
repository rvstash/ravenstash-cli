"""The Git token for ``git-credential-rvs get``: the helper's slow path.

It signs in with rvs's usual credential precedence (``RVS_TOKEN``, CI
federation, then the profile's session, refreshed as other commands do) and
calls ``POST /v0/code/mint-token`` with git's ``host`` and ``path`` as git gave
them, and never an account: a Git URL names the same Git repository whatever
account rvs has selected, as over SSH. The answer goes to git's stdout only.

rvs's own messages never reach git's stdout: everything the shared code
prints is captured, and each failure becomes one stderr line.
"""

import contextlib
import io
import os
from datetime import datetime
from typing import IO, TYPE_CHECKING, Any

from ..identity import COMMAND
from .credential_helper import Request, fail, first


if TYPE_CHECKING:
    from .. import config as cfg_mod
    from ..client import ApiClient, ApiError


# git's limit for a challenge we forward; longer ones are not sent.
_MAX_CHALLENGE = 4096
NOT_FOUND = "Git repository not found or no access"
NO_PATH = (
    f"git did not send the Git repository's path; run `{COMMAND} auth setup-git` to configure "
    "the credential helper (it sets credential.useHttpPath)"
)
INVALID_ANSWER = "Ravenstash returned an unexpected answer to the Git token request"


class HelperError(Exception):
    """A failure reported to git as one line and ``quit=1``."""

    def __init__(self, line: str) -> None:
        super().__init__(line)
        self.line = line


def sign_in_line(profile: str, default_profile: str) -> str:
    suffix = "" if profile == default_profile else f" --profile {profile}"
    return f"sign in with `{COMMAND} auth login{suffix}`"


def signed_in_client(cfg: cfg_mod.RvsConfig, name: str) -> ApiClient:
    """Return an API client for *name*, as ``ApiClient.from_profile`` builds one, without printing."""
    from .. import auth as auth_mod
    from .. import config as cfg_mod
    from ..auth.control import ENV_TOKEN
    from ..auth.token_format import validate_public_token
    from ..client import ApiClient

    profile = cfg.active_profile(name)
    try:
        source = auth_mod.credential_source()
        if source == "oidc":
            session = auth_mod.workload_session(name)
            if session.api_origin != cfg_mod.api_origin(profile.api_url):
                raise HelperError("the CI workload session was issued for another Ravenstash API")
            return ApiClient(
                api_url=profile.api_url,
                token=session.session,
                profile=name,
                allow_refresh=False,
                workload=True,
            )
        if source == "token":
            try:
                token = validate_public_token(os.environ.get(ENV_TOKEN, ""))
            except ValueError:
                raise HelperError(
                    "RVS_TOKEN does not hold a current rvs_ust, rvs_uot, or rvs_oat token; "
                    "unset it to use your sign-in"
                ) from None
            return ApiClient(
                api_url=profile.api_url, token=token, profile=name, allow_refresh=False
            )
        if origin_error := auth_mod.credential_origin_error(name):
            raise HelperError(origin_error)
        refresh_first = auth_mod.credential_needs_refresh(name)
        token = auth_mod.get_token(name, refresh=not refresh_first)
        if not token and refresh_first:
            token = auth_mod.get_token(name)
            refresh_first = False
    except auth_mod.StoreStateError as exc:
        raise HelperError(f"{exc.detail}. {exc.fix}") from None
    except auth_mod.FederationError as exc:
        raise HelperError(str(exc)) from None
    if not token:
        raise HelperError(sign_in_line(name, cfg.default_profile))
    return ApiClient(
        api_url=profile.api_url,
        token=token,
        profile=name,
        allow_refresh=True,
        refresh_before_request=refresh_first,
    )


def _challenge(request: Request) -> str | None:
    for value in request.get("wwwauth[]", []):
        if value and len(value) <= _MAX_CHALLENGE:
            return value
    return None


def _api_failure(exc: ApiError, name: str, default_profile: str) -> str:
    from ..client import ApiRouteRetiredError
    from .error_details import (
        CODE_BETA_ACCESS_REQUIRED,
        REPOSITORY_TARGET_AMBIGUOUS,
        access_link,
        ambiguous_match_urls,
    )

    status = exc.status_code
    message = exc.server_message
    details = exc.error_fields().get("details")
    details = details if isinstance(details, dict) else None
    if isinstance(exc, ApiRouteRetiredError) or status == 410:
        return str(exc)
    if status == 401:
        return sign_in_line(name, default_profile)
    if exc.code == CODE_BETA_ACCESS_REQUIRED:
        line = message or "Ravenstash Code is in private beta, and this account has no access."
        link = access_link(details)
        return f"{line} Request access: {link}" if link and link not in line else line
    if exc.code == REPOSITORY_TARGET_AMBIGUOUS:
        line = message or "this path matches several Git repositories you can read"
        missing = [url for url in ambiguous_match_urls(details) if url not in line]
        return f"{line}; use one of: {', '.join(missing)}" if missing else line
    if status == 404:
        return NOT_FOUND
    if status == 429:
        retry = f" Try again in {exc.retry_after:g} seconds." if exc.retry_after else ""
        return f"{message or 'Too many Git token requests.'}{retry}"
    return message or str(exc)


def _expiry(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return int(moment.timestamp()) if moment.tzinfo is not None else None


def _protocol_value(value: object) -> str:
    """A value git can take on one ``key=value`` line."""
    if not isinstance(value, str) or not value or not value.isprintable():
        raise HelperError(INVALID_ANSWER)
    return value


def mint(request: Request, profile: str | None) -> dict[str, Any]:
    """Mint a Git token for git's request and return the lines to answer."""
    import httpx2 as httpx

    from .. import config as cfg_mod
    from ..api import code_mint_token_path
    from ..client import ApiError

    host = first(request, "host") or ""
    path = first(request, "path")
    if not path:
        raise HelperError(NO_PATH)
    try:
        cfg = cfg_mod.load()
    except cfg_mod.ConfigError as exc:
        raise HelperError(f"{exc}. {exc.hint}") from None
    name = profile or cfg_mod.current_profile_name(cfg)
    client = signed_in_client(cfg, name)
    payload: dict[str, str] = {"host": host, "path": path}
    if challenge := _challenge(request):
        payload["challenge"] = challenge
    try:
        body = client.issue_native(code_mint_token_path(), payload).json()
    except ApiError as exc:
        raise HelperError(_api_failure(exc, name, cfg.default_profile)) from None
    except httpx.TransportError as exc:
        api = cfg_mod.api_origin(cfg.active_profile(name).api_url)
        raise HelperError(f"could not reach {api}: {exc}") from None
    except ValueError:
        raise HelperError(INVALID_ANSWER) from None
    if not isinstance(body, dict):
        raise HelperError(INVALID_ANSWER)
    answer: dict[str, Any] = {
        "username": _protocol_value(body.get("username")),
        "password": _protocol_value(body.get("password")),
    }
    expiry = _expiry(body.get("expires_at"))
    if expiry is not None:
        answer["password_expiry_utc"] = expiry
    return answer


def _forwarded(text: str) -> list[str]:
    """rvs's own warnings, such as an API deprecation, as helper lines."""
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        for marker in ("Error:", "!", "->"):
            if stripped.startswith(marker):
                stripped = stripped[len(marker) :].strip()
                break
        if stripped:
            lines.append(stripped)
    return lines


def answer(request: Request, *, profile: str | None, stdout: IO[str], stderr: IO[str]) -> int:
    """Answer git's ``get``; return the exit status."""
    captured = io.StringIO()
    try:
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            credential = mint(request, profile)
    except HelperError as exc:
        return fail(exc.line, stdout, stderr)
    except SystemExit:
        # Shared code that reports a failure by printing and exiting.
        printed = _forwarded(captured.getvalue())
        return fail(" ".join(printed) or "could not get a Git token", stdout, stderr)
    except Exception as exc:
        return fail(f"could not get a Git token: {exc}", stdout, stderr)
    for line in _forwarded(captured.getvalue()):
        stderr.write(f"Ravenstash: {line}\n")
    stdout.write("".join(f"{key}={value}\n" for key, value in credential.items()))
    stdout.flush()
    return 0
