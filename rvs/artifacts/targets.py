"""Artifact-target parsing, resolution, and credential exchange."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, cast

import httpx2 as httpx

from .. import config as cfg_mod
from .. import output
from ..account.commands import acting_account_ref, ensure_active_account
from ..api import (
    artifacts_path,
    collection_all,
    private_mirror_mint_token_path,
    repository_mint_token_path,
)
from ..auth import control
from ..auth.token_format import STATIC_NATIVE_DURATION_SECONDS, validate_public_token
from ..client import ApiClient, ApiError
from .formats import FORMATS, PACKAGE_FORMATS, joined
from .routing import native_path


if TYPE_CHECKING:
    from collections.abc import Callable


PackageFormat = cfg_mod.PackageFormat
PackageOperation = Literal["read", "publish", "delete"]
DEFAULT_OFFICIAL_SOURCES: dict[PackageFormat, str] = {
    "pypi": "pypiorg",
    "npm": "npmjs",
    "maven": "maven-central",
    "cargo": "crates-io",
    "nuget": "nuget-org",
    "go": "go-proxy",
    "composer": "packagist-org",
}


class TargetNotFoundError(ValueError):
    """A mirror target names no mirror of the account."""


@dataclass(frozen=True)
class TargetSpec:
    target_type: cfg_mod.ArtifactTargetType
    selector: str
    namespace_realm: cfg_mod.NamespaceRealm | None = None


@dataclass(frozen=True)
class RegistryContext:
    profile_name: str
    account_ref: str
    kind: cfg_mod.Format
    target: cfg_mod.ArtifactTarget
    read_base_url: str
    push_base_url: str | None
    # Opaque server-issued native path without its outer slashes.
    native_path: str
    token: str = field(repr=False)


_GIT_REPOSITORY_REF_PREFIX = "cr_"


def is_git_repository_reference(value: str) -> bool:
    """Whether *value* is a Git repository's reference: ``cr_...``, ``in/cr_...``, ``gn/cr_...``."""
    parts = value.strip().strip("/").removeprefix(cfg_mod.REPOSITORY_TARGET_PREFIX).split("/")
    if len(parts) == 1:
        return parts[0].startswith(_GIT_REPOSITORY_REF_PREFIX)
    return (
        len(parts) == 2
        and parts[0] in {"in", "gn"}
        and parts[1].startswith(_GIT_REPOSITORY_REF_PREFIX)
    )


def refuse_git_repository_target(value: str) -> None:
    """Stop when a package command is given a Git repository instead of a package repository."""
    if is_git_repository_reference(value):
        output.fatal(
            f"{value.strip()} is a Git repository, not a package repository; "
            "use `rvs code` for Git repositories."
        )


def parse_target(value: str) -> TargetSpec:
    """Parse ``[repo:]namespace/repository``, ``in/ar_...``, or a mirror target."""
    candidate = value.strip().strip("/")
    if not candidate:
        output.fatal("Artifact target cannot be empty.")
    refuse_git_repository_target(candidate)
    if candidate.startswith(cfg_mod.REPOSITORY_TARGET_PREFIX):
        # The canonical repository resource name; a bare repository selector is the default.
        candidate = candidate.removeprefix(cfg_mod.REPOSITORY_TARGET_PREFIX).strip().strip("/")
        if not candidate or ":" in candidate:
            output.fatal("Repository targets must be repo:namespace/repository.")
    if candidate.startswith("mirror:"):
        selector = candidate.removeprefix("mirror:").strip().strip("/")
        target_type: cfg_mod.ArtifactTargetType = "official_mirror"
        namespace_realm = None
    elif candidate.startswith("custom-mirror:"):
        selector = candidate.removeprefix("custom-mirror:").strip().strip("/")
        target_type = "custom_mirror"
        namespace_realm = None
    elif ":" in candidate or candidate.startswith("@"):
        output.fatal(
            "Unknown repository or mirror. Use a name-based target "
            "(namespace/repository), an ID-based target (in/ar_...), mirror:<source>, "
            "or custom-mirror:<name>."
        )
    else:
        selector = candidate
        target_type = "repository"
        namespace_realm = None
    if not selector or (target_type != "repository" and "/" in selector):
        output.fatal("The repository or mirror name is invalid.")
    if target_type == "repository":
        parts = selector.split("/")
        if len(parts) != 2 or not all(parts):
            output.fatal(
                "Repository targets must be name-based (namespace/repository) "
                "or ID-based (in/ar_...)."
            )
        namespace_part, repository_part = parts
        typed = namespace_part.startswith(
            ("in_", "gn_", "ar_", "cr_")
        ) or repository_part.startswith(("in_", "gn_", "ar_", "cr_"))
        if repository_part.startswith("ar_"):
            if namespace_part != "in":
                output.fatal("Internal ID-based targets must use `in/ar_...`.")
            namespace_realm = "internal"
        elif typed:
            output.fatal(
                "Permanent IDs cannot be substituted into a name-based target. "
                "Use in/ar_... for an ID-based target."
            )
    return TargetSpec(
        target_type=target_type,
        selector=selector,
        namespace_realm=namespace_realm,
    )


def _package_kind(kind: str | None) -> PackageFormat | None:
    if kind is None:
        return None
    if kind not in DEFAULT_OFFICIAL_SOURCES:
        output.fatal(f"Private mirrors support only {joined(PACKAGE_FORMATS)}.")
    return cast("PackageFormat", kind)


def token_scope_hint(kind: str | None = None) -> str:
    """Explain a hidden format without revealing whether the repository exists.

    An automation token or CI workload can be limited to selected formats, and
    Ravenstash hides repositories and formats it does not cover.
    """
    if not control.is_automation():
        return ""
    subject = f"the {kind} format" if kind else "these formats"
    if control.credential_source() == control.OIDC:
        return (
            f" Check that the grants of workload {control.workload_ref()} include this "
            f"repository and {subject}."
        )
    return f" Check that RVS_TOKEN includes this repository and {subject}."


def repository_formats(repository: dict) -> tuple[str, ...]:
    """Return the enabled formats of an API ``Repository``."""
    return tuple(item["format"] for item in repository["formats"])


def repository_display_name(repository: dict) -> str:
    return f"{repository['namespace']['name']}/{repository['name']}"


def repository_target_name(repository: dict) -> str:
    """Return the canonical ``repo:namespace/repository`` resource name."""
    return f"{cfg_mod.REPOSITORY_TARGET_PREFIX}{repository_display_name(repository)}"


def remote_public_name(remote: dict) -> str:
    """Return the official source ref or custom name that selects a private mirror."""
    if remote["source_type"] == "official":
        return str(remote.get("official_source_ref") or remote["ref"])
    return str(remote.get("name") or remote["ref"])


def remote_target_name(remote: dict) -> str:
    prefix = "mirror" if remote["source_type"] == "official" else "custom-mirror"
    return f"{prefix}:{remote_public_name(remote)}"


_NAMESPACE_REALMS = ("internal", "global")


def _repository_target(repository: dict) -> cfg_mod.ArtifactTarget:
    namespace = repository["namespace"]
    # The server's value sets are open; never persist a value config loading rejects.
    if namespace["realm"] not in _NAMESPACE_REALMS:
        raise ValueError(f"rvs does not support namespace realm {namespace['realm']!r} yet")
    repository_kinds = repository_formats(repository)
    inferred_kind = (
        repository_kinds[0]
        if len(repository_kinds) == 1 and repository_kinds[0] in FORMATS
        else None
    )
    return cfg_mod.ArtifactTarget(
        target_type="repository",
        account_ref=repository["account"]["ref"],
        stable_selector=f"in/{repository['ref']}",
        display_selector=repository_target_name(repository),
        format=cast("cfg_mod.Format | None", inferred_kind),
        namespace_realm=namespace["realm"],
        namespace_ref=namespace["ref"],
        namespace_name_cache=namespace["name"],
        repository_ref=repository["ref"],
        repository_name_cache=repository["name"],
    )


def _remote_target(remote: dict, target_type: cfg_mod.ArtifactTargetType) -> cfg_mod.ArtifactTarget:
    family = remote["source_type"]
    expected_family = "official" if target_type == "official_mirror" else "custom"
    if family != expected_family:
        raise ValueError(f"Private mirror is {family}, not {expected_family}")
    if remote["format"] not in FORMATS:
        raise ValueError(f"rvs does not support the {remote['format']!r} format yet")
    public_name = remote_public_name(remote)
    prefix = "mirror" if target_type == "official_mirror" else "custom-mirror"
    private_mirror_ref = remote["ref"]
    return cfg_mod.ArtifactTarget(
        target_type=target_type,
        account_ref=remote["account"]["ref"],
        stable_selector=f"{prefix}:{private_mirror_ref}",
        display_selector=f"{prefix}:{public_name}",
        format=cast("cfg_mod.Format", remote["format"]),
        private_mirror_ref=private_mirror_ref,
        mirror_name_cache=public_name,
    )


def matching_private_mirrors(
    remotes: list[dict], target_type: cfg_mod.ArtifactTargetType, selector: str
) -> list[dict]:
    family = "official" if target_type == "official_mirror" else "custom"
    return [
        remote
        for remote in remotes
        if remote["source_type"] == family
        and selector in {remote["ref"], remote_public_name(remote)}
    ]


def is_stable_repository_selector(selector: str) -> bool:
    """Typed references identify resources; readable names stay account-scoped.

    The API validates reference syntax and authorization. Bare repository refs
    are accepted only by repository-management commands.
    """
    parts = selector.split("/")
    return (len(parts) == 1 and parts[0].startswith("ar_")) or (
        len(parts) == 2 and parts[0] == "in" and parts[1].startswith("ar_")
    )


def resolve_repository_entry(
    client: ApiClient,
    selector: str,
    account_ref: str,
    kind: str | None = None,
    *,
    announce_owner: bool = True,
) -> dict:
    """Resolve a repository selector to its API ``Repository``.

    A typed selector may name another account's repository; *announce_owner*
    says so on output, which a project pin does not need on every run.
    """
    stable = is_stable_repository_selector(selector)
    params = {"selector": selector}
    if not stable:
        params["account_ref"] = account_ref
    if kind is not None:
        params["format"] = kind
    try:
        repository = client.get(artifacts_path("repositories/resolve"), params=params).json()
    except ApiError as exc:
        hint = token_scope_hint(kind) if kind is not None else ""
        if exc.status_code != 404 or not hint or not isinstance(exc.detail, str):
            raise
        raise ApiError(exc.status_code, exc.detail.rstrip(".") + "." + hint) from exc
    owner = repository["account"]
    if owner["ref"] != account_ref:
        if not stable:
            output.fatal("The repository belongs to a different account.")
        if announce_owner:
            output.resource_account_hint(selector, account_ref, owner)
    return repository


def resolve_target(
    value: str,
    *,
    profile: str | None = None,
    account_ref: str | None = None,
    kind: str | None = None,
    selected_for: cfg_mod.Format | None = None,
    selection_display: str | None = None,
    announce_owner: bool = True,
) -> tuple[str, cfg_mod.AccountContext, cfg_mod.ArtifactTarget]:
    profile_name, account, target, _ = resolve_target_formats(
        value,
        profile=profile,
        account_ref=account_ref,
        kind=kind,
        selected_for=selected_for,
        selection_display=selection_display,
        announce_owner=announce_owner,
    )
    return profile_name, account, target


def resolve_target_formats(
    value: str,
    *,
    profile: str | None = None,
    account_ref: str | None = None,
    kind: str | None = None,
    selected_for: cfg_mod.Format | None = None,
    selection_display: str | None = None,
    announce_owner: bool = True,
) -> tuple[str, cfg_mod.AccountContext, cfg_mod.ArtifactTarget, tuple[cfg_mod.Format, ...]]:
    """Resolve a target and return the formats it has: a mirror has exactly one.

    *selected_for* names the format whose saved selection is being resolved, so
    a selection that no longer resolves gets a message that says how to fix it.
    """
    spec = parse_target(value)
    profile_name = profile or cfg_mod.current_profile_name()
    if kind is not None and kind not in FORMATS:
        output.fatal(f"Unknown format '{kind}'.")
    if spec.target_type != "repository":
        target_format: str | None = _package_kind(kind)
    else:
        target_format = kind
    client = ApiClient.from_profile(profile_name)
    try:
        if spec.target_type == "repository":
            effective_account_ref = account_ref or acting_account_ref(profile_name)
            if effective_account_ref is None:
                output.fatal("No account is selected. Run `rvs account switch`.")
            repository = resolve_repository_entry(
                client,
                spec.selector,
                effective_account_ref,
                target_format,
                announce_owner=announce_owner,
            )
            account = cfg_mod.cache_account(
                profile=profile_name,
                account=repository["account"],
                activate=False,
            )
            target = _repository_target(repository)
            formats: tuple[cfg_mod.Format, ...] = tuple(
                cast("cfg_mod.Format", item)
                for item in repository_formats(repository)
                if item in FORMATS
            )
        else:
            profile_name, account = ensure_active_account(profile_name, account_ref)
            remotes = collection_all(
                client,
                artifacts_path("private-mirrors"),
                {"account_ref": account.account_ref, "format": target_format},
            )
            matches = matching_private_mirrors(remotes, spec.target_type, spec.selector)
            if not matches:
                raise TargetNotFoundError(f"Package target '{value}' was not found in this account")
            if len(matches) > 1:
                kinds = ", ".join(sorted({str(item["format"]) for item in matches}))
                raise ValueError(
                    f"Package target '{value}' is ambiguous across {kinds}. Pass --format."
                )
            target = _remote_target(matches[0], spec.target_type)
            formats = (cast("cfg_mod.Format", target.format),)
    except (ApiError, KeyError, TypeError, ValueError) as exc:
        if selected_for is not None and (
            isinstance(exc, TargetNotFoundError) or getattr(exc, "status_code", None) == 404
        ):
            output.fatal(
                f"The {selected_for} selection '{selection_display or value}' was not found "
                f"or has no {selected_for} format: {exc} Select another target with "
                f"`rvs art select`, or clear it with `rvs art clear --format {selected_for}`."
            )
        output.fatal_exception(exc)
    return profile_name, account, target, formats


def interactive_session() -> bool:
    """Return whether the CLI acts for a signed-in person rather than automation.

    Every access token and CI workload is treated as automation, so CI keeps
    explicit routing even when the credential belongs to a personal account.
    """
    return not control.is_automation()


def default_mirror_applies(
    account: cfg_mod.AccountContext,
    kind: str,
    operations: tuple[PackageOperation, ...],
) -> bool:
    """Return whether an unselected format may use the default official mirror.

    Only read-only package commands of a personal account in an interactive
    session do: organizations control their members' sources, automation stays
    explicit, mirrors cannot publish, and container images have no mirror.
    """
    return (
        kind in DEFAULT_OFFICIAL_SOURCES
        and set(operations) <= {"read"}
        and account.account_type == "personal"
        and interactive_session()
    )


def pick_default_official(items: list[dict], kind: str, name: Callable[[dict], str]) -> dict | None:
    """Return the item of *kind* that Ravenstash marks as the default official one.

    ``is_default`` is true for the default, false for the others, and absent or
    null from a server that cannot tell; only then is the well-known default
    name of the format used.
    """
    candidates = [item for item in items if item.get("format") == kind]
    marked = [item for item in candidates if item.get("is_default") is True]
    if marked:
        return marked[0]
    if any(item.get("is_default") is not None for item in candidates):
        return None
    fallback = DEFAULT_OFFICIAL_SOURCES.get(cast("PackageFormat", kind))
    return next((item for item in candidates if name(item) == fallback), None)


def default_official_mirror(remotes: list[dict], kind: str) -> dict | None:
    """Return the account's mirror of the default official source for *kind*."""
    official = [item for item in remotes if item.get("source_type") == "official"]
    return pick_default_official(official, kind, remote_public_name)


def default_mirror_target(
    client: ApiClient, account: cfg_mod.AccountContext, kind: str
) -> cfg_mod.ArtifactTarget | None:
    """Look up the account's default official mirror for *kind*; never create one."""
    remotes = collection_all(
        client,
        artifacts_path("private-mirrors"),
        {"account_ref": account.account_ref, "format": kind},
    )
    remote = default_official_mirror(remotes, kind)
    return _remote_target(remote, "official_mirror") if remote is not None else None


def no_selection_message(kind: str, target_flag: str = "--target") -> str:
    if kind == "oci":
        return (
            "Container images and Helm charts need a private repository with the oci "
            "format. Run `rvs art select NAMESPACE/REPOSITORY`, pass --rvs-target, or "
            "create a repository in the Ravenstash dashboard."
        )
    return (
        f"No {kind} repository or mirror is selected. Pass {target_flag} or run `rvs art select`."
    )


def effective_target(
    *,
    kind: str,
    target: str | None = None,
    repo: str | None = None,
    profile: str | None = None,
    account_ref: str | None = None,
    operations: tuple[PackageOperation, ...] = ("read",),
    target_flag: str = "--target",
    announce_owner: bool = True,
) -> tuple[str, cfg_mod.AccountContext, cfg_mod.ArtifactTarget]:
    package_format = _package_kind(kind)
    assert package_format is not None
    profile_name, account = ensure_active_account(profile, account_ref)
    explicit = target or repo
    if explicit:
        value = explicit if target else cast("str", repo)
        return resolve_target(
            value,
            profile=profile_name,
            account_ref=account.account_ref,
            kind=kind,
            announce_owner=announce_owner,
        )
    saved = cfg_mod.selected_artifact_target(
        profile_name, account.account_ref, cast("cfg_mod.Format", kind)
    )
    if saved is not None:
        return resolve_target(
            saved.stable_selector,
            profile=profile_name,
            account_ref=account.account_ref,
            kind=kind,
            selected_for=cast("cfg_mod.Format", kind),
            selection_display=saved.display_selector,
        )
    if not default_mirror_applies(account, kind, operations):
        if set(operations) - {"read"}:
            output.fatal(
                f"No {kind} repository is selected. Mirrors are read-only; pass {target_flag} "
                "or run `rvs art select NAMESPACE/REPOSITORY` to choose a private repository."
            )
        output.fatal(no_selection_message(kind, target_flag))
    try:
        mirror = default_mirror_target(ApiClient.from_profile(profile_name), account, kind)
    except (ApiError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        output.fatal_exception(exc, prefix=f"Could not look up the default {kind} mirror: ")
    if mirror is None:
        output.fatal(
            f"No {kind} target is selected and this account has no default {kind} mirror. "
            f"Run `rvs art mirror create --format {kind} --select`, or select a "
            "repository with `rvs art select`."
        )
    output.note(
        f"Using {mirror.display_selector}, the default {kind} mirror (no {kind} target "
        "selected; run `rvs art select` to change)."
    )
    return profile_name, account, mirror


def expected_repository_target(selected: cfg_mod.ArtifactTarget) -> dict[str, object]:
    """Return the identity guard sent with every repository token mint."""
    return {
        "namespace_ref": selected.namespace_ref,
        "namespace_name": selected.namespace_name_cache,
        "namespace_realm": selected.namespace_realm,
        "repository_ref": selected.repository_ref,
        "repository_name": selected.repository_name_cache,
    }


def repository_native_path(credential: dict, repository_ref: str) -> str:
    """Return the native path of a credential minted for *repository_ref*, or raise.

    The native path is opaque; the credential's target identity is what proves
    it was minted for the selected repository.
    """
    target = credential.get("target")
    if not isinstance(target, dict) or target.get("repository_ref") != repository_ref:
        raise ValueError("Ravenstash returned a credential for a different repository.")
    return native_path(credential.get("native_path"))


def private_mirror_native_path(credential: dict, private_mirror_ref: str, kind: str) -> str:
    """Return the native path of a credential minted for one private mirror, or raise."""
    if (
        credential.get("format") != kind
        or credential.get("private_mirror_ref") != private_mirror_ref
    ):
        raise ValueError("Ravenstash returned a credential for a different private mirror.")
    return native_path(credential.get("native_path"))


def registry_context(
    *,
    kind: str,
    target: str | None = None,
    repo: str | None = None,
    profile: str | None = None,
    account_ref: str | None = None,
    require_private: bool = False,
    operations: tuple[PackageOperation, ...] = ("read",),
    target_flag: str = "--target",
    duration_seconds: int = STATIC_NATIVE_DURATION_SECONDS,
    announce_owner: bool = True,
) -> RegistryContext:
    profile_name, account, selected = effective_target(
        kind=kind,
        target=target,
        repo=repo,
        profile=profile,
        account_ref=account_ref,
        target_flag=target_flag,
        operations=operations,
        announce_owner=announce_owner,
    )
    if require_private and selected.target_type != "repository":
        output.fatal(f"'{selected.display_selector}' is read-only; select a private repository.")
    client = ApiClient.from_profile(profile_name)
    package_format = cast("PackageFormat", kind)
    try:
        if selected.target_type == "repository":
            if not selected.repository_ref:
                raise ValueError("Selected private repository has no permanent ID")
            credential = client.issue_native(
                repository_mint_token_path(selected.repository_ref),
                {
                    "formats": [kind],
                    "operations": list(operations),
                    "duration_seconds": duration_seconds,
                    "expected_target": expected_repository_target(selected),
                },
            ).json()
            route_path = repository_native_path(credential, selected.repository_ref)
        else:
            if not selected.private_mirror_ref:
                raise ValueError("Selected private mirror has no permanent ID")
            credential = client.issue_native(
                private_mirror_mint_token_path(selected.private_mirror_ref),
                {"duration_seconds": duration_seconds},
            ).json()
            route_path = private_mirror_native_path(credential, selected.private_mirror_ref, kind)
        native_token = validate_public_token(credential["access_token"], native=True)
    except (ApiError, KeyError, TypeError, ValueError) as exc:
        output.fatal_exception(exc)
    # Minting may refresh the session and its registry discovery; read the profile
    # afterwards so this invocation uses the current endpoints.
    try:
        endpoints = (
            cfg_mod.load().active_profile(profile_name).native_registries.package(package_format)
        )
    except ValueError as exc:
        output.fatal_exception(exc)
    if selected.target_type == "repository":
        read_base_url = endpoints.read_base_url
        push_base_url: str | None = endpoints.push_base_url
    else:
        read_base_url = endpoints.mirror_base_url
        push_base_url = None
    return RegistryContext(
        profile_name=profile_name,
        account_ref=account.account_ref,
        kind=cast("cfg_mod.Format", kind),
        target=selected,
        read_base_url=read_base_url,
        push_base_url=push_base_url,
        native_path=route_path,
        token=native_token,
    )
