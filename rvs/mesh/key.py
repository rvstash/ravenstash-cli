"""`rvs mesh key`: list, create, and revoke a network's registration keys.

Registration keys let a device join a network without a browser, for servers
and CI. They need a Mesh Admin, or a token whose access enrolls devices (role
``enroll``): it creates tagged keys only and lists and revokes the keys it
created. A key's secret is printed once, when it is created; Ravenstash keeps
only a digest of it. `rvs mesh up` needs none of this: it mints its own
one-use key.
"""

from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..code.cli import CodeTyper, confirm, yes_option
from ..identity import COMMAND
from . import client_program, render
from .context import (
    Context,
    account_option,
    context,
    create_registration_key,
    json_option,
    list_keys,
    network_option,
    network_path,
    profile_option,
    resolve_key,
    resolve_network,
)
from .errors import ADMIN_REQUIRED, CodeError, from_api_error, mesh_command


app = CodeTyper(name="key", help="Manage a Mesh network's registration keys.")

TAG_PREFIX = "tag:"


def tag(value: str) -> str:
    """``tag:NAME`` for ``NAME`` or ``tag:NAME``."""
    value = value.strip()
    return value if value.startswith(TAG_PREFIX) else f"{TAG_PREFIX}{value}"


@app.command("list")
@mesh_command
def key_list(
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """List a network's registration keys, used and revoked ones included."""
    as_json = render.use_json(json_output)
    mesh = context(profile, account)
    keys = list_keys(mesh, resolve_network(mesh, network, fetch=False)["ref"])
    if as_json:
        render.print_json(keys)
        return
    if not keys:
        output.note(f"No registration keys. Create one with `{COMMAND} mesh key create`.")
        return
    render.key_table(keys)


@app.command("create")
@mesh_command
def key_create(
    network: str | None = network_option(),
    description: str | None = typer.Option(
        None, "--description", "-d", metavar="TEXT", help="What the key is for."
    ),
    reusable: bool = typer.Option(
        False, "--reusable", help="Let the key register several devices (default: one)."
    ),
    ephemeral: bool = typer.Option(
        False,
        "--ephemeral",
        help="Remove the devices it registers soon after they go offline.",
    ),
    pre_approved: bool = typer.Option(
        False,
        "--pre-approved",
        help="Approve the devices it registers, when the network asks for approval.",
    ),
    tags: list[str] | None = typer.Option(
        None,
        "--tag",
        metavar="TAG",
        help=(
            "Tag the devices it registers (NAME or tag:NAME); repeat for several. A tagged "
            "device belongs to its tags, not to you, and its key does not expire."
        ),
    ),
    expires_in_days: int = typer.Option(
        1, "--expires-in-days", min=1, max=90, metavar="DAYS", help="Days until the key expires."
    ),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Create a registration key and print its secret, once.

    The secret goes to standard output and everything else to standard error,
    so capturing the output in a shell variable keeps only the secret. Give it to
    `rvs-mesh up --auth-key` on the device, with the network's control server as
    --login-server, as the printed command shows.

    The key is revoked with the sign-in or token that created it: when you sign
    out, or the token is revoked or rotated or its access is saved again. Devices
    that joined with it stay. A key created in the web app has no such end.
    """
    as_json = render.use_json(json_output)
    mesh = context(profile, account)
    network_ref = resolve_network(mesh, network, fetch=False)["ref"]
    payload: dict[str, Any] = {
        "reusable": reusable,
        "ephemeral": ephemeral,
        "pre_approved": pre_approved,
        "tags": [tag(value) for value in tags or []],
        "expires_in_days": expires_in_days,
    }
    if description is not None:
        payload["description"] = description
    try:
        created = create_registration_key(mesh, network_ref, payload)
    except ApiError as exc:
        if exc.code == ADMIN_REQUIRED and not payload["tags"]:
            raise _untagged_refused(exc) from exc
        raise
    secret = created.get("secret")
    key = created.get("key")
    if not isinstance(secret, str) or not secret or not isinstance(key, dict):
        raise ValueError("the new registration key has no secret")
    if as_json:
        render.print_json(created)
        return
    output.note(f"Created registration key {key.get('ref')}. Its secret is shown only now.")
    for line in render.key_summary(key):
        output.err_console.print(f"  {output.plain(line)}", markup=False, highlight=False)
    output.note(
        "To join a Linux device, save the secret in a file only root can read (KEY_FILE), "
        f"then run there: {client_program.auth_key_command(_login_server(created))}"
    )
    output.note(_LIFETIME_NOTE)
    output.console.print(secret, markup=False, highlight=False, soft_wrap=True)


# Mesh revokes a key with the credential that created it (a CLI sign-in or a token);
# a key created in a browser session stays until it expires or is revoked.
_LIFETIME_NOTE = (
    f"The key stops working when this sign-in ends (`{COMMAND} auth logout`) or this token "
    "is revoked or rotated or its access is saved again; devices that joined with it stay. "
    "A key created in the web app has no such end."
)


def _untagged_refused(exc: ApiError) -> CodeError:
    """``AdminRequired`` for a key without tags: a token that enrolls devices needs --tag."""
    translated = from_api_error(exc)
    return CodeError(
        translated.message,
        code=ADMIN_REQUIRED,
        hint=(
            "A token that enrolls devices (role enroll in "
            f"`{COMMAND} mesh network list`) creates keys only with --tag."
        ),
        http_status=exc.status_code,
        details=translated.details,
    )


def _login_server(created: dict[str, Any]) -> str | None:
    """The control server the answer names; the key exists already, so a bad one is left out."""
    try:
        return client_program.control_url(created)
    except ValueError:
        return None


@app.command("revoke")
@mesh_command
def key_revoke(
    key: str = typer.Argument(..., metavar="KEY", help="The registration key's mk_... ID."),
    network: str | None = network_option(),
    yes: bool = yes_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Revoke a registration key: it registers no more devices; registered ones stay."""
    as_json = render.use_json(json_output)
    mesh = context(profile, account)
    network_ref = resolve_network(mesh, network, fetch=False)["ref"]
    found = resolve_key(mesh, network_ref, key)
    described = f" ({found['description']})" if found.get("description") else ""
    path = network_path(network_ref, "registration-keys", found["ref"])
    # A revoked key stays readable, as ``revoked``, until Mesh deletes it.
    if found.get("state") == "revoked":
        if as_json:
            render.print_json(found)
            return
        output.note(f"Registration key {found['ref']}{described} is already revoked.")
        return
    confirm(f"Revoke registration key {found['ref']}{described}?", yes=yes, what="Revoking a key")
    mesh.client.delete(path)
    if as_json:
        render.print_json(_revoked(mesh, path, found))
        return
    output.success(f"Revoked registration key {found['ref']}{described}.")


def _revoked(mesh: Context, path: str, found: dict[str, Any]) -> dict[str, Any]:
    """The key as the server shows it after the revocation; *found* when it cannot be read."""
    try:
        shown = mesh.client.get(path).json()
    except ApiError:
        return found
    return shown if isinstance(shown, dict) else found
