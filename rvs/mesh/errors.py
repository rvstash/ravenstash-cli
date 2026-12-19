"""Error codes of `rvs mesh` and the reading of Mesh's refusals.

`rvs mesh` shares the error envelope, exit statuses, and usage errors of
`rvs code` (:mod:`rvs.code.errors`): ``Error: <message>`` and a hint on stderr,
or with JSON output one ``{"level": "error", "message", "code", ...}`` object;
exit status 1 for failures and 2 for usage errors. Mesh's own codes pass
through unchanged. Three get more than the server's message:

- ``MeshBetaAccessRequired``: Mesh is not turned on for the account, as
  ``CodeBetaAccessRequired`` is for Git hosting, or its access was turned off;
- ``LimitExceeded``: names the limit and its maximum;
- ``ValidationError``: names the fields the server refused, and what to pass
  when the server needs an account or a Mesh DNS value or route is not valid;
- ``AddressInvalid``: what to pass when a new IPv4 pool leaves out a device.

Policy refusals (``PolicyVersionConflict``, ``PolicyInvalid``),
``DnsVersionConflict``, and ``TagNotOwned`` get a hint that says what to do. ``NameConflict`` and
``DnsLabelAlreadyChanged`` keep the server's message and get a hint for the
Mesh DNS label and record names, and ``RouteNotAllowed`` one for a route that
overlaps the network's own Mesh addresses.
"""

import functools
from typing import TYPE_CHECKING, Any

from ..client import ApiError
from ..code import errors as code_errors
from ..code.errors import CodeError, UsageError, report
from ..identity import COMMAND


if TYPE_CHECKING:
    from collections.abc import Callable


MESH_BETA_ACCESS_REQUIRED = "MeshBetaAccessRequired"
MESH_CLIENT_NOT_FOUND = "MeshClientNotFound"
AMBIGUOUS_NETWORK = "AmbiguousNetwork"
AMBIGUOUS_DEVICE = "AmbiguousDevice"
NOT_FOUND = code_errors.NOT_FOUND
LIMIT_EXCEEDED = "LimitExceeded"
VALIDATION_ERROR = "ValidationError"
ADDRESS_INVALID = "AddressInvalid"
# Central's reason when the account's Mesh access was turned off, not never granted.
BETA_ACCESS_REVOKED_REASON = "mesh_beta_access_revoked"
ACCESS_DENIED = "AccessDenied"
NAME_CONFLICT = "NameConflict"
DNS_LABEL_ALREADY_CHANGED = "DnsLabelAlreadyChanged"
ROUTE_NOT_ALLOWED = "RouteNotAllowed"

# Mesh's refusals whose fix the server's message does not name.
_CODE_HINTS = {
    "PolicyVersionConflict": (
        "Someone saved another policy version since; run the command again to compare with it."
    ),
    "PolicyInvalid": f"Run `{COMMAND} mesh policy test FILE` to see what is wrong.",
    "DnsVersionConflict": (
        "Someone changed the network's DNS settings meanwhile; check them with "
        f"`{COMMAND} mesh dns get`, then run the command again."
    ),
    "TagNotOwned": "The network's policy (tagOwners) names who may apply these tags.",
}

# Mesh's validation (and address) reasons that a command line can fix.
_REASON_HINTS = {
    "account_required": f"Pass --account, or choose one with `{COMMAND} account switch`.",
    "account_ref_conflict": "Pass --account only once.",
    "ipv4_pool": "Pass each --ipv4-pool as a CIDR range inside 100.64.0.0/10.",
    "pool_excludes_devices": "Keep every device's address inside the new --ipv4-pool.",
    "dns_override_without_resolvers": (
        "Pass --resolver with --override-local-dns, or --no-override-local-dns."
    ),
    "dns_duplicate_route": "Pass each --route domain once.",
    "dns_duplicate_record": "Pass each --record once.",
}
# Hints for the rule a refused Mesh DNS value or route broke (the ``type`` of the field).
_RULE_HINTS = {
    "dns_resolver": (
        "A resolver is an IP address, IP:PORT, [IPv6]:PORT, or an https:// URL whose host "
        "is an IP address; not a loopback, link-local, or Mesh address."
    ),
    "dns_domain": (
        "A domain takes letters, digits, hyphens, and dots; write an internationalized "
        "name in its xn-- form."
    ),
    "dns_reserved_domain": "Mesh answers the reverse zones of its own addresses; route another domain.",
    "dns_record_name": "A record name is one or more DNS labels inside the network's domain.",
    "dns_record_value": "Pass --record NAME=ADDRESS with an IPv4 or IPv6 address.",
    "dns_duplicate": "Pass each value once.",
    "dns_label": f"Pick a label from `{COMMAND} mesh dns labels`.",
    "route": (
        "A ROUTE is a CIDR prefix without host bits, such as 10.1.0.0/24; "
        "--exit-node stands for 0.0.0.0/0 and ::/0."
    ),
    "routes_empty": "Pass a ROUTE or --exit-node.",
}
_CONFLICT_HINTS = {
    "dns_label": f"Pick a label from `{COMMAND} mesh dns labels`.",
    "device_name": "A one-label --record name may not be a device's name; rename one of them.",
}


def _details(exc: ApiError) -> dict[str, Any] | None:
    details = exc.error_fields().get("details")
    return details if isinstance(details, dict) else None


def _message(exc: ApiError, fallback: str) -> str:
    return exc.server_message or fallback


def _problems(details: dict[str, Any] | None) -> list[str]:
    """``location: type`` for each refused field of a Mesh validation error."""
    errors = (details or {}).get("errors")
    if not isinstance(errors, list):
        return []
    problems = []
    for item in errors[:3]:
        if not isinstance(item, dict):
            continue
        location = [str(part) for part in item.get("loc") or [] if part != "body"]
        kind = item.get("type")
        if location and isinstance(kind, str):
            problems.append(f"{'.'.join(location)}: {kind}")
    return problems


def _rule_hint(details: dict[str, Any] | None) -> str | None:
    errors = (details or {}).get("errors")
    for item in errors if isinstance(errors, list) else []:
        kind = item.get("type") if isinstance(item, dict) else None
        if isinstance(kind, str) and kind in _RULE_HINTS:
            return _RULE_HINTS[kind]
    return None


def from_api_error(exc: ApiError, *, not_found_hint: str | None = None) -> CodeError:
    """Translate an API refusal into a :class:`CodeError` with Mesh's code and hint."""
    details = _details(exc)
    common: dict[str, Any] = {"http_status": exc.status_code, "details": details}
    reason = (details or {}).get("reason")
    if exc.code == MESH_BETA_ACCESS_REQUIRED:
        if reason == BETA_ACCESS_REVOKED_REASON:
            return CodeError(
                _message(exc, "Mesh access is turned off for this account."),
                code=MESH_BETA_ACCESS_REQUIRED,
                hint="Ask Ravenstash support to turn Mesh on again for this account.",
                **common,
            )
        return CodeError(
            _message(exc, "Mesh is not turned on for this account."),
            code=MESH_BETA_ACCESS_REQUIRED,
            hint="Mesh is in private beta; ask Ravenstash support to turn it on.",
            **common,
        )
    if exc.code == LIMIT_EXCEEDED:
        limit = (details or {}).get("limit")
        maximum = (details or {}).get("maximum")
        suffix = ""
        if isinstance(limit, str) and limit:
            words = limit.replace("_", " ")
            suffix = f" ({words}: at most {maximum})" if isinstance(maximum, int) else f" ({words})"
        message = _message(exc, "A Mesh limit was reached.").rstrip(".") + suffix + "."
        return CodeError(message, code=LIMIT_EXCEEDED, **common)
    if exc.code == VALIDATION_ERROR:
        message = _message(exc, "The request is not valid.")
        problems = _problems(details)
        if problems:
            message = f"{message.rstrip('.')} ({'; '.join(problems)})."
        hint = _REASON_HINTS.get(reason) if isinstance(reason, str) else None
        return CodeError(message, code=VALIDATION_ERROR, hint=hint or _rule_hint(details), **common)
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
    if exc.code == ROUTE_NOT_ALLOWED and reason == "mesh_addresses":
        return CodeError(
            _message(exc, "This route cannot be approved in this network."),
            code=ROUTE_NOT_ALLOWED,
            hint=(
                "A route may not overlap Mesh's own addresses: the network's IPv4 pool "
                f"(`{COMMAND} mesh network get`) and Mesh's reserved IPv4 and IPv6 ranges."
            ),
            **common,
        )
    if exc.code == ACCESS_DENIED and reason == "account_mismatch":
        return CodeError(
            _message(exc, "You do not have access to this resource."),
            code=ACCESS_DENIED,
            hint="The credential acts for another account; check --account or RVS_ACCOUNT_REF.",
            **common,
        )
    if exc.code in _CODE_HINTS:
        return CodeError(
            _message(exc, "Mesh refused the request."),
            code=exc.code,
            hint=_CODE_HINTS[exc.code],
            **common,
        )
    return code_errors.from_api_error(exc, not_found_hint=not_found_hint)


def translate(exc: BaseException) -> CodeError | None:
    """Return the :class:`CodeError` for an exception a command may raise, else ``None``."""
    if isinstance(exc, ApiError):
        return from_api_error(exc)
    return code_errors.translate(exc)


def mesh_command[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Run a command and report its failures through :func:`report`.

    Apply it under ``@app.command(...)``. ``typer.Exit``, ``SystemExit`` (the
    status of ``rvs-mesh``), and credential-store errors pass through unchanged.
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
    "LIMIT_EXCEEDED",
    "MESH_BETA_ACCESS_REQUIRED",
    "MESH_CLIENT_NOT_FOUND",
    "NAME_CONFLICT",
    "NOT_FOUND",
    "ROUTE_NOT_ALLOWED",
    "CodeError",
    "UsageError",
    "from_api_error",
    "mesh_command",
    "report",
    "translate",
]
