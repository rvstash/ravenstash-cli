"""`rvs art native init`: pin a project to one Ravenstash target, once, in its own files.

The pin is the package tool's own configuration (see `rvs/native/pin.py`), so
the plain tool reads it too. Init writes nothing until the person
running it has chosen the target and confirmed the exact change, or passed
`--yes` with `--target` or a saved selection. Every file it changes is restored
if a later step fails.
"""

import os
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from rich.markup import escape

from .. import config as cfg_mod
from .. import output
from ..account.commands import acting_account_ref, ensure_active_account, resolve_account
from ..api import artifacts_path, collection_all
from ..client import ApiClient, ApiError
from ..native import composer as native_composer
from ..native import lockfiles
from ..native.pin import (
    PinSource,
    ProjectPin,
    classify_address,
    display_path,
    npm_pin_source,
    npm_project_root,
    npmrc_scoped_registries,
    ravenstash_root,
    recognize,
    same_target,
    uv_config_file,
    uv_default_source,
    uv_indexes,
    uv_settings,
    uv_workspace_root,
)
from ..native.pin_edit import PinEditError, edit_npmrc, edit_uv_config, pin_comment
from ..publishing import clean_display, confirm_question
from .audit import nuget
from .discovery import Discovery, discover
from .native_init_formats import (
    FormatTool,
    ToolProject,
    composer_outside,
    composer_packages,
    edit_config,
    read_project,
)
from .targets import (
    _remote_target,
    _repository_target,
    default_official_mirror,
    parse_target,
    remote_public_name,
)


if TYPE_CHECKING:
    from ..config import PackageFormat, PackageRegistryEndpoints
    from .audit.model import AuditFormat


InitKind = Literal["pypi", "npm", "cargo", "nuget", "composer"]
TOOLS: dict[str, InitKind] = {
    "uv": "pypi",
    "npm": "npm",
    "pnpm": "npm",
    "cargo": "cargo",
    "dotnet": "nuget",
    "composer": "composer",
}
TOOL_NAMES = "uv, npm, pnpm, cargo, dotnet, or composer"
# An account may not have these formats, so a project file alone is no reason to fail.
OPTIONAL_TOOLS: tuple[FormatTool, ...] = ("cargo", "dotnet", "composer")
GO_MESSAGE = (
    "Go has no project file that names a module proxy, so init cannot pin a Go project. Each "
    "person selects the target once with `rvs art select NAMESPACE/REPOSITORY --format go` and "
    "runs `rvs go`; `rvs art native config go` prints the setup without rvs."
)
# The longest target list init shows; `--target` names any other.
MAX_CHOICES = 15


class NoTargetError(ValueError):
    """There is no target for a format; the message says why and what to do."""


class InitError(ValueError):
    """Init cannot continue; the message says why and what to do."""


@dataclass
class Candidate:
    found: Discovery
    reason: str = ""


@dataclass
class FormatState:
    """What one format's project files say now (npm and pnpm share one)."""

    kind: InitKind
    tools: list[str]
    config_path: Path
    source: PinSource | None
    pin: ProjectPin | None
    endpoints: PackageRegistryEndpoints
    # Ravenstash repositories the project already uses: target selector -> reason.
    hints: dict[str, str] = field(default_factory=dict)
    npm_lock: lockfiles.NpmLock | None = None
    # npm scopes (`@acme`) an npmrc sends to their own registry: init leaves
    # their lockfile addresses as they are.
    npm_scopes: frozenset[str] = frozenset()
    uv_lock: Path | None = None
    # The files of a Cargo, .NET, or Composer project.
    project: ToolProject | None = None


@dataclass
class FormatPlan:
    state: FormatState
    found: Discovery
    url: str
    new_config: str | None
    config_changes: list[str]
    npm_rewrite: lockfiles.NpmRewrite | None = None
    uv_relock: bool = False
    uv_outside: int = 0
    composer_relock: bool = False
    previous: str | None = None

    @property
    def changes_anything(self) -> bool:
        return bool(
            self.new_config is not None
            or (self.npm_rewrite is not None and self.npm_rewrite.moved)
            or self.uv_relock
            or self.composer_relock
        )


# Detection ------------------------------------------------------------------


def detect_tools(root: Path, requested: list[str]) -> list[str]:
    if requested:
        if "go" in requested:
            raise InitError(GO_MESSAGE)
        unknown = [tool for tool in requested if tool not in TOOLS]
        if unknown:
            raise InitError(f"Unknown tool '{unknown[0]}'. Choose {TOOL_NAMES}.")
        return list(dict.fromkeys(requested))
    tools: list[str] = []
    if _uv_project(root):
        tools.append("uv")
    package_json = root / "package.json"
    pnpm = (root / "pnpm-lock.yaml").is_file() or (root / "pnpm-workspace.yaml").is_file()
    if package_json.is_file() and not pnpm:
        try:
            import json

            manager = json.loads(package_json.read_text(encoding="utf-8")).get("packageManager")
        except OSError, UnicodeError, ValueError, AttributeError:
            manager = None
        pnpm = isinstance(manager, str) and manager.startswith("pnpm@")
    if pnpm:
        tools.append("pnpm")
    if lockfiles.npm_lockfile(root) is not None or (package_json.is_file() and not pnpm):
        tools.append("npm")
    if (root / "Cargo.toml").is_file():
        tools.append("cargo")
    if nuget.has_project(root):
        tools.append("dotnet")
    if native_composer.manifest_and_lock(root)[0].is_file():
        tools.append("composer")
    if not tools:
        if (root / "go.mod").is_file():
            raise InitError(GO_MESSAGE)
        yarn = (
            " yarn.lock was found, but rvs does not wrap Yarn."
            if (root / "yarn.lock").is_file()
            else ""
        )
        raise InitError(
            "No uv, npm, pnpm, Cargo, .NET, or Composer project was found in this directory."
            + yarn
            + " Run init in the project root, or name the tool: `rvs art native init "
            + "|".join(TOOLS)
            + "`."
        )
    return tools


def _uv_project(root: Path) -> bool:
    """Whether *root* is a uv project: a `uv.lock`, or a `pyproject.toml` project
    that Poetry or PDM does not manage (a config-only file is no project)."""
    import tomllib

    if (root / "uv.lock").is_file():
        return True
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    except OSError, UnicodeError, tomllib.TOMLDecodeError:
        return False
    found = data.get("tool")
    tool: dict = found if isinstance(found, dict) else {}
    if isinstance(tool.get("uv"), dict):
        return True
    if "poetry" in tool or "pdm" in tool:
        return False
    if (root / "poetry.lock").is_file() or (root / "pdm.lock").is_file():
        return False
    return isinstance(data.get("project"), dict)


def _endpoints(profile_name: str, kind: str) -> PackageRegistryEndpoints:
    registries = cfg_mod.load().active_profile(profile_name).native_registries
    return registries.package(cast("PackageFormat", kind))


def _count(count: int, noun: str) -> str:
    plural = (
        noun[:-1] + "ies" if noun.endswith("y") else noun + ("es" if noun.endswith("s") else "s")
    )
    return f"{count} {noun if count == 1 else plural}"


def _used_by(count: int, lockfile: str) -> str:
    return f"used by {_count(count, 'entry')} of {lockfile}"


def _uv_state(root: Path, profile_name: str) -> FormatState:
    # uv reads a workspace's settings, and keeps its lock, at the workspace root.
    project = uv_workspace_root(root) or root
    config = uv_config_file(root)
    if config is None:
        config = project / "pyproject.toml"
        if not config.is_file():
            raise InitError("uv needs a pyproject.toml here; create the project first (`uv init`).")
    endpoints = _endpoints(profile_name, "pypi")
    source = uv_default_source(config)
    state = FormatState(
        "pypi", ["uv"], config, source, recognize(source, endpoints, "pypi"), endpoints
    )
    lock = next(
        (path for path in (project / "uv.lock", config.parent / "uv.lock") if path.is_file()),
        None,
    )
    state.uv_lock = lock
    if lock is not None:
        try:
            sources = lockfiles.uv_registry_sources(lockfiles.read_uv_lock(lock))
        except lockfiles.LockfileError as exc:
            raise InitError(str(exc)) from exc
        for address, count in sources.most_common():
            target = classify_address(address, endpoints, "pypi")
            if target is not None and target.target_type == "repository":
                state.hints.setdefault(target.selector, _used_by(count, "uv.lock"))
    return state


def _npm_state(root: Path, tools: list[str], profile_name: str) -> FormatState:
    project = npm_project_root(root)
    if project is None:
        raise InitError("npm and pnpm need a package.json here; create the project first.")
    endpoints = _endpoints(profile_name, "npm")
    npmrc = project / ".npmrc"
    source = npm_pin_source(root)
    state = FormatState("npm", tools, npmrc, source, recognize(source, endpoints, "npm"), endpoints)
    if "pnpm" in tools:
        workspace = project / "pnpm-workspace.yaml"
        if workspace.is_file():
            import yaml

            try:
                settings = yaml.safe_load(workspace.read_text(encoding="utf-8"))
            except OSError, UnicodeError, yaml.YAMLError:
                settings = None
            if isinstance(settings, dict) and ("registry" in settings or "registries" in settings):
                raise InitError(
                    "pnpm-workspace.yaml sets a registry, which pnpm prefers to the .npmrc pin. "
                    "Remove it there, then run init again."
                )
    lock_path = lockfiles.npm_lockfile(project) if "npm" in tools else None
    if lock_path is not None:
        from ..native.npm import npmrc_files

        # A scope may go to its own registry in any npmrc npm reads, the
        # person's own included.
        state.npm_scopes = frozenset(
            scope
            for path in npmrc_files(os.environ, project)
            if path.is_file()
            for scope in npmrc_scoped_registries(path)
        )
        try:
            state.npm_lock = lockfiles.read_npm_lock(lock_path)
        except lockfiles.LockfileError as exc:
            raise InitError(str(exc)) from exc
        for root_url, count in lockfiles.npm_repository_hints(
            state.npm_lock, endpoints
        ).most_common():
            target = classify_address(root_url + "/", endpoints, "npm")
            if target is not None:
                state.hints.setdefault(target.selector, _used_by(count, lock_path.name))
    if npmrc.is_file():
        for scope, address in npmrc_scoped_registries(npmrc).items():
            target = classify_address(address, endpoints, "npm")
            if target is not None and target.target_type == "repository":
                state.hints.setdefault(target.selector, f"the project .npmrc uses it for {scope}")
    return state


def _tool_state(root: Path, tool: FormatTool, profile_name: str) -> FormatState:
    needed = {
        "cargo": (root / "Cargo.toml").is_file(),
        # A folder above the projects can hold the configuration of all of them.
        "dotnet": True,
        "composer": native_composer.manifest_and_lock(root)[0].is_file(),
    }
    if not needed[tool]:
        name = {"cargo": "Cargo.toml", "composer": "composer.json"}[tool]
        raise InitError(f"{tool} needs a {name} here; create the project first (`{tool} init`).")
    kind = TOOLS[tool]
    endpoints = _endpoints(profile_name, kind)
    try:
        project = read_project(tool, root)
    except PinEditError as exc:
        raise InitError(str(exc)) from exc
    pin = recognize(project.source, endpoints, kind)
    if pin is not None:
        project.source = pin.source
    state = FormatState(kind, [tool], project.config_path, project.source, pin, endpoints)
    state.project = project
    uses: Counter[str] = Counter()
    for address, count in project.addresses.items():
        target_root = ravenstash_root(address, endpoints)
        if target_root is not None:
            uses[target_root] += count
    for target_root, count in uses.most_common():
        target = classify_address(f"{target_root}/", endpoints, kind)
        if target is not None and target.target_type == "repository" and project.lock is not None:
            state.hints.setdefault(target.selector, _used_by(count, project.lock.name))
    return state


# Targets --------------------------------------------------------------------


def _describe(found: Discovery) -> str:
    target = found.target
    account = cfg_mod.cached_account(found.profile, target.account_ref)
    owner = f" ({account.account_handle})" if account is not None and account.account_handle else ""
    if target.target_type == "repository":
        return f"{target.display_selector.removeprefix('repo:')}  private repository{owner}"
    source = found.native_path.split("/", 1)[1]
    if target.target_type == "official_mirror":
        return f"mirror:{source}  the {source} mirror of whoever runs rvs: public packages only"
    return f"custom-mirror:{source}  the custom mirror {source} of whoever runs rvs"


def _comment(found: Discovery) -> str:
    source = found.native_path.split("/", 1)[1]
    if found.target.target_type == "repository":
        return pin_comment(f"repository {found.target.display_selector.removeprefix('repo:')}")
    if found.target.target_type == "official_mirror":
        return pin_comment(f"mirror of {source}, each person's own")
    return pin_comment(f"custom mirror {source}, each person's own")


def _access_line(found: Discovery) -> str:
    if found.target.target_type == "repository":
        name = found.target.display_selector.removeprefix("repo:")
        return f"Everyone who installs this project downloads through {name} and needs read access to it."
    source = found.native_path.split("/", 1)[1]
    return (
        f"Everyone who installs this project downloads through their own account's {source} "
        "mirror, which serves public packages only."
    )


def _account(profile_name: str, account: str | None) -> cfg_mod.AccountContext:
    account_ref = (
        str(resolve_account(account, profile_name)["ref"])
        if account
        else acting_account_ref(profile_name)
    )
    return ensure_active_account(profile_name, account_ref)[1]


def _candidates(state: FormatState, profile_name: str, account: str | None) -> list[Candidate]:
    """The targets to offer, the recommended one first: hints, selection, default mirror."""
    kind = state.kind
    found: list[Candidate] = []
    seen: set[str] = set()

    def add(item: Discovery | None, reason: str = "") -> None:
        if item is not None and item.native_path not in seen and kind in item.formats:
            seen.add(item.native_path)
            found.append(Candidate(item, reason))

    for selector, reason in list(state.hints.items())[:3]:
        try:
            add(discover(selector, profile_name, account, kind), reason)
        except ApiError, ValueError:
            output.warn(f"The project uses {selector}, which this account cannot read.")
    context = _account(profile_name, account)
    try:
        add(discover(None, profile_name, account, kind), "your current selection")
    except ApiError:
        output.warn(f"Your {kind} selection cannot be read; choose another target.")
    except ValueError:
        # Nothing is selected for this format.
        pass
    client = ApiClient.from_profile(profile_name)
    remotes = collection_all(
        client,
        artifacts_path("private-mirrors"),
        {"account_ref": context.account_ref, "format": kind},
    )
    if context.account_type == "personal":
        default = default_official_mirror(remotes, kind)
        if default is not None:
            add(
                Discovery(
                    profile_name,
                    _remote_target(default, "official_mirror"),
                    (kind,),
                    f"o/{remote_public_name(default)}",
                ),
                "your default mirror",
            )
    repositories = collection_all(
        client, artifacts_path("repositories"), {"account_ref": context.account_ref, "format": kind}
    )
    for repository in repositories:
        try:
            target = _repository_target(repository)
        except ValueError:
            # A namespace realm this rvs does not know yet: --target still works.
            continue
        add(Discovery(profile_name, target, (kind,), f"in/{target.repository_ref}"))
    for remote in remotes:
        family = "official_mirror" if remote.get("source_type") == "official" else "custom_mirror"
        prefix = "o" if family == "official_mirror" else "c"
        try:
            target = _remote_target(remote, family)
        except ValueError:
            continue
        add(Discovery(profile_name, target, (kind,), f"{prefix}/{remote_public_name(remote)}"))
    return found


def _pick(state: FormatState, candidates: list[Candidate]) -> Discovery:
    from ..interactive import select_index

    shown = candidates[:MAX_CHOICES]
    tools = " and ".join(state.tools)
    more = (
        [f"[dim]{len(candidates) - len(shown)} more: pass --target to choose one of them.[/]"]
        if len(candidates) > len(shown)
        else []
    )

    def render(index: int) -> str:
        lines = [
            f"[bold]Where should this project's {tools} packages come from?[/]",
            "[dim]Use up/down and ENTER to choose; nothing is written before you confirm.[/]",
            "",
        ]
        for number, item in enumerate(shown):
            pointer = ">" if number == index else " "
            label = escape(output.plain(_describe(item.found)))
            if number == index:
                label = f"[bold]{label}[/]"
            reason = f" [dim]{escape(output.plain(item.reason))}[/]" if item.reason else ""
            recommended = " [green](recommended)[/]" if number == 0 else ""
            lines.append(f"[cyan]{pointer}[/] {label}{reason}{recommended}")
        return "\n".join([*lines, *more])

    index = select_index(
        item_count=len(shown),
        initial_index=0,
        render=render,
        unavailable_message="Cannot open the target list here. Pass --target.",
    )
    return shown[index].found


def choose(
    state: FormatState,
    *,
    target: str | None,
    profile_name: str,
    account: str | None,
    interactive: bool,
    dry_run: bool,
    yes: bool = False,
) -> Discovery:
    """Return the target to pin for one format, without writing anything."""
    kind = state.kind
    if target is not None:
        # Without tool names, --target applies to every tool init detected.
        other_tools = (
            "Pin the tools it serves by naming them, as in "
            f"`rvs art native init TOOL --target {target}`."
        )
        try:
            found = discover(target, profile_name, account, kind)
        except ValueError as exc:
            if parse_target(target).target_type == "repository":
                raise
            raise NoTargetError(
                f"{target} is not a {kind} mirror of this account. {other_tools}"
            ) from exc
        if kind not in found.formats:
            raise NoTargetError(
                f"{found.target.display_selector} has no {kind} format for "
                f"{' and '.join(state.tools)}. {other_tools}"
            )
        return found
    if state.pin is not None:
        # Running init again keeps the project's pin: a selection never moves it.
        return discover(state.pin.target.selector, profile_name, account, kind)
    if interactive or dry_run:
        candidates = _candidates(state, profile_name, account)
        if not candidates:
            raise NoTargetError(
                f"This account has no repository or mirror with the {kind} format. Create one, "
                "then run init again."
            )
        if dry_run:
            output.note(
                f"Without --target, init would ask; it recommends {_describe(candidates[0].found)}."
            )
            return candidates[0].found
        return _pick(state, candidates)
    try:
        found = discover(None, profile_name, account, kind)
    except ValueError as exc:
        raise NoTargetError(
            f"Choose the {kind} target: pass --target, or select one with `rvs art select` "
            "first. Run init in a terminal without --yes to choose from a list."
        ) from exc
    if yes and state.hints and found.native_path not in state.hints:
        # Only a run that goes on to pin the selection says so.
        first, reason = next(iter(state.hints.items()))
        output.warn(
            f"The project already uses {first} ({reason}); init pins your selection "
            f"{found.target.display_selector.removeprefix('repo:')} instead."
        )
    return found


# Planning -------------------------------------------------------------------


def _read_config(path: Path) -> str:
    """The text of *path* with its own line endings, or nothing when it is not there."""
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", newline="")
    except UnicodeDecodeError as exc:
        raise InitError(
            f"{display_path(path)} is not a UTF-8 file, so rvs cannot edit it."
        ) from exc


def plan_format(state: FormatState, found: Discovery, *, replace: bool) -> FormatPlan:
    kind = state.kind
    url = found.endpoint(kind, "read")
    switching = state.pin is not None and not same_target(state.pin, found.native_path)
    keep = state.pin is not None and not switching
    new_config: str | None = None
    changes: list[str] = []
    # The present address, when the project's own file has it; a pin of a folder above stays there.
    pinned = (
        state.pin.source.address
        if state.pin is not None and state.project is not None and state.project.pins_itself
        else None
    )
    if not keep or pinned is not None:
        text = _read_config(state.config_path)
        try:
            if kind == "pypi":
                publish = (
                    found.endpoint(kind, "publish")
                    if found.target.target_type == "repository"
                    else None
                )
                ours = _uv_pin_position(state) if state.pin is not None else None
                edit = edit_uv_config(
                    state.config_path,
                    text,
                    ours=ours,
                    url=url,
                    publish_url=publish,
                    comment=_comment(found),
                    # A pin in the legacy `index-url` is the project's own: replace it.
                    replace_foreign=replace or (state.pin is not None and ours is None),
                )
            elif state.project is not None:
                edit = edit_config(
                    cast("FormatTool", state.tools[0]),
                    state.project,
                    text,
                    pinned=pinned,
                    url=pinned if keep and pinned is not None else url,
                    comment=_comment(found),
                    replace=replace,
                )
            else:
                edit = edit_npmrc(
                    state.config_path,
                    text,
                    url=url,
                    comment=_comment(found),
                    ours=state.pin is not None,
                    replace_foreign=replace,
                )
        except PinEditError as exc:
            raise InitError(str(exc)) from exc
        if edit.changed:
            new_config, changes = edit.text, edit.changes
    plan = FormatPlan(state, found, url, new_config, changes)
    if switching and state.source is not None:
        plan.previous = state.source.address
    if state.npm_lock is not None:
        plan.npm_rewrite = lockfiles.plan_npm_rewrite(
            state.npm_lock, url, state.endpoints, apply=False, scopes=state.npm_scopes
        )
    if state.uv_lock is not None:
        sources = lockfiles.uv_registry_sources(lockfiles.read_uv_lock(state.uv_lock))
        address = state.source.address if keep and state.source is not None else url
        # Packages locked from the project's other indexes stay there.
        stays = [address, *_uv_other_indexes(state.config_path)]
        plan.uv_outside = sum(
            count
            for source, count in sources.items()
            if not any(lockfiles.same_index(source, kept) for kept in stays)
        )
        plan.uv_relock = new_config is not None or plan.uv_outside > 0
    if kind == "composer" and state.project is not None and state.project.lock is not None:
        # The lock file has a checksum of the repositories in `composer.json`.
        plan.composer_relock = (
            new_config is not None or composer_outside(state.project.lock, url, state.endpoints) > 0
        )
    return plan


def _uv_other_indexes(config: Path) -> list[str]:
    """The project's indexes other than its default one, which a pin keeps."""
    import tomllib

    try:
        settings = uv_settings(config, tomllib.loads(config.read_text(encoding="utf-8")))
    except OSError, UnicodeError, tomllib.TOMLDecodeError:
        return []
    urls = [
        index["url"]
        for index in uv_indexes(settings)
        if index.get("default") is not True and isinstance(index.get("url"), str)
    ]
    extra = settings.get("extra-index-url")
    if isinstance(extra, list):
        urls.extend(item for item in extra if isinstance(item, str))
    return urls


def _uv_pin_position(state: FormatState) -> int | None:
    import tomllib

    data = tomllib.loads(state.config_path.read_text(encoding="utf-8"))
    indexes = uv_indexes(uv_settings(state.config_path, data))
    for position, index in enumerate(indexes):
        if (
            index.get("default") is True
            and state.source is not None
            and index.get("url") == state.source.address
        ):
            return position
    return None


def describe_plan(plan: FormatPlan) -> list[str]:
    state = plan.state
    name = _describe(plan.found).split("  ", 1)[0]
    head = f"{' and '.join(state.tools)} -> {name}"
    if plan.previous is not None:
        head += f" (now {plan.previous})"
    lines = [head]
    config = display_path(state.config_path)
    if plan.new_config is not None:
        lines.extend(f"  {config}: {change}" for change in plan.config_changes)
    elif state.pin is not None:
        where = display_path(state.pin.source.path)
        lines.append(f"  {where}: already pinned to this target; unchanged")
    rewrite = plan.npm_rewrite
    if rewrite is not None and state.npm_lock is not None:
        lock = display_path(state.npm_lock.path)
        if rewrite.moved:
            moves = "moves" if rewrite.moved == 1 else "move"
            lines.append(
                f"  {lock}: {_count(rewrite.moved, 'package address')} {moves} to this target"
            )
        elif rewrite.already:
            lines.append(f"  {lock}: every registry address already points at this target")
        if rewrite.scoped:
            lines.append(
                f"  {lock}: packages of a scope with its own registry in an .npmrc keep their "
                f"addresses ({rewrite.scoped})"
            )
        for host, count in sorted(rewrite.others.items()):
            lines.append(f"  {lock}: addresses on {host} stay as they are ({count})")
    if plan.uv_relock and state.uv_lock is not None:
        lines.append(f"  {display_path(state.uv_lock)}: relocked through this target (`uv lock`)")
    if state.project is not None and state.project.lock is not None:
        lock = display_path(state.project.lock)
        if plan.composer_relock:
            lines.append(
                f"  {lock}: relocked through this target, with the same versions "
                "(`composer update --lock`)"
            )
        if state.kind == "cargo":
            lines.append(f"  {lock}: keeps naming crates.io, as Cargo writes it; unchanged")
            others = [
                target
                for target in state.hints
                if target != plan.found.native_path and target.startswith("in/")
            ]
            lines.extend(
                f"  {lock}: crates of {target} stay on their own registry" for target in others
            )
    lines.append(f"  {_access_line(plan.found)}")
    return lines


# Writing --------------------------------------------------------------------


def _new_file_mode() -> int:
    umask = os.umask(0)
    os.umask(umask)
    return 0o666 & ~umask


def _write_atomic(path: Path, text: str) -> None:
    # A symlinked file keeps its link: the file it points at changes.
    path = path.resolve()
    mode = path.stat().st_mode & 0o777 if path.exists() else _new_file_mode()
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


class _Backups:
    """The original bytes of every file init changes, to put back on failure."""

    def __init__(self) -> None:
        self.saved: dict[Path, bytes | None] = {}
        self.folders: list[Path] = []

    def keep(self, path: Path) -> None:
        if path not in self.saved:
            self.saved[path] = path.read_bytes() if path.exists() else None
            if not path.parent.exists():
                # Cargo's configuration has a folder of its own.
                path.parent.mkdir()
                self.folders.append(path.parent)

    def restore(self) -> None:
        for path, content in self.saved.items():
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)
        for folder in self.folders:
            folder.rmdir()


def apply_plans(plans: list[FormatPlan], *, profile_name: str, account: str | None) -> list[str]:
    """Write every planned change; restore all files if any step fails."""
    from ..native.runner import NativeOptions, run_status

    backups = _Backups()
    report: list[str] = []
    try:
        for plan in plans:
            state = plan.state
            if plan.new_config is not None:
                backups.keep(state.config_path)
                _write_atomic(state.config_path, plan.new_config)
            if (
                plan.npm_rewrite is not None
                and plan.npm_rewrite.moved
                and state.npm_lock is not None
            ):
                lockfiles.plan_npm_rewrite(
                    state.npm_lock, plan.url, state.endpoints, apply=True, scopes=state.npm_scopes
                )
                backups.keep(state.npm_lock.path)
                _write_atomic(state.npm_lock.path, lockfiles.dump_npm_lock(state.npm_lock))
        for plan in plans:
            state = plan.state
            if not plan.uv_relock or state.uv_lock is None:
                continue
            backups.keep(state.uv_lock)
            before = lockfiles.uv_versions(lockfiles.read_uv_lock(state.uv_lock))
            status = run_status(
                "uv",
                ["lock"],
                NativeOptions(profile=profile_name, account=account, announce=False),
            )
            if not status.succeeded:
                raise InitError(
                    f"`uv lock` through {_describe(plan.found).split('  ', 1)[0]} failed, for "
                    "example because it does not serve a locked package. The project files "
                    "are unchanged."
                )
            after = lockfiles.uv_versions(lockfiles.read_uv_lock(state.uv_lock))
            changes = lockfiles.version_changes(before, after)
            if changes:
                report.append(f"uv lock changed {_count(len(changes), 'locked version')}:")
                report.extend(f"  {line}" for line in changes)
        for plan in plans:
            lock = plan.state.project.lock if plan.state.project is not None else None
            if plan.composer_relock and lock is not None:
                backups.keep(lock)
                report.extend(_relock_composer(plan, lock, profile_name, account))
    except OSError as exc:
        backups.restore()
        raise InitError(
            f"Cannot write {exc.filename or 'a project file'}: {exc.strerror or exc}. "
            "The project files are unchanged."
        ) from exc
    except BaseException:
        backups.restore()
        raise
    return report


def _relock_composer(
    plan: FormatPlan, lock: Path, profile_name: str, account: str | None
) -> list[str]:
    from ..native.runner import NativeOptions, run_status

    before = lockfiles.uv_versions(composer_packages(lock))
    # `--lock` keeps every version, and the others keep it from running code or installing.
    status = run_status(
        "composer",
        ["update", "--lock", "--no-install", "--no-scripts", "--no-plugins"],
        NativeOptions(profile=profile_name, account=account, announce=False),
    )
    if not status.succeeded:
        raise InitError(
            f"`composer update --lock` through {_describe(plan.found).split('  ', 1)[0]} failed, "
            "for example because it does not serve a locked package. The project files are "
            "unchanged."
        )
    changes = lockfiles.version_changes(before, lockfiles.uv_versions(composer_packages(lock)))
    if not changes:
        return []
    count = _count(len(changes), "locked version")
    return [f"composer update --lock changed {count}:", *(f"  {line}" for line in changes)]


def _done(message: str) -> None:
    """Report the outcome; with --json, stdout carries only the result document."""
    if output.is_json():
        output.note(message)
    else:
        output.success(message)


def _account_has(kind: str, profile_name: str, account: str | None) -> bool:
    from .audit.service import has_format

    context = _account(profile_name, account)
    client = ApiClient.from_profile(profile_name)
    return has_format(client, context.account_ref, cast("AuditFormat", kind))


def _names_the_way_around(exc: InitError, tool: str) -> InitError:
    return InitError(
        f"{exc} To leave {tool} as it is, name the tools to pin: `rvs art native init TOOL`."
    )


def run_init(
    requested: list[str],
    *,
    target: str | None,
    profile: str | None,
    account: str | None,
    yes: bool,
    dry_run: bool,
    replace: bool,
) -> dict:
    root = Path.cwd()
    profile_name = profile or cfg_mod.current_profile_name()
    tools = detect_tools(root, requested)
    # Only a person at a terminal chooses from the list or confirms; every
    # other run states the target and passes --yes.
    from ..interactive import terminal_available

    interactive = not yes and terminal_available()
    states: list[FormatState] = []
    if "uv" in tools:
        states.append(_uv_state(root, profile_name))
    npm_tools = [tool for tool in tools if TOOLS[tool] == "npm"]
    if npm_tools:
        states.append(_npm_state(root, npm_tools, profile_name))
    named = bool(requested)
    skipped: list[ValueError] = []
    for tool in OPTIONAL_TOOLS:
        if tool not in tools:
            continue
        try:
            states.append(_tool_state(root, tool, profile_name))
        except InitError as exc:
            if named or len(tools) == 1:
                raise
            raise _names_the_way_around(exc, tool) from exc
        except ValueError as exc:
            # The profile has no address of a format that its server does not have.
            if named:
                raise
            skipped.append(exc)
    plans = []
    for state in states:
        # A project file of an optional format does not stop the pins of the others.
        optional = not named and state.project is not None
        try:
            found = choose(
                state,
                target=target,
                profile_name=profile_name,
                account=account,
                interactive=interactive,
                dry_run=dry_run and not yes,
                yes=yes,
            )
        except NoTargetError as exc:
            if not optional:
                raise InitError(str(exc)) from exc
            skipped.append(exc)
            if _account_has(state.kind, profile_name, account):
                output.note(f"{state.tools[0]} is not pinned. {exc}")
            continue
        except ApiError as exc:
            # A server without the format refuses its name.
            if not optional or exc.status_code not in {400, 422}:
                raise
            skipped.append(ValueError(str(exc)))
            continue
        try:
            plans.append(plan_format(state, found, replace=replace))
        except InitError as exc:
            if not optional or len(states) == 1:
                raise
            raise _names_the_way_around(exc, state.tools[0]) from exc
    if not plans:
        raise InitError(str(skipped[0]))
    result = {
        "dry_run": dry_run,
        "formats": [
            {
                "format": plan.state.kind,
                "tools": plan.state.tools,
                "target": plan.found.target.display_selector,
                "address": plan.url,
                "config": str(plan.state.config_path),
                "config_changes": plan.config_changes,
                "lockfile_moves": plan.npm_rewrite.moved if plan.npm_rewrite else 0,
                "relock": plan.uv_relock or plan.composer_relock,
            }
            for plan in plans
        ],
        "written": [],
        "version_changes": [],
    }
    pending = [plan for plan in plans if plan.changes_anything]
    summary = [line for plan in plans for line in describe_plan(plan)]
    if not pending:
        for line in summary:
            output.note(clean_display(line))
        _done("The project is already pinned; nothing to change.")
        return result
    if dry_run:
        for line in summary:
            output.note(clean_display(line))
        output.note("Dry run: nothing was written.")
        return result
    if not yes:
        if not interactive:
            # Nothing is written without a person's answer or an explicit --yes.
            raise InitError(
                "init writes project files only after confirmation. Run it in a terminal, or "
                "pass --yes with --target (or a saved selection)."
            )
        for line in summary:
            output.err_console.print(escape(clean_display(line)), highlight=False)
    else:
        # A --yes run records what it changes in the job log.
        for line in summary:
            output.note(clean_display(line))
    confirm_question("Write these changes?", yes=yes, skip_option="--yes")
    report = apply_plans(pending, profile_name=profile_name, account=account)
    written: Counter[str] = Counter()
    for plan in pending:
        if plan.new_config is not None:
            written[display_path(plan.state.config_path)] += 1
        if plan.npm_rewrite is not None and plan.npm_rewrite.moved and plan.state.npm_lock:
            written[display_path(plan.state.npm_lock.path)] += 1
        if plan.uv_relock and plan.state.uv_lock is not None:
            written[display_path(plan.state.uv_lock)] += 1
        if plan.composer_relock and plan.state.project and plan.state.project.lock:
            written[display_path(plan.state.project.lock)] += 1
    for line in report:
        output.note(line)
    result["written"] = list(written)
    result["version_changes"] = report
    _done(f"Pinned. Commit {', '.join(written)} so everyone installs the same way.")
    return result
