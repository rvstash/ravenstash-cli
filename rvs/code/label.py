"""`rvs code label`: the labels of a Git repository, as `gh label` manages them."""

import random
import re
from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..identity import COMMAND
from . import discussion, errors, fields, meta, paging
from .browse import show_web, web_address
from .cli import (
    CodeTyper,
    account_option,
    choice,
    confirm,
    profile_option,
    repo_option,
    yes_option,
)
from .errors import CodeError, UsageError, code_command
from .selectors import RepoContext, select_repository


app = CodeTyper(name="label", help="Work with the labels of a Git repository.")

FEATURE = meta.FEATURE_LABELS
_COLOR_RE = re.compile(r"^#?[0-9A-Fa-f]{6}$")
# gh picks a new label's color from this palette when none is given.
PALETTE = (
    "b60205",
    "d93f0b",
    "fbca04",
    "0e8a16",
    "006b75",
    "1d76db",
    "0052cc",
    "5319e7",
    "e99695",
    "f9d0c4",
    "fef2c0",
    "c2e0c6",
    "bfdadc",
    "c5def5",
    "bfd4f2",
    "d4c5f9",
)
SORTS = ("created", "name")
ORDERS = ("asc", "desc")

LABEL_FIELDS = fields.field_set(
    "label",
    {
        "color": fields.key("color"),
        "createdAt": fields.key("created_at"),
        "description": lambda label: label.get("description") or "",
        "id": fields.key("id"),
        "name": fields.key("name"),
        "updatedAt": fields.key("updated_at"),
    },
)


def _color(value: str | None) -> str | None:
    if value is None:
        return None
    if not _COLOR_RE.match(value.strip()):
        raise UsageError(
            f'Invalid value "{value}" for --color: use six hexadecimal digits, such as d73a4a.'
        )
    return value.strip().removeprefix("#").lower()


def _all_labels(context: RepoContext) -> list[dict[str, Any]]:
    return paging.list_items(context.client, context.path("labels"), limit=None)


def _find(context: RepoContext, name: str) -> dict[str, Any] | None:
    page = context.client.get(context.path("labels"), params={"name": name}).json()
    for label in page.get("items") or []:
        if str(label.get("name", "")).casefold() == name.casefold():
            return label
    return None


def _require(context: RepoContext, name: str) -> dict[str, Any]:
    label = _find(context, name)
    if label is None:
        raise CodeError(
            f'Label "{name}" not found in {context.full_name}.',
            code=errors.NOT_FOUND,
            hint=f"List the labels with `{COMMAND} code label list`.",
        )
    return label


def _create(context: RepoContext, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return context.client.post(context.path("labels"), json=payload).json()
    except ApiError as exc:
        translated = errors.from_api_error(exc)
        if discussion.has_error_type(exc, "label_name_taken"):
            translated.hint = "Pass --force to update its color and description."
        raise translated from exc


# ── list ─────────────────────────────────────────────────────────────────────


@app.command("list")
@code_command
def label_list(
    limit: int = paging.limit_option(noun="labels"),
    search: str | None = typer.Option(
        None, "--search", "-S", help="Search label names and descriptions."
    ),
    sort: str = typer.Option("created", "--sort", help="Sort fetched labels: created or name."),
    order: str = typer.Option("asc", "--order", help="Order of labels returned: asc or desc."),
    web: bool = typer.Option(False, "--web", "-w", help="List labels in the web browser."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List labels in a Git repository."""
    selection = fields.selection(json_fields, LABEL_FIELDS)
    choice(sort, "--sort", SORTS)
    choice(order, "--order", ORDERS)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    if web:
        show_web(web_address(context.repository, "labels"))
        return
    labels = _all_labels(context)
    if search:
        needle = search.casefold()
        labels = [
            label
            for label in labels
            if needle in str(label.get("name", "")).casefold()
            or needle in str(label.get("description", "")).casefold()
        ]
    if sort == "name":
        labels.sort(key=lambda label: str(label.get("name", "")).casefold())
    else:
        labels.sort(key=lambda label: str(label.get("created_at", "")))
    if order == "desc":
        labels.reverse()
    total = len(labels)
    labels = labels[:limit]
    if selection.active:
        selection.emit_list(labels)
        return
    if not labels:
        output.note(f"No labels found in {context.full_name}.")
        return
    discussion.print_line()
    discussion.print_line(f"Showing {len(labels)} of {total} labels in {context.full_name}")
    discussion.print_line()
    output.table(
        ["NAME", "DESCRIPTION", "COLOR"],
        [
            [str(label.get("name")), str(label.get("description") or ""), f"#{label.get('color')}"]
            for label in labels
        ],
    )


app.command("ls", hidden=True)(label_list)


# ── create / edit / delete ───────────────────────────────────────────────────


@app.command("create")
@code_command
def label_create(
    name: str = typer.Argument(..., metavar="NAME", help="The label's name."),
    color: str | None = typer.Option(
        None, "--color", "-c", help="Color of the label (six hexadecimal digits); random if unset."
    ),
    description: str | None = typer.Option(
        None, "--description", "-d", help="Description of the label."
    ),
    force: bool = typer.Option(
        False, "--force", "-f", help="Update the label's color and description if it exists."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Create a new label."""
    chosen = _color(color)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    existing = _find(context, name) if force else None
    if existing is not None:
        patch: dict[str, Any] = {"color": chosen or existing.get("color")}
        if description is not None:
            patch["description"] = description
        context.client.patch(context.path("labels", existing["id"]), json=patch)
        output.success(f'Label "{existing.get("name")}" updated in {context.full_name}')
        return
    payload: dict[str, Any] = {"name": name, "color": chosen or random.choice(PALETTE)}
    if description is not None:
        payload["description"] = description
    label = _create(context, payload)
    if output.is_json():
        fields.print_json(LABEL_FIELDS.project(label))
        return
    output.success(f'Label "{label.get("name", name)}" created in {context.full_name}')


@app.command("edit")
@code_command
def label_edit(
    name: str = typer.Argument(..., metavar="NAME", help="The label's current name."),
    new_name: str | None = typer.Option(None, "--name", "-n", help="New name of the label."),
    color: str | None = typer.Option(None, "--color", "-c", help="Color of the label."),
    description: str | None = typer.Option(
        None, "--description", "-d", help="Description of the label."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Update a label."""
    if new_name is None and color is None and description is None:
        raise UsageError("Specify at least one of --color, --description, or --name.")
    chosen = _color(color)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    label = _require(context, name)
    patch = {
        key: value
        for key, value in (("name", new_name), ("color", chosen), ("description", description))
        if value is not None
    }
    updated = context.client.patch(context.path("labels", label["id"]), json=patch).json()
    if output.is_json():
        fields.print_json(LABEL_FIELDS.project(updated))
        return
    output.success(f'Label "{label.get("name")}" updated in {context.full_name}')


@app.command("delete")
@code_command
def label_delete(
    name: str = typer.Argument(..., metavar="NAME", help="The label's name."),
    yes: bool = yes_option("Confirm deletion without prompting."),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Delete a label; every issue and pull request that had it loses it."""
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    label = _require(context, name)
    confirm(
        f'Delete label "{label.get("name")}" in {context.full_name}?',
        yes=yes,
        what="Deleting a label",
    )
    context.client.delete(context.path("labels", label["id"]))
    output.success(f'Label "{label.get("name")}" deleted from {context.full_name}')


# ── clone ────────────────────────────────────────────────────────────────────


@app.command("clone")
@code_command
def label_clone(
    source: str = typer.Argument(
        ..., metavar="SOURCE", help="The Git repository to copy labels from (NAMESPACE/REPO)."
    ),
    force: bool = typer.Option(
        False, "--force", "-f", help="Overwrite labels in the destination Git repository."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Copy the labels of another Git repository into this one.

    Labels whose name already exists are kept unless --force updates their
    color and description.
    """
    destination = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    origin = select_repository(source, account=account, profile=profile, feature=FEATURE)
    existing = {str(label.get("name", "")).casefold(): label for label in _all_labels(destination)}
    copied = 0
    labels = _all_labels(origin)
    for label in labels:
        payload = {
            "name": label["name"],
            "color": label["color"],
            "description": label.get("description") or "",
        }
        present = existing.get(str(label["name"]).casefold())
        if present is None:
            _create(destination, payload)
            copied += 1
        elif force:
            destination.client.patch(
                destination.path("labels", present["id"]),
                json={"color": payload["color"], "description": payload["description"]},
            )
            copied += 1
    message = f"{copied} labels{'' if copied == len(labels) else f' of {len(labels)}'}"
    text = f"Cloned {message} from {origin.full_name} to {destination.full_name}"
    if copied == len(labels):
        output.success(text)
    else:
        output.warn(text)
        output.note("Labels that already exist were kept; pass --force to overwrite them.")
