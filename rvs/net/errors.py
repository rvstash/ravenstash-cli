"""Error codes of `rvs net` and the reading of Private Networks' refusals.

`rvs net` shares the error envelope, exit statuses, and usage errors of
`rvs code` (:mod:`rvs.code.errors`): ``Error: <message>`` and a hint on stderr,
or with JSON output one ``{"level": "error", "message", "code", ...}`` object;
exit status 1 for failures and 2 for usage errors. Private Networks' own codes
pass through unchanged. Some get more than the server's message:

- ``PrivateNetworksBetaAccessRequired``: Private Networks is not turned on for
  the account, as ``CodeBetaAccessRequired`` is for Git hosting, its access was
  turned off, or the account cannot use Private Networks for another reason,
  such as a hold on the whole account, which the hint names;
- ``LimitReached``: names the limit and its number;
- ``ValidationFailed``: names the fields the server refused, and what to pass
  when the server needs an account or a DNS value or route is not valid;
- ``AddressInvalid``: what to pass when a new IPv4 pool leaves out a device.

``PolicyInvalid``, ``RevisionConflict`` (someone saved another policy version or
changed the DNS settings meanwhile), ``IdempotencyConflict``, ``TagNotOwned``,
and ``PersonRequired`` get a hint that says what to do, as do a write still
running (``ServiceBusy``) and an account still being set up for Private Networks. ``NameConflict`` and ``DnsLabelAlreadyChanged`` keep the
server's message and get a hint for the network's DNS label and record names,
and ``RouteNotAllowed`` one for a route that overlaps the network's own
addresses. ``PrivateNetworksUnavailable``, ``PlatformUnavailable``, and any other
502, 503, or 504 answer (after the client's own retries) say to try again later.

The API gives Private Networks' errors their public names: ``ValidationFailed`` with
``errors[].location``, ``Unauthorized`` for a rejected credential, and 503
``ServiceUnavailable`` with reason ``platform_projection_pending`` for an
account not set up yet. Codes and reasons are open sets: an unknown one keeps
the server's message.
"""

import functools
import re
from typing import TYPE_CHECKING, Any

from ..api import ApiVersionMismatchError
from ..client import ApiError
from ..code import errors as code_errors
from ..code.errors import CodeError, UsageError, report
from ..identity import COMMAND


if TYPE_CHECKING:
    from collections.abc import Callable


NET_BETA_ACCESS_REQUIRED = "PrivateNetworksBetaAccessRequired"
NET_CLIENT_NOT_FOUND = "NetClientNotFound"
NET_OPERATOR_REQUIRED = "NetOperatorRequired"
NET_SERVICE_UNAVAILABLE = "NetServiceUnavailable"
NET_SWITCH_FAILED = "NetSwitchFailed"
AMBIGUOUS_NETWORK = "AmbiguousNetwork"
AMBIGUOUS_DEVICE = "AmbiguousDevice"
NOT_FOUND = code_errors.NOT_FOUND
FEATURE_NOT_ENABLED = code_errors.FEATURE_NOT_ENABLED
HTTPS_CERTIFICATES_UNAVAILABLE = "HttpsCertificatesUnavailable"
LIMIT_REACHED = "LimitReached"
REVISION_CONFLICT = "RevisionConflict"
VALIDATION_FAILED = "ValidationFailed"
ADDRESS_INVALID = "AddressInvalid"
ADMIN_REQUIRED = "AdminRequired"
# The reasons of PrivateNetworksBetaAccessRequired: never turned on, or turned off.
# Any other reason (a hold on the whole account, no decision yet) is named in the hint.
BETA_ACCESS_REQUIRED_REASON = "net_beta_access_required"
BETA_ACCESS_REVOKED_REASON = "net_beta_access_revoked"
# A reason the hint may repeat: a server word such as ``billing_suspended``.
_REASON_RE = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
NAME_CONFLICT = "NameConflict"
SERVICE_BUSY = "ServiceBusy"
IDEMPOTENCY_IN_PROGRESS = "idempotency_in_progress"
SERVICE_UNAVAILABLE = "ServiceUnavailable"
PLATFORM_PROJECTION_PENDING_REASON = "platform_projection_pending"
DNS_LABEL_ALREADY_CHANGED = "DnsLabelAlreadyChanged"
ROUTE_NOT_ALLOWED = "RouteNotAllowed"
NET_UNAVAILABLE = "PrivateNetworksUnavailable"
PLATFORM_UNAVAILABLE = "PlatformUnavailable"
# An outage: one of these codes, or any 502, 503, or 504 whatever its code.
_UNAVAILABLE_CODES = frozenset({NET_UNAVAILABLE, PLATFORM_UNAVAILABLE})
_UNAVAILABLE_STATUSES = frozenset({502, 503, 504})
_UNAVAILABLE_HINT = "Try again in a few minutes."

# Private Networks' refusals whose fix the server's message does not name.
_CODE_HINTS = {
    "PolicyInvalid": f"Run `{COMMAND} net policy test FILE` to see what is wrong.",
    "IdempotencyConflict": "Run the command again; each run sends a new idempotency key.",
    "TagNotOwned": (
        "The network's policy (tagOwners) names who may apply these tags; a token that "
        "enrolls devices may apply the tags its access names and the tags those own."
    ),
    # Minting a key for `rvs net up`, and creating a key without tags, whose
    # devices belong to the person who created it.
    "PersonRequired": (
        "A device without a tag belongs to a person: that needs a person's sign-in "
        f"(`{COMMAND} auth login`) or personal access token. With an automation token or CI "
        "workload, pass --tag."
    ),
}
# RevisionConflict: a policy save names a ``version`` and gets ``current_version`` back;
# of the other changes, only `net dns set` names the revision it was made from.
_POLICY_CONFLICT_HINT = (
    "Someone saved another policy version since; run the command again to compare with it."
)
_DNS_CONFLICT_HINT = (
    "Someone changed the network's DNS settings meanwhile; check them with "
    f"`{COMMAND} net dns get`, then run the command again."
)
_PROJECTION_PENDING_HINT = (
    "The account is still being set up for Private Networks; try again in a minute."
)
_BUSY_HINT = (
    "An earlier attempt of this change is still running; check the result before running "
    "the command again."
)

_RESERVED_DOMAIN_HINT = (
    "The network answers its own domain and the reverse zones of its addresses itself; "
    "route another domain."
)
# Private Networks' validation (and address) reasons that a command line can fix.
_REASON_HINTS = {
    "key_reusable": "Leave out --reusable: the key of a CI job or pod works once.",
    "account_required": f"Pass --account, or choose one with `{COMMAND} account switch`.",
    "ipv4_pool": "Pass each --ipv4-pool as a CIDR range inside 100.64.0.0/10.",
    "pool_excludes_devices": "Keep every device's address inside the new --ipv4-pool.",
    "pool_overlaps_routes": (
        "The new --ipv4-pool overlaps an approved subnet route: revoke the route first "
        f"(`{COMMAND} net route revoke`), or pass other ranges."
    ),
    "dns_override_without_resolvers": (
        "Pass --resolver with --override-local-dns, or --no-override-local-dns."
    ),
    "dns_reserved_domain": _RESERVED_DOMAIN_HINT,
    "dns_duplicate_route": "Pass each --route domain once.",
    "dns_duplicate_record": "Pass each --record once.",
}
# Hints for the rule a refused DNS value or route broke (the ``type`` of the field).
_RULE_HINTS = {
    "dns_resolver": (
        "A resolver is an IP address, IP:PORT, [IPv6]:PORT, or an https:// URL whose host "
        "is an IP address; not a loopback, link-local, or Private Networks address."
    ),
    "dns_domain": (
        "A domain takes letters, digits, hyphens, and dots; write an internationalized "
        "name in its xn-- form."
    ),
    "dns_reserved_domain": _RESERVED_DOMAIN_HINT,
    "dns_record_name": "A record name is one or more DNS labels inside the network's domain.",
    "dns_record_value": "Pass --record NAME=ADDRESS with an IPv4 or IPv6 address, or a device's name.",
    "dns_record_device": f"Run `{COMMAND} net device list` to see the network's devices.",
    "dns_duplicate": "Pass each value once.",
    "dns_label": f"Pick a label from `{COMMAND} net dns labels`.",
    "route": (
        "A ROUTE is a CIDR prefix without host bits, such as 10.1.0.0/24; "
        "--exit-node stands for 0.0.0.0/0 and ::/0."
    ),
    "routes_empty": "Pass a ROUTE or --exit-node.",
}
_CONFLICT_HINTS = {
    "dns_label": f"Pick a label from `{COMMAND} net dns labels`.",
    "device_name": "A one-label --record name may not be a device's name; rename one of them.",
}


# The fields a command line fills, as a person names them, and the rule each follows.
_FIELD_RULES = {
    "name": (
        "network name",
        "A network name takes lowercase letters, digits, and single hyphens, starts with a "
        "letter, and has at most 40 characters.",
    ),
    "given_name": (
        "device name",
        "A device name takes lowercase letters, digits, and hyphens (not at either end), and "
        "has at most 63 characters.",
    ),
    "https_name": (
        "HTTPS name",
        "An HTTPS name takes lowercase letters, digits, and hyphens (not at either end), and "
        "has at most 63 characters.",
    ),
    "tags": (
        "tag",
        "A tag is `tag:` followed by lowercase letters, digits, and hyphens, such as "
        "tag:server; a key takes at most 16.",
    ),
    "description": ("description", "A description has 1 to 100 characters."),
    "expires_in_days": ("key lifetime", "A registration key is valid for 1 to 90 days."),
    "key_expiry_days": ("device key expiry", "Device keys expire after 1 to 365 days."),
    "ipv4_pool": ("IPv4 pool", "Pass each --ipv4-pool as a CIDR range inside 100.64.0.0/10."),
    "message": ("policy message", "A policy message has at most 500 characters."),
}


def _details(exc: ApiError) -> dict[str, Any] | None:
    details = exc.error_fields().get("details")
    return details if isinstance(details, dict) else None


def _message(exc: ApiError, fallback: str) -> str:
    return exc.server_message or fallback


def _problems(details: dict[str, Any] | None) -> list[str]:
    """``location: type`` for each refused field of a validation error."""
    errors = (details or {}).get("errors")
    if not isinstance(errors, list):
        return []
    problems = []
    for item in errors[:3]:
        if not isinstance(item, dict):
            continue
        where = item.get("location")
        parts = where if isinstance(where, list) else []
        location = [str(part) for part in parts if part != "body"]
        kind = item.get("type")
        if location and isinstance(kind, str):
            problems.append(f"{'.'.join(location)}: {kind}")
    return problems


def _refused_fields(details: dict[str, Any] | None) -> list[tuple[str, str]]:
    """The name and rule of each refused field; empty unless the CLI knows every one."""
    found: dict[str, tuple[str, str]] = {}
    errors = (details or {}).get("errors")
    for item in errors if isinstance(errors, list) else []:
        where = item.get("location") if isinstance(item, dict) else None
        field = next((part for part in reversed(where or []) if part in _FIELD_RULES), None)
        if field is None or item.get("type") in _RULE_HINTS:
            return []
        found[field] = _FIELD_RULES[field]
    return list(found.values())


def _rule_hint(details: dict[str, Any] | None) -> str | None:
    errors = (details or {}).get("errors")
    for item in errors if isinstance(errors, list) else []:
        kind = item.get("type") if isinstance(item, dict) else None
        if isinstance(kind, str) and kind in _RULE_HINTS:
            return _RULE_HINTS[kind]
    return None


def from_api_error(exc: ApiError, *, not_found_hint: str | None = None) -> CodeError:
    """Translate an API refusal into a :class:`CodeError` with Private Networks' code and hint."""
    details = _details(exc)
    common: dict[str, Any] = {"http_status": exc.status_code, "details": details}
    reason = (details or {}).get("reason")
    if exc.code == NET_BETA_ACCESS_REQUIRED:
        return _beta_access(exc, reason, common)
    if exc.code == LIMIT_REACHED:
        name = (details or {}).get("name")
        limit = (details or {}).get("limit")
        suffix = ""
        if isinstance(name, str) and name:
            words = name.replace("_", " ")
            suffix = f" ({words}: at most {limit})" if isinstance(limit, int) else f" ({words})"
        message = _message(exc, "A Private Networks limit was reached.").rstrip(".") + suffix + "."
        return CodeError(message, code=LIMIT_REACHED, **common)
    if exc.code == REVISION_CONFLICT:
        policy = "current_version" in (details or {})
        return CodeError(
            _message(exc, "This changed since it was read."),
            code=REVISION_CONFLICT,
            hint=_POLICY_CONFLICT_HINT if policy else _DNS_CONFLICT_HINT,
            **common,
        )
    if exc.code == VALIDATION_FAILED:
        fields = _refused_fields(details)
        if fields:
            names = " and ".join(f"the {name}" for name, _ in fields)
            message = (
                f"{names[0].upper()}{names[1:]} {'is' if len(fields) == 1 else 'are'} not valid."
            )
            hint = " ".join(rule for _, rule in fields)
            if isinstance(reason, str) and reason in _REASON_HINTS:
                hint = f"{hint} {_REASON_HINTS[reason]}"
            return CodeError(message, code=exc.code, hint=hint, **common)
        message = _message(exc, "The request is not valid.")
        problems = _problems(details)
        if problems:
            message = f"{message.rstrip('.')} ({'; '.join(problems)})."
        hint = _REASON_HINTS.get(reason) if isinstance(reason, str) else None
        return CodeError(message, code=exc.code, hint=hint or _rule_hint(details), **common)
    if exc.status_code == 503 and reason == PLATFORM_PROJECTION_PENDING_REASON:
        return CodeError(
            _message(exc, "The account is still being set up for Private Networks."),
            code=exc.code or SERVICE_UNAVAILABLE,
            hint=_PROJECTION_PENDING_HINT,
            **common,
        )
    if exc.code == SERVICE_BUSY and reason == IDEMPOTENCY_IN_PROGRESS:
        return CodeError(
            _message(exc, "An earlier attempt of this change is still running."),
            code=SERVICE_BUSY,
            hint=_BUSY_HINT,
            **common,
        )
    if exc.code == ADDRESS_INVALID and isinstance(reason, str) and reason in _REASON_HINTS:
        return CodeError(
            _message(exc, "The address is not available in this network."),
            code=ADDRESS_INVALID,
            hint=_REASON_HINTS[reason],
            **common,
        )
    if exc.code == NAME_CONFLICT and isinstance(reason, str) and reason in _CONFLICT_HINTS:
        return CodeError(
            _message(exc, "The name is already in use."),
            code=NAME_CONFLICT,
            hint=_CONFLICT_HINTS[reason],
            **common,
        )
    if exc.code == DNS_LABEL_ALREADY_CHANGED:
        return CodeError(
            _message(exc, "The network's DNS label was already changed once."),
            code=DNS_LABEL_ALREADY_CHANGED,
            hint="A network's DNS label changes only once.",
            **common,
        )
    if exc.code == ROUTE_NOT_ALLOWED and reason == "net_addresses":
        return CodeError(
            _message(exc, "This route cannot be approved in this network."),
            code=ROUTE_NOT_ALLOWED,
            hint=(
                "A route may not overlap the network's own addresses: its IPv4 pool "
                f"(`{COMMAND} net get`) and Private Networks' reserved IPv4 and IPv6 ranges."
            ),
            **common,
        )
    if _outage(exc):
        fallback = (
            "Private Networks is temporarily unavailable."
            if exc.code == NET_UNAVAILABLE
            else "Ravenstash is temporarily unavailable."
        )
        return CodeError(
            _message(exc, fallback),
            code=exc.code or f"HTTP{exc.status_code}",
            hint=_UNAVAILABLE_HINT,
            **common,
        )
    if exc.code in _CODE_HINTS:
        return CodeError(
            _message(exc, "Private Networks refused the request."),
            code=exc.code,
            hint=_CODE_HINTS[exc.code],
            **common,
        )
    return code_errors.from_api_error(exc, not_found_hint=not_found_hint)


def _beta_access(exc: ApiError, reason: Any, common: dict[str, Any]) -> CodeError:
    """``PrivateNetworksBetaAccessRequired``: never turned on, turned off, or another reason."""
    if reason == BETA_ACCESS_REVOKED_REASON:
        message = _message(exc, "Private Networks access is turned off for this account.")
        hint = "Ask Ravenstash support to turn Private Networks on again for this account."
    elif (
        isinstance(reason, str)
        and reason != BETA_ACCESS_REQUIRED_REASON
        and _REASON_RE.fullmatch(reason) is not None
    ):
        message = _message(exc, "This account cannot use Private Networks right now.")
        hint = (
            f"This account cannot use Private Networks right now ({reason}); "
            "ask Ravenstash support."
        )
    else:
        message = _message(exc, "Private Networks is not turned on for this account.")
        hint = "Private Networks is in private beta; ask Ravenstash support to turn it on."
    return CodeError(message, code=NET_BETA_ACCESS_REQUIRED, hint=hint, **common)


def _outage(exc: ApiError) -> bool:
    """Whether *exc* says that Private Networks or Ravenstash is down for now.

    A 502 that ``rvs`` makes itself for an answer of another API version is not.
    """
    if exc.code in _UNAVAILABLE_CODES:
        return True
    return exc.status_code in _UNAVAILABLE_STATUSES and not isinstance(
        exc.__cause__, ApiVersionMismatchError
    )


def translate(exc: BaseException) -> CodeError | None:
    """Return the :class:`CodeError` for an exception a command may raise, else ``None``."""
    if isinstance(exc, ApiError):
        return from_api_error(exc)
    return code_errors.translate(exc)


def net_command[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Run a command and report its failures through :func:`report`.

    Apply it under ``@app.command(...)``. ``typer.Exit``, ``SystemExit`` (the
    status of ``rvs-net``), and credential-store errors pass through unchanged.
    """

    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return function(*args, **kwargs)
        except Exception as exc:
            translated = translate(exc)
            if translated is None:
                raise
            report(translated)

    return wrapper


__all__ = [
    "ADDRESS_INVALID",
    "AMBIGUOUS_DEVICE",
    "AMBIGUOUS_NETWORK",
    "DNS_LABEL_ALREADY_CHANGED",
    "LIMIT_REACHED",
    "NAME_CONFLICT",
    "NET_BETA_ACCESS_REQUIRED",
    "NET_CLIENT_NOT_FOUND",
    "NET_OPERATOR_REQUIRED",
    "NET_SERVICE_UNAVAILABLE",
    "NET_SWITCH_FAILED",
    "NET_UNAVAILABLE",
    "NOT_FOUND",
    "PLATFORM_UNAVAILABLE",
    "REVISION_CONFLICT",
    "ROUTE_NOT_ALLOWED",
    "VALIDATION_FAILED",
    "CodeError",
    "UsageError",
    "from_api_error",
    "net_command",
    "report",
    "translate",
]
