"""`rvs ssh-key`: the SSH keys of the signed-in person, as `gh ssh-key` manages them.

The routes need an `rvs auth login` device session; adding a key needs one
approved in the browser recently (``428 RecentAuthenticationRequired``
otherwise, printed as the server says it, without starting a login).
"""

from typing import Any

import typer

from .. import output
from ..api import platform_path, segment
from . import fields
from .cli import CodeTyper, confirm, yes_option
from .client import code_client
from .errors import CodeError, UsageError, code_command
from .keyfiles import default_title, parse_ssh_public_key, read_key_input
from .paging import list_items


USAGES = ("authentication", "signing", "both")
SSH_KEY_NOT_FOUND = "SshKeyNotFound"

SSH_KEY_FIELDS = fields.field_set(
    "ssh-key",
    {
        "createdAt": fields.key("created_at"),
        "fingerprint": fields.key("fingerprint"),
        "id": fields.key("ref"),
        "keyBits": fields.key("key_bits"),
        "keyType": fields.key("key_type"),
        "lastUsedAt": fields.key("last_used_at"),
        "title": fields.key("title"),
        "usage": fields.key("usage"),
    },
)

app = CodeTyper(
    name="ssh-key",
    help="Manage the SSH keys you use for Git over SSH and for signing commits and tags.",
)


def _keys_path(*parts: str) -> str:
    return platform_path("/".join(["ssh-keys", *(segment(part) for part in parts)]))


def _list_keys() -> list[dict[str, Any]]:
    return list_items(code_client(), _keys_path(), limit=None)


def _find(keys: list[dict[str, Any]], selector: str) -> dict[str, Any] | None:
    wanted = selector.strip()
    fingerprint = wanted if wanted.startswith("SHA256:") else f"SHA256:{wanted}"
    for key in keys:
        if key.get("ref") == wanted or key.get("fingerprint") == fingerprint:
            return key
    return None


@app.command("add")
@code_command
def ssh_key_add(
    key_file: str | None = typer.Argument(
        None, metavar="KEY-FILE", help="Public key file (.pub), or - to read stdin."
    ),
    title: str | None = typer.Option(
        None, "--title", "-t", help="Title for the key (default: its comment, else host name)."
    ),
    usage: str = typer.Option(
        "authentication",
        "--type",
        metavar="TYPE",
        help="What the key does: authentication, signing, or both.",
    ),
) -> None:
    """Add an SSH public key to your account.

    Private keys are refused before anything is sent. Prints the SHA-256
    fingerprint computed here and the one Ravenstash computed.
    """
    if usage not in USAGES:
        raise UsageError(
            f'Invalid value for --type: "{usage}"; valid values are {", ".join(USAGES)}.',
            details={"values": list(USAGES)},
        )
    selection = fields.selection(None, SSH_KEY_FIELDS)
    public_key = parse_ssh_public_key(read_key_input(key_file, what="public key"))
    payload = {
        "public_key": public_key.line,
        "title": title if title is not None else default_title(public_key.comment),
        "usage": usage,
    }
    key = code_client().post(_keys_path(), json=payload).json()
    server_fingerprint = key.get("fingerprint")
    if server_fingerprint != public_key.fingerprint:
        output.warn(
            f"Ravenstash reports fingerprint {server_fingerprint}, not "
            f"{public_key.fingerprint} as computed here; check the key in your account."
        )
    if selection.active:
        selection.emit(key)
        return
    output.success(f'Added SSH key "{key.get("title")}" ({key.get("ref")}) to your account.')
    output.kv(
        {
            "Fingerprint (local)": public_key.fingerprint,
            "Fingerprint (Ravenstash)": server_fingerprint,
            "Type": key.get("key_type"),
            "Usage": key.get("usage"),
        }
    )


@app.command("list")
@code_command
def ssh_key_list(json_fields: str | None = fields.json_option()) -> None:
    """List the SSH keys in your account."""
    selection = fields.selection(json_fields, SSH_KEY_FIELDS)
    keys = _list_keys()
    if selection.active:
        selection.emit_list(keys)
        return
    if not keys:
        output.note("No SSH keys in your account. Add one with `rvs ssh-key add`.")
        return
    output.table(
        ["Title", "ID", "Fingerprint", "Type", "Usage", "Added", "Last used"],
        [
            [
                str(key.get("title") or ""),
                str(key.get("ref") or ""),
                str(key.get("fingerprint") or ""),
                str(key.get("key_type") or ""),
                str(key.get("usage") or ""),
                output.utc_time(key.get("created_at")) or "",
                output.utc_time(key.get("last_used_at")) or "never",
            ]
            for key in keys
        ],
    )


@app.command("delete")
@code_command
def ssh_key_delete(
    key_ref: str = typer.Argument(
        ..., metavar="KEY", help="The key's ID (uk_...) or SHA-256 fingerprint."
    ),
    yes: bool = yes_option(),
    compromised: bool = typer.Option(
        False,
        "--compromised",
        help="The key leaked: commits and tags it signed, earlier ones too, stop being verified.",
    ),
) -> None:
    """Delete an SSH key from your account."""
    key = _find(_list_keys(), key_ref)
    if key is None:
        raise CodeError(
            f"No SSH key {key_ref} in your account.",
            code=SSH_KEY_NOT_FOUND,
            hint="Run `rvs ssh-key list` to see them.",
        )
    label = f'"{key.get("title")}" ({key["ref"]})'
    confirm(f"Delete SSH key {label}?", yes=yes, what="Deleting an SSH key")
    params = {"compromised": "true"} if compromised else None
    code_client().delete(_keys_path(key["ref"]), params=params)
    if output.is_json():
        fields.print_json(SSH_KEY_FIELDS.project(key))
        return
    output.success(f"Deleted SSH key {label} from your account.")


# gh's alias.
app.command("ls", hidden=True)(ssh_key_list)
