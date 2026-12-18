"""What a `rvs secrets` command works on: project, environment, folder paths, and account.

There is no default environment. Flags select first; otherwise a trusted
``rvs.toml`` link does; otherwise the command stops with ``SelectionRequired``.
Selectors are sent to the API as strings in request bodies, never in URLs.
"""

import os
import re
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .. import config as cfg_mod
from ..identity import COMMAND
from .errors import (
    PATH_INVALID,
    SELECTION_INVALID,
    SELECTION_REQUIRED,
    usage_error,
)


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .api import Credential
    from .link import Link
    from .trust import TrustEntry


PROJECT_NAME_RE = re.compile(r"^[a-z](?:[a-z0-9]|-(?=[a-z0-9])){0,63}$")
ENVIRONMENT_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
NAMESPACE_NAME_RE = re.compile(r"^[A-Za-z](?:[A-Za-z0-9-]{1,62}[A-Za-z0-9])?$")
FOLDER_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_FOLDER_DEPTH = 20
ROOT_PATH = "/"
_WINDOWS_FILE_PATH = re.compile(r"^[A-Za-z]:[\\/]")

FLAG = "flag"
LINK = "link"
DEFAULT = "default"

ACCOUNT_REF_ENV = "RVS_ACCOUNT_REF"


def normalize_path(value: str, *, option: str = "--path") -> str:
    """Return the canonical folder path (``/`` or ``/a/b``), or stop with ``PathInvalid``.

    One leading and one trailing ``/`` are stripped and the rest is split on
    ``/``. Empty, ``.`` and ``..`` segments, segments outside the folder
    grammar, and more than 20 levels are refused.
    """
    if sys.platform == "win32" and _WINDOWS_FILE_PATH.match(value):
        raise usage_error(
            f"{option} received a Windows file path ({value}). Git Bash rewrites arguments "
            "that start with '/'. Write the path without the leading slash (api), or set "
            "MSYS_NO_PATHCONV=1.",
            code=PATH_INVALID,
        )
    if value == ROOT_PATH:
        return ROOT_PATH
    stripped = value.removeprefix("/").removesuffix("/")
    segments = stripped.split("/")
    if len(segments) > MAX_FOLDER_DEPTH:
        raise usage_error(f"{option} is deeper than {MAX_FOLDER_DEPTH} folders.", code=PATH_INVALID)
    if not all(FOLDER_SEGMENT_RE.fullmatch(segment) for segment in segments):
        raise usage_error(
            f"{option} must be / or folder names separated by /, each 1-64 letters, digits, "
            "'_' or '-' (no empty, '.' or '..' parts).",
            code=PATH_INVALID,
        )
    return "/" + "/".join(segments)


def is_project_ref(value: str) -> bool:
    return cfg_mod.SECRET_PROJECT_REF_RE.fullmatch(value) is not None


def is_environment_ref(value: str) -> bool:
    return cfg_mod.SECRET_ENVIRONMENT_REF_RE.fullmatch(value) is not None


def validate_project(value: str) -> str:
    """Accept an ``sp_`` ref, ``NAMESPACE/NAME`` (a namespace name or ``in_`` ref), or ``NAME``."""
    if is_project_ref(value) or PROJECT_NAME_RE.fullmatch(value):
        return value
    namespace, separator, name = value.partition("/")
    if (
        separator
        and PROJECT_NAME_RE.fullmatch(name)
        and (cfg_mod.is_internal_namespace_ref(namespace) or NAMESPACE_NAME_RE.fullmatch(namespace))
    ):
        return value
    raise usage_error(
        "--project must be a project reference (sp_...), NAMESPACE/NAME, or NAME.",
        code=SELECTION_INVALID,
    )


def validate_environment(value: str) -> str:
    """Accept an environment slug or an ``se_`` ref."""
    if is_environment_ref(value) or ENVIRONMENT_SLUG_RE.fullmatch(value):
        return value
    raise usage_error(
        "--env must be an environment slug such as dev, or a reference (se_...).",
        code=SELECTION_INVALID,
    )


@dataclass(frozen=True)
class Selection:
    """The project, environment, and folder paths one command reads or writes."""

    project: str
    environment: str
    environment_source: str
    paths: tuple[str, ...]
    path_source: str
    link: Link | None = None
    trust: str | None = None
    trust_entry: TrustEntry | None = field(default=None, compare=False)

    @property
    def environment_label(self) -> str:
        """The environment for messages: the link's display name, else the selector."""
        link = self.link
        if self.environment_source == LINK and link is not None and link.environment_slug:
            return link.environment_slug
        return self.environment


def require_selection(
    *,
    project: str | None,
    environment: str | None,
    paths: Sequence[str] = (),
    discover: Callable[[], Link | None],
    require_trust: Callable[[Link], tuple[str, TrustEntry | None]],
) -> Selection:
    """Choose what a command works on: flags, then a trusted link, else stop.

    ``--project`` needs ``--env``; a link is used only after ``require_trust``
    accepts it, whatever the credential. ``--env`` on a linked command keeps the
    linked project and replaces the environment (``environment_source: flag``).
    """
    normalized = tuple(normalize_path(path) for path in paths)
    if project is not None:
        validate_project(project)
        if environment is None:
            raise usage_error("--project needs --env.", code=SELECTION_REQUIRED)
        validate_environment(environment)
        return Selection(
            project=project,
            environment=environment,
            environment_source=FLAG,
            paths=normalized or (ROOT_PATH,),
            path_source=FLAG if normalized else DEFAULT,
        )
    if environment is not None:
        validate_environment(environment)
    link = discover()
    if link is None:
        raise usage_error(
            f"No project selected. Pass --project and --env, or run {COMMAND} secrets init.",
            code=SELECTION_REQUIRED,
        )
    trust, entry = require_trust(link)
    return Selection(
        project=link.project,
        environment=environment if environment is not None else link.environment,
        environment_source=FLAG if environment is not None else LINK,
        paths=normalized or (link.path,),
        path_source=FLAG if normalized else LINK,
        link=link,
        trust=trust,
        trust_entry=entry,
    )


# ── the acting account ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ActingAccount:
    """The account a request acts for, and its typed handle when known locally."""

    ref: str | None
    name: str | None = None


def cached_account_name(profile: str, account_ref: str | None) -> str | None:
    """Return an account's typed handle from the profile's cache, without a request."""
    if not account_ref:
        return None
    from ..account.handles import typed_handle

    try:
        cached = cfg_mod.load().profiles.get(profile)
        account = cached.accounts.get(account_ref) if cached is not None else None
        if account is None or not account.account_handle:
            return None
        return typed_handle(account.account_type, account.account_handle)
    except cfg_mod.ConfigError, ValueError:
        return None


def acting_account(
    credential: Credential,
    *,
    account: str | None = None,
    account_ref: str | None = None,
    trust_entry: TrustEntry | None = None,
) -> ActingAccount:
    """Return the ``account_ref`` to send, found without an extra request where possible.

    1. ``--account-ref``, then ``--account NAME`` (one account lookup), then
       ``RVS_ACCOUNT_REF``;
    2. a device session steered by a trusted link: the account recorded when
       the link was trusted, if it was trusted under the active profile;
    3. a device session otherwise: the profile's acting account;
    4. a token or CI workload session: nothing, so the credential's own account
       applies.
    """
    profile = credential.profile
    if account is not None and account_ref is not None:
        raise usage_error("Pass --account or --account-ref, not both.", code=SELECTION_INVALID)
    if account_ref is not None:
        if not account_ref.strip():
            raise usage_error("--account-ref cannot be empty.", code=SELECTION_INVALID)
        return ActingAccount(account_ref, cached_account_name(profile, account_ref))
    if account is not None:
        from ..account.commands import (
            accounts,
            match_account,
            payload_display_name,
            resolve_account,
        )

        # A token or CI workload writes nothing under the rvs home, so its lookup
        # is not cached in the profile.
        item = (
            match_account(accounts(profile), account)
            if credential.automation
            else resolve_account(account, profile)
        )
        return ActingAccount(str(item["ref"]), payload_display_name(item))
    explicit = os.environ.get(ACCOUNT_REF_ENV, "").strip()
    if explicit:
        return ActingAccount(explicit, cached_account_name(profile, explicit))
    if credential.automation:
        return ActingAccount(None)
    if trust_entry is not None and trust_entry.profile == profile and trust_entry.account:
        return ActingAccount(trust_entry.account, cached_account_name(profile, trust_entry.account))
    ref = cfg_mod.current_account_ref(profile)
    return ActingAccount(ref, cached_account_name(profile, ref))


__all__ = [
    "DEFAULT",
    "FLAG",
    "LINK",
    "ROOT_PATH",
    "ActingAccount",
    "Selection",
    "acting_account",
    "normalize_path",
    "require_selection",
    "validate_environment",
    "validate_project",
]
