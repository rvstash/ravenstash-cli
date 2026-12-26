"""`rvs code webhook`: the webhooks of a Git repository or a namespace, and their deliveries.

gh has no webhook commands; these follow its flag style. A secret is never
taken from the command line: Ravenstash generates one and rvs prints it once,
or ``--secret-stdin`` reads it from standard input. Webhooks need an
`rvs auth login` session; API tokens and CI sessions cannot manage them.

``--namespace`` works on a namespace's webhooks instead, which receive the
events of every Git repository in the namespace; only the namespace's Admins
manage them. Every command takes it in place of ``-R``, and a namespace's
delivery log names the Git repository of each event (``repositoryRef``).
"""

import contextlib
import sys
from typing import TYPE_CHECKING, Any

import typer

from .. import output
from ..client import ApiError
from ..identity import COMMAND
from . import cli, discussion, errors, fields, meta, paging
from .cli import (
    CodeTyper,
    account_option,
    confirm,
    only_one,
    profile_option,
    repo_option,
    yes_option,
)
from .errors import UsageError, code_command
from .selectors import NamespaceContext, RepoContext, select_namespace, select_repository


if TYPE_CHECKING:
    from collections.abc import Iterator


app = CodeTyper(name="webhook", help="Manage the webhooks of a Git repository or a namespace.")

FEATURE = meta.FEATURE_WEBHOOKS
SESSION_REQUIRED = "DeveloperSessionRequired"
EVENTS_HELP = (
    "Events to send, comma-separated: push, create, delete, pull_request, "
    "pull_request_review, pull_request_review_comment, issue_comment, issues, status, bird, "
    'milestone, release, fork, deploy_key, label, member, repository, or "*" for all.'
)
NUMBER_HELP = f"The webhook's number (its id in `{COMMAND} code webhook list`)."
NAMESPACE_HELP = (
    "Work on the webhooks of this namespace instead of a Git repository's: NAME, "
    "internal:NAME, global:NAME, or its in_... or gn_... reference. They receive the "
    "events of every Git repository in the namespace."
)

_WEBHOOK_MAPPING: dict[str, fields.Extractor] = {
    "active": lambda w: bool(w.get("active")),
    "consecutiveFailures": lambda w: w.get("consecutive_failures") or 0,
    "createdAt": fields.key("created_at"),
    "disabledReason": fields.key("disabled_reason"),
    "events": lambda w: list(w.get("events") or []),
    "id": fields.key("number"),
    "lastDeliveryAt": fields.key("last_delivery_at"),
    "lastOutcome": fields.key("last_outcome"),
    "payloadVersion": fields.key("payload_version"),
    "secretSet": lambda w: bool(w.get("secret_set")),
    "updatedAt": fields.key("updated_at"),
    "url": fields.key("url"),
    "urlHost": fields.key("url_host"),
}

WEBHOOK_FIELDS = fields.field_set("webhook", _WEBHOOK_MAPPING)
# The answer to create and edit: the webhook and the generated secret, shown only there.
WEBHOOK_SECRET_FIELDS = fields.field_set(
    "webhook-with-secret", {**_WEBHOOK_MAPPING, "secret": fields.key("secret")}
)
_DELIVERY_MAPPING: dict[str, fields.Extractor] = {
    "action": fields.key("action"),
    "attempts": lambda d: d.get("attempts") or 0,
    "createdAt": fields.key("created_at"),
    "deliveredAt": fields.key("finished_at"),
    "durationMs": fields.key("duration_ms"),
    "errorClass": fields.key("error_class"),
    "event": fields.key("event"),
    "id": fields.key("id"),
    "kind": fields.key("kind"),
    "nextAttemptAt": fields.key("next_attempt_at"),
    "redeliveryOf": fields.key("redelivery_of"),
    "responseStatus": fields.key("response_status"),
    "status": lambda d: fields.upper(d.get("state")),
}
DELIVERY_FIELDS = fields.field_set("webhook-delivery", _DELIVERY_MAPPING)
# A namespace webhook's deliveries also name the Git repository of the event
# (``null`` for a ping).
NAMESPACE_DELIVERY_FIELDS = fields.field_set(
    "namespace-webhook-delivery",
    {**_DELIVERY_MAPPING, "repositoryRef": fields.key("repository_ref")},
)

Target = RepoContext | NamespaceContext


def namespace_option() -> Any:
    return typer.Option(None, "--namespace", metavar="NAMESPACE", help=NAMESPACE_HELP)


@contextlib.contextmanager
def _session_hint(target: Target, *, conflict: str | None = None) -> Iterator[None]:
    """Explain the refusals a webhook route answers with."""
    try:
        yield
    except ApiError as exc:
        translated = errors.from_api_error(exc)
        namespace = isinstance(target, NamespaceContext)
        if translated.code == SESSION_REQUIRED:
            translated.hint = (
                f"Webhooks need an `{COMMAND} auth login` session; API tokens and CI sessions "
                "cannot manage them."
            )
        elif namespace and exc.status_code == 403:
            translated.hint = "Only the namespace's Admins manage its webhooks."
        elif exc.status_code == 422 and discussion.has_error_type(exc, "webhook_limit"):
            translated.hint = (
                f"Delete a webhook {target.full_name} no longer needs first "
                f"(`{COMMAND} code webhook list`)."
            )
        elif exc.status_code == 409 and (conflict or namespace):
            translated.hint = conflict or "The namespace is being deleted."
        raise translated from exc


def _select(
    repo: str | None,
    namespace: str | None,
    account: str | None,
    profile: str | None,
) -> Target:
    only_one(("--repo", repo is not None), ("--namespace", namespace is not None))
    if namespace is not None:
        return select_namespace(namespace, account=account, profile=profile, feature=FEATURE)
    return select_repository(repo, account=account, profile=profile, feature=FEATURE)


def _delivery_fields(namespace: str | None) -> fields.FieldSet:
    return NAMESPACE_DELIVERY_FIELDS if namespace is not None else DELIVERY_FIELDS


def _events(values: list[str] | None) -> list[str] | None:
    events = discussion.split_values(values)
    return events or None


def _read_secret() -> str:
    """The secret from standard input: a hidden prompt in a terminal, else all of stdin."""
    if cli.stdin_is_terminal():
        secret = str(typer.prompt("Secret", hide_input=True, err=True))
    else:
        secret = sys.stdin.read().rstrip("\r\n")
    if not secret.strip():
        raise UsageError("The secret from standard input is empty.")
    return secret


def _flatten(answer: dict[str, Any]) -> dict[str, Any]:
    return {**answer["webhook"], "secret": answer.get("secret")}


def _show_saved(answer: dict[str, Any], selection: fields.JsonSelection, *, verb: str) -> None:
    item = _flatten(answer)
    if selection.active:
        selection.emit(item)
        return
    output.success(f"{verb} webhook {item['number']} for {item.get('url') or item.get('url_host')}")
    secret = item.get("secret")
    if secret:
        discussion.print_line(f"Secret: {secret}")
        output.warn("Copy the secret now: Ravenstash does not show it again.")


# ── list ─────────────────────────────────────────────────────────────────────


@app.command("list")
@code_command
def webhook_list(
    limit: int = paging.limit_option(noun="webhooks"),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    namespace: str | None = namespace_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List the webhooks of a Git repository or a namespace."""
    selection = fields.selection(json_fields, WEBHOOK_FIELDS)
    context = _select(repo, namespace, account, profile)
    with _session_hint(context):
        hooks = paging.list_items(context.client, context.path("webhooks"), limit=limit)
    if selection.active:
        selection.emit_list(hooks)
        return
    if not hooks:
        output.note(f"No webhooks in {context.full_name}.")
        return
    discussion.listing(
        ["ID", "URL", "EVENTS", "ACTIVE", "LAST DELIVERY"],
        [
            [
                str(hook.get("number")),
                str(hook.get("url") or hook.get("url_host") or ""),
                ", ".join(hook.get("events") or []),
                "yes" if hook.get("active") else "no",
                " ".join(
                    part
                    for part in (
                        str(hook.get("last_outcome") or ""),
                        discussion.time_cell(hook.get("last_delivery_at")),
                    )
                    if part
                ),
            ]
            for hook in hooks
        ],
    )


# ── create / edit / delete ───────────────────────────────────────────────────


@app.command("create")
@code_command
def webhook_create(
    url: str = typer.Option(..., "--url", help="The payload URL: a public https address."),
    events: list[str] = typer.Option(..., "--events", "-e", help=EVENTS_HELP),
    secret_stdin: bool = typer.Option(
        False,
        "--secret-stdin",
        help="Read the secret from standard input instead of having Ravenstash generate one.",
    ),
    active: bool = typer.Option(True, "--active/--inactive", help="Whether deliveries are sent."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    namespace: str | None = namespace_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Create a webhook; Ravenstash sends it a ping at once.

    Without --secret-stdin, Ravenstash generates the secret and rvs prints it
    once (`secret` in JSON).
    """
    selection = fields.selection(json_fields, WEBHOOK_SECRET_FIELDS)
    chosen = _events(events)
    if not chosen:
        raise UsageError("Pass at least one event with --events.")
    secret = _read_secret() if secret_stdin else None
    context = _select(repo, namespace, account, profile)
    payload: dict[str, Any] = {"url": url, "events": chosen, "active": active}
    if secret is not None:
        payload["secret"] = secret
    else:
        payload["generate_secret"] = True
    with _session_hint(context):
        answer = context.client.post(context.path("webhooks"), json=payload).json()
    _show_saved(answer, selection, verb="Created")


@app.command("edit")
@code_command
def webhook_edit(
    number: int = typer.Argument(..., metavar="ID", help=NUMBER_HELP),
    url: str | None = typer.Option(None, "--url", help="A new payload URL."),
    events: list[str] | None = typer.Option(
        None, "--events", "-e", help="Replace the events. " + EVENTS_HELP
    ),
    active: bool | None = typer.Option(
        None, "--active/--inactive", help="Resume or pause deliveries."
    ),
    secret_stdin: bool = typer.Option(
        False, "--secret-stdin", help="Replace the secret with one read from standard input."
    ),
    rotate_secret: bool = typer.Option(
        False,
        "--rotate-secret",
        help="Replace the secret with one Ravenstash generates (printed once).",
    ),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    namespace: str | None = namespace_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Change a webhook's URL, events, or state, or replace its secret."""
    selection = fields.selection(json_fields, WEBHOOK_SECRET_FIELDS)
    if secret_stdin and rotate_secret:
        raise UsageError("Pass either --secret-stdin or --rotate-secret, not both.")
    chosen = _events(events)
    patch: dict[str, Any] = {
        key: value
        for key, value in (("url", url), ("events", chosen), ("active", active))
        if value is not None
    }
    if secret_stdin:
        patch["secret"] = _read_secret()
    if rotate_secret:
        patch["generate_secret"] = True
    if not patch:
        raise UsageError(
            "Pass at least one change: --url, --events, --active, --inactive, "
            "--secret-stdin, or --rotate-secret."
        )
    context = _select(repo, namespace, account, profile)
    with _session_hint(context):
        answer = context.client.patch(context.path("webhooks", number), json=patch).json()
    _show_saved(answer, selection, verb="Updated")


@app.command("delete")
@code_command
def webhook_delete(
    number: int = typer.Argument(..., metavar="ID", help=NUMBER_HELP),
    yes: bool = yes_option("Confirm deletion without prompting."),
    repo: str | None = repo_option(),
    namespace: str | None = namespace_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Delete a webhook and its delivery log."""
    context = _select(repo, namespace, account, profile)
    with _session_hint(context):
        hook = context.client.get(context.path("webhooks", number)).json()
        confirm(
            f"Delete webhook {number} ({hook.get('url') or hook.get('url_host')}) "
            f"in {context.full_name}?",
            yes=yes,
            what="Deleting a webhook",
        )
        context.client.delete(context.path("webhooks", number))
    output.success(f"Deleted webhook {number} from {context.full_name}")


# ── deliveries ───────────────────────────────────────────────────────────────


def _show_delivery(delivery: dict[str, Any], message: str, namespace: str | None) -> None:
    if output.is_json():
        fields.print_json(_delivery_fields(namespace).project(delivery))
        return
    output.success(message)


@app.command("ping")
@code_command
def webhook_ping(
    number: int = typer.Argument(..., metavar="ID", help=NUMBER_HELP),
    repo: str | None = repo_option(),
    namespace: str | None = namespace_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Send a ping delivery to a webhook."""
    context = _select(repo, namespace, account, profile)
    with _session_hint(context):
        delivery = context.client.post(context.path("webhooks", number, "ping")).json()
    _show_delivery(
        delivery, f"Queued ping delivery {delivery.get('id')} for webhook {number}", namespace
    )


@app.command("deliveries")
@code_command
def webhook_deliveries(
    number: int = typer.Argument(..., metavar="ID", help=NUMBER_HELP),
    limit: int = paging.limit_option(noun="deliveries"),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    namespace: str | None = namespace_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List a webhook's recent deliveries, newest first, with their status and attempts.

    A namespace webhook's deliveries also name the Git repository of each
    event by its cr_... reference.
    """
    selection = fields.selection(json_fields, _delivery_fields(namespace))
    context = _select(repo, namespace, account, profile)
    with _session_hint(context):
        deliveries = paging.list_items(
            context.client, context.path("webhooks", number, "deliveries"), limit=limit
        )
    if selection.active:
        selection.emit_list(deliveries)
        return
    if not deliveries:
        output.note(f"Webhook {number} has no deliveries.")
        return
    by_namespace = isinstance(context, NamespaceContext)
    discussion.listing(
        [
            "ID",
            "EVENT",
            *(["REPOSITORY"] if by_namespace else []),
            "STATUS",
            "ATTEMPTS",
            "RESPONSE",
            "DELIVERED",
        ],
        [
            [
                str(delivery.get("id")),
                ".".join(
                    str(part) for part in (delivery.get("event"), delivery.get("action")) if part
                ),
                *([str(delivery.get("repository_ref") or "-")] if by_namespace else []),
                str(delivery.get("state") or ""),
                str(delivery.get("attempts") or 0),
                str(delivery.get("response_status") or delivery.get("error_class") or ""),
                discussion.time_cell(delivery.get("finished_at") or delivery.get("created_at")),
            ]
            for delivery in deliveries
        ],
    )


@app.command("redeliver")
@code_command
def webhook_redeliver(
    number: int = typer.Argument(..., metavar="ID", help=NUMBER_HELP),
    delivery_id: str = typer.Argument(..., metavar="DELIVERY-ID", help="The delivery to repeat."),
    repo: str | None = repo_option(),
    namespace: str | None = namespace_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Send a delivery again, as a new delivery."""
    context = _select(repo, namespace, account, profile)
    conflict = (
        "The event's Git repository has left the namespace or was deleted."
        if isinstance(context, NamespaceContext)
        else None
    )
    with _session_hint(context, conflict=conflict):
        delivery = context.client.post(
            context.path("webhooks", number, "deliveries", delivery_id, "redeliver")
        ).json()
    _show_delivery(
        delivery, f"Queued delivery {delivery.get('id')}, repeating {delivery_id}", namespace
    )
