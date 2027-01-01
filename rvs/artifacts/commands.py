"""`rvs art` command group."""

import json
from dataclasses import replace
from typing import TYPE_CHECKING, cast

import click
import typer
from typer._click.globals import get_current_context

from .. import config as cfg_mod
from .. import output
from ..account.commands import (
    acting_account_ref,
    ensure_active_account,
    payload_display_name,
    resolve_account,
)
from ..account.commands import display_name as account_display_name
from ..api import (
    artifacts_path,
    collection_all,
    is_path_segment,
    platform_path,
    read_collection,
    segment,
)
from ..client import ApiClient, ApiError
from ..native import NEW_FORMAT_COMMANDS_HIDDEN
from ..publishing import confirm_question
from ..status import (
    account_json,
    format_rows,
    format_selections,
    formats_json,
    inspect_selection,
    selection_account_display,
    target_json,
    with_source,
)
from .audit.command import audit
from .auth_commands import app as native_auth_app
from .evidence_commands import app as evidence_app
from .formats import (
    FORMAT_CHOICES,
    FORMATS,
    PACKAGE_FORMAT_CHOICES,
    PACKAGE_FORMATS,
    flatten_formats,
    joined,
)
from .oci_commands import app as oci_app
from .package_publish.command import publish as package_publish
from .primitives import endpoint, native_app, reference
from .targets import (
    DEFAULT_OFFICIAL_SOURCES,
    parse_target,
    pick_default_official,
    refuse_git_repository_target,
    remote_target_name,
    repository_display_name,
    repository_formats,
    repository_target_name,
    resolve_repository_entry,
    resolve_target_formats,
)
from .trash import moved_to_trash
from .usage import fetch_usage, render_usage


if TYPE_CHECKING:
    from collections.abc import Sequence


app = typer.Typer(
    name="art",
    help="Manage repositories for packages, container images, and Helm charts.",
    no_args_is_help=True,
)

repo_app = typer.Typer(help="Manage Ravenstash repositories.", no_args_is_help=True)
upstream_app = typer.Typer(
    help="List the package sources used by a repository.", no_args_is_help=True
)
remote_app = typer.Typer(help="Manage private mirrors.", no_args_is_help=True)
package_app = typer.Typer(help="Manage packages hosted in a repository.", no_args_is_help=True)
package_tag_app = typer.Typer(
    help="Manage package tags such as npm distribution tags (latest, next, beta).",
    no_args_is_help=True,
)
app.add_typer(repo_app, name="repo")
repo_app.add_typer(upstream_app, name="upstream")
app.add_typer(remote_app, name="mirror")
app.add_typer(package_app, name="package")
package_app.add_typer(package_tag_app, name="tag")
app.add_typer(evidence_app, name="evidence")
app.add_typer(oci_app, name="oci")
app.add_typer(native_auth_app, name="token")
app.add_typer(native_app, name="native")
app.command("endpoint")(endpoint)
app.command("audit")(audit)
app.command("reference")(reference)

_REPOSITORY_NAME_HELP = "Name-based target (namespace/repository) or ID-based target (in/ar_...)."
_PACKAGE_TARGET_HELP = (
    "Repository (namespace/repository or in/ar_...); defaults to the target chosen "
    "with `rvs art select`."
)
_PACKAGE_FORMAT_HELP = (
    f"Package format: {PACKAGE_FORMAT_CHOICES}; needed only when the repository has more than "
    "one of them."
)
_ACCOUNT_HELP = "Typed account handle (user:USERNAME or org:HANDLE) or a bare handle."


def _format_age_hours(value: float | int | str | None, *, missing: str) -> str:
    if value is None:
        return missing
    return f"{float(value):g} hours"


def _profile_name(profile: str | None) -> str:
    cfg = cfg_mod.load()
    return profile or cfg_mod.current_profile_name(cfg)


def _profile(profile: str | None) -> tuple[str, cfg_mod.ProfileConfig]:
    cfg = cfg_mod.load()
    name = profile or cfg_mod.current_profile_name(cfg)
    return name, cfg.active_profile(name)


def _client(profile: str | None) -> ApiClient:
    return ApiClient.from_profile(profile or _root_package_options().get("profile"))


def _account_ref(profile: str | None, explicit_account_ref: str | None = None) -> str:
    if explicit_account_ref:
        return explicit_account_ref
    options = _root_package_options()
    profile = profile or options.get("profile")
    if options.get("account"):
        return str(resolve_account(cast("str", options["account"]), profile)["ref"])
    profile_name, _ = _profile(profile)
    account_ref = acting_account_ref(profile_name)
    if not account_ref:
        output.fatal("No account is selected. Run `rvs account switch`.")
    return account_ref


def _context_account_ref(profile: str | None, account: str | None) -> str | None:
    if account is None:
        return None
    return str(resolve_account(account, profile)["ref"])


_SELECT_FORMAT_HELP = (
    f"Format to select the target for: {FORMAT_CHOICES}. Repeat or separate "
    "with commas. Default: every format the target has."
)


def _requested_formats(kinds: list[str] | None) -> list[cfg_mod.Format]:
    try:
        return cast("list[cfg_mod.Format]", flatten_formats(kinds or []))
    except ValueError as exc:
        output.fatal(str(exc))


def _format_list(kinds: Sequence[str]) -> str:
    return ", ".join(kinds)


@app.command("select")
def target_select(
    target: str = typer.Argument(
        ...,
        help=(
            "Name-based target (namespace/repository), ID-based target (in/ar_...), "
            "mirror:<source>, or custom-mirror:<name>."
        ),
    ),
    kinds: list[str] | None = typer.Option(None, "--format", "-f", help=_SELECT_FORMAT_HELP),
    account: str | None = typer.Option(None, "--account", help=_ACCOUNT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Choose the repository or mirror used for its formats when --target is omitted.

    Without --format the target is selected for every format it has; formats it
    lacks keep their current selection.
    """
    _select_target(
        target,
        _requested_formats(kinds),
        profile=profile,
        account_ref=_context_account_ref(profile, account),
    )


def _select_target(
    target: str,
    requested: list[cfg_mod.Format],
    *,
    profile: str | None,
    account_ref: str | None,
) -> None:
    """Save *target* for the *requested* formats, or for every format it has."""
    profile_name, selected_account = ensure_active_account(profile, account_ref)
    _, _, selected, formats = resolve_target_formats(
        target,
        profile=profile_name,
        account_ref=selected_account.account_ref,
        kind=requested[0] if len(requested) == 1 else None,
    )
    missing = [item for item in requested if item not in formats]
    if missing:
        output.fatal(
            f"'{selected.display_selector}' has no {_format_list(missing)} format. "
            f"It has: {_format_list(formats) or 'none'}."
        )
    chosen = requested or list(formats)
    if not chosen:
        output.fatal(f"'{selected.display_selector}' has no enabled format to select.")
    # A format still pointing at this target although the target lacks it (a
    # schema-1 selection migrated to every format, or a removed format) can
    # never work; selecting the target again forgets it.
    current = cfg_mod.selected_artifact_targets(profile_name, selected_account.account_ref)
    stale: tuple[cfg_mod.Format, ...] = tuple(
        kind
        for kind, saved in current.items()
        if kind not in formats and saved.stable_selector == selected.stable_selector
    )
    try:
        cfg_mod.update_selected_artifact_targets(
            select={kind: replace(selected, format=kind) for kind in chosen},
            clear=stale,
            profile=profile_name,
            account_ref=selected_account.account_ref,
        )
    except ValueError as exc:
        output.fatal(str(exc))
    output.success(
        f"Selected '{selected.display_selector}' for {_format_list(chosen)} in "
        f"{account_display_name(selected_account)}."
    )
    if stale:
        output.note(
            f"Cleared the {_format_list(list(stale))} selection: "
            f"'{selected.display_selector}' has no such format."
        )


@app.command("status")
def target_status(
    account: str | None = typer.Option(None, "--account", help=_ACCOUNT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Show the account and the repository or mirror each format uses."""
    selection = inspect_selection(profile, account)
    rows = format_selections(selection)
    account_name = selection_account_display(selection)
    output.kv(
        {
            "Account": (
                with_source(account_name, selection.account_source)
                if account_name
                else "not selected"
            ),
            **format_rows(rows),
        },
        title="Artifacts status",
        json_values={
            "account": account_json(selection),
            **(target_json(selection.target) or {"target": None, "type": None, "format": None}),
            "formats": formats_json(rows),
        },
    )


@app.command("usage")
def usage(
    account: str | None = typer.Option(None, "--account", help=_ACCOUNT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Show the account's artifact reads and storage against its plan limits."""
    client = _client(profile)
    selected_account_ref = _account_ref(profile, account_ref)
    try:
        summary = fetch_usage(client, selected_account_ref)
    except ApiError as exc:
        if exc.status_code == 403 and exc.code in {None, "Forbidden"}:
            # Organization members may use the account but not read its plan usage.
            output.fatal(
                f"{exc}: only personal accounts and organization owners and "
                "administrators can read usage.",
                fields=exc.error_fields(),
            )
        output.fatal_exception(exc)
    except ValueError as exc:
        output.fatal_exception(exc)
    render_usage(summary, _selected_account_handle(profile, selected_account_ref, []))


@app.command("clear")
def target_clear(
    kinds: list[str] | None = typer.Option(
        None,
        "--format",
        "-f",
        help=f"Format to clear: {FORMAT_CHOICES}. Repeat or separate with commas. "
        "Default: every format.",
    ),
    account: str | None = typer.Option(None, "--account", help=_ACCOUNT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Clear the selected repository or mirror without signing out."""
    requested = _requested_formats(kinds)
    account_ref = _context_account_ref(profile, account)
    profile_name, selected_account = ensure_active_account(profile, account_ref)
    cleared = tuple(requested) or cfg_mod.FORMAT_VALUES
    try:
        cfg_mod.update_selected_artifact_targets(
            clear=cleared,
            profile=profile_name,
            account_ref=selected_account.account_ref,
        )
    except ValueError as exc:
        output.fatal(str(exc))
    scope = f" for {_format_list(requested)}" if requested else ""
    output.success(
        f"Cleared the repository or mirror{scope} in {account_display_name(selected_account)}."
    )


def _require_kind(kind: str) -> cfg_mod.Format:
    if kind not in FORMATS:
        output.fatal(f"Unknown format '{kind}'. Use: {', '.join(FORMATS)}")
    return cast("cfg_mod.Format", kind)


def _require_package_kind(kind: str) -> cfg_mod.Format:
    if kind not in PACKAGE_FORMATS:
        output.fatal(
            f"Package/version commands and private mirrors support only {joined(PACKAGE_FORMATS)}. "
            "Use rvs docker, rvs helm, or rvs oras for OCI content."
        )
    return cast("cfg_mod.Format", kind)


def _yes_no(value: object) -> str:
    return "yes" if value else "no"


# Formats whose versions can be taken out of new resolutions, with the client's word
# for it. The API calls it `yanked` for all of them.
_UNLISTING_LABELS = {"pypi": "Yanked", "cargo": "Yanked", "nuget": "Unlisted"}
# What to do instead, for formats that have no yank, deprecation, or tags of their own.
_LIFECYCLE_ALTERNATIVES = {
    "go": (
        "Go has no yank, deprecation, or tags: publish a newer version whose go.mod "
        "names the version in a `retract` line, or the module in a `// Deprecated:` comment."
    ),
    "composer": (
        "Composer has no yank, deprecation, or tags: publish a newer version whose "
        "composer.json sets `abandoned`."
    ),
}


def _package_lifecycle_columns(
    package_format: str,
    version: dict,
) -> tuple[list[str], list[str]]:
    """Return the lifecycle column heading and value of a version for its format."""
    if package_format in _UNLISTING_LABELS:
        return [_UNLISTING_LABELS[package_format]], [_yes_no(version.get("yanked"))]
    if package_format == "npm":
        return ["Deprecated"], [_yes_no(version.get("deprecated"))]
    return [], []


def _split_repo_ref(repo_ref: str) -> tuple[str | None, str]:
    value = repo_ref.strip().removeprefix(cfg_mod.REPOSITORY_TARGET_PREFIX).strip().strip("/")
    if not value:
        output.fatal("Repository name cannot be empty.")
    if "/" not in value:
        return None, value
    namespace_selector, repository_name = value.split("/", 1)
    namespace_selector = namespace_selector.strip()
    repository_name = repository_name.strip().strip("/")
    if not namespace_selector or not repository_name or "/" in repository_name:
        output.fatal("Repository must be <repository-name> or <namespace>/<repository-name>.")
    return namespace_selector, repository_name


def _selected_account_handle(
    profile: str | None,
    account_ref: str,
    repositories: list[dict],
) -> str:
    for repository in repositories:
        if repository["account"]["ref"] == account_ref:
            return payload_display_name(repository["account"])

    profile_name, selected = ensure_active_account(profile, account_ref)
    if selected.account_handle:
        return account_display_name(selected)
    return payload_display_name(resolve_account(account_ref, profile_name))


def _root_package_options() -> dict[str, str | None]:
    # typer runs commands on its own copy of click, so the context of the `click`
    # package is always empty here.
    context = get_current_context(silent=True)
    if context is None:
        return {}
    params = context.params
    return {
        "target": params.get("target") or params.get("repo"),
        "account": params.get("account"),
        "kind": params.get("kind"),
        "profile": params.get("profile"),
    }


def _resolve_repository_entry(
    repo: str,
    profile: str | None,
    *,
    kind: str | None = None,
    account_ref: str | None = None,
) -> dict:
    """Resolve a repository selector to its API ``Repository``."""
    candidate = repo.strip().strip("/")
    if not candidate:
        output.fatal("Repository selector cannot be empty.")
    refuse_git_repository_target(candidate)
    if "/" in candidate or ":" in candidate:
        spec = parse_target(candidate)
        if spec.target_type != "repository":
            output.fatal("Repository commands require a repository target.")
        selector = spec.selector
    else:
        # Repository-management commands also accept a bare repository name or
        # ref. Saved artifact targets require the complete namespace pair.
        selector = candidate
    options = _root_package_options()
    profile = profile or options.get("profile")
    try:
        return resolve_repository_entry(
            _client(profile), selector, _account_ref(profile, account_ref), kind
        )
    except ApiError as exc:
        output.fatal_exception(exc)


def _package_lane(
    repo: str | None,
    kind: str | None,
    profile: str | None,
    *,
    only: tuple[str, ...] = PACKAGE_FORMATS,
    operation: str | None = None,
) -> tuple[str, cfg_mod.Format, str]:
    """Return the repository ref, package format, and display name to act on.

    Without ``--target`` the target chosen with ``rvs art select`` is used. The
    format comes from ``--format``, the one format a command supports (``only``),
    the selection, or the one format of the repository that the command supports.
    """
    implied = only[0] if len(only) == 1 else None
    if kind is not None:
        _require_package_kind(kind)
        if kind not in only:
            output.fatal(
                " ".join(
                    filter(
                        None,
                        (
                            f"{operation} is supported only for {joined(only)} packages.",
                            _LIFECYCLE_ALTERNATIVES.get(kind),
                        ),
                    )
                )
            )
    account_ref: str | None = None
    saved_kind: str | None = None
    if repo is None:
        profile_name, _ = _profile(profile or _root_package_options().get("profile"))
        account_ref = _account_ref(profile_name)
        saved, saved_kind = _selected_package_repository(
            cfg_mod.selected_artifact_targets(profile_name, account_ref), kind or implied, only
        )
        repo = saved.stable_selector
    # Only an explicit --format filters the lookup, so a repository without the
    # format a command implies is reported as such rather than as not found.
    repository = _resolve_repository_entry(repo, profile, kind=kind, account_ref=account_ref)
    display = repository_target_name(repository)
    present = [item for item in repository_formats(repository) if item in PACKAGE_FORMATS]
    formats = [item for item in present if item in only]
    applies = f"{operation} applies only to {joined(only)} packages." if operation else ""
    if applies and len(present) == 1 and present[0] in _LIFECYCLE_ALTERNATIVES:
        applies += f" {_LIFECYCLE_ALTERNATIVES[present[0]]}"
    wanted = kind or implied
    if wanted is not None:
        if wanted not in formats:
            output.fatal(f"'{display}' has no {wanted} format. {applies}".rstrip())
        return repository["ref"], cast("cfg_mod.Format", wanted), display
    if saved_kind in formats:
        return repository["ref"], cast("cfg_mod.Format", saved_kind), display
    if not formats and present:
        output.fatal(f"'{display}' has no {joined(only, 'or')} format. {applies}")
    if not formats:
        output.fatal(
            f"'{display}' has no package format ({joined(PACKAGE_FORMATS, 'or')}). "
            "Use rvs docker, rvs helm, or rvs oras for OCI content."
        )
    if len(formats) > 1:
        output.fatal(
            f"'{display}' has several package formats; pass --format {' | '.join(formats)}."
        )
    return repository["ref"], cast("cfg_mod.Format", formats[0]), display


def _selected_package_repository(
    selections: dict[cfg_mod.Format, cfg_mod.ArtifactTarget],
    wanted: str | None,
    only: tuple[str, ...] = PACKAGE_FORMATS,
) -> tuple[cfg_mod.ArtifactTarget, str | None]:
    """Return the repository selected for package commands and its one selected format.

    With a known format, that format's selection is used. Otherwise the formats of
    ``only`` selected with a repository must all use one repository; its format is
    returned only when it is selected for exactly one of them.
    """
    if wanted is not None:
        saved = selections.get(cast("cfg_mod.Format", wanted))
        if saved is None:
            output.fatal(
                f"No {wanted} repository is selected. Pass --target or run `rvs art select`."
            )
        present = {cast("cfg_mod.Format", wanted): saved}
    else:
        package = {kind: target for kind, target in selections.items() if kind in only}
        present = {
            kind: target for kind, target in package.items() if target.target_type == "repository"
        }
        if not present and package:
            present = package
        if not present:
            output.fatal("No repository is selected. Pass --target or run `rvs art select`.")
    first = next(iter(present.values()))
    if first.target_type != "repository":
        output.fatal(
            f"'{first.display_selector}' is a private mirror; package commands need "
            "a private repository. Pass --target."
        )
    if len({target.stable_selector for target in present.values()}) > 1:
        output.fatal(
            "Different repositories are selected for "
            f"{_format_list(sorted(present))}; pass --format or --target."
        )
    return first, (next(iter(present)) if len(present) == 1 else None)


def _format_path(repository_ref: str, package_format: str, suffix: str) -> str:
    return artifacts_path(
        f"repositories/{segment(repository_ref)}/formats/{package_format}/{suffix}"
    )


def _private_mirror_path(private_mirror_ref: str) -> str:
    return artifacts_path(f"private-mirrors/{segment(private_mirror_ref)}")


# ── repo ─────────────────────────────────────────────────────────────────────


# Actions only the Admin level adds on top of Maintainer.
_ADMIN_ACTIONS = frozenset({"repository.delete", "repository.settings.write"})
# Actions the Maintainer level adds on top of Publisher.
_MAINTAINER_ACTIONS = frozenset(
    {
        "content.delete",
        "upstream.write",
        "repository.write",
        "repository.security.write",
        "repository.access.write",
        "repository.metrics.read",
    }
)


def _repository_access_label(repository: dict) -> str:
    """Name the highest repository level the caller's actions reach."""
    actions = set(repository["allowed_actions"])
    if actions & _ADMIN_ACTIONS:
        return "Admin"
    if actions & _MAINTAINER_ACTIONS:
        return "Maintainer"
    if "content.publish" in actions:
        return "Publisher"
    if "content.read" in actions:
        return "Reader"
    return "Unknown"


@repo_app.command("list")
def repo_list(
    account: str | None = typer.Option(None, "--account"),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
    kind: str | None = typer.Option(
        None,
        "--format",
        "-f",
        help=f"Format: {FORMAT_CHOICES}.",
    ),
) -> None:
    """List repositories in the selected account's namespaces."""
    if kind:
        _require_kind(kind)
    client = _client(profile)
    selected_account_ref = _account_ref(profile, account_ref)
    params = {
        key: value
        for key, value in {
            "account_ref": selected_account_ref,
            "format": kind,
        }.items()
        if value is not None
    }
    try:
        items = collection_all(client, artifacts_path("repositories"), params)
    except (ApiError, ValueError) as exc:
        output.fatal_exception(exc)

    if output.is_json():
        account_handle = (
            _selected_account_handle(profile, selected_account_ref, items) if items else ""
        )
        output.table(
            ["Account", "Namespace", "Repository", "ID-based target", "Formats", "Access"],
            [
                [
                    account_handle,
                    item["namespace"]["name"],
                    item["name"],
                    f"in/{item['ref']}",
                    ", ".join(repository_formats(item)),
                    _repository_access_label(item),
                ]
                for item in items
            ],
            json_keys=[
                "account",
                "namespace",
                "repository",
                "id_based_target",
                "formats",
                "access",
            ],
        )
        return

    account_handle = _selected_account_handle(profile, selected_account_ref, items)
    output.kv({"Account": account_handle})
    if not items:
        output.info("No repositories found.")
        return

    output.table(
        ["Repository", "ID-based target", "Formats", "Access"],
        [
            [
                repository_display_name(item),
                f"in/{item['ref']}",
                ", ".join(repository_formats(item)),
                _repository_access_label(item),
            ]
            for item in items
        ],
    )


@repo_app.command("create")
def repo_create(
    account: str | None = typer.Option(None, "--account"),
    name: str = typer.Argument(..., help="Repository name or namespace/repository."),
    kind: list[str] = typer.Option(
        ...,
        "--format",
        "-f",
        help="Formats to enable, comma-separated or with repeated --format flags.",
    ),
    select: bool = typer.Option(
        False, "--select", help="Select the repository for its formats after creating it."
    ),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed owner account reference.", hidden=True
    ),
) -> None:
    """Create a repository."""
    namespace_selector, repository_name = _split_repo_ref(name)
    try:
        kinds = cast("list[cfg_mod.Format]", flatten_formats(kind))
    except ValueError as exc:
        output.fatal(str(exc))
    client = _client(profile)
    try:
        selected_account_ref = _context_account_ref(profile, account) or _account_ref(
            profile, account_ref
        )
        namespaces = collection_all(
            client, platform_path("namespaces"), {"account_ref": selected_account_ref}
        )
        matches = [
            namespace
            for namespace in namespaces
            if namespace["account"]["ref"] == selected_account_ref
            and (
                (namespace["is_default"] and namespace["realm"] == "internal")
                if namespace_selector is None
                else (
                    namespace["ref"] == namespace_selector
                    or namespace["name"].casefold() == namespace_selector.casefold()
                )
            )
        ]
        if len(matches) != 1:
            output.fatal(
                "Select an accessible namespace with namespace/repository. "
                "If this account has no namespace, finish onboarding in the web app."
            )
        payload = {
            "namespace_ref": matches[0]["ref"],
            "name": repository_name,
            "formats": kinds,
        }
        repo = client.post(artifacts_path("repositories"), json=payload).json()
    except (ApiError, ValueError) as exc:
        output.fatal_exception(exc)

    output.success(f"Created repository '{repo['name']}' with formats: {', '.join(kinds)}.")
    if select:
        _select_target(
            f"{matches[0]['name']}/{repo['name']}",
            kinds,
            profile=profile,
            account_ref=selected_account_ref,
        )


@repo_app.command("show")
def repo_show(
    account: str | None = typer.Option(None, "--account"),
    repo: str = typer.Argument(..., help=_REPOSITORY_NAME_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Show repository details."""
    try:
        item = _resolve_repository_entry(repo, profile)
    except ApiError as exc:
        output.fatal_exception(exc)

    account_handle = payload_display_name(item["account"])
    repository_name = item["name"]
    namespace = item["namespace"]
    id_based_target = f"in/{item['ref']}"
    formats = ", ".join(repository_formats(item))
    totals = item["totals"]
    packages = str(totals["package_count"])
    versions = str(totals["version_count"])
    oci_paths = str(totals.get("oci_path_count", 0))
    manifests = str(totals.get("manifest_count", 0))
    storage_bytes = str(totals["storage_bytes"])
    created = str(item["created_at"])
    if output.is_json():
        output.kv(
            {
                "Name": repository_name,
                "Account": account_handle,
                "Namespace": namespace["name"],
                "Namespace permanent ID": namespace["ref"],
                "Repository permanent ID": item["ref"],
                "Formats": formats,
                "Packages": packages,
                "Versions": versions,
                "OCI paths": oci_paths,
                "Manifests": manifests,
                "Storage bytes": storage_bytes,
                "Created": created,
            },
            title=f"Repository {repo}",
            json_keys=[
                "name",
                "account",
                "namespace",
                "namespace_id",
                "repository_id",
                "formats",
                "packages",
                "versions",
                "oci_paths",
                "manifests",
                "storage_bytes",
                "created",
            ],
        )
        return

    output.kv(
        {
            "Repository": repository_display_name(item),
            "Account": account_handle,
            "ID-based target": id_based_target,
            "Formats": formats,
            "Packages": packages,
            "Versions": versions,
            "OCI paths": oci_paths,
            "Manifests": manifests,
            "Storage bytes": storage_bytes,
            "Created": created,
        },
        title=f"Repository {repository_display_name(item)}",
    )


def _upstream_path(repository_ref: str, package_format: str) -> str:
    return _format_path(repository_ref, package_format, "upstreams")


def _upstream_source_label(source: dict) -> str:
    if source.get("namespace_name"):
        return f"{source['namespace_name']}/{source['display_name']}"
    return str(source["display_name"])


def _print_upstreams(items: list[dict]) -> None:
    output.table(
        ["Position", "Type", "Source", "Source ref", "Minimum age", "Maximum age"],
        [
            [
                str(item["position"]),
                str(item["source"]["kind"]),
                _upstream_source_label(item["source"]),
                # A private mirror the caller cannot see has no public reference.
                str(item["source"]["ref"] or "-"),
                _format_age_hours(item.get("min_age_hours"), missing="No minimum"),
                _format_age_hours(item.get("max_age_hours"), missing="No maximum"),
            ]
            for item in sorted(items, key=lambda value: int(value["position"]))
        ],
        title="Repository upstreams",
        json_keys=["position", "type", "source", "source_ref", "min_age_hours", "max_age_hours"],
    )


@upstream_app.command("list")
def upstream_list(
    account: str | None = typer.Option(None, "--account"),
    repository: str = typer.Argument(...),
    format: str = typer.Argument(..., metavar="FORMAT"),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """List the package sources used by one repository format, by position."""
    package_format = _require_package_kind(format)
    client = _client(profile)
    try:
        destination = _resolve_repository_entry(repository, profile, kind=package_format)
        items = collection_all(client, _upstream_path(destination["ref"], package_format))
    except (ApiError, KeyError, TypeError, ValueError) as exc:
        output.fatal_exception(exc)
    _print_upstreams(items)


# ── private mirrors ──────────────────────────────────────────────────────────


@remote_app.command("select", hidden=True)
def remote_select(
    mirror: str = typer.Argument(..., help="Official source slug or custom mirror name."),
    custom: bool = typer.Option(False, "--custom", help="Select a custom mirror."),
    kind: str | None = typer.Option(None, "--format", help="Package format if needed."),
    account: str | None = typer.Option(None, "--account", help=_ACCOUNT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Deprecated: use `rvs art select mirror:SOURCE` or `custom-mirror:NAME`."""
    prefix = "custom-mirror" if custom else "mirror"
    replacement = f"rvs art select {prefix}:{mirror}" + (f" --format {kind}" if kind else "")
    output.warn(f"`rvs art mirror select` is deprecated; use `{replacement}`.")
    target_select(
        f"{prefix}:{mirror}", kinds=[kind] if kind else None, account=account, profile=profile
    )


@remote_app.command("list")
def remote_list(
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account_ref: str | None = typer.Option(None, "--account-ref", hidden=True),
    account: str | None = typer.Option(None, "--account"),
    kind: str | None = typer.Option(None, "--format", "-f"),
) -> None:
    """List private mirrors for the selected account."""
    if kind:
        _require_package_kind(kind)
    client = _client(profile)
    effective_account_ref = _context_account_ref(profile, account) or _account_ref(
        profile, account_ref
    )
    params = {"account_ref": effective_account_ref}
    if kind:
        params["format"] = kind
    try:
        items = collection_all(client, artifacts_path("private-mirrors"), params)
    except (ApiError, ValueError) as exc:
        output.fatal_exception(exc)
    if not items:
        output.info("No private mirrors found.")
        return
    output.table(
        [
            "Account",
            "Private mirror ref",
            "Source",
            "Publication",
            "Mirror",
            "Format",
            "Minimum age",
        ],
        [
            [
                payload_display_name(item["account"]),
                str(item["ref"]),
                str(item["source_type"]),
                "externally_controlled" if item["source_type"] == "official" else "unknown",
                remote_target_name(item),
                str(item["format"]),
                _format_age_hours(item.get("min_age_hours"), missing="No minimum"),
            ]
            for item in items
        ],
        json_keys=[
            "account",
            "private_mirror_ref",
            "source",
            "publication",
            "mirror",
            "format",
            "min_age_hours",
        ],
    )


def _default_official_source(sources: list[dict], kind: str) -> dict | None:
    """Return the official source Ravenstash marks as the default for *kind*."""
    return pick_default_official(sources, kind, lambda item: str(item.get("ref")))


def _existing_official_mirror(client: ApiClient, account_ref: str, source: dict) -> dict | None:
    remotes = collection_all(
        client,
        artifacts_path("private-mirrors"),
        {"account_ref": account_ref, "format": source["format"]},
    )
    return next(
        (
            item
            for item in remotes
            if item.get("source_type") == "official"
            and item.get("official_source_ref") == source["ref"]
        ),
        None,
    )


@remote_app.command("create")
def remote_create(
    source: str | None = typer.Argument(None, help="Official source slug; defaults by format."),
    kind: str | None = typer.Option(None, "--format", help="Package format if needed."),
    min_age_hours: float | None = typer.Option(None, "--min-age-hours", min=0),
    max_age_hours: float | None = typer.Option(None, "--max-age-hours", min=0),
    select: bool = typer.Option(False, "--select", help="Select the mirror after creating it."),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account"),
) -> None:
    """Create a Ravenstash-provided private mirror; an existing one is reused."""
    if source is None and kind not in DEFAULT_OFFICIAL_SOURCES:
        output.fatal(f"Pass a SOURCE or --format {joined(PACKAGE_FORMATS, 'or')}.")
    account_ref = _context_account_ref(profile, account) or _account_ref(profile)
    if kind:
        _require_package_kind(kind)
    client = _client(profile)
    existed = False
    try:
        sources = collection_all(
            client, artifacts_path("official-sources"), {"account_ref": account_ref}
        )
        if source is None:
            default = _default_official_source(sources, cast("str", kind))
            if default is None:
                output.fatal(f"Ravenstash has no default {kind} mirror source.")
            matches = [default]
            source = str(default["ref"])
        else:
            matches = [
                item
                for item in sources
                if source == item["ref"] and (kind is None or item["format"] == kind)
            ]
        if not matches:
            output.fatal(f"Official mirror source '{source}' was not found.")
        if len(matches) > 1:
            output.fatal(f"Official mirror source '{source}' is ambiguous. Pass --format.")
        # Personal accounts already have every Ravenstash-provided mirror, so
        # look for it first; the request below is only for a missing one.
        found = _existing_official_mirror(client, account_ref, matches[0])
        if found is not None:
            item, existed = found, True
        else:
            payload: dict[str, object] = {
                "account_ref": account_ref,
                "source_ref": matches[0]["ref"],
            }
            if min_age_hours is not None:
                payload["min_age_hours"] = min_age_hours
            if max_age_hours is not None:
                payload["max_age_hours"] = max_age_hours
            try:
                item = client.post(artifacts_path("private-mirrors"), json=payload).json()
            except ApiError as exc:
                # Older servers refuse a second mirror of the same source.
                if exc.status_code != 409:
                    raise
                found = _existing_official_mirror(client, account_ref, matches[0])
                if found is None:
                    raise
                item, existed = found, True
    except (ApiError, KeyError, TypeError, ValueError) as exc:
        output.fatal_exception(exc)
    target_name = remote_target_name(item)
    if existed:
        output.success(f"Private mirror '{target_name}' already exists.")
        if min_age_hours is not None or max_age_hours is not None:
            output.note("Age options apply only to a new mirror; change them in the dashboard.")
    else:
        output.success(f"Added private mirror '{target_name}'.")
    if select:
        target_select(
            target_name,
            kinds=[str(item["format"])],
            account=account,
            profile=profile,
        )


@remote_app.command("show")
def remote_show(
    remote: str = typer.Argument(
        ..., help="Private mirror permanent ID (pm_...).", metavar="PRIVATE_MIRROR_ID"
    ),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    kind: str | None = typer.Option(None, "--format", "-f", help="Require this format."),
) -> None:
    """Show a private mirror."""
    if kind:
        _require_package_kind(kind)
    client = _client(profile)
    try:
        item = client.get(_private_mirror_path(remote)).json()
    except ApiError as exc:
        output.fatal_exception(exc)
    if kind and item.get("format") != kind:
        output.fatal(f"Private mirror '{remote}' is for {item.get('format')}, not {kind}.")
    output.kv(
        {
            "Private mirror ref": item["ref"],
            "Type": item["source_type"],
            "Target": remote_target_name(item),
            "Format": item["format"],
            "Account ref": item["account"]["ref"],
            "Private mirror": "ready",
            "Mirror minimum package age": _format_age_hours(
                item.get("min_age_hours"), missing="No minimum"
            ),
            "Maximum package age": _format_age_hours(
                item.get("max_age_hours"), missing="No maximum"
            ),
        },
        title=f"Private mirror {remote}",
        json_keys=[
            "private_mirror_ref",
            "type",
            "target",
            "format",
            "account_ref",
            "private_mirror",
            "min_age_hours",
            "max_age_hours",
        ],
    )


# ── package ──────────────────────────────────────────────────────────────────


@package_app.command("list")
def package_list(
    account: str | None = typer.Option(None, "--account"),
    repo: str | None = typer.Option(None, "--target", "-t", help=_PACKAGE_TARGET_HELP),
    kind: str | None = typer.Option(None, "--format", "-f", help=_PACKAGE_FORMAT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """List packages hosted in a package repository."""
    repository_ref, package_format, display = _package_lane(repo, kind, profile)
    client = _client(profile)
    try:
        items = collection_all(client, _format_path(repository_ref, package_format, "packages"))
    except (ApiError, ValueError) as exc:
        output.fatal_exception(exc)

    if not items:
        output.info(f"No {package_format} packages found in '{display}'.")
        return

    output.table(
        ["Name", "Latest", "Versions", "Size", "Downloads", "Bandwidth"],
        [
            [
                item["name"],
                item.get("latest_version") or "",
                str(item.get("version_count", "")),
                str(item.get("total_size_bytes", "")),
                str(item.get("downloads", "0")),
                str(item.get("bandwidth_bytes", "0")),
            ]
            for item in items
        ],
        title=f"{package_format} packages in {display}",
        json_keys=["name", "latest", "versions", "size", "downloads", "bandwidth"],
    )


_DEFAULT_VERSION_LIMIT = 50
_MAX_VERSION_LIMIT = 100
# Formats whose packages have tags; npm calls them distribution tags.
_TAGGED_PACKAGE_FORMATS = ("npm",)


def _package_tags(item: dict) -> object:
    return item.get("tags")


def _tags_label(tags: object, details: list[dict] | None = None) -> str:
    """Show effective tags as ``tag=version``, noting tags that do not resolve
    to their stored version in this repository and tags an upstream defines."""
    if details:
        return ", ".join(_tag_detail_label(entry) for entry in details)
    if not isinstance(tags, dict):
        return ""
    order = sorted(tags.items(), key=lambda item: (item[0] != _LATEST_TAG, item[0]))
    return ", ".join(f"{tag}={version}" for tag, version in order)


_HIDDEN_REASONS = {"in_trash": "in the trash", "not_available": "not installable here"}
_REPOSITORY_TAG_SOURCE = "repository"
# Where a tag's version is defined: the repository itself, or one of its upstreams.
_TAG_SOURCES = {
    _REPOSITORY_TAG_SOURCE: "this repository",
    "upstream_repository": "upstream repository",
    "private_mirror": "private mirror",
    "upstream": "upstream",
}


def _tag_state(entry: dict) -> str:
    """The tag's state, with why its stored version is not installable."""
    state = str(entry.get("state") or "")
    reason = _HIDDEN_REASONS.get(str(entry.get("hidden_reason") or ""))
    return f"{state}: {reason}" if reason and state in {"fallback", "hidden"} else state


def _tag_source(entry: dict) -> str:
    """The source kind of a tag; an answer without one lists the repository's own."""
    source = entry.get("source")
    if isinstance(source, str) and source:
        return source
    return "upstream" if entry.get("read_only") else _REPOSITORY_TAG_SOURCE


def _tag_source_label(entry: dict) -> str:
    source = _tag_source(entry)
    return _TAG_SOURCES.get(source, source)


def _tag_source_cell(entry: dict) -> str:
    """The source with the upstream's position, as `repo upstream list` shows it."""
    label = _tag_source_label(entry)
    position = entry.get("upstream_position")
    return f"{label} (position {position})" if isinstance(position, int) else label


def _tag_detail_label(entry: dict) -> str:
    tag = str(entry.get("tag", ""))
    version = entry.get("version")
    stored = entry.get("stored_version")
    details: list[str] = []
    if entry.get("state") in {"fallback", "hidden"}:
        details.append(_tag_state(entry))
        if stored:
            details.append(f"set to {stored}")
    if _tag_source(entry) != _REPOSITORY_TAG_SOURCE:
        details.append(f"from {_tag_source_label(entry)}")
    label = f"{tag}={version or '-'}"
    return f"{label} ({'; '.join(details)})" if details else label


def _read_package_tags(
    client: ApiClient, repository_ref: str, package_format: str, name: str
) -> list[dict] | None:
    """Read the tag detail best effort; the package summary still lists tags."""
    if package_format not in _TAGGED_PACKAGE_FORMATS:
        return None
    try:
        return collection_all(
            client,
            _format_path(repository_ref, package_format, "package/tags"),
            {"package_name": name},
        )
    except ApiError, ValueError:
        return None


def _version_tags_label(entry: dict) -> str:
    tags = entry.get("tags")
    return ", ".join(str(tag) for tag in tags) if isinstance(tags, list) else ""


def _digests_label(digests: object) -> str:
    """Show every digest as ``algorithm:hex``; algorithms are an open set."""
    if not isinstance(digests, dict):
        return ""
    order = sorted(digests, key=lambda algorithm: (algorithm != "sha256", str(algorithm)))
    return "\n".join(f"{algorithm}:{digests[algorithm]}" for algorithm in order)


@package_app.command("show")
def package_show(
    account: str | None = typer.Option(None, "--account"),
    name: str = typer.Argument(..., help="Package name."),
    repo: str | None = typer.Option(None, "--target", "-t", help=_PACKAGE_TARGET_HELP),
    kind: str | None = typer.Option(None, "--format", "-f", help=_PACKAGE_FORMAT_HELP),
    version: str | None = typer.Option(
        None, "--version", help="Show one version with its files and digests."
    ),
    limit: int | None = typer.Option(
        None,
        "--limit",
        min=1,
        max=_MAX_VERSION_LIMIT,
        help=f"Newest versions to list (default {_DEFAULT_VERSION_LIMIT}).",
    ),
    all_versions: bool = typer.Option(
        False, "--all-versions", help="List every version instead of only the newest."
    ),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Show a package summary and its newest versions, or one version in detail."""
    if version is not None and (limit is not None or all_versions):
        output.fatal("--version cannot be combined with --limit or --all-versions.")
    if limit is not None and all_versions:
        output.fatal("--limit and --all-versions are mutually exclusive.")
    repository_ref, package_format, _ = _package_lane(repo, kind, profile)
    client = _client(profile)
    try:
        if version is not None:
            coordinate = {"package_name": name, "version": version}
            detail = client.get(
                _format_path(repository_ref, package_format, "package/version"),
                params=coordinate,
            ).json()
            # A version's files are their own filename-ordered collection.
            files = collection_all(
                client,
                _format_path(repository_ref, package_format, "package/version/files"),
                coordinate,
            )
        else:
            item = client.get(
                _format_path(repository_ref, package_format, "package"),
                params={"package_name": name},
            ).json()
            versions = read_collection(
                client,
                _format_path(repository_ref, package_format, "package/versions"),
                {"package_name": name},
                max_items=None if all_versions else limit or _DEFAULT_VERSION_LIMIT,
            )
    except (ApiError, ValueError) as exc:
        output.fatal_exception(exc)
    tag_details = (
        None
        if version is not None
        else _read_package_tags(client, repository_ref, package_format, name)
    )

    if version is not None:
        _print_package_version(repository_ref, name, package_format, detail, files)
        return

    # A cursor may be returned even when no version follows; the count settles it.
    version_count = item.get("version_count")
    more_versions = versions.next_cursor is not None and not (
        isinstance(version_count, int) and len(versions.items) >= version_count
    )
    if output.is_json():
        # One document with the wire fields; the cursor is null once every version is listed.
        click.echo(
            json.dumps(
                {
                    "repository": repository_ref,
                    "package": item,
                    "versions": versions.items,
                    "versions_next_cursor": versions.next_cursor if more_versions else None,
                    **({"tags": tag_details} if tag_details is not None else {}),
                }
            )
        )
        return

    output.kv(
        {
            "Repository": repository_ref,
            "Name": item["name"],
            "Status": str(item.get("status") or "active"),
            "Status reason": item.get("status_reason") or "",
            "Latest": item.get("latest_version") or "",
            "Latest stable": item.get("latest_stable_version") or "",
            "Versions": str(item.get("version_count", "")),
            "Size": str(item.get("total_size_bytes", "")),
            "Last upload": str(item.get("latest_uploaded_at") or ""),
            "Tags": _tags_label(_package_tags(item), tag_details),
        },
        title=name,
    )

    if versions.items:
        lifecycle_headings, _ = _package_lifecycle_columns(package_format, versions.items[0])
        tagged = any(entry.get("tags") for entry in versions.items)
        output.table(
            [
                "Version",
                *(["Tags"] if tagged else []),
                *lifecycle_headings,
                "Published",
                "Files",
                "Size",
                "Downloads",
            ],
            [
                [
                    str(entry.get("version", "")),
                    *([_version_tags_label(entry)] if tagged else []),
                    *_package_lifecycle_columns(package_format, entry)[1],
                    str(entry.get("published_at") or ""),
                    str(entry.get("file_count", "")),
                    str(entry.get("size_bytes", "")),
                    str(entry.get("downloads", "0")),
                ]
                for entry in versions.items
            ],
            title="Versions (newest first)",
        )
    if more_versions:
        output.warn(
            f"Showing the newest {len(versions.items)} of {version_count} versions. "
            "Pass --all-versions to list every version or --version VERSION for one version."
        )


def _declared_lifecycle(details: object) -> dict[str, str | None]:
    """Return what the author says in the package: a retracted Go version, an abandoned package."""
    if not isinstance(details, dict):
        return {}
    rows: dict[str, str | None] = {}
    if "retracted" in details:
        rows["Retracted"] = _yes_no(details["retracted"])
        if rationale := details.get("retract_rationale"):
            rows["Retraction reason"] = str(rationale)
        if deprecated := details.get("deprecated"):
            rows["Module deprecated"] = "yes" if deprecated is True else str(deprecated)
    if "abandoned" in details:
        abandoned = details["abandoned"]
        rows["Abandoned"] = (
            f"yes, use {abandoned}" if isinstance(abandoned, str) else _yes_no(abandoned)
        )
    return rows


def _print_package_version(
    repository_ref: str, name: str, package_format: str, detail: dict, files: list[dict]
) -> None:
    if output.is_json():
        click.echo(
            json.dumps({"repository": repository_ref, "package": name, **detail, "files": files})
        )
        return
    lifecycle: dict[str, str | None] = _declared_lifecycle(detail.get("format_details"))
    if package_format == "pypi":
        lifecycle = {
            "Yanked": _yes_no(detail.get("yanked")),
            "Yank reason": detail.get("yanked_reason") or "",
        }
    elif package_format in _UNLISTING_LABELS:
        lifecycle = {_UNLISTING_LABELS[package_format]: _yes_no(detail.get("yanked"))}
    elif package_format == "npm":
        lifecycle = {
            "Deprecated": _yes_no(detail.get("deprecated")),
            "Deprecation message": detail.get("deprecated_reason") or "",
        }
    keywords = detail.get("keywords")
    output.kv(
        {
            "Repository": repository_ref,
            "Package": name,
            "Version": str(detail.get("version", "")),
            **({"Tags": _version_tags_label(detail)} if detail.get("tags") else {}),
            "Published": str(detail.get("published_at") or ""),
            **lifecycle,
            "Summary": detail.get("summary") or "",
            "License": detail.get("license") or "",
            "Home page": detail.get("home_page") or "",
            "Keywords": ", ".join(str(word) for word in keywords)
            if isinstance(keywords, list)
            else "",
            "Files": str(detail.get("file_count", len(files))),
            "Size": str(detail.get("size_bytes", "")),
            "Downloads": str(detail.get("downloads", "0")),
        },
        title=f"{name} {detail.get('version', '')}",
    )
    if files:
        output.table(
            ["File", "Size", "Published", "Digests"],
            [
                [
                    str(entry.get("filename", "")),
                    str(entry.get("size_bytes", "")),
                    str(entry.get("published_at") or ""),
                    _digests_label(entry.get("digests")),
                ]
                for entry in files
            ],
            title="Files",
        )


# Where a deleted version breaks more than new installs of it.
_DELETE_WARNINGS = {
    "go": (
        " A build fails if any module it uses names this version in its go.mod, also when "
        "the build selects another one."
    ),
    "composer": (" `composer install` will fail for every lock file that names this version."),
}


@package_app.command("delete-version")
def package_delete_version(
    account: str | None = typer.Option(None, "--account"),
    name: str = typer.Argument(..., help="Package name."),
    version: str = typer.Argument(..., help="Version to move to the trash."),
    repo: str | None = typer.Option(None, "--target", "-t", help=_PACKAGE_TARGET_HELP),
    kind: str | None = typer.Option(None, "--format", "-f", help=_PACKAGE_FORMAT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
) -> None:
    """Move one package version to the repository trash.

    It stops being installable, and the same version cannot be published again
    until it is permanently deleted. Restore it in the web app until then.
    """
    repository_ref, package_format, display = _package_lane(repo, kind, profile)
    if not yes:
        typer.confirm(
            f"Move {package_format} package version {name}@{version} in '{display}' to trash? "
            "It stops being installable and this version can't be published again until "
            "it is permanently deleted. You can restore it in the web app until then."
            + _DELETE_WARNINGS.get(package_format, ""),
            abort=True,
        )
    client = _client(profile)
    try:
        client.delete(
            _format_path(repository_ref, package_format, "package/version"),
            params={"package_name": name, "version": version},
        )
    except ApiError as exc:
        output.fatal_exception(exc)
    output.success(moved_to_trash(f"{name}@{version}", f"'{display}'"))


def _update_package_version(
    client: ApiClient,
    repository_ref: str,
    package_format: str,
    name: str,
    version: str,
    body: dict[str, object],
) -> None:
    client.patch(
        _format_path(repository_ref, package_format, "package/version"),
        params={"package_name": name, "version": version},
        json=body,
    )


_UNLISTING_FORMATS = tuple(_UNLISTING_LABELS)
_UNLISTING_FORMAT_HELP = (
    f"Package format: {' | '.join(_UNLISTING_FORMATS)}; needed only when the repository has "
    "more than one of them."
)


package_app.command("publish", hidden=NEW_FORMAT_COMMANDS_HIDDEN)(package_publish)


@package_app.command("yank")
def package_yank(
    account: str | None = typer.Option(None, "--account"),
    name: str = typer.Argument(..., help="Package name."),
    version: str = typer.Argument(..., help="Version to yank."),
    repo: str | None = typer.Option(None, "--target", "-t", help=_PACKAGE_TARGET_HELP),
    kind: str | None = typer.Option(None, "--format", "-f", help=_UNLISTING_FORMAT_HELP),
    reason: str | None = typer.Option(None, "--reason", "-m", help="Yank reason (pypi only)."),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Mark a package version as yanked, so that new installs do not choose it.

    A project that already names the version still installs it. For NuGet, this
    unlists the version.
    """
    repository_ref, package_format, display = _package_lane(
        repo, kind, profile, only=_UNLISTING_FORMATS, operation="Yanking a package version"
    )
    if reason is not None and package_format != "pypi":
        output.fatal(f"--reason is supported only for pypi packages, not {package_format}.")
    client = _client(profile)
    body: dict[str, object] = {"yanked": True}
    if reason is not None:
        body["yanked_reason"] = reason
    try:
        _update_package_version(client, repository_ref, package_format, name, version, body)
    except ApiError as exc:
        output.fatal_exception(exc)
    output.success(f"{_UNLISTING_LABELS[package_format]} {name}@{version} in '{display}'.")


@package_app.command("unyank")
def package_unyank(
    account: str | None = typer.Option(None, "--account"),
    name: str = typer.Argument(..., help="Package name."),
    version: str = typer.Argument(..., help="Version to unyank."),
    repo: str | None = typer.Option(None, "--target", "-t", help=_PACKAGE_TARGET_HELP),
    kind: str | None = typer.Option(None, "--format", "-f", help=_UNLISTING_FORMAT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Make a yanked package version selectable again. For NuGet, this lists the version."""
    repository_ref, package_format, display = _package_lane(
        repo, kind, profile, only=_UNLISTING_FORMATS, operation="Unyanking a package version"
    )
    client = _client(profile)
    try:
        _update_package_version(
            client, repository_ref, package_format, name, version, {"yanked": False}
        )
    except ApiError as exc:
        output.fatal_exception(exc)
    verb = "Listed" if package_format == "nuget" else "Unyanked"
    output.success(f"{verb} {name}@{version} in '{display}'.")


@package_app.command("deprecate")
def package_deprecate(
    account: str | None = typer.Option(None, "--account"),
    name: str = typer.Argument(..., help="Package name."),
    version: str = typer.Argument(..., help="Version to deprecate."),
    repo: str | None = typer.Option(None, "--target", "-t", help=_PACKAGE_TARGET_HELP),
    kind: str | None = typer.Option(None, "--format", "-f", hidden=True),
    message: str = typer.Option(
        ...,
        "--message",
        "-m",
        help="Deprecation message shown by npm clients.",
    ),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Attach a warning message to an npm package version."""
    normalized_message = message.strip()
    if not normalized_message:
        output.fatal("--message cannot be empty. Use undeprecate to clear the message.")
    repository_ref, package_format, display = _package_lane(
        repo, kind, profile, only=("npm",), operation="Deprecating a package version"
    )
    client = _client(profile)
    try:
        _update_package_version(
            client,
            repository_ref,
            package_format,
            name,
            version,
            {"deprecated": True, "deprecated_reason": normalized_message},
        )
    except ApiError as exc:
        output.fatal_exception(exc)
    output.success(f"Deprecated {name}@{version} in '{display}'.")


@package_app.command("undeprecate")
def package_undeprecate(
    account: str | None = typer.Option(None, "--account"),
    name: str = typer.Argument(..., help="Package name."),
    version: str = typer.Argument(..., help="Version to undeprecate."),
    repo: str | None = typer.Option(None, "--target", "-t", help=_PACKAGE_TARGET_HELP),
    kind: str | None = typer.Option(None, "--format", "-f", hidden=True),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Clear the warning message from an npm package version."""
    repository_ref, package_format, display = _package_lane(
        repo, kind, profile, only=("npm",), operation="Undeprecating a package version"
    )
    client = _client(profile)
    try:
        _update_package_version(
            client, repository_ref, package_format, name, version, {"deprecated": False}
        )
    except ApiError as exc:
        output.fatal_exception(exc)
    output.success(f"Undeprecated {name}@{version} in '{display}'.")


# ── package tag ──────────────────────────────────────────────────────────────

_LATEST_TAG = "latest"
_TAG_FORMAT_HELP = "Package format; package tags are available for npm."
_TAG_CONFLICT_HINTS = {
    "revision_mismatch": "The tag changed since you read it. Run `rvs art package tag list` "
    "and retry with its current --expect-revision.",
    "target_unavailable": "That version is not installable in this repository, for example "
    "because it is in the trash or held for checking.",
    "latest_required": "Every npm package keeps a `latest` tag while it has versions; move "
    "it with `rvs art package tag set` instead.",
    "tag_limit": "The package already has the maximum number of tags; delete one first.",
    "read_only_upstream": "`rvs art package tag list` shows where each tag comes from.",
}


def _tag_lane(
    repo: str | None, kind: str | None, profile: str | None, operation: str
) -> tuple[str, cfg_mod.Format, str]:
    return _package_lane(repo, kind, profile, only=_TAGGED_PACKAGE_FORMATS, operation=operation)


def _tag_error(exc: ApiError) -> str:
    reason = exc.detail.get("reason") if isinstance(exc.detail, dict) else None
    hint = _TAG_CONFLICT_HINTS.get(reason) if isinstance(reason, str) else None
    if not hint:
        return str(exc)
    # The API message is a sentence without its final period.
    message = str(exc).rstrip()
    if not message.endswith((".", "!", "?")):
        message += "."
    return f"{message} {hint}"


def _require_tag_name(tag: str) -> None:
    # HTTP clients resolve dot segments, so `..` would address another route.
    if not is_path_segment(tag):
        output.fatal("A package tag cannot be empty, '.', or '..'.")


@package_tag_app.command("list")
def package_tag_list(
    account: str | None = typer.Option(None, "--account", help=_ACCOUNT_HELP),
    name: str = typer.Argument(..., help="Package name."),
    repo: str | None = typer.Option(None, "--target", "-t", help=_PACKAGE_TARGET_HELP),
    kind: str | None = typer.Option(None, "--format", "-f", help=_TAG_FORMAT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """List a package's tags as installs in this repository resolve them.

    The list holds the repository's own tags and the tags its upstreams define.
    An upstream's tag is read-only here and can only be changed in its source.
    A tag whose version is not installable here is marked: `latest` falls back
    to the best installable version, and other tags are hidden until it is.
    """
    repository_ref, package_format, display = _tag_lane(repo, kind, profile, "Listing package tags")
    client = _client(profile)
    try:
        items = collection_all(
            client,
            _format_path(repository_ref, package_format, "package/tags"),
            {"package_name": name},
        )
    except ApiError as exc:
        output.fatal(_tag_error(exc), fields=exc.error_fields())
    except ValueError as exc:
        output.fatal(str(exc))
    if output.is_json():
        click.echo(json.dumps({"repository": repository_ref, "package": name, "items": items}))
        return
    if not items:
        output.info(f"{name} has no tags in '{display}'.")
        return
    output.table(
        ["Tag", "Version", "State", "Source", "Read-only", "Stored", "Revision"],
        [
            [
                str(item.get("tag", "")),
                str(item.get("version") or "-"),
                _tag_state(item),
                _tag_source_cell(item),
                _yes_no(item.get("read_only")),
                str(item.get("stored_version") or ""),
                "" if item.get("revision") is None else str(item["revision"]),
            ]
            for item in items
        ],
        title=f"Tags of {name} in {display}",
    )


@package_tag_app.command("set")
def package_tag_set(
    account: str | None = typer.Option(None, "--account", help=_ACCOUNT_HELP),
    name: str = typer.Argument(..., help="Package name."),
    tag: str = typer.Argument(..., help="Tag to create or move, such as latest or beta."),
    version: str = typer.Argument(..., help="Version the tag points at."),
    repo: str | None = typer.Option(None, "--target", "-t", help=_PACKAGE_TARGET_HELP),
    kind: str | None = typer.Option(None, "--format", "-f", help=_TAG_FORMAT_HELP),
    expect_revision: int | None = typer.Option(
        None,
        "--expect-revision",
        min=1,
        help="Change the tag only if its revision (see `tag list`) is still this one.",
    ),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
) -> None:
    """Create TAG or move it to VERSION.

    Package tags move, unlike OCI tags. Moving `latest` changes what installs
    without a version or tag resolve to, so it asks for confirmation. A tag
    points only at the repository's own versions: a version or a package that
    comes from an upstream is refused.
    """
    _require_tag_name(tag)
    repository_ref, package_format, display = _tag_lane(
        repo, kind, profile, "Changing package tags"
    )
    if tag == _LATEST_TAG:
        confirm_question(
            f"Point '{_LATEST_TAG}' of {name} in '{display}' at {version}? Installs "
            "without a version or tag then get this version.",
            yes=yes,
            skip_option="--yes",
        )
    client = _client(profile)
    try:
        payload = client.put(
            _format_path(repository_ref, package_format, f"package/tags/{segment(tag)}"),
            json={"version": version, "expected_revision": expect_revision},
            params={"package_name": name},
        ).json()
    except ApiError as exc:
        output.fatal(_tag_error(exc), fields=exc.error_fields())
    if output.is_json():
        click.echo(json.dumps({"repository": repository_ref, "package": name, **payload}))
        return
    result = payload.get("result")
    target = f"{name}@{payload.get('version', version)}"
    revision = payload.get("revision")
    if result == "created":
        output.success(f"Created tag '{tag}' at {target} in '{display}' (revision {revision}).")
    elif result == "unchanged":
        output.success(f"Tag '{tag}' already points at {target} in '{display}'.")
    else:
        output.success(f"Moved tag '{tag}' to {target} in '{display}' (revision {revision}).")


@package_tag_app.command("delete")
def package_tag_delete(
    account: str | None = typer.Option(None, "--account", help=_ACCOUNT_HELP),
    name: str = typer.Argument(..., help="Package name."),
    tag: str = typer.Argument(..., help="Tag to delete."),
    repo: str | None = typer.Option(None, "--target", "-t", help=_PACKAGE_TARGET_HELP),
    kind: str | None = typer.Option(None, "--format", "-f", help=_TAG_FORMAT_HELP),
    expect_revision: int | None = typer.Option(
        None,
        "--expect-revision",
        min=1,
        help="Delete the tag only if its revision (see `tag list`) is still this one.",
    ),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
) -> None:
    """Delete TAG at once; the version it pointed at is unchanged.

    Installs by the tag stop working unless an upstream supplies the same tag.
    A tag an upstream defines is read-only here and cannot be deleted. `latest`
    cannot be deleted while the package has versions, unless an upstream
    supplies some of them: installs then resolve that upstream's `latest`.
    """
    _require_tag_name(tag)
    repository_ref, package_format, display = _tag_lane(
        repo, kind, profile, "Changing package tags"
    )
    confirm_question(
        f"Delete tag '{tag}' of {name} in '{display}'? Installs by this tag stop working "
        "unless an upstream supplies the same tag.",
        yes=yes,
        skip_option="--yes",
    )
    client = _client(profile)
    try:
        client.delete(
            _format_path(repository_ref, package_format, f"package/tags/{segment(tag)}"),
            params={
                "package_name": name,
                **({"expected_revision": expect_revision} if expect_revision else {}),
            },
        )
    except ApiError as exc:
        output.fatal(_tag_error(exc), fields=exc.error_fields())
    output.success(f"Deleted tag '{tag}' of {name} in '{display}'.")
