"""The secrets management API as `rvs secrets` uses it.

Every call goes through :class:`rvs.client.ApiClient`, so the control
credential comes from one place: ``RVS_TOKEN`` (a personal or organization
access token, or an automation token), a CI workload session exchanged from
``RVS_WORKLOAD``, or the profile's signed-in session, with ``RVS_AUTH`` pinning
the source. URLs carry only references, ``account_ref``, and paging; names,
keys, folder paths, and values travel in JSON bodies.

Paged reads follow ``next_cursor`` to the end. A bundle or a listing is pinned
to the revisions its first page saw; when a write lands between pages the
service answers ``SnapshotChanged`` and the read starts again from the first
page. Answers may carry fields and values rvs does not know; they are ignored.
"""

import dataclasses
import os
import re
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..api import secrets_path
from .errors import (
    KEY_INVALID,
    SNAPSHOT_CHANGED,
    ErrorContext,
    invalid_response,
    permission_prompt,
    usage_error,
)


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from ..client import ApiClient, ApiError
    from ..permissions import PermissionPrompt, PermissionRequest
    from .selection import Selection


# Credential kinds as secrets management answers name them, from the token prefix.
TOKEN_KINDS = (
    ("rvs_ust", "personal_pat"),
    ("rvs_uot", "org_pat"),
    ("rvs_oat", "organization_workload"),
)
CLI_SESSION = "cli_session"
# What rvs says it is in the audit record of a change set or a bundle read.
CLIENT_NAME = "rvs"
PAGE_LIMIT = 100
DEFAULT_PAGE_LIMIT = 50
MAX_PICKER_PROJECTS = 100
MAX_BUNDLE_PATHS = 20
MAX_BUNDLE_KEYS = 50
# A paged bundle or listing starts again after ``SnapshotChanged`` this many times.
MAX_SNAPSHOT_RESTARTS = 3
# A paged read that yields this many pages without ending is treated as broken.
MAX_PAGES = 1_000
# The optional feature that accepts templates and includes (``GET /meta``).
COMPOSITION_FEATURE = "composition"
# Secret names, values, and comments as the service accepts them.
SECRET_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,254}$")
MAX_VALUE_BYTES = 65_536
MAX_COMMENT_CHARACTERS = 10_000


@dataclass(frozen=True)
class Credential:
    """Which control credential a command uses, without the credential itself.

    ``source`` is ``token``, ``oidc`` (a CI workload session), or ``session``.
    ``kind`` comes from the token prefix or the profile; a CI workload session's
    kind is only known from a ``resolve`` answer, so it starts as ``None``.
    """

    source: str
    kind: str | None
    profile: str

    @property
    def automation(self) -> bool:
        return self.source != "session"


def current_credential(profile: str | None = None) -> Credential:
    """Describe the control credential the next request will use."""
    from .. import config as cfg_mod
    from ..auth import control

    name = profile or cfg_mod.current_profile_name()
    source = control.credential_source()
    if source == control.TOKEN:
        token = os.environ.get(control.ENV_TOKEN, "")
        kind = next((kind for prefix, kind in TOKEN_KINDS if token.startswith(prefix)), None)
        return Credential(source=source, kind=kind, profile=name)
    if source == control.OIDC:
        return Credential(source=source, kind=None, profile=name)
    return Credential(source=source, kind=CLI_SESSION, profile=name)


def new_idempotency_key() -> str:
    """Return a fresh idempotency key: a hyphenated UUID4.

    One key names one logical write. Every retry of that request sends the same
    body, so the service replays the first answer instead of writing twice; a
    changed body gets a new key.
    """
    return str(uuid.uuid4())


def client_body(action: str | None = None) -> dict[str, str]:
    """What rvs declares it is and does, for the audit: ``{"name": "rvs", "action": ...}``."""
    body = {"name": CLIENT_NAME}
    if action:
        body["action"] = action
    return body


def selection_body(selection: Selection) -> dict[str, Any]:
    """The project and environment a request names, and where the environment came from."""
    return {
        "project": selection.project,
        "environment": selection.environment,
        "environment_source": selection.environment_source,
    }


def bundle_body(
    selection: Selection,
    *,
    action: str,
    recursive: bool,
    keys: Sequence[str] | None = None,
    includes: bool = True,
    expand: bool = True,
    cursor: str | None = None,
    if_none_match: str | None = None,
) -> dict[str, Any]:
    """One page of a bundle read of the selected folders; ``action`` is recorded in audit.

    ``includes`` adds the keys of the folders each selected folder includes;
    ``expand`` replaces the references of templates with their targets' values.
    ``cursor`` asks for a later page; ``if_none_match`` (a page's ETag) gets
    ``not_modified`` instead of values when nothing the page covers changed.
    """
    body: dict[str, Any] = {
        **selection_body(selection),
        "paths": list(selection.paths),
        "recursive": recursive,
        "includes": includes,
        "expand": expand,
        "client": client_body(action),
    }
    if keys is not None:
        body["keys"] = list(keys)
    if cursor is not None:
        body["cursor"] = cursor
    if if_none_match is not None:
        body["if_none_match"] = if_none_match
    return body


def secret_body(selection: Selection, key: str) -> dict[str, Any]:
    """One secret: the first selected folder and its name."""
    return {**selection_body(selection), "path": selection.paths[0], "key": key}


@dataclass(frozen=True)
class BundleEntry:
    key: str
    value: str
    path: str


@dataclass(frozen=True)
class Bundle:
    """A bundle read: entries, environment and project, and every visited revision.

    ``etag`` names the first page; a read sent with it as ``if_none_match``
    returns ``not_modified`` (and no entries) while nothing it covers changed.
    """

    entries: tuple[BundleEntry, ...]
    environment: dict[str, Any]
    revision: dict[str, Any]
    project: dict[str, Any] = field(default_factory=dict[str, Any])
    etag: str | None = None
    not_modified: bool = False

    @property
    def environment_slug(self) -> str | None:
        slug = self.environment.get("slug")
        return slug if isinstance(slug, str) and slug else None

    @property
    def environment_ref(self) -> str | None:
        ref = self.environment.get("ref")
        return ref if isinstance(ref, str) and ref else None

    @property
    def project_ref(self) -> str | None:
        ref = self.project.get("ref")
        return ref if isinstance(ref, str) and ref else None

    def pairs(self) -> list[tuple[str, str]]:
        return [(entry.key, entry.value) for entry in self.entries]


def check_key(key: str) -> str:
    """Refuse a KEY argument that is not a secret name; exit status 2."""
    if SECRET_KEY_RE.fullmatch(key) is None:
        raise usage_error(
            "KEY must be a secret name: up to 255 letters, digits, '_', '.' or '-', "
            "starting with a letter or '_'.",
            code=KEY_INVALID,
        )
    return key


def _is_text(value: str) -> bool:
    """Whether *value* encodes as UTF-8: a JSON escape can spell half a surrogate pair."""
    if value.isascii():
        return True
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


@dataclass(frozen=True)
class BundlePage:
    """One page of a bundle answer, checked."""

    bundle: Bundle
    next_cursor: str | None


def _revision_map(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _cursor(payload: dict[str, Any], what: str) -> str | None:
    cursor = payload.get("next_cursor")
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise invalid_response(what)
    return cursor


def parse_bundle_page(payload: dict[str, Any]) -> BundlePage:
    """Check one bundle page's shape; messages never contain a value."""
    etag = payload.get("etag")
    etag = etag if isinstance(etag, str) and etag else None
    if payload.get("not_modified") is True:
        bundle = Bundle(
            entries=(),
            environment={},
            revision=_revision_map(payload.get("revision")),
            etag=etag,
            not_modified=True,
        )
        return BundlePage(bundle, None)
    bundle = parse_bundle(payload)
    return BundlePage(bundle, _cursor(payload, "bundle"))


def parse_bundle(payload: dict[str, Any]) -> Bundle:
    """Check a bundle page's entries and names; messages never contain a value."""
    entries = payload.get("items")
    if not isinstance(entries, list):
        raise invalid_response("bundle")
    parsed: list[BundleEntry] = []
    for item in entries:
        if not isinstance(item, dict):
            raise invalid_response("bundle")
        key, value, path = item.get("key"), item.get("value"), item.get("path")
        if (
            not isinstance(key, str)
            or SECRET_KEY_RE.fullmatch(key) is None
            or not isinstance(value, str)
            or "\x00" in value
            or not isinstance(path, str)
            or not _is_text(value)
        ):
            raise invalid_response("bundle")
        parsed.append(BundleEntry(key, value, path))
    environment = payload.get("environment")
    project = payload.get("project")
    etag = payload.get("etag")
    return Bundle(
        entries=tuple(parsed),
        environment=environment if isinstance(environment, dict) else {},
        revision=_revision_map(payload.get("revision")),
        project=project if isinstance(project, dict) else {},
        etag=etag if isinstance(etag, str) and etag else None,
    )


def _object(response: Any) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise invalid_response()
    return payload


# Names a server can still use for fields of project, environment, and listing
# answers. This can go once every Ravenstash API answers with the new ones.
_FORMER_FIELDS = {
    "restricted": "protected",
    "crosses_restriction": "crosses_protection",
    "references_cross_restriction": "references_cross_protection",
}


def _rename_fields(value: Any) -> None:
    if isinstance(value, dict):
        for former, current in _FORMER_FIELDS.items():
            if former in value:
                value.setdefault(current, value.pop(former))
        for item in value.values():
            _rename_fields(item)
    elif isinstance(value, list):
        for item in value:
            _rename_fields(item)


def _with_current_names(answer: dict[str, Any]) -> dict[str, Any]:
    """*answer* with every former field name replaced, at any depth.

    A protected environment is then never taken for one that is not. Bundles
    do not pass here: no command decides anything from their environment.
    """
    _rename_fields(answer)
    return answer


def _snapshot_changed(exc: Exception) -> bool:
    from ..client import ApiError

    return isinstance(exc, ApiError) and exc.code == SNAPSHOT_CHANGED


class SecretsApi:
    """The routes of secrets management, bound to one client and acting account.

    A protected environment can require that the person allows a signed-in
    device in the browser. Every request then asks for that, waits, and is sent
    again (:mod:`rvs.permissions`), unless ``asks_permission`` is false: the
    refusal is then raised like any other. ``context`` names the environments
    in the question.
    """

    def __init__(
        self,
        client: ApiClient,
        *,
        account_ref: str | None = None,
        context: ErrorContext | None = None,
    ) -> None:
        self.client = client
        self.account_ref = account_ref
        self.context = context or ErrorContext()
        self.asks_permission = True
        self._meta: dict[str, Any] | None = None

    @classmethod
    def for_profile(
        cls,
        profile: str | None,
        *,
        account_ref: str | None = None,
        context: ErrorContext | None = None,
    ) -> SecretsApi:
        from ..client import ApiClient

        return cls(ApiClient.from_profile(profile), account_ref=account_ref, context=context)

    def _query(self, **values: object) -> dict[str, object] | None:
        query = {key: value for key, value in values.items() if value is not None}
        if self.account_ref:
            query["account_ref"] = self.account_ref
        return query or None

    def _post(self, *segments: str, body: dict[str, Any], repeatable: bool) -> dict[str, Any]:
        from ..permissions import with_permission

        def send() -> dict[str, Any]:
            return _object(
                self.client.post(
                    secrets_path(*segments), json=body, params=self._query(), idempotent=repeatable
                )
            )

        if not self.asks_permission:
            return send()
        return with_permission(self.client, send, self._permission_prompt)

    def _permission_prompt(self, exc: ApiError, request: PermissionRequest) -> PermissionPrompt:
        # Looking up a name is a request of its own, which never asks in turn.
        self.asks_permission = False
        try:
            return permission_prompt(exc, request, self.context)
        finally:
            self.asks_permission = True

    def _lookup(self, *segments: str, body: dict[str, Any]) -> dict[str, Any]:
        # A POST that only reads, so it follows the retry contract of reads.
        return self._post(*segments, body=body, repeatable=True)

    def _write(self, *segments: str, body: dict[str, Any]) -> dict[str, Any]:
        # Resent on a temporary failure only when an idempotency key makes a
        # repeat safe, or when nothing is written (a dry run).
        repeatable = bool(body.get("idempotency_key")) or body.get("dry_run") is True
        return self._post(*segments, body=body, repeatable=repeatable)

    # ── what the service offers ───────────────────────────────────────────────

    def meta(self) -> dict[str, Any]:
        """``GET /meta``: the optional features turned on and the limits; read once."""
        if self._meta is None:
            self._meta = _object(self.client.get(secrets_path("meta"), params=self._query()))
        return self._meta

    def features(self) -> frozenset[str]:
        """The optional features the service accepts, such as ``composition``."""
        listed = self.meta().get("features")
        if not isinstance(listed, list):
            return frozenset()
        return frozenset(item for item in listed if isinstance(item, str))

    def revisions(self, project: str, environments: Sequence[str] | None = None) -> dict[str, Any]:
        """``POST /revisions``: environment revisions for change detection, never a value.

        A project the caller cannot see, and environments it cannot read
        metadata in, are left out of the answer instead of refused.
        """
        target: dict[str, Any] = {"project": project}
        if environments is not None:
            target["environments"] = list(environments)
        return self._lookup("revisions", body={"targets": [target]})

    # ── projects and environments ─────────────────────────────────────────────

    def projects_page(
        self,
        *,
        namespace_ref: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """One page of visible projects: ``{items[{project, environments}], next_cursor}``."""
        return _with_current_names(
            _object(
                self.client.get(
                    secrets_path("projects"),
                    params=self._query(namespace_ref=namespace_ref, limit=limit, cursor=cursor),
                )
            )
        )

    def projects(
        self, *, namespace_ref: str | None = None, max_items: int | None = None
    ) -> list[dict[str, Any]]:
        """Visible projects across pages, up to *max_items*."""
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            limit = PAGE_LIMIT if max_items is None else min(PAGE_LIMIT, max_items - len(items))
            page = self.projects_page(namespace_ref=namespace_ref, limit=limit, cursor=cursor)
            entries = page.get("items")
            if not isinstance(entries, list):
                raise invalid_response("project list")
            items.extend(item for item in entries if isinstance(item, dict))
            cursor = _cursor(page, "project list")
            if cursor is None:
                return items
            if (max_items is not None and len(items) >= max_items) or cursor in seen:
                return items[:max_items] if max_items is not None else items
            seen.add(cursor)

    def resolve(self, project: str) -> dict[str, Any]:
        """Resolve a project selector with its environments and the caller's access."""
        return _with_current_names(self._lookup("projects", "resolve", body={"project": project}))

    def create_project(
        self,
        *,
        namespace: str,
        name: str,
        description: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "namespace": namespace,
            "name": name,
            "idempotency_key": idempotency_key or new_idempotency_key(),
        }
        if description is not None:
            body["description"] = description
        return _with_current_names(self._write("projects", body=body))

    def create_environment(
        self,
        project_ref: str,
        *,
        slug: str,
        tier: str,
        name: str | None = None,
        position: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "slug": slug,
            "name": name or slug,
            "tier": tier,
            "idempotency_key": idempotency_key or new_idempotency_key(),
        }
        if position is not None:
            body["position"] = position
        return _with_current_names(self._write("projects", project_ref, "environments", body=body))

    # ── metadata and values ───────────────────────────────────────────────────

    def listing(self, body: dict[str, Any]) -> dict[str, Any]:
        """A whole folder listing: every page's keys in ``items``; never a value.

        Folders and includes come in full on every page, so they are taken
        from the first. A write between pages starts the listing again.
        """
        for restart in range(MAX_SNAPSHOT_RESTARTS + 1):
            try:
                return self._listing_pages(body)
            except Exception as exc:
                if not _snapshot_changed(exc) or restart == MAX_SNAPSHOT_RESTARTS:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    def _listing_pages(self, body: dict[str, Any]) -> dict[str, Any]:
        first: dict[str, Any] | None = None
        items: list[Any] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            page = _with_current_names(
                self._lookup("listing", body=body if cursor is None else {**body, "cursor": cursor})
            )
            found = page.get("items")
            if not isinstance(found, list):
                raise invalid_response("listing")
            first = first or page
            items.extend(found)
            cursor = _cursor(page, "listing")
            if cursor is None:
                return {**first, "items": items, "next_cursor": None}
            if cursor in seen:
                raise invalid_response("listing")
            seen.add(cursor)
        raise invalid_response("listing")

    def describe(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._lookup("describe", body=body)

    def bundle(self, body: dict[str, Any]) -> dict[str, Any]:
        """Read one page of values; each page that reaches the service is an audited read."""
        return self._lookup("bundle", body=body)

    def read_bundle(
        self,
        selection: Selection,
        *,
        action: str,
        recursive: bool,
        keys: Sequence[str] | None = None,
        includes: bool = True,
        expand: bool = True,
        if_none_match: str | None = None,
    ) -> Bundle:
        """A whole bundle read of the selection, every page, checked.

        A write between pages answers ``SnapshotChanged``, and the read starts
        again from the first page. With *if_none_match* (the ``etag`` of an
        earlier read) a first page that changed nothing returns a bundle with
        ``not_modified`` set and no entries: nothing was decrypted or audited.
        """

        def body(cursor: str | None, tag: str | None) -> dict[str, Any]:
            return bundle_body(
                selection,
                action=action,
                recursive=recursive,
                keys=keys,
                includes=includes,
                expand=expand,
                cursor=cursor,
                if_none_match=tag,
            )

        for restart in range(MAX_SNAPSHOT_RESTARTS + 1):
            try:
                return self._bundle_pages(body, if_none_match)
            except Exception as exc:
                if not _snapshot_changed(exc) or restart == MAX_SNAPSHOT_RESTARTS:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    def _bundle_pages(
        self, body: Callable[[str | None, str | None], dict[str, Any]], if_none_match: str | None
    ) -> Bundle:
        first = parse_bundle_page(self.bundle(body(None, if_none_match)))
        if first.bundle.not_modified or first.next_cursor is None:
            return first.bundle
        entries = list(first.bundle.entries)
        cursor: str | None = first.next_cursor
        seen = {cursor}
        for _ in range(MAX_PAGES):
            page = parse_bundle_page(self.bundle(body(cursor, None)))
            # Every page is pinned to the revisions of the first.
            if page.bundle.not_modified or page.bundle.revision != first.bundle.revision:
                raise invalid_response("bundle")
            entries.extend(page.bundle.entries)
            cursor = page.next_cursor
            if cursor is None:
                return dataclasses.replace(first.bundle, entries=tuple(entries))
            if cursor in seen:
                raise invalid_response("bundle")
            seen.add(cursor)
        raise invalid_response("bundle")

    def versions(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._lookup("versions", body=body)

    def version_value(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._lookup("versions", "value", body=body)

    # ── change sets ───────────────────────────────────────────────────────────

    def change_set(self, body: dict[str, Any]) -> dict[str, Any]:
        """Apply or preview (``dry_run``) one change set."""
        return self._write("change-sets", body=body)

    def change_sets_page(
        self,
        *,
        project_ref: str,
        environment_ref: str,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return _object(
            self.client.get(
                secrets_path("change-sets"),
                params=self._query(
                    project_ref=project_ref,
                    environment_ref=environment_ref,
                    limit=limit,
                    cursor=cursor,
                ),
            )
        )

    def change_set_show(self, change_set_ref: str) -> dict[str, Any]:
        return _object(
            self.client.get(secrets_path("change-sets", change_set_ref), params=self._query())
        )

    def revert(self, change_set_ref: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._write("change-sets", change_set_ref, "revert", body=body)


__all__ = [
    "CLIENT_NAME",
    "CLI_SESSION",
    "COMPOSITION_FEATURE",
    "Bundle",
    "BundleEntry",
    "BundlePage",
    "Credential",
    "SecretsApi",
    "bundle_body",
    "check_key",
    "client_body",
    "current_credential",
    "new_idempotency_key",
    "parse_bundle",
    "parse_bundle_page",
    "secret_body",
    "selection_body",
]
