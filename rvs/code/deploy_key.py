"""`rvs code repo deploy-key`: list, add, and delete deploy keys, as `gh repo deploy-key`.

A deploy key is an SSH key with access to one Git repository. gh's ``key``
field is absent: the server never returns a key's public part.
"""

import sys
from pathlib import Path

import typer

from .. import output
from .cli import CodeTyper, account_option, profile_option, repo_option
from .errors import UsageError, code_command
from .fields import JsonSelection, field_set, json_option, key, person
from .fields import selection as json_selection
from .meta import FEATURE_DEPLOY_KEYS
from .paging import list_items
from .selectors import select_repository


app = CodeTyper(name="deploy-key", help="Manage the deploy keys of a Git repository.")

DEPLOY_KEY_FIELDS = field_set(
    "deploy-key",
    {
        "createdAt": key("created_at"),
        "createdBy": lambda item: person(item.get("created_by")),
        "fingerprint": key("fingerprint"),
        "id": key("ref"),
        "keyBits": key("key_bits"),
        "keyType": key("key_type"),
        "lastUsedAt": key("last_used_at"),
        "readOnly": lambda item: bool(item.get("read_only")),
        "title": key("title"),
    },
)


@app.command("list")
@code_command
def deploy_key_list(
    repo: str | None = repo_option(),
    json_fields: str | None = json_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List a Git repository's deploy keys."""
    selection = json_selection(json_fields, DEPLOY_KEY_FIELDS)
    ctx = select_repository(repo, account=account, profile=profile, feature=FEATURE_DEPLOY_KEYS)
    keys = list_items(ctx.client, ctx.path("deploy-keys"), limit=None)
    if selection.active:
        selection.emit_list(keys)
        return
    if not keys:
        output.note(f"No deploy keys in {ctx.full_name}.")
        return
    output.table(
        ["ID", "TITLE", "TYPE", "FINGERPRINT", "ACCESS", "CREATED", "LAST USED"],
        [
            [
                str(item.get("ref")),
                str(item.get("title")),
                str(item.get("key_type")),
                str(item.get("fingerprint")),
                "read-only" if item.get("read_only") else "read-write",
                output.utc_time(item.get("created_at")) or "",
                output.utc_time(item.get("last_used_at")) or "never",
            ]
            for item in keys
        ],
    )


def _read_public_key(key_file: str) -> tuple[str, str]:
    """The public key text and its default title (the key's comment, else the file name)."""
    if key_file == "-":
        text, default_title = sys.stdin.read(), "deploy key"
    else:
        path = Path(key_file)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"Cannot read {key_file}: {exc.strerror or exc}") from exc
        except UnicodeDecodeError as exc:
            raise UsageError(f"{key_file} is not a text public key.") from exc
        default_title = path.stem
    text = text.strip()
    if "PRIVATE KEY" in text:
        raise UsageError(
            f"{key_file} holds a private key.", hint="Pass the public key, such as id_ed25519.pub."
        )
    if not text:
        raise UsageError(f"{key_file} is empty.")
    parts = text.split()
    title = " ".join(parts[2:]) if len(parts) > 2 else default_title
    return text, title


@app.command("add")
@code_command
def deploy_key_add(
    key_file: str = typer.Argument(
        ..., metavar="KEY-FILE", help="Public key file; - reads it from stdin."
    ),
    title: str | None = typer.Option(
        None, "--title", "-t", help="Title of the key (default: the key's comment)."
    ),
    allow_write: bool = typer.Option(
        False, "--allow-write", "-w", help="Let the key push, not only fetch."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Add a deploy key to a Git repository."""
    public_key, default_title = _read_public_key(key_file)
    ctx = select_repository(repo, account=account, profile=profile, feature=FEATURE_DEPLOY_KEYS)
    created = ctx.client.post(
        ctx.path("deploy-keys"),
        json={
            "public_key": public_key,
            "title": (title or default_title)[:100],
            "read_only": not allow_write,
        },
    ).json()
    if output.is_json():
        JsonSelection(DEPLOY_KEY_FIELDS).emit(created)
        return
    output.success(f"Deploy key added to {ctx.full_name}: {created.get('fingerprint')}")


@app.command("delete")
@code_command
def deploy_key_delete(
    key_id: str = typer.Argument(..., metavar="KEY-ID", help="The key's ID from the list."),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Delete a deploy key from a Git repository."""
    ctx = select_repository(repo, account=account, profile=profile, feature=FEATURE_DEPLOY_KEYS)
    ctx.client.delete(ctx.path("deploy-keys", key_id.strip()))
    output.success(f"Deploy key deleted from {ctx.full_name}")
