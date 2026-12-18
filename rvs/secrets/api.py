"""The secrets management API as `rvs secrets` uses it.

Every call goes through :class:`rvs.client.ApiClient`, so the control
credential comes from one place: ``RVS_TOKEN`` (a personal or organization
access token, or an automation token), a CI workload session exchanged from
``RVS_WORKLOAD``, or the profile's signed-in session, with ``RVS_AUTH`` pinning
the source. URLs carry only references, ``account_ref``, and paging; names,
keys, folder paths, and values travel in JSON bodies.
"""

import os
import re
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..api import secrets_path
from .errors import KEY_INVALID, invalid_response, usage_error


if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..client import ApiClient
    from .selection import Selection


# Credential kinds as secrets management names them, from the token prefix.
TOKEN_KINDS = (
    ("rvs_ust", "personal_pat"),
    ("rvs_uot", "org_pat"),
    ("rvs_oat", "workload"),
)
CLI_SESSION = "cli_session"
PAGE_LIMIT = 100
DEFAULT_PAGE_LIMIT = 50
MAX_PICKER_PROJECTS = 100
MAX_BUNDLE_PATHS = 20
MAX_BUNDLE_KEYS = 50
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
    """Return a fresh idempotency key: a hyphenated UUID4."""
    return str(uuid.uuid4())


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
    client_action: str,
    recursive: bool,
    keys: Sequence[str] | None = None,
    includes: bool = True,
    expand: bool = True,
) -> dict[str, Any]:
    """A bundle read of the selected folders; ``client_action`` is recorded in audit.

    ``includes`` adds the keys of the folders each selected folder includes;
    ``expand`` replaces the references of templates with their targets' values.
    """
    return {
        **selection_body(selection),
        "paths": list(selection.paths),
        "recursive": recursive,
        "includes": includes,
        "expand": expand,
        "keys": list(keys) if keys is not None else None,
        "shape": "entries",
        "client_action": client_action,
    }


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
    """A bundle read: entries, environment and project, and every visited revision."""

    entries: tuple[BundleEntry, ...]
    environment: dict[str, Any]
    revision: dict[str, Any]
    project: dict[str, Any] = field(default_factory=dict[str, Any])

    @property
    def environment_slug(self) -> str | None:
        slug = self.environment.get("slug")
        return slug if isinstance(slug, str) and slug else None

    @property
    def environment_ref(self) -> str | None:
        ref = self.environment.get("environment_ref")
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


def parse_bundle(payload: dict[str, Any]) -> Bundle:
    """Check a bundle answer's shape; messages never contain a value."""
    entries = payload.get("entries")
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
    revision = payload.get("revision")
    project = payload.get("project")
    return Bundle(
        entries=tuple(parsed),
        environment=environment if isinstance(environment, dict) else {},
        revision=revision if isinstance(revision, dict) else {},
        project=project if isinstance(project, dict) else {},
    )


def _object(response: Any) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise invalid_response()
    return payload


class SecretsApi:
    """The routes of secrets management, bound to one client and acting account."""

    def __init__(self, client: ApiClient, *, account_ref: str | None = None) -> None:
        self.client = client
        self.account_ref = account_ref

    @classmethod
    def for_profile(cls, profile: str | None, *, account_ref: str | None = None) -> SecretsApi:
        from ..client import ApiClient

        return cls(ApiClient.from_profile(profile), account_ref=account_ref)

    def _query(self, **values: object) -> dict[str, object] | None:
        query = {key: value for key, value in values.items() if value is not None}
        if self.account_ref:
            query["account_ref"] = self.account_ref
        return query or None

    def _lookup(self, *segments: str, body: dict[str, Any]) -> dict[str, Any]:
        # A POST that only reads, so it follows the retry contract of reads.
        return _object(
            self.client.post(
                secrets_path(*segments), json=body, params=self._query(), idempotent=True
            )
        )

    def _write(self, *segments: str, body: dict[str, Any]) -> dict[str, Any]:
        # Resent on a temporary failure only when an idempotency key makes a
        # repeat safe, or when nothing is written (a dry run).
        repeatable = bool(body.get("idempotency_key")) or body.get("dry_run") is True
        return _object(
            self.client.post(
                secrets_path(*segments), json=body, params=self._query(), idempotent=repeatable
            )
        )

    # ── projects and environments ─────────────────────────────────────────────

    def projects_page(
        self,
        *,
        namespace_ref: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """One page of visible projects: ``{projects[{project, environments}], next_cursor}``."""
        return _object(
            self.client.get(
                secrets_path("projects"),
                params=self._query(namespace_ref=namespace_ref, limit=limit, cursor=cursor),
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
            entries = page.get("projects")
            if not isinstance(entries, list):
                raise invalid_response("project list")
            items.extend(item for item in entries if isinstance(item, dict))
            cursor = page.get("next_cursor")
            if not isinstance(cursor, str) or not cursor:
                return items
            if (max_items is not None and len(items) >= max_items) or cursor in seen:
                return items[:max_items] if max_items is not None else items
            seen.add(cursor)

    def resolve(self, project: str) -> dict[str, Any]:
        """Resolve a project selector with its environments and the caller's access."""
        return self._lookup("projects", "resolve", body={"project": project})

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
        return self._write("projects", body=body)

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
        return self._write("projects", project_ref, "environments", body=body)

    # ── metadata and values ───────────────────────────────────────────────────

    def listing(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._lookup("listing", body=body)

    def describe(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._lookup("describe", body=body)

    def bundle(self, body: dict[str, Any]) -> dict[str, Any]:
        """Read values; each attempt that reaches the service is its own audited read."""
        return self._lookup("bundle", body=body)

    def read_bundle(
        self,
        selection: Selection,
        *,
        client_action: str,
        recursive: bool,
        keys: Sequence[str] | None = None,
        includes: bool = True,
        expand: bool = True,
    ) -> Bundle:
        """One bundle read of the selection, checked."""
        body = bundle_body(
            selection,
            client_action=client_action,
            recursive=recursive,
            keys=keys,
            includes=includes,
            expand=expand,
        )
        return parse_bundle(self.bundle(body))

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
    "CLI_SESSION",
    "Bundle",
    "BundleEntry",
    "Credential",
    "SecretsApi",
    "bundle_body",
    "check_key",
    "current_credential",
    "new_idempotency_key",
    "parse_bundle",
    "secret_body",
    "selection_body",
]
