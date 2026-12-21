"""The API client of `rvs net`, its paths, and what each command acts on.

Networks, devices, and registration keys are named by their stable references
(``nw_...``, ``nd_...``, ``nk_...``) or, for networks and devices, by name.
Names are looked up in the acting account: ``--account`` first; an access
token or CI workload then acts for its own account; otherwise
``RVS_ACCOUNT_REF``, the shell session, or the account chosen with
`rvs account switch`; without any of them, the server's default account of
the sign-in. The account travels only as the ``account_ref`` query parameter.
Calls on an existing network send no account: the server acts for the
network's account. An account the credential cannot act for answers 404, as a
missing network does.

Private Networks' listings are collections (``{items, next_cursor}``); the commands read
every page.

Every write carries an ``idempotency_key``, new for each command run and the
same in every retry of its request, so a retry replays the first answer
instead of changing anything twice (:func:`write`).
"""

import ipaddress
import os
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import typer

from .. import config as cfg_mod
from .. import output
from ..api import collection_all, net_path, platform_path, segment
from ..auth import control
from ..client import ApiClient, ApiError
from ..code.cli import interactive
from ..identity import COMMAND
from .errors import AMBIGUOUS_DEVICE, AMBIGUOUS_NETWORK, NOT_FOUND, CodeError, UsageError


if TYPE_CHECKING:
    from collections.abc import Callable


_REF_ID = r"[23456789abcdefghijkmnpqrstuvwxyz]{8}"
# Private Networks' references (nw_, nd_, nk_) take 8 to 12 characters after the prefix:
# devices have 12 today, networks and keys 8.
_NET_REF_ID = r"[23456789abcdefghijkmnpqrstuvwxyz]{8,12}"
NETWORK_REF_RE = re.compile(rf"^nw_{_NET_REF_ID}$")
DEVICE_REF_RE = re.compile(rf"^nd_{_NET_REF_ID}$")
KEY_REF_RE = re.compile(rf"^nk_{_NET_REF_ID}$")
NAMESPACE_REF_RE = re.compile(rf"^in_{_REF_ID}$")
_ACCOUNT_REF_RE = re.compile(rf"^ac_{_REF_ID}$")

NETWORK_HELP = (
    "Private network: its name or its nw_... reference. Default: the account's only "
    "network (asked in a terminal when there are several)."
)
ACCOUNT_HELP = (
    "Account whose networks a network name is looked up in: user:HANDLE, org:HANDLE, "
    f"or a bare handle. Default: the account chosen with `{COMMAND} account switch`."
)


def network_option() -> Any:
    return typer.Option(None, "--network", metavar="NETWORK", help=NETWORK_HELP)


def account_option() -> Any:
    return typer.Option(None, "--account", help=ACCOUNT_HELP)


def profile_option() -> Any:
    return typer.Option(None, "--profile", help=f"{COMMAND} profile to use.")


def json_option() -> Any:
    return typer.Option(False, "--json", help="Print the result as JSON.")


@dataclass(frozen=True)
class Context:
    """The API client of one command, its profile, and the acting account."""

    client: ApiClient
    profile_name: str
    account_ref: str | None


def context(profile: str | None, account: str | None = None) -> Context:
    """The signed-in API client of *profile* and the account names are looked up in."""
    profile_name = profile or cfg_mod.current_profile_name()
    account_ref = selected_account_ref(profile_name, account)
    return Context(net_client(profile_name), profile_name, account_ref)


def net_client(profile: str | None = None) -> ApiClient:
    """Return the signed-in API client of *profile*."""
    return ApiClient.from_profile(profile)


def selected_account_ref(profile_name: str, account: str | None = None) -> str | None:
    """The account names are looked up in, when one is chosen (see the module help)."""
    if account:
        value = account.strip()
        if _ACCOUNT_REF_RE.match(value):
            return value
        from ..account.commands import resolve_account

        return str(resolve_account(value, profile_name)["ref"])
    if control.credential_source() in {control.TOKEN, control.OIDC}:
        return None
    explicit = os.environ.get("RVS_ACCOUNT_REF", "").strip()
    if explicit:
        return explicit
    session = cfg_mod.load_session()
    if session.account_ref and session.profile in {None, profile_name}:
        return session.account_ref
    profile = cfg_mod.load().profiles.get(profile_name)
    return profile.active_account_ref if profile is not None else None


def new_idempotency_key() -> str:
    """A new idempotency key: a hyphenated UUID4, inside the API's 16-128 character grammar."""
    return str(uuid.uuid4())


def write(
    ctx: Context,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    params: dict[str, Any] | None = None,
) -> Any:
    """Send one Private Networks write with a new idempotency key and return its JSON answer.

    The client retries the request on connection errors and on ``429`` and
    ``503`` with the same body, and so the same key: the server then replays the
    first answer (``replayed: true``) instead of running the write again.
    """
    payload = {**(body or {}), "idempotency_key": new_idempotency_key()}
    client = ctx.client
    if method == "POST":
        response = client.post(path, json=payload, params=params, idempotent=True)
    elif method == "PATCH":
        response = client.patch(path, json=payload, params=params, idempotent=True)
    elif method == "PUT":
        response = client.put(path, json=payload, params=params, idempotent=True)
    else:
        raise ValueError(f"not a Private Networks write method: {method}")
    return response.json()


def networks_path() -> str:
    return net_path("networks")


def network_path(network_ref: str, *parts: str) -> str:
    """``/v0/net/networks/<ref>[/<part>...]``; each part is one encoded segment."""
    return net_path("/".join(["networks", segment(network_ref), *(segment(p) for p in parts)]))


def list_all(ctx: Context, path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Every item of the collection at *path*, following ``next_cursor`` to the end."""
    items = collection_all(ctx.client, path, params)
    if not all(isinstance(item, dict) for item in items):
        raise ValueError("the Private Networks listing is not a list of objects")
    return items


# ── Networks ─────────────────────────────────────────────────────────────────


def list_networks(ctx: Context) -> list[dict[str, Any]]:
    params = {"account_ref": ctx.account_ref} if ctx.account_ref else None
    try:
        return list_all(ctx, networks_path(), params)
    except ApiError as exc:
        if exc.status_code != 404 or not ctx.account_ref:
            raise
        raise account_not_found(exc, ctx.account_ref) from None


def account_not_found(exc: ApiError, account_ref: str) -> CodeError:
    """The 404 Private Networks answers for an account the credential cannot act for."""
    return CodeError(
        f"This sign-in or token cannot use Private Networks for account {account_ref}.",
        code=NOT_FOUND,
        hint=(
            "Check --account and RVS_ACCOUNT_REF; an access token or CI workload acts only "
            f"for its own account. Run `{COMMAND} account list` to see your accounts."
        ),
        http_status=exc.status_code,
    )


def label(item: dict[str, Any]) -> str:
    """``name (ref)`` of a network or device."""
    name = item.get("name") or item.get("given_name")
    return f"{name} ({item.get('ref')})" if name else str(item.get("ref"))


def resolve_network(
    ctx: Context,
    selector: str | None,
    *,
    fetch: bool = True,
    prefer: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """The network *selector* names, or the account's only one when it is ``None``.

    An ``nw_...`` reference is read from the server, or with ``fetch=False``
    returned as ``{"ref": ...}`` without a call. Without *selector*, an account
    with several networks gives the one network *prefer* accepts, else asks.
    """
    if selector is not None and NETWORK_REF_RE.match(selector.strip()):
        ref = selector.strip()
        if not fetch:
            return {"ref": ref}
        return ctx.client.get(network_path(ref)).json()
    networks = list_networks(ctx)
    if selector is None:
        if not networks:
            raise CodeError(
                "No private network in this account.",
                code=NOT_FOUND,
                hint=f"Create one with `{COMMAND} net create NAME`, or pass --account.",
            )
        if len(networks) == 1:
            return networks[0]
        preferred = [item for item in networks if prefer is not None and prefer(item)]
        if len(preferred) == 1:
            return preferred[0]
        return choose(
            networks,
            what="network",
            code=AMBIGUOUS_NETWORK,
            hint="Pass --network NAME.",
        )
    wanted = selector.strip().casefold()
    matches = [item for item in networks if str(item.get("name", "")).casefold() == wanted]
    if not matches:
        raise CodeError(
            f"No private network {selector} in this account.",
            code=NOT_FOUND,
            hint=f"Run `{COMMAND} net list` to see them, or pass --account.",
        )
    if len(matches) > 1:
        return choose(matches, what="network", code=AMBIGUOUS_NETWORK, hint="Pass its nw_... ID.")
    return matches[0]


def choose(
    items: list[dict[str, Any]],
    *,
    what: str,
    code: str,
    hint: str,
    describe: Callable[[dict[str, Any]], str] = label,
) -> dict[str, Any]:
    """Ask which of *items* in a terminal; without one, a usage error that lists them."""
    choices = [describe(item) for item in items]
    if not interactive():
        raise UsageError(
            f"Several {what}s match; choose one:",
            code=code,
            hint=hint,
            lines=choices,
            details={"matches": [item.get("ref") for item in items]},
        )
    for number, text in enumerate(choices, start=1):
        output.err_console.print(f"  {number}. {output.plain(text)}", markup=False, highlight=False)
    answer = typer.prompt(f"Which {what}? (1-{len(items)})", err=True)
    try:
        index = int(answer.strip()) - 1
    except ValueError:
        index = -1
    if not 0 <= index < len(items):
        raise UsageError(f'Invalid choice "{answer}".', code=code, hint=hint)
    return items[index]


# ── Devices ──────────────────────────────────────────────────────────────────


def list_devices(ctx: Context, network_ref: str) -> list[dict[str, Any]]:
    return list_all(ctx, network_path(network_ref, "devices"))


def resolve_device(
    ctx: Context, network_ref: str, selector: str, *, fetch: bool = True
) -> dict[str, Any]:
    """The device *selector* names: its ``nd_...`` ID, its name, or one of its addresses.

    An ``nd_...`` ID is read from the server, or with ``fetch=False`` returned
    as ``{"ref": ...}`` without a call.
    """
    wanted = selector.strip()
    if DEVICE_REF_RE.match(wanted):
        if not fetch:
            return {"ref": wanted}
        return ctx.client.get(network_path(network_ref, "devices", wanted)).json()
    devices = list_devices(ctx, network_ref)
    matches = [item for item in devices if item.get("given_name") == wanted.casefold()]
    if not matches:
        address = _address(wanted)
        matches = [
            item
            for item in devices
            if address is not None
            and address in {_address(item.get("ipv4")), _address(item.get("ipv6"))}
        ]
    if not matches:
        raise CodeError(
            f"No device {selector} in this network that you can see.",
            code=NOT_FOUND,
            hint=f"Run `{COMMAND} net device list` to see them.",
        )
    if len(matches) > 1:
        return choose(matches, what="device", code=AMBIGUOUS_DEVICE, hint="Pass its nd_... ID.")
    return matches[0]


def _address(value: object) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """*value* as an IP address, so that ``FDD2::2`` and ``fdd2:0:0::2`` are one address."""
    if not isinstance(value, str):
        return None
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


# ── Registration keys ────────────────────────────────────────────────────────


def list_keys(ctx: Context, network_ref: str) -> list[dict[str, Any]]:
    return list_all(ctx, network_path(network_ref, "registration-keys"))


def resolve_key(ctx: Context, network_ref: str, selector: str) -> dict[str, Any]:
    wanted = selector.strip()
    if not KEY_REF_RE.match(wanted):
        raise UsageError(
            f'Invalid value "{selector}" for KEY: use the registration key\'s nk_... ID.',
            hint=f"Run `{COMMAND} net key list` to see them.",
        )
    try:
        found = ctx.client.get(network_path(network_ref, "registration-keys", wanted)).json()
    except ApiError as exc:
        if exc.status_code != 404:
            raise
        raise CodeError(
            f"No registration key {wanted} in this network.",
            code=NOT_FOUND,
            hint=f"Run `{COMMAND} net key list` to see them.",
        ) from None
    if not isinstance(found, dict):
        raise ValueError("the registration key is not an object")
    return found


def create_registration_key(
    ctx: Context, network_ref: str, body: dict[str, Any], *, mint: bool = False
) -> dict[str, Any]:
    """Create (or, with *mint*, mint) a registration key and return the answer with its secret.

    A replayed answer (``replayed: true``: a retry after the first answer was
    lost) holds no secret, because the server never stores one. That key is
    revoked, so no key whose secret nobody holds stays usable, and one more is created
    under a new idempotency key.
    """
    parts = ("registration-keys", "mint") if mint else ("registration-keys",)
    created = write(ctx, "POST", network_path(network_ref, *parts), body)
    if isinstance(created, dict) and created.get("replayed") is True and not created.get("secret"):
        _revoke_unheld_key(ctx, network_ref, created)
        created = write(ctx, "POST", network_path(network_ref, *parts), body)
    if not isinstance(created, dict):
        raise ValueError("the new registration key is not an object")
    return created


def _revoke_unheld_key(ctx: Context, network_ref: str, created: dict[str, Any]) -> None:
    key = created.get("key")
    ref = key.get("ref") if isinstance(key, dict) else None
    if not isinstance(ref, str) or KEY_REF_RE.match(ref) is None:
        raise ValueError("the replayed registration key has no reference")
    try:
        ctx.client.delete(network_path(network_ref, "registration-keys", ref))
    except ApiError as exc:
        if exc.status_code != 404:
            raise


# ── Namespaces ───────────────────────────────────────────────────────────────


def resolve_namespace(ctx: Context, selector: str | None) -> dict[str, Any]:
    """The internal namespace a new network goes to: by name or ``in_...`` ID.

    Without *selector*, the default namespace of the acting account (else of the
    personal account).
    """
    account_ref = ctx.account_ref
    if (
        selector is None
        and account_ref is None
        and control.credential_source()
        not in {
            control.TOKEN,
            control.OIDC,
        }
    ):
        profile = cfg_mod.load().profiles.get(ctx.profile_name)
        account_ref = profile.account_ref if profile is not None else None
    params = {"account_ref": account_ref} if account_ref else None
    namespaces = [
        item
        for item in collection_all(ctx.client, platform_path("namespaces"), params)
        if item.get("realm") == "internal"
    ]
    if selector is None:
        matches = [item for item in namespaces if item.get("is_default")]
    else:
        wanted = selector.strip()
        matches = [
            item
            for item in namespaces
            if item.get("ref") == wanted
            or str(item.get("name", "")).casefold() == wanted.casefold()
        ]
    if not matches:
        raise CodeError(
            f"No namespace {selector or '(default)'} you can use.",
            code=NOT_FOUND,
            hint="Pass --namespace NAME, or --account for another account.",
        )
    if len(matches) > 1:
        return choose(
            matches,
            what="namespace",
            code="NamespaceAmbiguous",
            hint="Pass --account, or the namespace's in_... ID.",
            describe=lambda item: (
                f"{item.get('name')} ({item.get('ref')}, "
                f"{(item.get('account') or {}).get('handle')})"
            ),
        )
    return matches[0]


__all__ = [
    "Context",
    "account_not_found",
    "account_option",
    "context",
    "create_registration_key",
    "json_option",
    "label",
    "list_all",
    "list_devices",
    "list_keys",
    "list_networks",
    "net_client",
    "network_option",
    "network_path",
    "networks_path",
    "new_idempotency_key",
    "profile_option",
    "resolve_device",
    "resolve_key",
    "resolve_namespace",
    "resolve_network",
    "selected_account_ref",
    "write",
]
