"""Errors of `rvs secrets`: the codes rvs raises itself, and the copy for API refusals.

Every message names what to do next. No message ever contains a secret value,
a request body, or an excerpt of a file: server text is shown only through
``output``, which makes control characters visible-safe.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NoReturn

# The usage and confirmation codes are shared by every product group.
from ..groups import CONFIRMATION_REQUIRED as CONFIRMATION_REQUIRED
from ..groups import EXIT_USAGE
from ..groups import USAGE_INVALID as USAGE_INVALID
from ..identity import COMMAND


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from ..client import ApiError
    from ..permissions import PermissionPrompt, PermissionRequest


SUPPORT_EMAIL = "support@ravenstash.com"

# Codes rvs raises itself.
SELECTION_REQUIRED = "SelectionRequired"
SELECTION_INVALID = "SelectionInvalid"
PATH_INVALID = "PathInvalid"
LINK_INVALID = "LinkInvalid"
LINK_NOT_TRUSTED = "LinkNotTrusted"
TRUST_NOT_RECORDED = "TrustNotRecorded"
LINK_NOT_WRITTEN = "LinkNotWritten"
LINKED_ENVIRONMENT_PROTECTED = "LinkedEnvironmentProtected"
CANCELLED = "Cancelled"
NETWORK_ERROR = "NetworkError"
INVALID_RESPONSE = "InvalidResponse"
NOT_FOUND = "NotFound"
KEY_INVALID = "KeyInvalid"
PROTECTED_VARIABLE = "ProtectedVariable"
FORMAT_REFUSED = "FormatRefused"
OUTPUT_NOT_WRITTEN = "OutputNotWritten"
VALUE_ON_COMMAND_LINE = "ValueOnCommandLine"
INPUT_INVALID = "InputInvalid"
IMPORT_INVALID = "ImportInvalid"
CONFLICT_POLICY_REQUIRED = "ConflictPolicyRequired"
REFERENCES_POLICY_REQUIRED = "ReferencesPolicyRequired"
COMPOSITION_NOT_ENABLED = "CompositionNotEnabled"
KEY_INCLUDED = "KeyIncluded"
REQUEST_TOO_LARGE = "RequestTooLarge"
# The code of an item rvs refuses without a server code of its own.
VALIDATION_FAILED = "ValidationFailed"

# Server codes with their own copy. Codes, reasons and hints are open sets:
# one rvs does not know is shown with the server's message.
SECRETS_BETA_ACCESS_REQUIRED = "SecretsBetaAccessRequired"
CLI_ACCESS_BLOCKED = "CliAccessBlocked"
BETA_ACCESS_REQUIRED_REASON = "secrets_beta_access_required"
BETA_ACCESS_REVOKED_REASON = "secrets_beta_access_revoked"
SNAPSHOT_CHANGED = "SnapshotChanged"
INVALID_CURSOR = "InvalidCursor"
# 503 ServiceUnavailable reasons: the account is not set up for Secrets yet.
PLATFORM_PROJECTION_PENDING_REASON = "platform_projection_pending"
KEY_CUSTODY_NOT_READY_REASON = "key_custody_not_ready"
_UNAVAILABLE_CODES = frozenset(
    {
        "SecretsUnavailable",
        "PlatformUnavailable",
        "CentralUnavailable",
        "ServiceBusy",
        "ServiceUnavailable",
        "KeyServiceUnavailable",
    }
)


class SecretsError(Exception):
    """A refusal rvs makes itself, before or after talking to the API."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        exit_code: int = 1,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.details = details or {}

    def error_fields(self) -> dict[str, object]:
        fields: dict[str, object] = {"code": self.code}
        if self.details:
            fields["details"] = dict(self.details)
        return fields


def invalid_response(what: str = "secrets management response") -> SecretsError:
    """An answer rvs cannot use; the message names *what*, never a value."""
    return SecretsError(f"Ravenstash returned an invalid {what}.", code=INVALID_RESPONSE)


def usage_error(message: str, *, code: str) -> SecretsError:
    """A command line that cannot work as given: exit status 2."""
    return SecretsError(message, code=code, exit_code=EXIT_USAGE)


@dataclass
class ErrorContext:
    """What a command knows when an error arrives, for the copy only.

    Commands fill it in as they learn names, so a refusal can say "payments-api
    / dev" instead of a reference. Nothing here is ever sent anywhere.
    """

    credential_source: str = "session"
    account: str | None = None
    # The account_ref the command sends, when it sends one.
    account_ref: str | None = None
    project: str | None = None
    namespace: str | None = None
    environment: str | None = None
    path: str | None = None
    key: str | None = None
    change_set: str | None = None
    # The copy for a plain 404 of a lookup whose target is clear, such as one
    # secret: "No secret named KEY at dev:/ ...".
    not_found: str | None = None
    # True for project and environment creation, which need a signed-in person.
    management: bool = False
    # Keys of a change set by item ordinal, for a refused revert.
    keys_by_ordinal: Callable[[list[int]], list[str]] | None = field(default=None, repr=False)
    # The slug of an environment reference, for messages about templates and
    # includes; ``None`` when the slug is not known.
    environment_slug: Callable[[str], str | None] | None = field(default=None, repr=False)
    # The include an include command names, as ``ENV:PATH``, and its position.
    include_source: str | None = None
    position: int | None = None
    # What a command changes when it is not one key, such as "Folder /api".
    subject: str | None = None

    @property
    def automation(self) -> bool:
        return self.credential_source != "session"


def _details(exc: ApiError) -> dict[str, Any]:
    return exc.detail if isinstance(exc.detail, dict) else {}


def _account(context: ErrorContext, *, start: bool = False) -> str:
    if context.account:
        return context.account
    return "This account" if start else "this account"


def _environment(context: ErrorContext, details: dict[str, Any]) -> str:
    if context.environment:
        return context.environment
    refs = details.get("environment_refs")
    if isinstance(refs, list) and refs and isinstance(refs[0], str):
        return refs[0]
    return "this environment"


def _target(context: ErrorContext) -> str:
    if context.project and context.environment:
        return f"{context.project} / {context.environment}"
    return context.project or "this project"


def _names(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, list):
        names = [str(item) for item in value if isinstance(item, (str, int)) and str(item)]
        return ", ".join(names) if names else None
    return None


def _request_id_clause(exc: ApiError) -> str:
    return f"request ID {exc.request_id}" if exc.request_id else "no request ID"


def _unavailable(exc: ApiError) -> str:
    return (
        f"Secrets management is unavailable right now ({_request_id_clause(exc)}). "
        f"{COMMAND} does not fall back to cached values."
    )


_TOO_LARGE = "The request is larger than the 1 MiB request limit."


def _rate_limited(exc: ApiError) -> str:
    if exc.retry_after is not None:
        return f"Too many requests; retry after {exc.retry_after:g} seconds."
    return "Too many requests; retry later."


def _unreadable(exc: ApiError) -> str:
    """The copy for a body that is not an API error document, such as a gateway's HTML page.

    The status says what happened; the body is never printed.
    """
    status = exc.status_code
    if status == 413:
        return _TOO_LARGE
    if status == 429:
        return _rate_limited(exc)
    if status >= 500:
        return _unavailable(exc)
    return (
        f"The Ravenstash API answered HTTP {status} without an error {COMMAND} can read "
        f"({_request_id_clause(exc)})."
    )


def _kubernetes() -> bool:
    """Whether the workload session comes from this pod's service-account token."""
    from ..auth.control import ASSERTION_FROM_KUBERNETES, assertion_source

    return assertion_source() == ASSERTION_FROM_KUBERNETES


def _sign_in_invalid(context: ErrorContext) -> str:
    if context.credential_source == "oidc":
        if _kubernetes():
            return (
                "The Kubernetes workload session is no longer valid. Check the workload and "
                "its Kubernetes trust in the Ravenstash web app."
            )
        return (
            "The CI workload session is no longer valid. Check the workload and its trust "
            "in the Ravenstash web app."
        )
    return (
        "Your sign-in is no longer valid, or the token in RVS_TOKEN expired or was revoked. "
        f"Run {COMMAND} auth login, or replace the token."
    )


def _credential_stale(context: ErrorContext) -> str:
    """401 ``CredentialStale``: the access changed after the credential was checked.

    The client has already refreshed a session, or exchanged a workload session
    again, and sent the request once more; the next step depends on the source.
    """
    if context.credential_source == "oidc":
        if _kubernetes():
            return (
                "The Kubernetes workload's access changed after its session was checked "
                "(account, organization or role), also after a new exchange. Retry later; if it "
                "repeats, check the workload, its Kubernetes trust, and its grant in the "
                "Ravenstash web app."
            )
        return (
            "The CI workload's access changed after its session was checked (account, "
            "organization or role), also after a new exchange. Run the job again; if it "
            "repeats, check the workload, its trust, and its grant in the Ravenstash web app."
        )
    changed = (
        "Your access changed after this credential was checked (account, organization or role)."
    )
    if context.credential_source == "token":
        return (
            f"{changed} Run the command again; if it repeats, check the grant of the token in "
            "RVS_TOKEN."
        )
    return f"{changed} Run the command again; if it repeats, run {COMMAND} auth login."


def _beta_access(context: ErrorContext, details: dict[str, Any]) -> str:
    reason = details.get("reason")
    contact = f"Contact {SUPPORT_EMAIL}."
    if not reason or reason == BETA_ACCESS_REQUIRED_REASON:
        return f"Secrets management is not turned on for {_account(context)}. {contact}"
    if reason == BETA_ACCESS_REVOKED_REASON:
        return (
            f"Secrets management is turned off for {_account(context)}. Its secrets are kept. "
            f"{contact}"
        )
    return (
        f"{_account(context, start=True)} cannot use secrets management right now "
        f"({reason}). {contact}"
    )


def _access_denied(context: ErrorContext, details: dict[str, Any]) -> str:
    if context.management and context.automation:
        return (
            "Managing projects needs a signed-in session: unset RVS_TOKEN or RVS_WORKLOAD "
            f"and run {COMMAND} auth login."
        )
    required = _names(details.get("required"))
    needs = f" (needs {required})" if required else ""
    return f"Your access to {_target(context)} does not allow this{needs}. Ask a project admin."


def _other_account(context: ErrorContext) -> str | None:
    """Why a lookup may find nothing in the acting account: another account owns it.

    The service answers 404, as for anything that does not exist, when the
    credential cannot act for the selected account.
    """
    if context.credential_source == "session":
        return (
            "If the project belongs to another account, pass --account or run "
            f"{COMMAND} account switch; you must be a member of that account."
        )
    if not context.account_ref:
        return None
    if context.credential_source == "oidc":
        return (
            "The CI workload in RVS_WORKLOAD acts for one account only; if the account "
            "selected with --account, --account-ref, or RVS_ACCOUNT_REF is another one, remove "
            "that selection, or use a workload of that account."
        )
    return (
        "RVS_TOKEN acts for one account only; if the account selected with --account, "
        "--account-ref, or RVS_ACCOUNT_REF is another one, remove that selection, or use a "
        "token for that account."
    )


def _renamed(context: ErrorContext, details: dict[str, Any]) -> str | None:
    """The copy for a name that a rename replaced; the hint carries the current reference."""
    hint = details.get("hint")
    if hint == "environment_renamed":
        ref = details.get("environment_ref")
        now = _slug(context, ref)
        named = f" (now {now})" if now else ""
        return (
            f"The environment has been renamed{named}; run {COMMAND} secrets environment list, "
            "and use the new slug."
        )
    if hint == "folder_renamed":
        ref = details.get("folder_ref")
        named = f" (folder {ref})" if isinstance(ref, str) and ref else ""
        return (
            f"The folder has been renamed{named}; run {COMMAND} secrets folder list --recursive, "
            "and use its new path."
        )
    if hint == "project_renamed":
        ref = details.get("project_ref")
        use = f"pass --project {ref}, or " if isinstance(ref, str) and ref else ""
        return f"The project has been renamed; {use}run {COMMAND} secrets project list."
    return None


def _not_found(exc: ApiError, context: ErrorContext, details: dict[str, Any]) -> str:
    renamed = _renamed(context, details)
    if context.not_found and renamed is None and not details.get("keys"):
        parts = [context.not_found]
        if (other := _other_account(context)) is not None:
            parts.append(other)
        return " ".join(parts)
    parts = [exc.server_message or "Not found."]
    if renamed is not None:
        parts.append(renamed)
    if keys := _names(details.get("keys")):
        parts.append(f"Keys: {keys}.")
    if renamed is None:
        parts.append(f"Check --project, --env and --path, or run {COMMAND} secrets status.")
        if (other := _other_account(context)) is not None:
            parts.append(other)
    return " ".join(parts)


def _ambiguous(context: ErrorContext, details: dict[str, Any]) -> str:
    name = (context.project or "").rsplit("/", 1)[-1] or "this name"
    choices: list[str] = []
    matches = details.get("matches")
    for match in matches if isinstance(matches, list) else []:
        if not isinstance(match, dict):
            continue
        namespace = match.get("namespace")
        if isinstance(namespace, dict):
            namespace = namespace.get("name") or namespace.get("ref")
        ref = match.get("ref")
        if isinstance(namespace, str) and isinstance(ref, str):
            choices.append(f"{namespace}/{name} ({ref})")
    listed = f": {', '.join(choices)}" if choices else ""
    return f"Several projects are named {name}{listed}. Use NAMESPACE/NAME or the sp_ ref."


def stored_key(details: object) -> str | None:
    """The stored name of a ``KeyCaseConflict``: its first conflict's, or a dry run's own."""
    if not isinstance(details, dict):
        return None
    stored = details.get("stored_key")
    conflicts = details.get("conflicts")
    if not isinstance(stored, str) and isinstance(conflicts, list) and conflicts:
        first = conflicts[0]
        stored = first.get("stored_key") if isinstance(first, dict) else None
    return stored if isinstance(stored, str) and stored else None


def _case_conflict(context: ErrorContext, details: dict[str, Any]) -> str:
    stored = stored_key(details) or "a secret"
    where = f"{context.environment or 'this environment'}:{context.path or '/'}"
    typed = f" (you typed {context.key})" if context.key else ""
    return (
        f"A secret named {stored} already exists at {where}{typed}. "
        f"Run again with --yes to update {stored}; it keeps its name."
    )


def _revert_conflict(context: ErrorContext, details: dict[str, Any]) -> str:
    change_set = context.change_set or "that change set"
    ordinals = details.get("ordinals")
    keys: list[str] = []
    if context.keys_by_ordinal is not None and isinstance(ordinals, list):
        keys = context.keys_by_ordinal([item for item in ordinals if isinstance(item, int)])
    if keys:
        return (
            f"These items changed after {change_set}, so the revert was refused: {', '.join(keys)}."
        )
    return f"Some items changed after {change_set}, so the revert was refused."


def _duplicate_key(details: dict[str, Any]) -> str:
    paths = details.get("paths")
    listed = [path for path in paths if isinstance(path, str)] if isinstance(paths, list) else []
    where = " and ".join(listed[:2]) if listed else "two folders"
    keys = _names(details.get("keys"))
    named = f" ({keys})" if keys else ""
    return (
        f"Two secrets in {where} have the same name ignoring case{named}. "
        "Narrow --path or rename one of them."
    )


# ── templates and includes ────────────────────────────────────────────────────

COMPOSITION_DISABLED_REASON = "composition_disabled"
COMPOSITION_NOT_ENABLED_MESSAGE = "Templates and includes are not enabled on this server yet."
REFERENCE_DEPTH_LIMIT = 10
_EXPANSION_LIMITS = {
    "reference_resolutions": "1,000-reference",
    "expansion_bytes": "10 MiB processing",
    "expanded_value_bytes": "1 MiB expanded-value",
}
_LISTED_LINKS = 20
_LIMIT_CODES = frozenset({"LimitExceeded", "LimitReached"})
_LIMIT_LABELS = {
    "bundle_entries": "secrets in one read",
    "bundle_value_bytes": "bytes of values in one read",
    "bundle_response_bytes": "bytes in one answer",
    "listing_keys": "keys in one listing",
}


def _slug(context: ErrorContext, ref: object) -> str | None:
    """An environment's slug from its reference, else the reference itself."""
    if not isinstance(ref, str) or not ref:
        return None
    if context.environment_slug is not None:
        try:
            slug = context.environment_slug(ref)
        except Exception:  # a message never fails because a name could not be looked up
            slug = None
        if isinstance(slug, str) and slug:
            return slug
    return ref


def place(context: ErrorContext, entry: dict[str, Any], *, prefix: str = "") -> str | None:
    """``dev:/api DB_HOST`` for a secret, ``dev:/api`` for a folder, ``dev`` for an environment."""
    environment = _slug(context, entry.get(f"{prefix}environment_ref"))
    if environment is None and isinstance(entry.get(f"{prefix}environment"), str):
        environment = entry[f"{prefix}environment"]
    path, key = entry.get(f"{prefix}path"), entry.get(f"{prefix}key")
    if not isinstance(path, str) or not path:
        return environment
    where = f"{environment or '?'}:{path}"
    return f"{where} {key}" if isinstance(key, str) and key else where


def _entries(value: object) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def listed(names: list[str], total: object = None, limit: int = _LISTED_LINKS) -> str:
    """Up to *limit* names, then ``+N more`` counted from *total* when it is larger."""
    shown = names[:limit]
    count = total if isinstance(total, int) and not isinstance(total, bool) else len(names)
    more = f", +{count - len(shown)} more" if count > len(shown) else ""
    return ", ".join(shown) + more


def _environments(context: ErrorContext, refs: object) -> str:
    names = [
        name for ref in (refs if isinstance(refs, list) else []) if (name := _slug(context, ref))
    ]
    return ", ".join(dict.fromkeys(names)) or "another environment"


def _template_name(context: ErrorContext, details: dict[str, Any]) -> str | None:
    """The template a write names: the command's key, else the key of its first ordinal."""
    if context.key:
        return context.key
    ordinals = details.get("ordinals")
    if context.keys_by_ordinal is not None and isinstance(ordinals, list):
        keys = context.keys_by_ordinal([item for item in ordinals if isinstance(item, int)])
        if keys:
            return keys[0]
    return None


def _include_invalid(context: ErrorContext, details: dict[str, Any], *, reading: bool) -> str:
    if reading:
        return (
            "An include of this selection names a folder that no longer exists. Remove the "
            f"include with {COMMAND} secrets include remove."
        )
    target = f"{context.environment or 'this environment'}:{context.path or '/'}"
    source = context.include_source or "that folder"
    reason = details.get("reason")
    if reason == "self":
        return "A folder cannot include itself."
    if reason == "duplicate_source":
        return f"{target} already includes {source}."
    if reason == "source_not_found":
        return f"{source} does not exist in this project."
    if reason == "not_included":
        return f"{target} does not include {source}."
    if reason == "position_out_of_range":
        position = f"Position {context.position}" if context.position else "The position"
        return f"{position} is out of range."
    return f"{target} cannot include {source}."


def _crossing(context: ErrorContext, details: dict[str, Any], *, reading: bool) -> str:
    refs: list[object] = []
    for link in _entries(details.get("links")):
        refs += [
            link.get("environment_ref"),
            link.get("target_environment_ref"),
            link.get("source_environment_ref"),
        ]
    names = [name for ref in refs if (name := _slug(context, ref))]
    between = f" ({', '.join(dict.fromkeys(names))})" if names else ""
    message = (
        f"References and includes never connect protected and unprotected environments{between}."
    )
    return f"{message} Remove the link to read this selection." if reading else message


def composition_message(
    code: str | None, details: dict[str, Any], context: ErrorContext, *, reading: bool
) -> str | None:
    """The copy for a refusal about templates or includes, else ``None``.

    Server messages are constant, so the copy is built from the details. They
    name environments, paths, and keys only; never a template or a value.
    *reading* is true for the refusal of a read.
    """
    template = _template_name(context, details)
    subject = template or "A template"
    if code in {"ReferenceNotReadable", "IncludeSourceNotReadable"}:
        environments = _environments(context, details.get("environment_refs"))
        if reading:
            return f"This selection reads from environments you cannot read: {environments}."
        if code == "IncludeSourceNotReadable":
            return f"Including a folder needs read access to its environment: {environments}."
        return f"{subject} references environments you cannot read: {environments}."
    if code == "DependentsExist":
        found = [
            name for entry in _entries(details.get("dependents")) if (name := place(context, entry))
        ]
        users = listed(found, details.get("dependents_count")) or "other secrets"
        owner = context.key or context.subject or "This"
        return (
            f"{owner} is used by references or includes: {users}. Remove them in the same "
            "change, or first."
        )
    if code == "ReferenceSyntaxInvalid":
        from .templates import REASONS

        reason = details.get("reason")
        described = REASONS.get(reason, reason) if isinstance(reason, str) else None
        because = f" ({described})" if described else ""
        return (
            f"{template or 'This value'} is not a valid template{because}. Fix the reference, "
            "or store the value as a literal."
        )
    if code == "ReferenceTargetMissing":
        targets = _entries(details.get("targets"))
        named = [name for entry in targets if entry.get("key") and (name := place(context, entry))]
        if named:
            return f"{subject} references {listed(named)}, which does not exist."
        environments = _environments(context, [entry.get("environment_ref") for entry in targets])
        return (
            f"A template in this selection references a secret in {environments} that does not "
            "exist."
        )
    if code == "ReferenceCycle":
        found = [
            name for entry in _entries(details.get("cycle")) if (name := place(context, entry))
        ]
        chain = f": {', '.join(found)}" if found else ""
        return f"These references form a cycle{chain}."
    if code == "ReferenceDepthExceeded":
        name = template if template and not reading else "A template in this selection"
        return f"{name} is more than {REFERENCE_DEPTH_LIMIT} references deep."
    if code == "ReferenceExpansionTooLarge":
        name, _ = limit_of(details)
        label = _EXPANSION_LIMITS.get(name, name) if name else None
        which = f"the {label} limit" if label else "a size limit"
        return f"Expanding this selection exceeds {which}. Narrow --path, or use --no-expand."
    if code in {"ReferenceCrossesProtection", "IncludeCrossesProtection"}:
        return _crossing(context, details, reading=reading)
    if code == "IncludeInvalid":
        return _include_invalid(context, details, reading=reading)
    if code in _LIMIT_CODES:
        return _composition_limit(details)
    if code == VALIDATION_FAILED and details.get("reason") == COMPOSITION_DISABLED_REASON:
        return COMPOSITION_NOT_ENABLED_MESSAGE
    if code == VALIDATION_FAILED and details.get("reason") == "kind_requires_value":
        return "Changing whether a secret is a template needs its value; send the value again."
    return None


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def limit_of(details: dict[str, Any]) -> tuple[str | None, int | None]:
    """The identifier and the number of the limit an error is about, each when it is sent.

    They are ``name`` and ``limit``. An earlier service sends the identifier as
    ``limit`` and the number as ``maximum``.
    """
    name, number = details.get("name"), details.get("limit")
    if isinstance(number, str):
        name, number = number, details.get("maximum")
    return (name if isinstance(name, str) and name else None), _count(number)


def _composition_limit(details: dict[str, Any]) -> str | None:
    """A template's or a folder's limit, with the number the service sent."""
    name, number = limit_of(details)
    if name == "references_per_value":
        return f"A template holds at most {number if number is not None else 100} references."
    if name == "includes_per_folder":
        return f"A folder includes at most {number if number is not None else 20} other folders."
    return None


def _limit_exceeded(details: dict[str, Any]) -> str:
    """``LimitExceeded``: which limit, and its number when the service sends it."""
    name, number = limit_of(details)
    if name is None:
        return "The request exceeds a server limit."
    if number is None:
        return f"The request exceeds a server limit ({name})."
    label = _LIMIT_LABELS.get(name)
    at_most = f"at most {number:,} {label}" if label else f"at most {number:,}"
    narrow = " Narrow --path or --key, or drop --recursive." if name in _LIMIT_LABELS else ""
    return f"The request exceeds a server limit ({name}: {at_most}).{narrow}"


def _limit_reached(details: dict[str, Any]) -> str:
    """``LimitReached``: what is stored fills a limit, until something is removed."""
    name, number = limit_of(details)
    used = _count(details.get("used"))
    counts = [f"at most {number:,}"] if number is not None else []
    counts += [f"{used:,} now"] if used is not None else []
    said = ": ".join(part for part in (name, ", ".join(counts)) if part)
    return f"There is no room for more{f' ({said})' if said else ''}. Remove something first."


def composition_not_enabled() -> SecretsError:
    """``CompositionNotEnabled``: the server does not accept templates or includes yet."""
    return SecretsError(COMPOSITION_NOT_ENABLED_MESSAGE, code=COMPOSITION_NOT_ENABLED)


def _validation(details: dict[str, Any]) -> str:
    """``ValidationFailed``: where the request was refused, from ``errors[].location``.

    Never the refused input itself: an error item names a location and a type.
    """
    problems: list[str] = []
    errors = details.get("errors")
    for item in errors[:10] if isinstance(errors, list) else []:
        if not isinstance(item, dict):
            continue
        location = item.get("location") or item.get("loc") or []
        where = ".".join(str(part) for part in location) if isinstance(location, list) else ""
        kind = item.get("type")
        problems.append(f"{where or 'request'} ({kind})" if isinstance(kind, str) else where)
    listed = "; ".join(problem for problem in problems if problem)
    if listed:
        return f"The server rejected the request: {listed}."
    reason = details.get("reason")
    if isinstance(reason, str) and reason:
        return f"The server rejected the request ({reason})."
    return "The server rejected the request."


def _revision_conflict(context: ErrorContext, details: dict[str, Any]) -> str:
    """``RevisionConflict``: the environment, or one of the secrets, changed after it was read."""
    if details.get("reason") == "version_mismatch":
        keys: list[str] = []
        ordinals = details.get("ordinals")
        if context.keys_by_ordinal is not None and isinstance(ordinals, list):
            keys = context.keys_by_ordinal([item for item in ordinals if isinstance(item, int)])
        changed = f": {', '.join(keys)}" if keys else ""
        return f"A secret changed after it was read{changed}; run the command again."
    return "The environment changed after the preview; run the command again."


def _name_conflict(exc: ApiError, details: dict[str, Any]) -> str:
    if details.get("reason") == "former_slug":
        return (
            "That slug belonged to another environment of this project before it was renamed, "
            "and stays reserved for it. Choose another slug."
        )
    return exc.server_message or "That name already exists."


def _service_unavailable(exc: ApiError, context: ErrorContext, details: dict[str, Any]) -> str:
    """503 ``ServiceUnavailable``: not set up for this account yet, else unavailable."""
    reason = details.get("reason")
    if reason == PLATFORM_PROJECTION_PENDING_REASON:
        return (
            "Your account's latest changes have not reached secrets management yet; "
            "retry in a few seconds."
        )
    if reason == KEY_CUSTODY_NOT_READY_REASON:
        return (
            f"Secrets management is not ready for {_account(context)} yet, although its access "
            f"is granted. Retry later; if it lasts, contact {SUPPORT_EMAIL}."
        )
    return _unavailable(exc)


def describe_api_error(exc: ApiError, context: ErrorContext) -> str:
    """Return the `rvs secrets` copy for an API refusal (exit status 1)."""
    code = exc.code
    status = exc.status_code
    details = _details(exc)
    if status == 410:
        # The API no longer serves this route: the message says to update rvs.
        return str(exc)
    if status == 401:
        if code == "CredentialStale":
            return _credential_stale(context)
        return _sign_in_invalid(context)
    if exc.unreadable:
        return _unreadable(exc)
    if code == CLI_ACCESS_BLOCKED:
        return _access_blocked(context, details)
    if code == "CredentialExpiryRequired":
        days = details.get("max_days")
        limit = str(days) if isinstance(days, int) and not isinstance(days, bool) else "the allowed"
        return (
            "This token cannot use values in the protected environment "
            f"'{_environment(context, details)}': it has no expiry, or it expires more than "
            f"{limit} days from now. Use a token that expires within {limit} days."
        )
    if code == SECRETS_BETA_ACCESS_REQUIRED:
        return _beta_access(context, details)
    if code == "CustomerInactive":
        return f"{_account(context, start=True)} is not active, so its secrets cannot be used."
    if code == "NamespaceInactive":
        namespace = f"The namespace {context.namespace}" if context.namespace else "The namespace"
        return f"{namespace} is not active, so its projects cannot be used."
    if code == "Forbidden":
        return _access_denied(context, details)
    if not isinstance(exc.detail, dict):
        return f"{exc} ({_request_id_clause(exc)})"
    # A write answers 422, or 403 with the ordinals of the items it refused.
    reading = status != 422 and "ordinals" not in details
    if (composed := composition_message(code, details, context, reading=reading)) is not None:
        return composed
    if status == 404:
        return _not_found(exc, context, details)
    if code == "ProjectSelectorAmbiguous":
        return _ambiguous(context, details)
    if code == LINKED_ENVIRONMENT_PROTECTED:
        return linked_environment_protected(context.environment or "this environment")
    if code == "KeyCaseConflict":
        return _case_conflict(context, details)
    if code == "RevisionConflict":
        return _revision_conflict(context, details)
    if code == SNAPSHOT_CHANGED:
        return "The secrets changed while they were read page by page; run the command again."
    if code == "RevertConflict":
        return _revert_conflict(context, details)
    if code == "FolderNotEmpty":
        return (
            f"Folder {context.path or 'this folder'} is not empty. "
            "Pass --recursive to delete it with its contents."
        )
    if code == "NameConflict":
        return _name_conflict(exc, details)
    if code == "DuplicateKey":
        return _duplicate_key(details)
    if status == 503 and code == "ServiceUnavailable":
        return _service_unavailable(exc, context, details)
    if status == 413 or code == "RequestTooLarge":
        return _TOO_LARGE
    if code == "LimitExceeded":
        return _limit_exceeded(details)
    if code == "LimitReached":
        return _limit_reached(details)
    if code == VALIDATION_FAILED:
        return _validation(details)
    if code == INVALID_CURSOR:
        return (
            f"The service refused a page cursor {COMMAND} sent; run the command again "
            f"({_request_id_clause(exc)})."
        )
    if code == "IdempotencyConflict":
        return (
            "Internal error: a retry changed its request. Report it with "
            f"{_request_id_clause(exc)}."
        )
    if status == 428 or code == "RecentAuthenticationRequired":
        return "This action needs a recent sign-in in the browser; do it there."
    if status == 429:
        return _rate_limited(exc)
    if code in _UNAVAILABLE_CODES or status in {502, 503, 504}:
        return _unavailable(exc)
    message = exc.server_message or (f"HTTP {status} {code}" if code else f"HTTP {status}")
    return f"{message} ({_request_id_clause(exc)})"


def _access_blocked(context: ErrorContext, details: dict[str, Any]) -> str:
    """403 ``CliAccessBlocked``: no value from a signed-in device, by a project admin's choice."""
    names = _protected_names(context, details.get("environment_refs"))
    url = details.get("web_url")
    browser = f" Use the browser: {url}." if isinstance(url, str) and url else ""
    noun, its = ("environment", "its") if len(names) == 1 else ("environments", "their")
    return (
        f"The project's settings block the command line for the protected {noun} "
        f"{' and '.join(names) if len(names) < 3 else ', '.join(names)}: a signed-in device "
        f"never reads or changes {its} values.{browser} For a CI job, use a workload whose grant "
        f"names {'this environment' if len(names) == 1 else 'these environments'}; for another "
        "script, set RVS_TOKEN to a short-lived token (at most 90 days for a personal access "
        f"token) whose grant names {'it' if len(names) == 1 else 'them'}."
    )


def _protected_names(context: ErrorContext, refs: object) -> list[str]:
    """The names of the environments a refusal is about; at least one."""
    found = [ref for ref in refs if isinstance(ref, str) and ref] if isinstance(refs, list) else []
    if len(found) <= 1 and context.environment and context.environment_slug is None:
        return [context.environment]
    names = [name for ref in found if (name := _slug(context, ref))]
    return list(dict.fromkeys(names)) or [context.environment or "this environment"]


_PERMISSION_VERBS = {"read": "read", "write": "change"}


def permission_prompt(
    exc: ApiError, request: PermissionRequest, context: ErrorContext
) -> PermissionPrompt:
    """What a command says when a protected environment asks for permission in the browser."""
    from ..permissions import PermissionPrompt

    names = _protected_names(context, _details(exc).get("environment_refs"))
    verbs = [verb for action, verb in _PERMISSION_VERBS.items() if action in request.actions]
    use = " and ".join(verbs) or "use"
    if len(names) == 1:
        return PermissionPrompt(f"{names[0]} is a protected environment.", f"{use} it")
    listed = f"{', '.join(names[:-1])} and {names[-1]}"
    return PermissionPrompt(f"{listed} are protected environments.", f"{use} them")


def linked_environment_protected(environment: str) -> str:
    """The copy for a link that selects an environment that is now protected."""
    return (
        f"rvs.toml selects {environment}, which is now protected, and a link file never "
        f"selects a protected environment. Pass --env {environment} on each command, or link "
        f"another environment with {COMMAND} secrets init."
    )


def fail(exc: BaseException, context: ErrorContext | None = None) -> NoReturn:
    """Print *exc* as `rvs secrets` reports it and exit."""
    import httpx2 as httpx

    from .. import output
    from ..client import ApiError, RequestTooLargeError
    from ..permissions import CliPermissionError

    context = context or ErrorContext()
    if isinstance(exc, SecretsError):
        if exc.code == CANCELLED and not output.is_json():
            # A declined question is not an error: say so plainly.
            output.err_console.print(output.plain(str(exc)), markup=False, highlight=False)
            raise SystemExit(exc.exit_code)
        output.fatal(str(exc), exit_code=exc.exit_code, fields=exc.error_fields())
    if isinstance(exc, CliPermissionError):
        output.fatal(str(exc), exit_code=exc.exit_code, fields=exc.error_fields())
    if isinstance(exc, ApiError):
        output.fatal(describe_api_error(exc, context), fields=exc.error_fields())
    if isinstance(exc, RequestTooLargeError):
        output.fatal(str(exc), fields=exc.error_fields())
    if isinstance(exc, httpx.TransportError):
        output.fatal(
            f"Could not reach the Ravenstash API ({type(exc).__name__}). "
            f"{COMMAND} does not fall back to cached values.",
            fields={"code": NETWORK_ERROR},
        )
    raise exc


@contextmanager
def reported(context: ErrorContext) -> Iterator[ErrorContext]:
    """Report Secrets refusals, API errors, and network failures with their copy.

    CI federation and credential-store failures pass through unchanged: the
    entry point reports them with their own exit codes.
    """
    import httpx2 as httpx

    from ..client import ApiError, RequestTooLargeError
    from ..permissions import CliPermissionError

    try:
        yield context
    except (
        SecretsError,
        CliPermissionError,
        ApiError,
        RequestTooLargeError,
        httpx.TransportError,
    ) as exc:
        fail(exc, context)
