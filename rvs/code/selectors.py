"""Which Git repository a `rvs code` command acts on.

Accepted forms (anything else is a usage error, exit 2):

- ``<namespace>/<repo>``, which the server looks up as the SSH server does: in
  the internal namespaces of the explicitly selected account (``--account``,
  ``RVS_ACCOUNT_REF``, the shell session, `rvs account switch`), else of every
  account the person belongs to, and among global names only when no such
  account has (or had) an internal namespace of that name;
- ``internal:<namespace>/<repo>`` and ``global:<namespace>/<repo>`` (the realm
  prefixes), looked up in that realm only: an internal name as above, a
  global name in every account, since a global name is unique;
- the stable ``in/cr_...`` (internal) and ``gn/cr_...`` (global) forms, and the
  bare ``cr_...`` reference, which is unique across accounts, namespaces, and
  realms and is read with ``GET /v0/code/repositories/{cr_...}``;
- Git URLs on the profile's Git hosts only, with or without ``.git``:
  ``https://HOST/<path>``, ``HOST/<path>``, ``git@HOST:<path>`` and
  ``ssh://git@HOST/<path>``. An HTTPS URL resolves in its host's realm and an
  SSH URL everywhere, as git reaches them, never by the selected account.

Without ``-R`` the Git repository comes from the current checkout's remotes on
a Git host: ``origin`` first, else the only one; several prompt in a terminal
and are ``AmbiguousRepository`` (exit 2) otherwise. Nothing is stored.
"""

import json
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from .. import config as cfg_mod
from .. import output
from ..api import code_path, collection_all, platform_path, segment
from ..auth import control
from ..client import ApiError
from ..identity import COMMAND
from . import errors, fields, gitlocal, hostconfig
from .cli import interactive
from .client import code_client, ref_segments, repository_path
from .errors import UsageError
from .meta import FEATURE_REPOSITORIES, GitHosts, Realm, git_hosts, require_feature


if TYPE_CHECKING:
    from pathlib import Path

    from ..client import ApiClient


_REF_ID = r"[23456789abcdefghijkmnpqrstuvwxyz]{8}"
GIT_REPOSITORY_REF_RE = re.compile(rf"^cr_{_REF_ID}$")
_ACCOUNT_REF_RE = re.compile(rf"^ac_{_REF_ID}$")
_STABLE_PREFIXES: dict[str, Realm] = {"in": "internal", "gn": "global"}
# The realm prefixes: ``internal:NAMESPACE/REPO`` and ``global:NAMESPACE/REPO``.
_REALM_PREFIXES: dict[str, Realm] = {"internal": "internal", "global": "global"}
_SEGMENT_RE = re.compile(r"^[^/\s]+$")
# ``[user@]host:path``: git's SCP-like SSH syntax (no scheme, no slash before the colon).
_SCP_RE = re.compile(
    r"^(?:(?P<user>[^@/\s]+)@)?(?P<host>[^@:/\s\[\]]+|\[[^\]/\s]+\]):(?P<path>.+)$"
)

FORMS_HINT = (
    "Use NAMESPACE/REPO (internal:NAMESPACE/REPO or global:NAMESPACE/REPO for one realm), "
    "the Git repository's cr_... reference (or its in/cr_... or gn/cr_... form), or its "
    "clone URL."
)

# ``ref`` is a bare ``cr_...`` reference; ``stable`` its ``in/`` or ``gn/`` form.
Via = Literal["path", "stable", "ref", "https", "ssh"]


@dataclass(frozen=True)
class RepoSelector:
    """A parsed Git repository selector: the path sent to ``resolve`` and how it was named.

    ``realm`` is the realm a stable form or an HTTPS URL names, or that an
    ``internal:``/``global:`` prefix chose for ``NAMESPACE/REPO``.
    """

    path: str
    via: Via
    realm: Realm | None = None
    # What the person or the remote said, without any credentials.
    display: str = ""

    @property
    def stable(self) -> bool:
        """Whether it names the Git repository by reference (``cr_...``, ``in/cr_...``, ...)."""
        return self.via == "ref" or is_stable_path(self.path)


def is_stable_path(path: str) -> bool:
    prefix, _, ref = path.partition("/")
    return prefix in _STABLE_PREFIXES and GIT_REPOSITORY_REF_RE.match(ref) is not None


def stable_path(repository: dict[str, Any]) -> str:
    """``in/cr_...`` or ``gn/cr_...`` of an API Git repository object."""
    prefix = "gn" if repository["namespace"]["realm"] == "global" else "in"
    return f"{prefix}/{repository['ref']}"


def _repository_path(path: str, *, source: str) -> str:
    """Validate ``<namespace>/<repo>`` or a stable path taken from a selector or URL."""
    candidate = path.strip().strip("/")
    if candidate.endswith(".git"):
        candidate = candidate[: -len(".git")]
    parts = candidate.split("/")
    if len(parts) != 2 or not all(_SEGMENT_RE.match(part) for part in parts):
        raise UsageError(f"{source} does not name a Git repository.", hint=FORMS_HINT)
    namespace, name = parts
    if namespace in _STABLE_PREFIXES and name.startswith("cr_"):
        if GIT_REPOSITORY_REF_RE.match(name) is None:
            raise UsageError(f"{source} is not a valid Git repository reference.", hint=FORMS_HINT)
        return candidate
    if namespace.startswith("cr_") or name.startswith("cr_"):
        raise UsageError(
            f"{source} mixes a reference into a name.",
            hint="Use in/cr_... for an internal or gn/cr_... for a global Git repository.",
        )
    return candidate


def _without_credentials(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.username is None and parsed.password is None:
        return url
    host = parsed.hostname or ""
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return parsed._replace(netloc=netloc).geturl()


def _not_a_git_host(display: str, hosts: GitHosts) -> UsageError:
    return UsageError(
        f"{display} is not on a Ravenstash Git host ({hosts.display()}).",
        hint=FORMS_HINT,
    )


def parse_url(value: str, hosts: GitHosts) -> RepoSelector | None:
    """Parse a Git URL on one of *hosts*; ``None`` when *value* is no URL at all.

    A URL on another host raises :class:`UsageError`.
    """
    text = value.strip()
    if "://" in text:
        display = _without_credentials(text)
        try:
            parsed = urlsplit(text)
            port = parsed.port
        except ValueError:
            raise _not_a_git_host(display, hosts) from None
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower()
        if scheme == "ssh":
            if hostname not in hosts.hostnames():
                raise _not_a_git_host(display, hosts)
            path = _repository_path(parsed.path, source=display)
            return RepoSelector(path, "ssh", None, display)
        realm = hosts.realm_for(scheme, hostname, port)
        if realm is None or parsed.query or parsed.fragment:
            raise _not_a_git_host(display, hosts)
        path = _repository_path(parsed.path, source=display)
        return RepoSelector(path, "https", realm, display)
    scp = _SCP_RE.match(text)
    if scp is not None and not re.match(r"^[A-Za-z]:[\\/]", text):
        hostname = scp.group("host").strip("[]").lower()
        if hostname not in hosts.hostnames():
            raise _not_a_git_host(text, hosts)
        path = _repository_path(scp.group("path"), source=text)
        return RepoSelector(path, "ssh", None, text)
    return None


def _realm_selector(text: str, prefix: str, rest: str) -> RepoSelector:
    """``internal:NAMESPACE/REPO`` or ``global:NAMESPACE/REPO``, or that realm's stable form."""
    realm = _REALM_PREFIXES[prefix]
    path = _repository_path(rest, source=text)
    if is_stable_path(path):
        named = _STABLE_PREFIXES[path.split("/")[0]]
        if named != realm:
            raise UsageError(
                f"{text} puts the {prefix}: prefix on a {named} Git repository reference.",
                hint=f"Use {path} without a prefix.",
            )
        return RepoSelector(path, "stable", realm, text)
    return RepoSelector(path, "path", realm, text)


def parse_selector(value: str, hosts: GitHosts) -> RepoSelector:
    """Parse a ``-R`` value or argument; anything but the accepted forms exits 2."""
    text = value.strip()
    if not text:
        raise UsageError("The Git repository cannot be empty.", hint=FORMS_HINT)
    prefix, colon, rest = text.partition(":")
    if colon and prefix in _REALM_PREFIXES and prefix not in hosts.hostnames():
        return _realm_selector(text, prefix, rest)
    from_url = parse_url(text, hosts)
    if from_url is not None:
        return from_url
    parts = text.strip("/").split("/")
    if len(parts) == 3:
        # gh's HOST/OWNER/REPO: an HTTPS address without its scheme.
        for base in hosts.base_urls():
            if parts[0].lower() == hostconfig.netloc(base):
                return parse_url(f"{base}/{parts[1]}/{parts[2]}", hosts) or RepoSelector(
                    _repository_path("/".join(parts[1:]), source=text), "path"
                )
        raise _not_a_git_host(text, hosts)
    if len(parts) == 1 and parts[0].startswith("cr_"):
        if GIT_REPOSITORY_REF_RE.match(parts[0]) is None:
            raise UsageError(f"{text} is not a valid Git repository reference.", hint=FORMS_HINT)
        return RepoSelector(parts[0], "ref", None, text)
    path = _repository_path(text, source=text)
    if is_stable_path(path):
        return RepoSelector(path, "stable", _STABLE_PREFIXES[path.split("/")[0]], text)
    return RepoSelector(path, "path", None, text)


# ── Acting account ───────────────────────────────────────────────────────────


def selected_account_ref(profile_name: str, account: str | None = None) -> str | None:
    """Return the account a ``NAMESPACE/REPO`` is looked up in, when one is chosen.

    ``--account`` first; an access token or CI workload then lets the server use
    its own account; otherwise ``RVS_ACCOUNT_REF``, the shell session, or the
    account chosen with `rvs account switch`. ``None`` means every account.
    """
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


def _account_label(profile_name: str, account_ref: str) -> str:
    cached = cfg_mod.load().profiles.get(profile_name)
    context = cached.accounts.get(account_ref) if cached is not None else None
    if context is not None and context.account_handle:
        return f"{context.account_handle} ({account_ref})"
    return account_ref


# ── Resolution ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ResolvedRepository:
    repository: dict[str, Any]
    selector: RepoSelector
    canonical_path: str
    redirected: bool = False
    # The remote it was inferred from, when no -R was given.
    remote: str | None = None

    @property
    def ref(self) -> str:
        return str(self.repository["ref"])

    @property
    def full_name(self) -> str:
        return self.canonical_path

    @property
    def realm(self) -> str:
        return str(self.repository["namespace"]["realm"])


def _not_found_hint(selector: RepoSelector, account_ref: str | None, profile_name: str) -> str:
    if selector.via == "ref":
        return "Check the reference and that you can read the Git repository."
    if selector.via != "path":
        return "Check the address and that you can read the Git repository."
    if selector.realm == "global":
        return (
            "Check the name and that you can read it, or use the stable gn/cr_... form or "
            "the clone URL."
        )
    namespace = selector.path.split("/", 1)[0]
    if selector.realm == "internal":
        if account_ref:
            return (
                "It was looked up in the internal namespaces of account "
                f"{_account_label(profile_name, account_ref)} only. Pass --account, run "
                f"`{COMMAND} account switch`, or use the stable in/cr_... form or the clone URL."
            )
        return (
            "Check the name and that you can read it; pass --account, or use the stable "
            "in/cr_... form or the clone URL."
        )
    # The server's search: internal namespaces, then global names only when no
    # account it searched has (or had) an internal namespace of that name.
    if account_ref:
        return (
            "It was looked up in the internal namespaces of account "
            f"{_account_label(profile_name, account_ref)}, and among global names only if "
            f"that account has no internal namespace {namespace}. Use global:{selector.path} "
            f"for a global name, pass --account, run `{COMMAND} account switch`, or use the "
            "stable in/cr_... or gn/cr_... form or the clone URL."
        )
    return (
        "It was looked up in the internal namespaces of your accounts, and among global "
        f"names only if none of them has an internal namespace {namespace}. Check the name "
        f"and that you can read it; use global:{selector.path} for a global name, pass "
        "--account, or use the stable in/cr_... or gn/cr_... form or the clone URL."
    )


def resolve_selector(
    client: ApiClient,
    selector: RepoSelector,
    *,
    account_ref: str | None = None,
    profile_name: str = "default",
) -> ResolvedRepository:
    """Resolve *selector* with one ``GET /v0/code/repositories/resolve``.

    ``account_ref`` applies only to ``NAMESPACE/REPO`` and ``internal:``; an
    HTTPS URL and a realm prefix send their realm, and ``global:`` no account,
    since a global name is unique; SSH URLs and stable forms send neither. A
    bare ``cr_...`` reads the Git repository itself, whichever account and
    realm it is in. For a ``NAMESPACE/REPO`` without a prefix, the server
    decides between internal and global names (see the module documentation);
    rvs never retries it in another realm.
    """
    if selector.via == "ref":
        return _read_by_reference(client, selector, profile_name)
    params: dict[str, str] = {"path": selector.path}
    if selector.via == "path" and account_ref and selector.realm != "global":
        params["account_ref"] = account_ref
    if selector.via in {"path", "https"} and selector.realm is not None:
        params["realm"] = selector.realm
    try:
        payload = client.get(repository_resolve_path(), params=params).json()
    except ApiError as exc:
        raise errors.from_api_error(
            exc, not_found_hint=_not_found_hint(selector, account_ref, profile_name)
        ) from exc
    repository = payload["repository"]
    return ResolvedRepository(
        repository=repository,
        selector=selector,
        canonical_path=str(payload.get("canonical_path") or fields.full_name(repository)),
        redirected=bool(payload.get("redirected")),
    )


def _read_by_reference(
    client: ApiClient, selector: RepoSelector, profile_name: str
) -> ResolvedRepository:
    """``GET /v0/code/repositories/{cr_...}``: a reference never redirects."""
    try:
        repository = client.get(repository_path(selector.path)).json()
    except ApiError as exc:
        raise errors.from_api_error(
            exc, not_found_hint=_not_found_hint(selector, None, profile_name)
        ) from exc
    return ResolvedRepository(
        repository=repository, selector=selector, canonical_path=fields.full_name(repository)
    )


def repository_resolve_path() -> str:
    return code_path("repositories/resolve")


def remote_selectors(
    remotes: list[gitlocal.Remote], hosts: GitHosts
) -> list[tuple[gitlocal.Remote, RepoSelector]]:
    """The remotes whose configured URL is on a Ravenstash Git host, with their selectors."""
    found: list[tuple[gitlocal.Remote, RepoSelector]] = []
    for remote in remotes:
        try:
            selector = parse_url(remote.fetch_url, hosts)
        except UsageError:
            continue
        if selector is not None:
            found.append((remote, selector))
    return found


def infer_selector(hosts: GitHosts, *, cwd: str | Path | None = None) -> tuple[str, RepoSelector]:
    """Pick the Git repository of the checkout's remotes: ``origin``, else the only one."""
    found = gitlocal.remotes(cwd)
    if found is None:
        raise UsageError(
            "Not in a Git checkout; pass -R NAMESPACE/REPO to name the Git repository."
        )
    candidates = [(remote.name, selector) for remote, selector in remote_selectors(found, hosts)]
    if not candidates:
        raise UsageError(
            f"No remote of this checkout is on a Ravenstash Git host ({hosts.display()}).",
            hint="Pass -R NAMESPACE/REPO, or add the clone URL as a remote.",
        )
    for name, selector in candidates:
        if name == "origin":
            return name, selector
    if len(candidates) == 1:
        return candidates[0]
    if interactive():
        from ..interactive import select_index

        index = select_index(
            item_count=len(candidates),
            initial_index=0,
            render=lambda selected: "\n".join(
                f"{'>' if position == selected else ' '} {name} ({selector.display})"
                for position, (name, selector) in enumerate(candidates)
            ),
            unavailable_message="Several remotes are on Ravenstash Git hosts; pass -R.",
        )
        return candidates[index]
    raise UsageError(
        "Several remotes of this checkout are on Ravenstash Git hosts and none is origin.",
        code=errors.AMBIGUOUS_REPOSITORY,
        hint="Pass -R with one of them.",
        details={
            "remotes": [{"name": name, "url": selector.display} for name, selector in candidates]
        },
        lines=[f"{name}: {selector.display}" for name, selector in candidates],
    )


def _cross_account_notice(
    resolved: ResolvedRepository, profile_name: str, acting: str | None
) -> None:
    """Say that a stable form named another account's Git repository, on stderr.

    The wording follows `rvs art`'s notice; stdout stays clean for ``--json``.
    """
    owner = resolved.repository.get("account") or {}
    owner_ref = owner.get("ref")
    if not acting or owner_ref in {None, acting}:
        return
    selector = resolved.selector.display or resolved.selector.path
    label = owner.get("handle") or owner_ref
    message = (
        f"Git repository {selector} belongs to another account: {label} ({owner_ref}). "
        "The selected account is unchanged; the command acts for the owning account."
    )
    if output.is_json():
        output.err_console.print(
            json.dumps(
                {
                    "level": "info",
                    "event": "cross_account_resource",
                    "message": message,
                    "selector": selector,
                    "selected_account_ref": acting,
                    "owner_account_ref": owner_ref,
                    "owner_account": label,
                }
            ),
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
    else:
        output.note(message)


@dataclass(frozen=True)
class RepoContext:
    """The profile, API client, and resolved Git repository a command works with."""

    profile: str
    client: ApiClient
    resolved: ResolvedRepository

    @property
    def repository(self) -> dict[str, Any]:
        return self.resolved.repository

    @property
    def ref(self) -> str:
        return self.resolved.ref

    @property
    def full_name(self) -> str:
        return self.resolved.full_name

    def path(self, *parts: str | int) -> str:
        """``/v0/code/repositories/<ref>/<parts...>`` of this Git repository."""
        return repository_path(self.ref, *parts)

    def ref_path(self, *parts: str | int, ref: str) -> str:
        """:meth:`path` followed by the Git ref *ref*, whose ``/`` stay (a ``{ref:path}`` route)."""
        try:
            tail = ref_segments(ref)
        except ValueError:
            raise UsageError(f"{ref!r} is not a valid Git ref name.") from None
        return f"{self.path(*parts)}/{tail}"


def select_repository(
    repo: str | None,
    *,
    account: str | None = None,
    profile: str | None = None,
    feature: str | None = FEATURE_REPOSITORIES,
    cwd: str | Path | None = None,
) -> RepoContext:
    """Resolve ``-R``/an argument, or the current checkout's remote, to a Git repository.

    *feature* is checked against the server's features first (``FeatureNotEnabled``).
    Prints a note when the name was redirected after a rename, and the
    cross-account notice when a stable form names another account's Git repository.
    """
    profile_name = profile or cfg_mod.current_profile_name()
    if feature is not None:
        require_feature(feature, profile_name)
    hosts = git_hosts(profile_name)
    remote: str | None = None
    if repo:
        selector = parse_selector(repo, hosts)
    else:
        remote, selector = infer_selector(hosts, cwd=cwd)
    client = code_client(profile_name)
    acting = (
        selected_account_ref(profile_name, account)
        if selector.via in {"stable", "ref"}
        or (selector.via == "path" and selector.realm != "global")
        else None
    )
    resolved = resolve_selector(
        client,
        selector,
        account_ref=acting if selector.via == "path" else None,
        profile_name=profile_name,
    )
    if remote is not None:
        resolved = ResolvedRepository(
            resolved.repository,
            resolved.selector,
            resolved.canonical_path,
            resolved.redirected,
            remote,
        )
    if resolved.redirected:
        output.note(f"{selector.path} was renamed; it is now {resolved.canonical_path}.")
    if selector.via in {"stable", "ref"}:
        _cross_account_notice(resolved, profile_name, acting)
    return RepoContext(profile_name, client, resolved)


# ── Namespaces ───────────────────────────────────────────────────────────────


def resolve_namespace(
    client: ApiClient,
    name: str | None,
    *,
    profile_name: str,
    account: str | None = None,
) -> dict[str, Any]:
    """Return the namespace a new Git repository goes to, by name.

    In the selected account when there is one, else among every account's
    namespaces (one match is used; the same name in several accounts asks for
    ``--account``). An internal namespace of that name wins over a global one,
    as for SSH; ``internal:NAME`` and ``global:NAME`` look in one realm only (a
    global namespace is named by its account's handle). Without *name*, the
    default internal namespace of the selected account, else of the personal
    account.
    """
    acting = selected_account_ref(profile_name, account)
    shown = name
    realm: str | None = None
    if name is not None:
        for prefix in _REALM_PREFIXES:
            if name.startswith(f"{prefix}:"):
                realm, name = prefix, name[len(prefix) + 1 :]
        if not name or "/" in name or ":" in name:
            raise UsageError(
                f'Invalid namespace "{shown}": use NAME, internal:NAME or global:NAME.'
            )
    if name is None:
        account_ref = acting or _personal_account_ref(profile_name)
        namespaces = collection_all(
            client, platform_path("namespaces"), {"account_ref": account_ref}
        )
        matches = [
            item
            for item in namespaces
            if item.get("is_default") and item.get("realm") == "internal"
        ]
    else:
        query: dict[str, Any] = {"realm": realm or "all"}
        if acting:
            query["account_ref"] = acting
        namespaces = collection_all(client, platform_path("namespaces"), query)
        matches = [
            item
            for item in namespaces
            if str(item.get("name", "")).casefold() == name.casefold()
            and (acting is None or item["account"]["ref"] == acting)
            and (realm is None or item.get("realm", "internal") == realm)
        ]
        if realm is None and any(item.get("realm", "internal") == "internal" for item in matches):
            matches = [item for item in matches if item.get("realm", "internal") == "internal"]
    if not matches:
        where = f" in account {_account_label(profile_name, acting)}" if acting else ""
        raise errors.CodeError(
            f"No namespace {shown or '(default)'} you can use{where}.",
            code=errors.NOT_FOUND,
            hint=f"Check the name with `{COMMAND} code repo list`, or pass --account.",
        )
    if len(matches) > 1:
        accounts = ", ".join(sorted({str(item["account"]["handle"]) for item in matches}))
        raise errors.CodeError(
            f"Namespace {shown} exists in several of your accounts: {accounts}.",
            code="NamespaceAmbiguous",
            hint=f"Pass --account with one of them, or run `{COMMAND} account switch`.",
            details={
                "matches": [
                    {"namespace_ref": item["ref"], "account_handle": item["account"]["handle"]}
                    for item in matches
                ]
            },
        )
    return matches[0]


NAMESPACE_REF = re.compile(r"(?:in|gn)_[a-z0-9]{8}")


@dataclass(frozen=True)
class NamespaceContext:
    """The profile, API client, and namespace a namespace-level command works with."""

    profile: str
    client: ApiClient
    ref: str
    name: str

    @property
    def full_name(self) -> str:
        """How messages name the namespace: ``namespace NAME``."""
        return f"namespace {self.name}"

    def path(self, *parts: str | int) -> str:
        """``/v0/code/namespaces/<ref>/<parts...>``; each part is one encoded segment."""
        return code_path(
            "/".join(["namespaces", *(segment(str(part)) for part in (self.ref, *parts))])
        )


def select_namespace(
    value: str,
    *,
    account: str | None = None,
    profile: str | None = None,
    feature: str | None = None,
) -> NamespaceContext:
    """Resolve ``NAME``, ``internal:NAME``, ``global:NAME``, or an ``in_``/``gn_`` reference.

    A name is looked up among the namespaces of the selected account, else of
    every account, as a Git repository's namespace is: an internal namespace
    of that name wins over a global name, and ``global:NAME`` names the global
    one. A reference is used as it is.
    """
    profile_name = profile or cfg_mod.current_profile_name()
    if feature is not None:
        require_feature(feature, profile_name)
    client = code_client(profile_name)
    if NAMESPACE_REF.fullmatch(value):
        return NamespaceContext(profile_name, client, value, value)
    realm: str | None = None
    name = value
    for prefix in ("internal", "global"):
        if value.startswith(f"{prefix}:"):
            realm, name = prefix, value[len(prefix) + 1 :]
    if not name or "/" in name:
        raise UsageError(
            f'Invalid value "{value}" for --namespace: use NAME, internal:NAME, global:NAME, '
            "or an in_... or gn_... reference."
        )
    acting = selected_account_ref(profile_name, account)
    query: dict[str, Any] = {"realm": realm or "all"}
    if acting:
        query["account_ref"] = acting
    matches = [
        item
        for item in collection_all(client, platform_path("namespaces"), query)
        if str(item.get("name", "")).casefold() == name.casefold()
        and (realm is None or item.get("realm") == realm)
    ]
    if realm is None and any(item.get("realm") == "internal" for item in matches):
        matches = [item for item in matches if item.get("realm") == "internal"]
    if not matches:
        where = f" in account {_account_label(profile_name, acting)}" if acting else ""
        raise errors.CodeError(
            f"No namespace {value} you can use{where}.",
            code=errors.NOT_FOUND,
            hint=(
                f"Check the name with `{COMMAND} code repo list`, pass --account, "
                "or use its in_... or gn_... reference."
            ),
        )
    if len(matches) > 1:
        accounts = ", ".join(sorted({str(item["account"]["handle"]) for item in matches}))
        raise errors.CodeError(
            f"Namespace {value} exists in several of your accounts: {accounts}.",
            code="NamespaceAmbiguous",
            hint=f"Pass --account with one of them, or run `{COMMAND} account switch`.",
            details={
                "matches": [
                    {"namespace_ref": item["ref"], "account_handle": item["account"]["handle"]}
                    for item in matches
                ]
            },
        )
    found = matches[0]
    label = str(found.get("name") or name)
    return NamespaceContext(
        profile_name,
        client,
        str(found["ref"]),
        f"global:{label}" if found.get("realm") == "global" else label,
    )


def _personal_account_ref(profile_name: str) -> str | None:
    profile = cfg_mod.load().profiles.get(profile_name)
    return profile.account_ref if profile is not None else None
