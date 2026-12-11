"""Credential-aware native package-manager launchers.

These wrappers never persist Ravenstash credentials into package-manager config
files. They require a selected target, preserve additional native sources, and inject
short-lived credentials for the child process without editing lockfiles. Each
tool's behavior lives in its adapter (see `adapters.py`).
"""

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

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
    child_environment,
    exit_like,
    spawn_and_wait,
    terminate_after_cleanup,
)
from ..tool_advisories import warn_if_old
from .adapters import NativeTool, adapter_for
from .common import PackageOperation, RegistryRoute


if TYPE_CHECKING:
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
        if not status.succeeded:
            # Raised inside the block, so the temporary credentials go first.
            exit_like(status)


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
    if (
        not options.target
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
    route = _resolve_route(
        adapter.kind,
        options,
        operations,
        artifacts=adapter.publish_items(argv) if adapter.is_publishing(argv) else None,
        confirmation=adapter.confirmation(argv, env),
        duration_seconds=(
            CODE_RUN_NATIVE_DURATION_SECONDS
            if adapter.runs_code(argv)
            else STATIC_NATIVE_DURATION_SECONDS
        ),
    )
    adapter.inject(
        cmd,
        native_arg_start,
        env,
        route,
        temp_dir,
        isolate=options.native_config == "isolate",
    )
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
    artifacts: list[PublishItem] | None = None,
    confirmation: str | None = None,
    duration_seconds: int = STATIC_NATIVE_DURATION_SECONDS,
) -> RegistryRoute:
    context = registry_context(
        kind=kind,
        target_flag="--rvs-target",
        target=options.target,
        repo=None,
        profile=options.profile,
        account_ref=_selected_account_ref(options),
        operations=operations,
        duration_seconds=duration_seconds,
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
    )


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
