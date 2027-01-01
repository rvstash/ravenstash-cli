"""Credential-aware native package-manager launchers.

These wrappers never persist Ravenstash credentials into package-manager config
files. They need a target: `--rvs-target`, the project pin (see `pin.py`), the
selection, or a personal account's default mirror. They preserve additional
native sources and inject short-lived credentials for the child process without
editing lockfiles. Each tool's behavior lives in its adapter (see `adapters.py`).
"""

import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .. import config as cfg_mod
from .. import output
from ..account.commands import acting_account_ref, resolve_account
from ..artifacts.targets import (
    PackageFormat,
    default_mirror_applies,
    interactive_session,
    registry_context,
)
from ..auth.token_format import CODE_RUN_NATIVE_DURATION_SECONDS, STATIC_NATIVE_DURATION_SECONDS
from ..publishing import PublishItem, confirm_change, confirm_context
from ..subprocesses import (
    ChildStatus,
    child_environment,
    exit_like,
    spawn_and_wait,
    terminate_after_cleanup,
)
from ..tool_advisories import warn_if_old
from .adapters import NativeTool, adapter_for
from .arrival import require_settings_arrive
from .common import PackageOperation, RegistryRoute
from .pin import (
    ProjectPin,
    classify_address,
    display_path,
    npm_project_root,
    npmrc_scoped_registries,
    recognize,
    same_target,
)


if TYPE_CHECKING:
    from ..artifacts.targets import RegistryContext
    from .adapter import NativeAdapter


ConfigPolicy = Literal["respect", "override", "isolate"]

POLICIES: tuple[ConfigPolicy, ...] = ("respect", "override", "isolate")


@dataclass(frozen=True)
class NativeOptions:
    yes: bool = False
    profile: str | None = None
    target: str | None = None
    account: str | None = None
    account_ref: str | None = None
    native_config: ConfigPolicy = "respect"
    # `rvs pip --rvs-python`: the interpreter whose pip runs.
    python: str | None = None
    # False for the `uv lock` that `rvs art native init` runs: it is moving the
    # project to its pin, so notes about the pin and old lockfile addresses
    # would only confuse.
    announce: bool = True


@dataclass(frozen=True)
class TargetChoice:
    """The target one run uses and why: `flag`, `pin`, or `selection`.

    `selection` covers the saved selection and a personal account's default
    mirror, which the target resolution chooses between.
    """

    target: str | None
    source: Literal["flag", "pin", "selection"]
    pin: ProjectPin | None = None


def choose_target(
    options: NativeOptions,
    pin: ProjectPin | None,
    saved: cfg_mod.ArtifactTarget | None,
    operations: tuple[PackageOperation, ...],
) -> TargetChoice:
    """Order: `--rvs-target`, the project pin, the selection, the default mirror.

    A change (publish, delete, tag) goes to a pinned repository but never to a
    pinned mirror, which is read-only: there the selection applies. With
    `--rvs-native-config override`, a saved selection comes before the pin.
    """
    if options.target:
        return TargetChoice(options.target, "flag", pin)
    if pin is None:
        return TargetChoice(None, "selection")
    if set(operations) - {"read"}:
        if pin.target.target_type == "repository":
            return TargetChoice(pin.target.selector, "pin", pin)
        return TargetChoice(None, "selection", pin)
    if options.native_config == "override" and saved is not None:
        return TargetChoice(None, "selection", pin)
    return TargetChoice(pin.target.selector, "pin", pin)


def _project_pin(
    adapter: NativeAdapter, argv: list[str], options: NativeOptions
) -> ProjectPin | None:
    source = adapter.pin_source(argv)
    if source is None:
        return None
    profile_name = options.profile or cfg_mod.current_profile_name()
    try:
        endpoints = cfg_mod.load().active_profile(profile_name).native_registries
    except ValueError:
        return None
    return recognize(source, endpoints.package(adapter.kind), adapter.kind)


def _selection_is_pin(saved: cfg_mod.ArtifactTarget, pin: ProjectPin) -> bool:
    if pin.target.target_type == "repository":
        return saved.stable_selector == pin.target.selector
    name = pin.target.native_path.split("/", 1)[1]
    return saved.target_type == pin.target.target_type and saved.remote_name_cache == name


def _explain_choice(
    choice: TargetChoice,
    route: RegistryRoute,
    saved: cfg_mod.ArtifactTarget | None,
    operations: tuple[PackageOperation, ...],
) -> None:
    pin = choice.pin
    if pin is None or same_target(pin, route.native_path):
        return
    where = display_path(pin.source.path)
    target = route.target_display or route.native_path
    reads = not set(operations) - {"read"}
    if choice.source == "flag" and reads:
        output.warn(
            f"This project pins another target in {where}. --rvs-target {target} is used for "
            "this command only; lockfile entries it writes will point at that target."
        )
    elif choice.source == "selection" and reads:
        output.note(
            f"Using your selection {target} (--rvs-native-config override) instead of the "
            f"target this project pins in {where}."
        )


@dataclass
class ExecutionPlan:
    cmd: list[str]
    env: dict[str, str]
    native_command: tuple[str, ...]
    route: RegistryRoute | None = None
    publishing: bool = False


def normalize_policy(value: str) -> ConfigPolicy:
    policy = value.strip().lower()
    if policy not in POLICIES:
        joined = ", ".join(POLICIES)
        output.fatal(f"Unknown --rvs-native-config '{value}'. Use one of: {joined}.")
    return policy  # type: ignore[return-value]


def run(tool: NativeTool, argv: list[str], options: NativeOptions) -> None:
    """Run *tool* with ephemeral Ravenstash credential injection."""
    run_status(tool, argv, options, exit_on_failure=True)


def run_status(
    tool: NativeTool, argv: list[str], options: NativeOptions, *, exit_on_failure: bool = False
) -> ChildStatus:
    """Run *tool* like `run`, and return its status instead of exiting on failure."""
    adapter = adapter_for(tool, options.python)
    with terminate_after_cleanup(), tempfile.TemporaryDirectory(prefix="rvs-native-") as temp_dir:
        plan = _build_plan(adapter, argv, options, Path(temp_dir))
        targeted = bool(plan.native_command)
        if targeted:
            warn_if_old(adapter.advisory, list(plan.native_command))
            adapter.before_run(argv)
        status = spawn_and_wait(plan.cmd, plan.env)
        if status.exit_code and targeted:
            # A tool killed by a signal was interrupted, not refused: no hints.
            adapter.after_failure(argv)
            _plan_limit_hint(plan)
        if exit_on_failure and not status.succeeded:
            # Raised inside the block, so the temporary credentials go first.
            exit_like(status)
        return status


def _plan_limit_hint(plan: ExecutionPlan) -> None:
    """Say when a plan limit of the target's account explains a failed run.

    Package tools such as pip and Maven often hide the registry's refusal, so
    the usage of the account that owns the target is read once with a short
    timeout. Nothing is printed when no limit is reached or the read fails.
    """
    route = plan.route
    if route is None or route.profile_name is None or route.account_ref is None:
        return
    from ..artifacts.usage import print_limit_hint

    print_limit_hint(route.profile_name, route.account_ref, publishing=plan.publishing)


def _build_plan(
    adapter: NativeAdapter,
    argv: list[str],
    options: NativeOptions,
    temp_dir: Path,
) -> ExecutionPlan:
    env = child_environment()
    native_args = adapter.native_args(argv)
    command_prefix = adapter.command_prefix()
    cmd = [*command_prefix, *native_args]
    native_arg_start = len(command_prefix)
    if not adapter.needs_target(native_args):
        return ExecutionPlan(cmd=cmd, env=env, native_command=())
    account_ref = _selected_account_ref(options)
    operations = adapter.operations(argv)
    saved = cfg_mod.selected_artifact_target(options.profile, account_ref, adapter.kind)
    pin = _project_pin(adapter, argv, options)
    choice = choose_target(options, pin, saved, operations)
    if (
        choice.target is None
        and saved is None
        and not _may_use_default_mirror(options, account_ref, adapter.kind, operations)
    ):
        if set(operations) - {"read"}:
            output.fatal(
                f"No {adapter.kind} repository is selected. Publishing needs a private "
                "repository: run `rvs art select NAMESPACE/REPOSITORY` or pass --rvs-target."
            )
        output.fatal(
            f"No Ravenstash target is selected for {adapter.kind}. Choose a mirror or repository "
            "with `rvs art select`, or pass --rvs-target."
        )
    adapter.preflight(argv, command_prefix)
    # Never infer a target from native defaults or run an unconfigured client. A
    # personal account's interactive read may use its default Ravenstash mirror.
    duration_seconds = (
        CODE_RUN_NATIVE_DURATION_SECONDS
        if adapter.runs_code(argv)
        else STATIC_NATIVE_DURATION_SECONDS
    )
    route = _resolve_route(
        adapter.kind,
        options,
        operations,
        choice,
        artifacts=adapter.publish_items(argv) if adapter.is_publishing(argv) else None,
        confirmation=adapter.confirmation(argv, env),
        duration_seconds=duration_seconds,
    )
    if options.announce:
        if choice.source == "pin" and pin is not None and saved is not None:
            if not _selection_is_pin(saved, pin):
                output.note(
                    f"Using {route.target_display}, the target this project pins in "
                    f"{display_path(pin.source.path)}, instead of your {adapter.kind} "
                    f"selection {saved.display_selector}."
                )
        _explain_choice(choice, route, saved, operations)
    if adapter.kind == "npm" and not set(operations) - {"read"}:
        route = _with_scoped_tokens(adapter, argv, options, route, duration_seconds, choice)
    adapter.inject(
        cmd,
        native_arg_start,
        env,
        route,
        temp_dir,
        isolate=options.native_config == "isolate",
    )
    question = adapter.address_question(command_prefix, env, route)
    if question is not None:
        require_settings_arrive(
            adapter.name, question, env, route.target_display or route.native_path
        )
    if options.announce:
        from .sources import warn_additional_sources

        warn_additional_sources(adapter, argv, cmd[native_arg_start:], env, route)
    return ExecutionPlan(
        cmd=cmd,
        env=env,
        native_command=tuple(command_prefix),
        route=route,
        publishing="publish" in operations,
    )


def _resolve_route(
    kind: PackageFormat,
    options: NativeOptions,
    operations: tuple[PackageOperation, ...],
    choice: TargetChoice,
    artifacts: list[PublishItem] | None = None,
    confirmation: str | None = None,
    duration_seconds: int = STATIC_NATIVE_DURATION_SECONDS,
) -> RegistryRoute:
    context = registry_context(
        kind=kind,
        target_flag="--rvs-target",
        target=choice.target,
        repo=None,
        profile=options.profile,
        account_ref=_selected_account_ref(options),
        operations=operations,
        duration_seconds=duration_seconds,
        # A pinned repository may belong to an organization; saying so on every
        # install would only repeat what the project file states.
        announce_owner=choice.source != "pin",
    )
    if artifacts is not None:
        confirm_context(context, artifacts, yes=options.yes)
    if confirmation is not None:
        confirm_change(context, confirmation, yes=options.yes)
    return RegistryRoute(
        kind=kind,
        read_base_url=context.read_base_url,
        push_base_url=context.push_base_url,
        native_path=context.native_path,
        package_token=context.token,
        profile_name=context.profile_name,
        account_ref=context.account_ref,
        target_display=context.target.display_selector,
        pinned_address=(
            choice.pin.source.address if choice.source == "pin" and choice.pin is not None else None
        ),
        pin_root=choice.pin.root if choice.pin is not None else None,
    )


def _with_scoped_tokens(
    adapter: NativeAdapter,
    argv: list[str],
    options: NativeOptions,
    route: RegistryRoute,
    duration_seconds: int,
    choice: TargetChoice,
) -> RegistryRoute:
    """Add a read credential for each other Ravenstash target the project names.

    `@acme:registry=` in the project `.npmrc` sends `@acme` packages to that
    registry; npm then needs its credential next to the main one. When this run
    uses another target than the project pin (`--rvs-target`, or the selection
    with `override`), the lockfile still names the pin's addresses, so the pin
    gets one too.
    """
    project = npm_project_root(adapter.project_dir(argv))
    npmrc = project / ".npmrc" if project is not None else None
    if npmrc is None or not npmrc.is_file():
        return route
    profile_name = options.profile or cfg_mod.current_profile_name()
    endpoints = cfg_mod.load().active_profile(profile_name).native_registries.package("npm")
    tokens: list[tuple[str, str]] = []
    seen = {route.native_path.strip("/")}
    named = dict(npmrc_scoped_registries(npmrc))
    if choice.pin is not None and choice.source != "pin":
        named["the project pin"] = choice.pin.source.address
    for scope, address in named.items():
        target = classify_address(address, endpoints, "npm")
        if target is None or target.native_path in seen:
            continue
        seen.add(target.native_path)
        context, reason = _quiet_read_context(
            kind="npm",
            target=target.selector,
            profile=options.profile,
            account_ref=_selected_account_ref(options),
            operations=("read",),
            duration_seconds=duration_seconds,
            announce_owner=False,
        )
        if context is None:
            # The command's own target still works; only these packages fail.
            registry = (
                f"the {scope} registry the project .npmrc names"
                if scope.startswith("@")
                else "the target this project pins"
            )
            output.warn(
                f"This account cannot read {registry} ({reason}). Packages npm downloads "
                "from it will fail."
            )
            continue
        scoped = RegistryRoute(
            kind="npm",
            read_base_url=context.read_base_url,
            push_base_url=context.push_base_url,
            native_path=context.native_path,
            package_token=context.token,
        )
        tokens.append((scoped.npm_registry_url, context.token))
        if address.rstrip("/") + "/" != scoped.npm_registry_url:
            tokens.append((address, context.token))
    return replace(route, scoped_tokens=tuple(tokens)) if tokens else route


def _quiet_read_context(**kwargs: Any) -> tuple[RegistryContext | None, str]:
    """Return `registry_context(**kwargs)`, or None and the reason it failed.

    A failure is not printed as an error: the caller decides what it means.
    """
    import json

    from rich.text import Text

    with output.err_console.capture() as capture:
        try:
            context = registry_context(**kwargs)
        except SystemExit:
            context = None
    printed = capture.get()
    if context is not None:
        if printed:
            output.err_console.file.write(printed)
        return context, ""
    reason = Text.from_ansi(printed).plain.strip()
    try:
        reason = str(json.loads(reason.splitlines()[-1]).get("message", reason))
    except ValueError, IndexError, AttributeError:
        pass
    reason = reason.removeprefix("Error:").strip().rstrip(".")
    return None, reason or "the credential could not be created"


def _may_use_default_mirror(
    options: NativeOptions,
    account_ref: str | None,
    kind: PackageFormat,
    operations: tuple[PackageOperation, ...],
) -> bool:
    """Return whether an unselected read may fall back to the default mirror.

    The account is resolved when the route is, so an account not cached yet is
    given the benefit of the doubt here and checked there.
    """
    if not interactive_session() or set(operations) - {"read"}:
        return False
    account = cfg_mod.cached_account(options.profile, account_ref) if account_ref else None
    return account is None or default_mirror_applies(account, kind, operations)


def _selected_account_ref(options: NativeOptions) -> str | None:
    if options.account_ref:
        return options.account_ref
    if options.account:
        return str(resolve_account(options.account, options.profile)["ref"])
    return acting_account_ref(options.profile or cfg_mod.current_profile_name())


def _operations_for(tool: NativeTool, argv: list[str]) -> tuple[PackageOperation, ...]:
    return adapter_for(tool).operations(argv)


def _is_publishing(tool: NativeTool, argv: list[str]) -> bool:
    return adapter_for(tool).is_publishing(argv)


def _inject_override(
    tool: NativeTool,
    cmd: list[str],
    native_arg_start: int,
    env: dict[str, str],
    route: RegistryRoute,
    temp_dir: Path,
    *,
    isolate: bool,
) -> None:
    adapter_for(tool).inject(cmd, native_arg_start, env, route, temp_dir, isolate=isolate)
