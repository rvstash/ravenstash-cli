"""`rvs gpg-key`: the GPG keys of the signed-in person, as `gh gpg-key` manages them.

The routes need an `rvs auth login` device session; adding a key needs one
approved in the browser recently (``428 RecentAuthenticationRequired``
otherwise, printed as the server says it, without starting a login). A
signature verifies only when it names one of the person's verified emails.
"""

from typing import Any

import typer

from .. import output
from ..api import platform_path, segment
from ..identity import COMMAND
from . import fields
from .cli import CodeTyper, confirm, yes_option
from .client import code_client
from .discussion import listing, time_cell
from .errors import CodeError, code_command
from .keyfiles import armored_gpg_public_key, read_key_input
from .paging import list_items


GPG_KEY_NOT_FOUND = "GpgKeyNotFound"

GPG_KEY_FIELDS = fields.field_set(
    "gpg-key",
    {
        "createdAt": fields.key("created_at"),
        "emails": lambda key: [
            {"email": item.get("email"), "verified": bool(item.get("verified"))}
            for item in key.get("emails") or []
            if isinstance(item, dict)
        ],
        "expiresAt": fields.key("expires_at"),
        "id": fields.key("ref"),
        "keyAlgorithm": fields.key("key_algorithm"),
        "keyCreatedAt": fields.key("key_created_at"),
        "keyId": fields.key("key_id"),
        "primaryFingerprint": fields.key("primary_fingerprint"),
        "revoked": lambda key: bool(key.get("revoked")),
        "subkeyFingerprints": lambda key: list(key.get("subkey_fingerprints") or []),
    },
)

app = CodeTyper(
    name="gpg-key",
    help="Manage the GPG keys you sign commits and tags with.",
)


def _keys_path(*parts: str) -> str:
    return platform_path("/".join(["gpg-keys", *(segment(part) for part in parts)]))


def _list_keys() -> list[dict[str, Any]]:
    return list_items(code_client(), _keys_path(), limit=None)


def _hex(value: str) -> str:
    return "".join(value.split()).lower().removeprefix("0x")


def _find(keys: list[dict[str, Any]], selector: str) -> dict[str, Any] | None:
    wanted = selector.strip()
    digits = _hex(wanted)
    for key in keys:
        if key.get("ref") == wanted:
            return key
        if digits and digits in {
            _hex(str(key.get("key_id") or "")),
            _hex(str(key.get("primary_fingerprint") or "")),
        }:
            return key
    return None


def _emails(key: dict[str, Any]) -> str:
    items = [item for item in key.get("emails") or [] if isinstance(item, dict)]
    return ", ".join(
        f"{item.get('email')}" + ("" if item.get("verified") else " (not verified)")
        for item in items
    )


@app.command("add")
@code_command
def gpg_key_add(
    key_file: str | None = typer.Argument(
        None, metavar="KEY-FILE", help="Armored public key file, or - to read stdin."
    ),
) -> None:
    """Add a GPG public key to your account.

    Export it with `gpg --armor --export KEY-ID`. Secret keys are refused
    before anything is sent.
    """
    selection = fields.selection(None, GPG_KEY_FIELDS)
    armored = armored_gpg_public_key(read_key_input(key_file, what="GPG public key"))
    key = code_client().post(_keys_path(), json={"armored_public_key": armored}).json()
    if selection.active:
        selection.emit(key)
        return
    output.success(f"Added GPG key {key.get('key_id')} ({key.get('ref')}) to your account.")
    output.kv(
        {
            "Fingerprint": key.get("primary_fingerprint"),
            "Algorithm": key.get("key_algorithm"),
            "Emails": _emails(key),
            "Expires": output.utc_time(key.get("expires_at")) or "never",
        }
    )
    if any(isinstance(item, dict) and not item.get("verified") for item in key.get("emails") or []):
        output.note("Signatures verify only for the verified emails of your account.")


@app.command("list")
@code_command
def gpg_key_list(json_fields: str | None = fields.json_option()) -> None:
    """List the GPG keys in your account."""
    selection = fields.selection(json_fields, GPG_KEY_FIELDS)
    keys = _list_keys()
    if selection.active:
        selection.emit_list(keys)
        return
    if not keys:
        output.note(f"No GPG keys in your account. Add one with `{COMMAND} gpg-key add`.")
        return
    listing(
        ["KEY ID", "ID", "EMAILS", "ALGORITHM", "ADDED", "EXPIRES"],
        [
            [
                str(key.get("key_id") or ""),
                str(key.get("ref") or ""),
                _emails(key),
                str(key.get("key_algorithm") or ""),
                time_cell(key.get("created_at"), output.utc_time),
                "revoked"
                if key.get("revoked")
                else time_cell(key.get("expires_at"), output.utc_time) or "never",
            ]
            for key in keys
        ],
    )


@app.command("delete")
@code_command
def gpg_key_delete(
    key_ref: str = typer.Argument(
        ..., metavar="KEY", help="The key ID, primary fingerprint, or ID (gk_...)."
    ),
    yes: bool = yes_option(),
    compromised: bool = typer.Option(
        False,
        "--compromised",
        help="The key leaked: commits and tags it signed, earlier ones too, stop being verified.",
    ),
) -> None:
    """Delete a GPG key from your account."""
    key = _find(_list_keys(), key_ref)
    if key is None:
        raise CodeError(
            f"No GPG key {key_ref} in your account.",
            code=GPG_KEY_NOT_FOUND,
            hint=f"Run `{COMMAND} gpg-key list` to see them.",
        )
    label = f"{key.get('key_id')} ({key['ref']})"
    confirm(f"Delete GPG key {label}?", yes=yes, what="Deleting a GPG key")
    params = {"compromised": "true"} if compromised else None
    code_client().delete(_keys_path(key["ref"]), params=params)
    if output.is_json():
        fields.print_json(GPG_KEY_FIELDS.project(key))
        return
    output.success(f"Deleted GPG key {label} from your account.")


# gh's alias.
app.command("ls", hidden=True)(gpg_key_list)
