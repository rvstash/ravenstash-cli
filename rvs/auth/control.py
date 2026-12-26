"""The control credential: what rvs sends to the Ravenstash API, and where it comes from.

Package tools never see the control credential; each wrapped run gets a
short-lived ``rvs_slt`` registry token instead. The control credential has three
sources:

- ``token``: an account token in ``RVS_TOKEN``;
- ``oidc``: workload federation. The CI provider's OIDC identity token, or a
  Kubernetes pod's projected service-account token read from a file (the
  *assertion*), is exchanged for a short-lived workload session (``rvs_wis``)
  that lives only in this process's memory;
- ``session``: the profile's stored device-login session.

Choosing the source reads only the environment, and a conflicting environment
stops the first command that needs a credential. A CI federation exchange is
made lazily, once per process and API origin, on the first call that needs a
credential, and again shortly before the session expires; a Kubernetes token
file is read again for every exchange, because the kubelet rotates it. Neither
the assertion nor the session is ever written anywhere: not to the profile, a
credential store, a file, or the environment of a child process.
"""

import base64
import binascii
import json
import os
import random
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import quote, urlsplit

import httpx2 as httpx

from ..api import (
    ApiVersionMismatchError,
    api_url,
    platform_path,
    retry_after_seconds,
    validate_api_version,
)
from ..safe_text import plain


Source = Literal["token", "oidc", "session"]
TOKEN: Source = "token"
OIDC: Source = "oidc"
SESSION: Source = "session"

ENV_TOKEN = "RVS_TOKEN"
ENV_AUTH = "RVS_AUTH"
ENV_WORKLOAD = "RVS_WORKLOAD"
ENV_OIDC_TOKEN = "RVS_OIDC_TOKEN"
ENV_OIDC_AUDIENCE = "RVS_OIDC_AUDIENCE"
GITHUB_REQUEST_URL = "ACTIONS_ID_TOKEN_REQUEST_URL"
GITHUB_REQUEST_TOKEN = "ACTIONS_ID_TOKEN_REQUEST_TOKEN"
GITHUB_SERVER_URL = "GITHUB_SERVER_URL"
ENV_KUBERNETES_TOKEN_FILE = "RVS_KUBERNETES_TOKEN_FILE"
# `RVS_AUTH=kubernetes`: workload federation with the pod's service-account token.
AUTH_KUBERNETES = "kubernetes"
# Where a projected service-account token volume for Ravenstash is mounted.
DEFAULT_KUBERNETES_TOKEN_FILE = "/var/run/secrets/ravenstash/token"
# Kubernetes sets it in every container; it only chooses which fix a message names.
KUBERNETES_SERVICE_HOST = "KUBERNETES_SERVICE_HOST"

# The variable, and its value (None: any), by which each CI service marks its
# jobs. They only choose which fix a message names, never where a token comes from.
_CI_MARKERS: tuple[tuple[str, str | None, str], ...] = (
    ("GITHUB_ACTIONS", "true", "github"),
    ("GITLAB_CI", "true", "gitlab"),
    ("TF_BUILD", None, "azure"),
    ("BUILDKITE", "true", "buildkite"),
    ("CIRCLECI", "true", "circleci"),
    ("BITBUCKET_BUILD_NUMBER", None, "bitbucket"),
)
# The one audience Azure DevOps gives its pipeline tokens.
AZURE_PIPELINES_AUDIENCE = "api://AzureADTokenExchange"

# Variables that can authenticate to Ravenstash, directly, by minting an
# assertion, or by naming where one is read. Wrapped package tools, install
# scripts, and test runners never get them.
CHILD_EXCLUDED_VARIABLES = (
    ENV_TOKEN,
    ENV_OIDC_TOKEN,
    GITHUB_REQUEST_TOKEN,
    GITHUB_REQUEST_URL,
    ENV_KUBERNETES_TOKEN_FILE,
)
# Set for every program rvs starts, so an rvs run by a wrapped tool (an npm
# script calling `rvs pip install`) can say why it has no credential.
ENV_WRAPPED = "RVS_WRAPPED_TOOL"
_WRAPPED_HINT = (
    "This rvs runs inside a tool that rvs started, and rvs never passes the job's "
    "credentials to the tools it runs. Run this rvs command as its own CI step."
)
# How messages name the assertion.
_CI_TOKEN = "this job's OIDC token"
_KUBERNETES_TOKEN = "this pod's service-account token"
_KUBERNETES_WRAPPED_HINT = (
    "This rvs runs inside a tool that rvs started, and rvs never signs in for the tools it "
    "runs, so it does not read the pod's service-account token here. Run this rvs command "
    "directly in the container."
)


def running_under_rvs() -> bool:
    """Return whether this process was started by a tool that rvs wrapped."""
    return os.environ.get(ENV_WRAPPED) == "1"


# How the assertion was obtained (`rvs auth ci check --json`'s `assertion_source`).
ASSERTION_FROM_ENV = "RVS_OIDC_TOKEN"
ASSERTION_FROM_GITHUB = "github_actions"
ASSERTION_FROM_KUBERNETES = "kubernetes"

# sysexits: the job's configuration must change (EX_CONFIG), or the failure is
# temporary and the job can be retried (EX_TEMPFAIL). 69 stays the store-state code.
FEDERATION_CONFIG_EXIT_CODE = 78
FEDERATION_TEMPORARY_EXIT_CODE = 75

WORKLOAD_SESSION_EXPIRED = "WorkloadSessionExpired"
# The API checked the credential before the latest change to its account,
# organization, or role reached it. A workload session is exchanged again.
CREDENTIAL_STALE = "CredentialStale"

_WORKLOAD_REF = re.compile(r"wk_[23456789abcdefghijkmnpqrstuvwxyz]{8}")
_SESSION_FORMAT = re.compile(r"rvs_wis[A-Za-z0-9_-]{43}")
_GITHUB_TIMEOUT_SECONDS = 10.0
_GITHUB_BACKOFF_SECONDS = (0.5, 1.0)
_GITHUB_REFUSAL_LENGTH = 200
_EXCHANGE_TIMEOUT_SECONDS = 15.0
_EXCHANGE_ATTEMPTS = 3
_EXCHANGE_BACKOFF_SECONDS = (0.5, 2.0)
_RETRYABLE_EXCHANGE_STATUSES = frozenset({429, 502, 503, 504})
# A session this close to its end is exchanged again before use.
_EXPIRY_SKEW = timedelta(seconds=30)
# The exchange accepts an assertion of at most 16 KiB.
_KUBERNETES_TOKEN_MAX_BYTES = 16_384
_COMPACT_JWS = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
# The issuer of the secret-based service-account tokens that never expire.
LEGACY_SERVICE_ACCOUNT_ISSUER = "kubernetes/serviceaccount"
# Claims are shown in messages for orientation only; long values are cut.
_CLAIM_TEXT_LIMIT = 200
# Ravenstash API error codes of the workload exchange.
ASSERTION_INVALID = "WorkloadAssertionInvalid"
TRUST_DENIED = "WorkloadTrustDenied"
WORKLOAD_UNAVAILABLE = "WorkloadUnavailable"
WORKLOAD_NOT_FOUND = "WorkloadNotFound"
ISSUER_UNAVAILABLE = "WorkloadIssuerUnavailable"
EXCHANGE_DISABLED = "WorkloadExchangeDisabled"
RATE_LIMITED = "RateLimited"
VALIDATION_FAILED = "ValidationFailed"
# rvs's own code: the token was not sent because its audience is not this API's.
AUDIENCE_MISMATCH = "OidcAudienceMismatch"
_TEMPORARY_CODES = frozenset({ISSUER_UNAVAILABLE, EXCHANGE_DISABLED, RATE_LIMITED})
_REFUSAL_CODES = frozenset(
    {VALIDATION_FAILED, ASSERTION_INVALID, TRUST_DENIED, WORKLOAD_UNAVAILABLE, WORKLOAD_NOT_FOUND}
)


class FederationError(Exception):
    """CI federation cannot provide a credential; the command stops.

    Deliberately not a ``RuntimeError`` or ``ValueError``: command handlers that
    catch those must let it reach the entry point, which prints the message and
    exits with :attr:`exit_code`. Messages never contain the assertion or session.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str,
        exit_code: int = FEDERATION_CONFIG_EXIT_CODE,
        http_status: int | None = None,
        details: dict[str, object] | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.http_status = http_status
        self.details = {key: value for key, value in (details or {}).items() if value is not None}
        self.request_id = request_id

    @property
    def retryable(self) -> bool:
        return self.exit_code == FEDERATION_TEMPORARY_EXIT_CODE

    def error_fields(self) -> dict[str, object]:
        """Fields of a ``--json`` error, in the shape API errors use."""
        fields: dict[str, object] = {"code": self.code}
        if self.http_status is not None:
            fields["http_status"] = self.http_status
        if self.details:
            fields["details"] = dict(self.details)
        if self.request_id:
            fields["request_id"] = self.request_id
        fields["retryable"] = self.retryable
        return fields


def _config_error(message: str) -> FederationError:
    return FederationError(message, code="FederationConfigInvalid")


# ── source selection ──────────────────────────────────────────────────────────


def credential_source() -> Source:
    """Return the control credential's source, or stop on a conflicting environment.

    ``RVS_AUTH`` pins the source; without it, ``RVS_TOKEN`` selects a token and
    ``RVS_WORKLOAD`` selects workload federation. A stored session is used only
    when none of the three is set. ``RVS_AUTH=kubernetes`` is workload
    federation with the pod's service-account token. An empty ``RVS_TOKEN``
    counts as unset only with ``RVS_AUTH=oidc`` or ``kubernetes``; otherwise it is
    a token that fails validation.
    """
    pinned = os.environ.get(ENV_AUTH, "").strip().lower()
    token_set = ENV_TOKEN in os.environ
    token = os.environ.get(ENV_TOKEN, "")
    workload = os.environ.get(ENV_WORKLOAD, "").strip()
    if not pinned:
        if token_set and workload and not token.strip():
            raise _config_error(
                "RVS_TOKEN is set but empty, and RVS_WORKLOAD is set. An undefined CI secret "
                "expands to an empty value: remove RVS_TOKEN from this job to sign in with CI "
                "federation, or set RVS_AUTH=oidc."
            )
        if token_set and workload:
            raise _config_error(
                "Both RVS_TOKEN and RVS_WORKLOAD are set; remove one. RVS_WORKLOAD signs in "
                "with CI federation, RVS_TOKEN with an access token."
            )
        if token_set:
            return TOKEN
        if workload:
            _require_workload_ref(workload)
            return OIDC
        return SESSION
    if pinned == TOKEN:
        if not token and running_under_rvs():
            raise _config_error(
                f"RVS_TOKEN is not available here (RVS_AUTH=token). {_WRAPPED_HINT}"
            )
        if not token:
            raise _config_error(
                "This job is configured for token authentication (RVS_AUTH=token), but "
                "RVS_TOKEN is empty. Pass the access token from a CI secret."
            )
        if workload:
            raise _config_error(
                "This job is configured for token authentication (RVS_AUTH=token), but "
                "RVS_WORKLOAD is also set; remove RVS_WORKLOAD."
            )
        return TOKEN
    if pinned == OIDC:
        if token:
            raise _config_error(
                "This job is configured for OIDC (RVS_AUTH=oidc); remove RVS_TOKEN."
            )
        if not workload:
            raise _config_error(
                "RVS_WORKLOAD is required: this job is configured for OIDC (RVS_AUTH=oidc). "
                "Set it to the workload reference (wk_...) shown in the Ravenstash web app."
            )
        _require_workload_ref(workload)
        return OIDC
    if pinned == AUTH_KUBERNETES:
        if token:
            raise _config_error(
                "This pod is configured for Kubernetes sign-in (RVS_AUTH=kubernetes); remove "
                "RVS_TOKEN."
            )
        if not workload:
            raise _config_error(
                "RVS_WORKLOAD is required: this pod is configured for Kubernetes sign-in "
                "(RVS_AUTH=kubernetes). Set it to the workload reference (wk_...) shown in the "
                "Ravenstash web app."
            )
        _require_workload_ref(workload)
        return OIDC
    raise _config_error(
        "RVS_AUTH must be `token`, `oidc`, or `kubernetes`; unset it to choose automatically."
    )


def _require_workload_ref(value: str) -> str:
    if not _WORKLOAD_REF.fullmatch(value):
        raise _config_error(
            "RVS_WORKLOAD must be a workload reference such as wk_23456789, as shown in the "
            "Ravenstash web app."
        )
    return value


def workload_ref() -> str:
    """Return the validated ``RVS_WORKLOAD`` reference."""
    return _require_workload_ref(os.environ.get(ENV_WORKLOAD, "").strip())


def is_automation() -> bool:
    """Return whether rvs acts as automation (a token or a CI workload), not a person."""
    return credential_source() != SESSION


def identity_key() -> str | None:
    """Return what distinguishes one control credential's identity within a process."""
    source = credential_source()
    if source == TOKEN:
        return os.environ.get(ENV_TOKEN)
    if source == OIDC:
        return f"workload:{workload_ref()}"
    return None


def automation_label() -> str:
    """Name the automation credential in messages: the variable that selects it."""
    if credential_source() == OIDC:
        return f"workload {workload_ref()} (RVS_WORKLOAD)"
    return ENV_TOKEN


# ── the assertion ─────────────────────────────────────────────────────────────


def audience(api_base_url: str) -> str:
    """Return the audience requested for the assertion: the API origin by default."""
    override = os.environ.get(ENV_OIDC_AUDIENCE, "").strip()
    if override:
        return override
    from .. import config as cfg_mod

    return cfg_mod.api_origin(api_base_url)


def assertion_source() -> str | None:
    """Return how an assertion would be obtained, without any network call.

    ``RVS_AUTH=kubernetes`` reads only the Kubernetes token file. Otherwise a CI
    provider's token comes first, then the token file when
    ``RVS_KUBERNETES_TOKEN_FILE`` names one or the default file can be read.
    """
    if kubernetes_pinned():
        return ASSERTION_FROM_KUBERNETES
    if os.environ.get(ENV_OIDC_TOKEN, "").strip():
        return ASSERTION_FROM_ENV
    if os.environ.get(GITHUB_REQUEST_URL) and os.environ.get(GITHUB_REQUEST_TOKEN):
        return ASSERTION_FROM_GITHUB
    if os.environ.get(ENV_KUBERNETES_TOKEN_FILE, "").strip() or _readable_file(
        DEFAULT_KUBERNETES_TOKEN_FILE
    ):
        return ASSERTION_FROM_KUBERNETES
    return None


def kubernetes_pinned() -> bool:
    """Return whether ``RVS_AUTH=kubernetes`` pins the Kubernetes token file."""
    return os.environ.get(ENV_AUTH, "").strip().lower() == AUTH_KUBERNETES


def kubernetes_token_file() -> str:
    """Return the path of the projected service-account token rvs reads."""
    return os.environ.get(ENV_KUBERNETES_TOKEN_FILE, "").strip() or DEFAULT_KUBERNETES_TOKEN_FILE


def _readable_file(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.R_OK)


def _ci_service() -> str | None:
    """Return the CI service whose job this looks like, for messages only."""
    for name, expected, service in _CI_MARKERS:
        value = os.environ.get(name, "")
        if value and expected in (None, value):
            return service
    return None


def _missing_token_fix(service: str | None, requested_audience: str) -> str:
    """Say how a job of *service* gets its OIDC token into ``RVS_OIDC_TOKEN``."""
    if service == "github":
        return (
            "Add `permissions: id-token: write` to this job (pull requests from forks never "
            "get one)."
        )
    if service == "gitlab":
        return (
            "Add an `id_tokens:` block named RVS_OIDC_TOKEN with "
            f"`aud: {requested_audience}` to this job."
        )
    if service == "azure":
        return (
            "Request the pipeline's OIDC token from SYSTEM_OIDCREQUESTURI in the step that runs "
            "rvs (map SYSTEM_ACCESSTOKEN to $(System.AccessToken) in its `env:`), and set "
            f"RVS_OIDC_TOKEN to it and RVS_OIDC_AUDIENCE to {AZURE_PIPELINES_AUDIENCE}."
        )
    if service == "buildkite":
        return (
            "Set RVS_OIDC_TOKEN to the output of `buildkite-agent oidc request-token "
            f"--audience {requested_audience}` in the step that runs rvs."
        )
    if service == "circleci":
        claims = json.dumps({"aud": requested_audience})
        return (
            "Set RVS_OIDC_TOKEN to the output of "
            f"`circleci run oidc get --claims '{claims}'` in the step that runs rvs."
        )
    if service == "bitbucket":
        return (
            f"Add an `oidc:` block with `audiences: [{requested_audience}]` to this step, and "
            "set RVS_OIDC_TOKEN to $BITBUCKET_STEP_OIDC_TOKEN."
        )
    return "Set RVS_OIDC_TOKEN to the OIDC token your CI provider issued for this job."


def _audience_fix() -> str:
    """Say where the audience of a CI job's token is chosen."""
    return (
        "Use the audience shown on the trust: set RVS_OIDC_AUDIENCE for GitHub Actions and "
        "Azure DevOps, the `aud:` of the GitLab `id_tokens:` block, or the audience the job "
        "requests its token for"
    )


def missing_assertion_error(requested_audience: str) -> FederationError:
    """Explain how this CI environment or pod can provide a token."""
    service = _ci_service()
    if os.environ.get(KUBERNETES_SERVICE_HOST) and service is None:
        if running_under_rvs():
            return FederationError(_KUBERNETES_WRAPPED_HINT, code="KubernetesTokenMissing")
        return kubernetes_token_missing_error(requested_audience)
    prefix = (
        "CI federation (RVS_WORKLOAD) needs this job's OIDC identity token, and there is none. "
    )
    fix = _WRAPPED_HINT if running_under_rvs() else _missing_token_fix(service, requested_audience)
    return FederationError(prefix + fix, code="OidcTokenMissing")


def kubernetes_token_missing_error(requested_audience: str) -> FederationError:
    """Explain that the pod has no service-account token where rvs reads it."""
    path = plain(kubernetes_token_file())
    return FederationError(
        "Kubernetes sign-in (RVS_WORKLOAD) needs this pod's service-account token, and there "
        f"is none at {path}. Mount a projected service-account token volume there with "
        f"`audience: {requested_audience}`, or set RVS_KUBERNETES_TOKEN_FILE to where the "
        "token is mounted.",
        code="KubernetesTokenMissing",
        details={"token_file": path},
    )


def read_kubernetes_token(requested_audience: str) -> str:
    """Read the pod's projected service-account token from its file, every time.

    The kubelet replaces the file before the token expires, so each exchange
    reads it again; nothing keeps the token. Errors name the file, never its
    content. A legacy secret-based token, which never expires, is refused here
    before it is sent anywhere.
    """
    path = kubernetes_token_file()
    shown = plain(path)
    if running_under_rvs():
        raise FederationError(_KUBERNETES_WRAPPED_HINT, code="KubernetesTokenMissing")
    try:
        with open(path, "rb") as handle:
            data = handle.read(_KUBERNETES_TOKEN_MAX_BYTES + 1)
    except FileNotFoundError:
        raise kubernetes_token_missing_error(requested_audience) from None
    except OSError as exc:
        problem = "it is a directory" if isinstance(exc, IsADirectoryError) else None
        if problem is None and isinstance(exc, PermissionError):
            problem = "permission denied"
        problem = problem or plain(exc.strerror or type(exc).__name__)
        raise FederationError(
            f"rvs cannot read this pod's service-account token at {shown} ({problem}). "
            "Give the container's user read access to the projected volume (its `defaultMode`, "
            "or the pod's `fsGroup`), or set RVS_KUBERNETES_TOKEN_FILE to the token file.",
            code="KubernetesTokenUnreadable",
            details={"token_file": shown},
        ) from None
    token = data.decode("ascii", errors="replace").strip()
    shaped = len(data) <= _KUBERNETES_TOKEN_MAX_BYTES and _COMPACT_JWS.fullmatch(token)
    claims = unverified_claims(token) if shaped else {}
    if not claims:
        problem = "is empty" if not token else "is not a service-account token"
        raise FederationError(
            f"The file at {shown} {problem}. Mount a projected service-account token there, or "
            "set RVS_KUBERNETES_TOKEN_FILE to the token file.",
            code="KubernetesTokenInvalid",
            details={"token_file": shown},
        )
    if claims.get("iss") == LEGACY_SERVICE_ACCOUNT_ISSUER or "exp" not in claims:
        raise FederationError(
            f"The token at {shown} never expires, as a legacy secret-based service-account "
            "token does, so rvs did not send it. Ravenstash accepts only projected "
            f"service-account tokens: mount a projected volume with `audience: "
            f"{requested_audience}` and `expirationSeconds: 3600`.",
            code="KubernetesTokenLegacy",
            details={"token_file": shown},
        )
    return token


def _assertion(requested_audience: str) -> tuple[str, str]:
    """Return a fresh assertion and how it was obtained."""
    source = assertion_source()
    if source == ASSERTION_FROM_KUBERNETES:
        return read_kubernetes_token(requested_audience), source
    if source == ASSERTION_FROM_ENV:
        return os.environ[ENV_OIDC_TOKEN].strip(), source
    if source == ASSERTION_FROM_GITHUB:
        return _github_assertion(requested_audience), source
    raise missing_assertion_error(requested_audience)


def github_job_service() -> str:
    """Name the service that runs this job, for messages.

    Ravenstash CI gives a job the same variables as GitHub Actions; there the
    server is a Git host of Ravenstash.
    """
    from ..code.hostconfig import base_url_origin, known_git_host_origins

    server = base_url_origin(os.environ.get(GITHUB_SERVER_URL, ""))
    return "Ravenstash CI" if server in known_git_host_origins() else "GitHub Actions"


def _github_assertion(requested_audience: str) -> str:
    """Request this job's OIDC token for *requested_audience* from GitHub Actions or Ravenstash CI.

    Retries twice on a server error or a connection failure. A refusal mostly
    means that the job has no ``id-token: write`` permission.
    """
    from ..client import rvs_user_agent

    service = github_job_service()
    base = os.environ[GITHUB_REQUEST_URL]
    parsed = urlsplit(base)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise FederationError(
            f"{GITHUB_REQUEST_URL} is not an https URL, so rvs does not send this job's "
            f"token request to it. It is set by {service}; do not override it.",
            code="OidcTokenRequestFailed",
        )
    separator = "&" if "?" in base else "?"
    url = f"{base}{separator}audience={quote(requested_audience, safe='')}"
    headers = {
        "Authorization": f"bearer {os.environ[GITHUB_REQUEST_TOKEN]}",
        "Accept": "application/json",
        "User-Agent": rvs_user_agent(),
    }
    problem = "no response"
    with httpx.Client(timeout=_GITHUB_TIMEOUT_SECONDS) as client:
        for attempt in range(len(_GITHUB_BACKOFF_SECONDS) + 1):
            try:
                response = client.get(url, headers=headers)
            except httpx.TimeoutException:
                problem = "timed out"
            except httpx.TransportError:
                problem = "connection failed"
            else:
                if response.status_code >= 500:
                    problem = f"HTTP {response.status_code}"
                elif not response.is_success:
                    reason = _github_refusal(response)
                    message = (
                        f"{service} refused this job's OIDC token request "
                        f"(HTTP {response.status_code}{f': {reason}' if reason else ''})."
                    )
                    if response.status_code != 429:
                        message += (
                            " Check that the job has `permissions: id-token: write`; pull "
                            "requests from forks never get one."
                        )
                    raise FederationError(
                        message,
                        code="OidcTokenRequestFailed",
                        http_status=response.status_code,
                    )
                else:
                    value = _github_token_value(response)
                    if value is None:
                        raise FederationError(
                            f"{service} returned an unreadable OIDC token response; retry the job.",
                            code="OidcTokenRequestFailed",
                            exit_code=FEDERATION_TEMPORARY_EXIT_CODE,
                        )
                    return value
            if attempt < len(_GITHUB_BACKOFF_SECONDS):
                time.sleep(_GITHUB_BACKOFF_SECONDS[attempt])
    raise FederationError(
        f"Could not get this job's OIDC token from {service} ({problem}); retry the job.",
        code="OidcTokenRequestFailed",
        exit_code=FEDERATION_TEMPORARY_EXIT_CODE,
    )


def _github_refusal(response: httpx.Response) -> str:
    """The service's own words about a refusal, on one line and shortened; empty without any."""
    try:
        payload = response.json()
    except ValueError:
        return ""
    message = payload.get("message") if isinstance(payload, dict) else None
    line = plain(" ".join(message.split())).removesuffix(".") if isinstance(message, str) else ""
    return line if len(line) <= _GITHUB_REFUSAL_LENGTH else line[: _GITHUB_REFUSAL_LENGTH - 1] + "…"


def _github_token_value(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    value = payload.get("value") if isinstance(payload, dict) else None
    return value if isinstance(value, str) and value else None


def unverified_claims(assertion: str) -> dict[str, object]:
    """Decode an assertion's payload for messages only; it is never trusted.

    Ravenstash verifies the signature. rvs reads claims such as ``aud`` only to
    explain a refusal.
    """
    try:
        payload = assertion.split(".")[1]
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        claims = json.loads(decoded)
    except IndexError, ValueError, binascii.Error, UnicodeDecodeError:
        return {}
    return claims if isinstance(claims, dict) else {}


def _token_audiences(assertion: str) -> list[str]:
    """Return the audiences an assertion names (unverified), or none it can read."""
    value = unverified_claims(assertion).get("aud")
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return []


def _claimed_audience(assertion: str) -> str | None:
    return ", ".join(_token_audiences(assertion)) or None


def _claim_text(value: object) -> str | None:
    """A claim as message text: printable and bounded, or ``None`` when not a string."""
    if not isinstance(value, str) or not value:
        return None
    return plain(value)[:_CLAIM_TEXT_LIMIT]


def _key_id(assertion: str) -> str | None:
    """The unverified ``kid`` of an assertion's header, for messages only."""
    try:
        header = assertion.split(".")[0]
        decoded = json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4)))
    except ValueError, binascii.Error, UnicodeDecodeError:
        return None
    return _claim_text(decoded.get("kid")) if isinstance(decoded, dict) else None


def _service_account(claims: dict[str, object]) -> tuple[str | None, str | None]:
    """The unverified Kubernetes namespace and service account a token names."""
    info = claims.get("kubernetes.io")
    info = info if isinstance(info, dict) else {}
    account = info.get("serviceaccount")
    account = account if isinstance(account, dict) else {}
    return _claim_text(info.get("namespace")), _claim_text(account.get("name"))


def audience_mismatch_error(
    requested_audience: str,
    received: str | None,
    *,
    code: str,
    said: str = "",
    http_status: int | None = None,
    request_id: str | None = None,
    kubernetes: bool = False,
) -> FederationError:
    """Explain an OIDC token whose audience is not the one this API expects."""
    received = plain(received or "unknown")
    refused_by = "rvs did not send" if code == AUDIENCE_MISMATCH else "Ravenstash refused"
    token = _KUBERNETES_TOKEN if kubernetes else _CI_TOKEN
    fix = (
        f"Set the `audience` of the projected token volume to {requested_audience}"
        if kubernetes
        else _audience_fix()
    )
    message = (
        f"{refused_by} {token}: its audience does not match the workload's trust "
        f"(audience_mismatch). The token's audience is {received}; rvs expects "
        f"{requested_audience}. {fix}, and check that RVS_API_URL or the profile names the "
        "Ravenstash API that holds the workload."
    ) + said
    return FederationError(
        message,
        code=code,
        http_status=http_status,
        details={
            "reason": "audience_mismatch",
            "expected_audience": requested_audience,
            "received_audience": received,
        },
        request_id=request_id,
    )


# ── the exchange ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WorkloadSession:
    """A workload session held in memory for one API origin; never persisted."""

    session: str = field(repr=False)
    api_origin: str
    audience: str
    assertion_source: str
    expires_at: datetime
    authorization_expires_at: datetime
    # ``{ref, handle, type}``, the shape of an API account summary.
    account: dict[str, str]
    workload: dict[str, str]
    trust: dict[str, str]
    registry_endpoints: object = field(default=None, repr=False, compare=False)
    # When the session ends by this machine's clock: the receive time plus the
    # granted lifetime, so a runner clock that is off cannot force re-exchanges.
    local_expires_at: datetime | None = field(default=None, repr=False, compare=False)

    def expires_soon(self) -> bool:
        deadline = self.local_expires_at or self.expires_at
        return deadline - _EXPIRY_SKEW <= datetime.now(UTC)

    def summary(self) -> dict[str, object]:
        """Return the exchange result without the session (`rvs auth ci check --json`)."""
        return {
            "account": {
                "ref": self.account["ref"],
                "kind": self.account["type"],
                "handle": self.account["handle"],
            },
            "workload": dict(self.workload),
            "trust": dict(self.trust),
            "expires_at": self.expires_at.isoformat(),
            "authorization_expires_at": self.authorization_expires_at.isoformat(),
            "audience": self.audience,
            "assertion_source": self.assertion_source,
            "api_url": self.api_origin,
        }


_sessions: dict[tuple[str, str], WorkloadSession] = {}


def reset_process_state() -> None:
    """Forget the sessions of this process (tests run many commands in one process)."""
    _sessions.clear()


def workload_session(profile: str | None = None, *, fresh: bool = False) -> WorkloadSession:
    """Return the workload session for *profile*'s API, exchanging when needed.

    The session is bound to the API origin that issued it: a profile with
    another API URL gets its own exchange and never receives this session.
    """
    from .. import config as cfg_mod

    cfg = cfg_mod.load()
    name = profile or cfg_mod.current_profile_name(cfg)
    base_url = cfg.active_profile(name).api_url
    key = (cfg_mod.api_origin(base_url), workload_ref())
    current = _sessions.get(key)
    if current is None or fresh or current.expires_soon():
        current = exchange(base_url)
        _sessions[key] = current
        _use_registry_endpoints(name, current)
    return current


def current_session(profile: str | None, session: str) -> str:
    """Return the session to send now: *session*, or its replacement when it ends soon.

    A command that keeps one API client for a long time, such as a watch, gets a
    new session shortly before the old one expires, so no request is refused
    first. For Kubernetes the exchange reads the rotated token file again. A
    session this process no longer holds is left as it is: when the API reports
    it expired or stale, the client exchanges again (:func:`reexchange`).
    """
    held = next((item for item in _sessions.values() if item.session == session), None)
    if held is None or not held.expires_soon():
        return session
    return workload_session(profile).session


def reexchange(profile: str | None, stale_session: str) -> WorkloadSession:
    """Replace a session the API reported expired or stale, unless another call already did."""
    from .. import config as cfg_mod

    cfg = cfg_mod.load()
    name = profile or cfg_mod.current_profile_name(cfg)
    key = (cfg_mod.api_origin(cfg.active_profile(name).api_url), workload_ref())
    current = _sessions.get(key)
    if current is not None and current.session != stale_session:
        return current
    return workload_session(name, fresh=True)


def _use_registry_endpoints(profile: str, session: WorkloadSession) -> None:
    """Use the exchange's native registry endpoints for this process only."""
    from .. import config as cfg_mod

    if session.registry_endpoints is None:
        return
    try:
        endpoints = cfg_mod.parse_native_registries(
            session.registry_endpoints,
            profile_name=profile,
            repository_domain=cfg_mod.load().active_profile(profile).repository_domain,
        )
    except ValueError, TypeError, AttributeError:
        # Advisory, like registry discovery: the profile's endpoints still apply.
        return
    cfg_mod.use_runtime_native_registries(profile, endpoints)


def exchange(api_base_url: str) -> WorkloadSession:
    """Exchange a fresh assertion for a workload session at *api_base_url*.

    Rate limits and temporary outages are retried while their ``Retry-After``
    fits the 30-second wait budget; connection failures are retried twice.
    """
    from .. import config as cfg_mod
    from ..client import MAX_RETRY_AFTER_SECONDS, check_route_lifecycle, rvs_user_agent

    workload = workload_ref()
    origin = cfg_mod.api_origin(api_base_url)
    requested_audience = audience(api_base_url)
    assertion, source = _assertion(requested_audience)
    kubernetes = source == ASSERTION_FROM_KUBERNETES
    kind = "workload" if kubernetes else "CI"
    retry = "retry later" if kubernetes else "retry the job"
    # The token goes only to an API it was issued for: a token for another
    # audience (another service, or another API than a saved profile names) is
    # refused here instead of being sent.
    token_audiences = _token_audiences(assertion)
    if requested_audience not in token_audiences:
        raise audience_mismatch_error(
            requested_audience,
            ", ".join(token_audiences) or None,
            code=AUDIENCE_MISMATCH,
            kubernetes=kubernetes,
        )
    url = api_url(api_base_url, platform_path("auth/workload/exchange"))
    headers = {"Accept": "application/json", "User-Agent": rvs_user_agent()}
    body = {"workload": workload, "assertion": assertion}
    waited = 0.0
    response: httpx.Response | None = None
    with httpx.Client(timeout=_EXCHANGE_TIMEOUT_SECONDS) as client:
        for attempt in range(_EXCHANGE_ATTEMPTS):
            last = attempt + 1 == _EXCHANGE_ATTEMPTS
            try:
                response = client.post(url, json=body, headers=headers)
            except httpx.TransportError as exc:
                if last:
                    raise FederationError(
                        f"Could not reach the Ravenstash API at {origin} for the {kind} "
                        f"exchange ({type(exc).__name__}); {retry}.",
                        code="WorkloadExchangeUnreachable",
                        exit_code=FEDERATION_TEMPORARY_EXIT_CODE,
                    ) from None
                time.sleep(_EXCHANGE_BACKOFF_SECONDS[attempt])
                continue
            check_route_lifecycle(response)
            if response.status_code not in _RETRYABLE_EXCHANGE_STATUSES or last:
                break
            delay = retry_after_seconds(response.headers)
            if delay is None:
                delay = _EXCHANGE_BACKOFF_SECONDS[attempt] + random.uniform(0, 0.1)
            if waited + delay > MAX_RETRY_AFTER_SECONDS:
                break
            time.sleep(delay)
            waited += delay
    if response is None:  # pragma: no cover - the loop always sends or raises
        raise FederationError(
            f"The {kind} exchange was not sent.", code="WorkloadExchangeUnreachable"
        )
    received_at = datetime.now(UTC)
    if not response.is_success:
        raise exchange_error(
            response,
            workload=workload,
            origin=origin,
            requested_audience=requested_audience,
            claimed_audience=_claimed_audience(assertion),
            kubernetes=kubernetes,
            assertion=assertion if kubernetes else None,
        )
    try:
        validate_api_version(response)
        return _parse_session(
            response.json(),
            origin=origin,
            requested_audience=requested_audience,
            source=source,
            workload=workload,
            received_at=received_at,
        )
    except ApiVersionMismatchError, ValueError, KeyError, TypeError:
        raise FederationError(
            f"The Ravenstash API at {origin} returned an invalid {kind} exchange response.",
            code="WorkloadExchangeInvalidResponse",
            exit_code=FEDERATION_TEMPORARY_EXIT_CODE,
            http_status=response.status_code,
        ) from None


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("timestamp must be a string")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("timestamp must carry a time zone")
    return moment.astimezone(UTC)


def _text_fields(value: object, *keys: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise TypeError("expected an object")
    result = {key: value[key] for key in keys}
    if not all(isinstance(item, str) and item for item in result.values()):
        raise ValueError("expected non-empty strings")
    return result


def _parse_session(
    payload: object,
    *,
    origin: str,
    requested_audience: str,
    source: str,
    workload: str,
    received_at: datetime,
) -> WorkloadSession:
    if not isinstance(payload, dict):
        raise TypeError("expected an object")
    session = payload["session"]
    if not isinstance(session, str) or not _SESSION_FORMAT.fullmatch(session):
        raise ValueError("invalid workload session")
    raw_account = payload["account"]
    if not isinstance(raw_account, dict):
        raise TypeError("expected an account")
    # The public API names the account kind `type`, like every account summary.
    account = _text_fields(
        {**raw_account, "type": raw_account.get("type") or raw_account.get("kind")},
        "ref",
        "handle",
        "type",
    )
    workload_fields = _text_fields(payload["workload"], "ref", "name", "scenario")
    if workload_fields["ref"] != workload:
        raise ValueError("the exchange answered for another workload")
    lifetime = payload.get("expires_in")
    local_expires_at = (
        received_at + timedelta(seconds=lifetime)
        if isinstance(lifetime, int) and not isinstance(lifetime, bool) and lifetime > 0
        else None
    )
    return WorkloadSession(
        session=session,
        api_origin=origin,
        audience=requested_audience,
        assertion_source=source,
        expires_at=_parse_time(payload["expires_at"]),
        authorization_expires_at=_parse_time(payload["authorization_expires_at"]),
        account=account,
        workload=workload_fields,
        trust=_text_fields(payload["trust"], "ref", "provider", "access_ceiling"),
        registry_endpoints=payload.get("registry_endpoints"),
        local_expires_at=local_expires_at,
    )


def _error_envelope(response: httpx.Response) -> tuple[str | None, str | None, dict, str | None]:
    """Return the code, message, details, and request ID of an API error response."""
    try:
        payload = response.json()
    except ValueError:
        return None, None, {}, None
    if not isinstance(payload, dict):
        return None, None, {}, None
    request_id = payload.get("request_id")
    request_id = request_id if isinstance(request_id, str) else None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None, None, {}, request_id
    code = error.get("code")
    message = error.get("message")
    details = error.get("details")
    return (
        code if isinstance(code, str) else None,
        message if isinstance(message, str) else None,
        details if isinstance(details, dict) else {},
        request_id,
    )


def _validation_messages(details: dict) -> list[str]:
    """The messages of a ``ValidationFailed`` error's ``details.errors``."""
    errors = details.get("errors")
    return [
        plain(item["message"])
        for item in (errors if isinstance(errors, list) else [])
        if isinstance(item, dict) and isinstance(item.get("message"), str) and item["message"]
    ]


def _details_retry_after(details: dict) -> float | None:
    """``details.retry_after`` of an exchange error, when the header is missing."""
    value = details.get("retry_after")
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return None
    return float(value)


def exchange_error(
    response: httpx.Response,
    *,
    workload: str,
    origin: str,
    requested_audience: str,
    claimed_audience: str | None,
    kubernetes: bool = False,
    assertion: str | None = None,
) -> FederationError:
    """Map a refused exchange to the message and exit code a CI log or pod log needs.

    For a Kubernetes token, *assertion* lets the message name the key ID,
    issuer, namespace, and service account the token claims (unverified); the
    token itself never appears.
    """
    code, server_message, details, request_id = _error_envelope(response)
    status = response.status_code
    reason = details.get("reason") if isinstance(details.get("reason"), str) else None
    denial_ref = details.get("denial_ref") if isinstance(details.get("denial_ref"), str) else None
    retry_after = retry_after_seconds(response.headers)
    if retry_after is None:
        retry_after = _details_retry_after(details)
    said = f" Ravenstash said: {plain(server_message)}" if server_message else ""
    fields: dict[str, object] = {"reason": reason, "denial_ref": denial_ref}
    claims = unverified_claims(assertion) if assertion else {}
    subject = "pod" if kubernetes else "job"
    kind = "workload" if kubernetes else "CI"
    if code == ASSERTION_INVALID:
        if reason == "audience_mismatch":
            received = plain(claimed_audience or "unknown")
            fields |= {"expected_audience": requested_audience, "received_audience": received}
            fix = (
                f"Set the `audience` of the projected token volume to {requested_audience}."
                if kubernetes
                else f"{_audience_fix()}."
            )
            message = (
                f"Ravenstash refused {_KUBERNETES_TOKEN if kubernetes else _CI_TOKEN}: its "
                "audience does not match the workload's trust (audience_mismatch). The token's "
                f"audience is {received}; rvs expects {requested_audience}. {fix}"
            )
        elif reason == "signing_key_unknown" and not kubernetes:
            key_id = _key_id(assertion) if assertion else None
            fields["key_id"] = key_id
            named = f" Its key ID is {key_id}." if key_id else ""
            message = (
                f"Ravenstash refused {_CI_TOKEN} (signing_key_unknown): its issuer signed it "
                "with a key that the issuer's registered key set does not contain, as after a "
                f"key rotation.{named} An administrator of the account can check the keys of "
                "the CI issuer, or of the Kubernetes cluster, in Ravenstash and replace them "
                "with the current key set."
            )
        elif reason == "signing_key_unknown":
            key_id = _key_id(assertion) if assertion else None
            fields["key_id"] = key_id
            named = f" Its key ID is {key_id}." if key_id else ""
            message = (
                "Ravenstash refused this workload's token (signing_key_unknown): the "
                "Kubernetes cluster signed it with a key that the cluster's registered key "
                f"set does not contain, as after a key rotation.{named} An administrator of "
                "the account can check the cluster's keys in Ravenstash and replace them with "
                "the cluster's current key set (`kubectl get --raw /openid/v1/jwks`)."
            )
        elif reason in {"expired", "not_yet_valid", "lifetime"} and kubernetes:
            message = _kubernetes_time_refusal(reason)
        elif reason in {"expired", "not_yet_valid", "lifetime"}:
            message = (
                f"Ravenstash refused this job's OIDC token ({reason}): it is outside its "
                "validity period or lives too long. Use a token issued for this run."
            )
        elif kubernetes:
            message = _kubernetes_refusal(reason, workload=workload, claims=claims)
        else:
            message = (
                f"Ravenstash refused this job's OIDC token ({reason or 'invalid'}). "
                "It must come from the CI provider the workload's trust names."
            )
        message += said
    elif code == TRUST_DENIED and kubernetes:
        reference = denial_ref or "unavailable"
        namespace, account = _service_account(claims)
        fields |= {"kubernetes_namespace": namespace, "service_account": account}
        named = (
            f" {account} in Kubernetes namespace {namespace}"
            if namespace is not None and account is not None
            else ""
        )
        message = (
            f"No trust rule of workload {workload} matches this pod's service account{named} "
            f"(denial {reference}). A Kubernetes trust names one cluster, namespace, and "
            "service account exactly, and keeps the service account's UID from its first "
            "sign-in: a service account deleted and created again under the same name no "
            "longer matches until an administrator updates the trust. An administrator of the "
            "account can see which condition did not match in the Ravenstash web app: open "
            "the workload's activity and search for the denial reference."
        )
    elif code == TRUST_DENIED:
        reference = denial_ref or "unavailable"
        message = (
            f"No trust rule of workload {workload} matches this job (denial {reference}). "
            "An administrator of the account can see which claims did not match in the "
            "Ravenstash web app: open the workload's activity and search for the denial "
            "reference."
        )
    elif code == WORKLOAD_NOT_FOUND:
        message = (
            f"Workload {workload} was not found at {origin}. Check RVS_WORKLOAD and that the "
            f"{subject} uses the Ravenstash API that holds the workload."
        )
    elif code == WORKLOAD_UNAVAILABLE and reason == "cluster_disabled":
        message = (
            f"Workload {workload} cannot sign in: the Kubernetes cluster its trust names is "
            "disabled. An administrator of the account can enable it again; sessions issued "
            "before it was disabled stay ended."
        )
    elif code == WORKLOAD_UNAVAILABLE and reason == "issuer_disabled":
        message = (
            f"Workload {workload} cannot sign in: the CI issuer its trust names is disabled. An "
            "administrator of the account can enable it again; sessions issued before it was "
            "disabled stay ended."
        )
    elif code == WORKLOAD_UNAVAILABLE:
        message = (
            f"Workload {workload} cannot sign in: it is disabled, revoked, or deleted, or its "
            "account is inactive."
        )
    elif code == ISSUER_UNAVAILABLE and kubernetes:
        message = (
            "Ravenstash cannot verify this pod's service-account token right now because the "
            "cluster's signing keys cannot be fetched from its issuer; retry later."
        )
    elif code == ISSUER_UNAVAILABLE:
        message = (
            "Ravenstash cannot verify this job's OIDC token right now because the CI "
            "provider's signing keys are unavailable; retry the job."
        )
    elif code == EXCHANGE_DISABLED:
        federation = "Workload sign-in" if kubernetes else "CI federation"
        message = f"{federation} is turned off at {origin}; retry later or use RVS_TOKEN."
    elif code == RATE_LIMITED or status == 429:
        code = code or RATE_LIMITED
        wait = f" Retry after {retry_after:g} seconds." if retry_after is not None else ""
        message = (
            f"Too many {kind} exchanges for workload {workload}, or too many refused ones from "
            f"this address.{wait}"
        )
    elif code == VALIDATION_FAILED:
        messages = _validation_messages(details)
        problems = "; ".join(messages)
        if messages:
            fields["errors"] = messages
        message = f"Ravenstash refused the {kind} exchange request.{said}"
        if problems:
            message += f" ({problems})"
    else:
        label = f" {code}" if code else ""
        message = f"The {kind} exchange failed: HTTP {status}{label}.{said}"
    if retry_after is not None:
        fields["retry_after"] = retry_after
    if code in _TEMPORARY_CODES or status >= 500:
        exit_code = FEDERATION_TEMPORARY_EXIT_CODE
    elif code in _REFUSAL_CODES:
        exit_code = FEDERATION_CONFIG_EXIT_CODE
    else:
        exit_code = 1
    return FederationError(
        message,
        code=code or "WorkloadExchangeFailed",
        exit_code=exit_code,
        http_status=status,
        details=fields,
        request_id=request_id,
    )


def _kubernetes_time_refusal(reason: str) -> str:
    """Explain a projected token refused for its times (`expired`, `not_yet_valid`, `lifetime`)."""
    if reason == "expired":
        return (
            "Ravenstash refused this pod's service-account token (expired). The kubelet "
            "replaces a projected token well before it expires, so this file is no longer "
            "refreshed: mount the projected volume as a directory, because a file mounted with "
            "`subPath` never receives the new token, and check that RVS_KUBERNETES_TOKEN_FILE "
            "names the mounted file. Also check the clocks of the cluster's nodes."
        )
    if reason == "not_yet_valid":
        return (
            "Ravenstash refused this pod's service-account token (not_yet_valid): it was issued "
            "for a time that has not come yet. Check the clocks of the cluster's nodes and "
            "control plane."
        )
    return (
        "Ravenstash refused this pod's service-account token (lifetime): it is valid for more "
        "than 24 hours. Set the projected volume's `expirationSeconds` to 3600 (at most 86400)."
    )


def _kubernetes_refusal(reason: str | None, *, workload: str, claims: dict[str, object]) -> str:
    """Explain the other refusals of a projected token, by `details.reason`."""
    if reason == "issuer_not_trusted":
        issuer = _claim_text(claims.get("iss"))
        named = f", {issuer}" if issuer else ""
        return (
            "Ravenstash refused this pod's service-account token (issuer_not_trusted): no "
            f"enabled trust of workload {workload} names a cluster with the token's "
            f"issuer{named}. Check RVS_WORKLOAD, and that the cluster is registered in "
            "Ravenstash with exactly this issuer (`kubectl get --raw "
            "/.well-known/openid-configuration` shows it) and that a Kubernetes trust of the "
            "workload names it."
        )
    if reason == "malformed":
        return (
            "Ravenstash refused this pod's service-account token (malformed): it does not name "
            "one service account consistently in `sub` and the `kubernetes.io` claims. Use a "
            "projected token of the pod's own service account."
        )
    if reason == "signature":
        return (
            "Ravenstash refused this pod's service-account token (signature): it does not "
            "verify with the keys registered for its cluster. An administrator of the account "
            "can compare them with the cluster's key set (`kubectl get --raw "
            "/openid/v1/jwks`)."
        )
    if reason == "algorithm":
        return (
            "Ravenstash refused this pod's service-account token (algorithm): Ravenstash "
            "accepts tokens signed with RS256 or ES256 only."
        )
    return f"Ravenstash refused this pod's service-account token ({reason or 'invalid'})."


def response_error_code(response: httpx.Response) -> str | None:
    """Return the error code of an API error response, if it has one."""
    return _error_envelope(response)[0]


def response_error_details(response: httpx.Response) -> dict:
    """Return the ``details`` of an API error response; empty when it has none."""
    return _error_envelope(response)[2]
