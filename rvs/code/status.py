"""`rvs code status`: commit statuses, for CI that runs outside Ravenstash.

gh has no such command. ``status set`` is what an outside CI job calls to
report one context on a commit; ``status list`` shows the newest status of each
context on a branch, tag, or commit, with the combined state. The JSON fields
follow gh's names for a status context.
"""

import re

import typer

from .. import output
from . import fields, gitlocal
from .cli import CodeTyper, account_option, profile_option, repo_option
from .errors import UsageError, code_command
from .fields import key, person, upper
from .meta import FEATURE_STATUSES
from .selectors import select_repository


app = CodeTyper(
    name="status",
    help="Set and list commit statuses, for CI that runs outside Ravenstash.",
)

STATES = ("pending", "success", "failure", "error")
_FULL_SHA_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_ABBREVIATED_RE = re.compile(r"^[0-9a-fA-F]{4,63}$")

COMMIT_STATUS_FIELDS = fields.field_set(
    "commit-status",
    {
        "context": key("context"),
        "createdAt": key("created_at"),
        "creator": lambda r: person(r.get("creator")),
        "description": key("description"),
        "isRequired": key("required"),
        "state": lambda r: upper(r.get("state")),
        "targetUrl": key("target_url"),
    },
)


def _full_sha(value: str) -> str:
    """A full commit ID: given as one, or resolved by git in the current checkout."""
    candidate = value.strip()
    if _FULL_SHA_RE.match(candidate):
        return candidate.lower()
    if not candidate.startswith("-") and gitlocal.checkout_root() is not None:
        full = gitlocal.resolve_commit(candidate)
        if full:
            return full
    raise UsageError(
        f"{candidate} is not a full commit ID, and git cannot find it here.",
        hint="Pass the commit's full ID (40 or 64 hexadecimal digits).",
    )


def _ref(value: str) -> str:
    """A branch, tag, or full commit ID; an abbreviated ID or HEAD is expanded by git."""
    candidate = value.strip()
    if not candidate:
        raise UsageError("REF cannot be empty.")
    if (candidate == "HEAD" or _ABBREVIATED_RE.match(candidate)) and (
        gitlocal.checkout_root() is not None
    ):
        full = gitlocal.resolve_commit(candidate)
        if full and (candidate == "HEAD" or full.startswith(candidate.lower())):
            return full
    return candidate


@app.command("set")
@code_command
def set_status(
    sha: str = typer.Argument(
        ..., metavar="SHA", help="The commit: its full ID, or a ref git can find here."
    ),
    state: str = typer.Option(
        ..., "--state", "-s", help="The status: pending, success, failure, or error."
    ),
    context: str = typer.Option(
        ..., "--context", "-c", help="The check's name, such as ci/build; its newest status counts."
    ),
    target_url: str | None = typer.Option(
        None, "--target-url", "-u", help="Where the check's details are."
    ),
    description: str | None = typer.Option(
        None, "--description", "-d", help="A short description (at most 255 characters)."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Set the status of one context on a commit."""
    if state not in STATES:
        raise UsageError(
            f'invalid argument "{state}" for "-s, --state" flag: valid values are '
            "{pending|success|failure|error}"
        )
    if not context.strip():
        raise UsageError("--context cannot be empty.")
    full = _full_sha(sha)
    selected = select_repository(repo, feature=FEATURE_STATUSES, account=account, profile=profile)
    payload: dict[str, str] = {"state": state, "context": context.strip()}
    if target_url is not None:
        payload["target_url"] = target_url
    if description is not None:
        payload["description"] = description
    created = selected.client.post(selected.path("commits", full, "statuses"), json=payload).json()
    if output.is_json():
        fields.JsonSelection(COMMIT_STATUS_FIELDS).emit(created)
        return
    output.success(
        f"Set {created.get('context', context)} to {created.get('state', state)} on "
        f"{full[:7]} in {selected.full_name}"
    )


@app.command("list")
@code_command
def list_statuses(
    ref: str = typer.Argument(..., metavar="REF", help="A branch, a tag, or a commit."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List the newest status of each context on a commit, with the combined state."""
    selection = fields.selection(json_fields, COMMIT_STATUS_FIELDS)
    target = _ref(ref)
    selected = select_repository(repo, feature=FEATURE_STATUSES, account=account, profile=profile)
    combined = selected.client.get(selected.path("commit-status"), params={"ref": target}).json()
    statuses = list(combined.get("statuses") or [])
    if selection.active:
        selection.emit_list(statuses)
        return
    sha = str(combined.get("sha") or target)
    state = combined.get("state")
    if not statuses:
        output.note(f"No commit statuses on {target} ({sha[:7]}) in {selected.full_name}")
        return
    output.console.print(
        output.plain(
            f"{selected.full_name} {sha[:7]}: {state or 'no state'} "
            f"({len(statuses)} context{'s' if len(statuses) != 1 else ''})"
        ),
        markup=False,
        highlight=False,
        soft_wrap=True,
    )
    output.table(
        ["CONTEXT", "STATE", "REQUIRED", "DESCRIPTION", "TARGET URL", "UPDATED"],
        [
            [
                str(item.get("context") or ""),
                str(item.get("state") or ""),
                "yes" if item.get("required") else "",
                str(item.get("description") or ""),
                str(item.get("target_url") or ""),
                output.utc_time(item.get("created_at")) or "",
            ]
            for item in statuses
        ],
    )
