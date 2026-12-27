"""`rvs auth` command group."""

import json
import os
import sys
from typing import NoReturn

import click
import typer
from rich.markup import escape

from .. import auth as auth_mod
from .. import config as cfg_mod
from .. import output
from ..account.commands import identity_display, identity_federation, payload_display_name
from ..api import platform_path
from ..ci import CI_COMMANDS_HIDDEN
from ..client import ApiClient, ApiError, ApiRouteRetiredError
from ..code import CODE_COMMANDS_HIDDEN
from ..code.errors import code_command
from ..interactive import select_index
from . import control, os_keyring, stores
from .device import perform_device_login


app = typer.Typer(
    name="auth",
    help="Authenticate a Ravenstash user and manage local credentials.",
    no_args_is_help=True,
)
profile_app = typer.Typer(
    name="profile",
    help="Manage named local CLI profiles.",
    no_args_is_help=True,
)
storage_app = typer.Typer(
    name="storage",
    help="Choose, move, and diagnose where sign-in sessions are kept.",
    no_args_is_help=True,
)
app.add_typer(storage_app, name="storage")
ci_app = typer.Typer(
    name="ci",
    # It points to `rvs ci` only once `rvs --help` lists that.
    help="Check how a CI job signs in with CI federation."
    + ("" if CI_COMMANDS_HIDDEN else " For the workflows of your Git repositories, use `rvs ci`."),
    no_args_is_help=True,
)
app.add_typer(ci_app, name="ci")

FILE_STORE_NOTE = (
    "Credentials are stored in an obfuscated file only your user can read; it is not encryption."
)
_DOCTOR_HINT = " Run `rvs auth storage doctor` for options."
_TRADE_OFFS = {
    "keyring": "Protects against a stolen disk or backup; unlocked whenever you are logged in.",
    "file": "Obfuscation only: anything running as your user can read it.",
    "vault": (
        "A locked vault resists code running as you, but only while locked, and blocks "
        "agents until it is unlocked."
    ),
    "pass": "Deprecated; move sessions with `rvs auth storage set`.",
}


def _pass_deprecation(profile: str) -> str:
    return (
        "The pass store is deprecated; a future release moves its sessions automatically. "
        f"Move this session now with `rvs auth storage set keyring --profile {profile}` "
        "(or `file`, or `vault`)."
    )


def _current_profile_name(cfg: cfg_mod.RvsConfig) -> str:
    return cfg_mod.current_profile_name(cfg)


def _target_profile(profile: str | None, cfg: cfg_mod.RvsConfig) -> str:
    return profile or _current_profile_name(cfg)


def _require_profile(cfg: cfg_mod.RvsConfig, profile: str) -> None:
    if profile not in cfg.profiles:
        output.fatal(
            f"Profile '{profile}' is not configured. "
            f"Run `rvs auth login --profile {profile}` first."
        )


_OPTIONAL_FORMAT_LABELS: dict[cfg_mod.OptionalPackageFormat, str] = {
    "cargo": "Cargo",
    "nuget": "NuGet",
    "go": "Go",
    "composer": "Composer",
}


def _repository_status_fields(
    endpoints: cfg_mod.NativeRegistryEndpoints,
    *,
    verbose: bool,
) -> dict[str, str]:
    fields = {"Repository domain": cfg_mod.repository_domain_summary(endpoints)}
    if verbose:
        fields.update(
            {
                "PyPI read URL": endpoints.pypi.read_base_url,
                "PyPI push URL": endpoints.pypi.push_base_url,
                "PyPI mirror URL": endpoints.pypi.mirror_base_url,
                "npm read URL": endpoints.npm.read_base_url,
                "npm push URL": endpoints.npm.push_base_url,
                "npm mirror URL": endpoints.npm.mirror_base_url,
                "Maven read URL": endpoints.maven.read_base_url,
                "Maven push URL": endpoints.maven.push_base_url,
                "Maven mirror URL": endpoints.maven.mirror_base_url,
                "OCI registry URL": endpoints.oci_registry_base_url,
            }
        )
        for kind in cfg_mod.OPTIONAL_PACKAGE_FORMATS:
            if (named := endpoints.named(kind)) is not None:
                label = _OPTIONAL_FORMAT_LABELS[kind]
                fields.update(
                    {
                        f"{label} read URL": named.read_base_url,
                        f"{label} push URL": named.push_base_url,
                        f"{label} mirror URL": named.mirror_base_url,
                    }
                )
    return fields


def _render_profile_selector(
    profiles: list[str],
    selected_index: int,
    active_profile: str,
) -> str:
    lines = [
        "[bold]Select local Ravenstash profile[/]",
        "[dim]Use up/down and ENTER to confirm.[/]",
        "",
    ]
    for index, profile in enumerate(profiles):
        pointer = ">" if index == selected_index else " "
        active = " [dim](active)[/]" if profile == active_profile else ""
        label = f"[bold]{escape(profile)}[/]" if index == selected_index else escape(profile)
        lines.append(f"[cyan]{pointer}[/] {label}{active}")
    return "\n".join(lines)


def _select_profile_interactive(cfg: cfg_mod.RvsConfig) -> str:
    profiles = list(cfg.profiles)
    if not profiles:
        output.fatal("No profiles configured. Run `rvs auth login` first.")
    active_profile = _current_profile_name(cfg)
    initial_index = profiles.index(active_profile) if active_profile in profiles else 0
    selected_index = select_index(
        item_count=len(profiles),
        initial_index=initial_index,
        render=lambda index: _render_profile_selector(profiles, index, active_profile),
        unavailable_message="Cannot open profile selector. Use `rvs profile use <name>`.",
    )
    return profiles[selected_index]


def _warn_env_profile_override() -> None:
    if os.environ.get("RVS_PROFILE"):
        output.warn("RVS_PROFILE is set and still overrides the default profile in this shell.")


def _revoke_server_session(profile: str) -> ApiRouteRetiredError | None:
    """Revoke a profile's device session on its issuing API before local removal.

    Revocation stays best-effort. A retired route is returned so the command can
    finish removing local credentials and then fail with the update message.
    """
    retired: ApiRouteRetiredError | None = None
    try:
        revoked = auth_mod.revoke_stored_refresh_token(profile)
    except ApiRouteRetiredError as exc:
        retired, revoked = exc, False
    if revoked is None:
        return None
    if revoked:
        output.info(f"Device session for profile '{profile}' revoked on the server.")
        return None
    output.warn(
        f"Could not revoke the device session for profile '{profile}' on the server; "
        "its refresh token stays valid there until it expires. Local credentials are "
        "removed regardless."
    )
    return retired


def _fail_if_retired(retired: ApiRouteRetiredError | None) -> None:
    if retired is not None:
        output.fatal(str(retired))


def _interactive_terminal_available() -> bool:
    return sys.stdin.isatty() and output.console.is_terminal and not output.is_json()


def _store_state_fatal(exc: auth_mod.StoreStateError) -> NoReturn:
    output.fatal(
        str(exc),
        exit_code=auth_mod.STORE_STATE_EXIT_CODE,
        fields={"session_state": exc.state, "credential_store": exc.store},
    )


def _store_refusal_fatal(exc: auth_mod.NoCredentialStoreError, store: str) -> NoReturn:
    """Stop a command whose store cannot be used; a locked or unreachable one exits 69."""
    if exc.state is None:
        output.fatal(str(exc))
    output.fatal(
        f"{exc.state}: {exc}",
        exit_code=auth_mod.STORE_STATE_EXIT_CODE,
        fields={"session_state": exc.state, "credential_store": store},
    )


def _federation_fatal(exc: auth_mod.FederationError) -> NoReturn:
    output.fatal(str(exc), exit_code=exc.exit_code, fields=exc.error_fields())


def _credential_source() -> str:
    try:
        return auth_mod.credential_source()
    except auth_mod.FederationError as exc:
        _federation_fatal(exc)


def _refuse_ci_federation(command: str) -> None:
    """Stop a command that acts for a person while this job signs in as a CI workload."""
    if _credential_source() == "oidc":
        output.fatal(
            f"`{command}` is for a signed-in person. This job signs in as "
            f"{auth_mod.automation_label()} with CI federation; unset RVS_WORKLOAD and RVS_AUTH "
            "to use a stored login."
        )


def _assertion_label(source: str | None) -> str:
    """Name where the assertion comes from; the Kubernetes token by its file."""
    if source == control.ASSERTION_FROM_KUBERNETES:
        return f"Kubernetes service-account token ({control.kubernetes_token_file()})"
    if source == control.ASSERTION_FROM_GITHUB:
        return f"requested from {control.github_job_service()}"
    return "RVS_OIDC_TOKEN" if source == control.ASSERTION_FROM_ENV else "none available"


def _federation_status(
    profile_name: str, *, check: bool
) -> tuple[dict[str, str | None], dict[str, object], auth_mod.FederationError | None]:
    """Describe workload federation for status output; exchange only with *check*.

    Never shows the OIDC token or the workload session. Without *check*, a
    Kubernetes token file is read to report a missing, unreadable, or legacy
    token, but nothing is sent.
    """
    profile = cfg_mod.load().active_profile(profile_name)
    audience = control.audience(profile.api_url)
    source = control.assertion_source()
    workload = control.workload_ref()
    kubernetes = source == control.ASSERTION_FROM_KUBERNETES
    pairs: dict[str, str | None] = {
        "Credential source": (
            "Kubernetes workload sign-in (RVS_WORKLOAD)"
            if kubernetes
            else "CI federation (RVS_WORKLOAD)"
        ),
        "Workload": workload,
        "OIDC token": _assertion_label(source),
        "Audience": audience,
        "Ravenstash API": profile.api_url,
    }
    values: dict[str, object] = {
        "credential_source": auth_mod.CI_FEDERATION,
        "workload": workload,
        "assertion_source": source,
        "audience": audience,
        "api_url": profile.api_url,
    }
    if kubernetes:
        values["token_file"] = control.kubernetes_token_file()
    error = None if source is not None else control.missing_assertion_error(audience)
    if kubernetes and not check:
        try:
            control.read_kubernetes_token(audience)
        except auth_mod.FederationError as exc:
            error = exc
    if check and error is None:
        try:
            session = auth_mod.workload_session(profile_name)
        except auth_mod.FederationError as exc:
            error = exc
        else:
            pairs.update(
                {
                    "Account": f"{payload_display_name(session.account)} ({session.account['ref']})",
                    "Workload name": session.workload["name"],
                    "Trust": session.trust["ref"],
                    "Provider": session.trust["provider"],
                    "Access ceiling": session.trust["access_ceiling"],
                    "Authorization expires at": session.authorization_expires_at.isoformat(),
                }
            )
            values["check"] = session.summary()
    return pairs, values, error


def _warn_if_short_vault_passphrase(passphrase: str) -> None:
    if (
        stores.vault.MIN_PASSPHRASE_LENGTH
        <= len(passphrase)
        < stores.vault.RECOMMENDED_PASSPHRASE_LENGTH
    ):
        output.warn(
            f"This passphrase is accepted, but {stores.vault.RECOMMENDED_PASSPHRASE_LENGTH}+ "
            "characters or a short multi-word passphrase is recommended."
        )


def _prepare_vault(command: str) -> None:
    """Set up or unlock the vault, which needs a passphrase typed in a terminal."""
    if stores.vault.exists():
        if stores.vault.agent_running():
            return
        if not _interactive_terminal_available():
            output.fatal(
                "The rvs vault is locked, and unlocking it needs a terminal. Run "
                f"`rvs auth storage unlock` in a terminal, then `{command}`.",
                exit_code=auth_mod.STORE_STATE_EXIT_CODE,
                fields={"session_state": auth_mod.STORE_LOCKED, "credential_store": "vault"},
            )
        credential_storage_unlock()
        return
    if not _interactive_terminal_available():
        output.fatal(
            f"Setting up the rvs vault needs a terminal for its passphrase. Run `{command}` in a terminal."
        )
    output.info(
        "The rvs vault keeps your session encrypted with a passphrase. It must be unlocked "
        "after each reboot or 8 idle hours, and agents cannot use rvs while it is locked."
    )
    passphrase = typer.prompt(
        "New rvs vault passphrase (8 character minimum; 12+ recommended)",
        hide_input=True,
    )
    confirmation = typer.prompt("Confirm vault passphrase", hide_input=True)
    if passphrase != confirmation:
        output.fatal("Vault passphrases do not match.")
    _warn_if_short_vault_passphrase(passphrase)
    try:
        stores.vault.initialize(passphrase)
    except stores.vault.VaultError as exc:
        output.fatal(str(exc))
    output.success("rvs vault set up and unlocked.")


def _ready_store(store: str, command: str) -> None:
    """Make *store* usable for a write, then prove it with a disposable round trip."""
    try:
        auth_mod.check_selectable_store(store)
    except auth_mod.NoCredentialStoreError as exc:
        _store_refusal_fatal(exc, store)
    if store == "vault":
        _prepare_vault(command)
    try:
        auth_mod.preflight_store(store)
    except auth_mod.NoCredentialStoreError as exc:
        _store_refusal_fatal(exc, store)


def _warn_deprecated_insecure_storage_flag(allow_insecure_storage: bool) -> None:
    if allow_insecure_storage:
        output.warn(
            "--allow-insecure-storage is no longer needed and will be removed in a future "
            "release; the credential file needs no acknowledgement."
        )


@app.command("login")
def login(
    profile: str | None = typer.Option(
        None,
        "--profile",
        "-p",
        help="Local profile to write credentials into (default: selected profile).",
    ),
    api_url: str | None = typer.Option(
        None,
        "--api-url",
        hidden=True,
    ),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Suppress the browser-opening hint."
    ),
    duration: str | None = typer.Option(
        None,
        "--duration",
        help=(
            "Sign-in ends after this long without use (12 hours to 180 days; "
            "default 180 days). Each use extends it."
        ),
    ),
    credential_store: str | None = typer.Option(
        None,
        "--credential-store",
        help=(
            "Where to keep this session: auto (default: the OS keyring, or an obfuscated "
            "file where there is none), keyring, file, or vault."
        ),
    ),
    setup_git: bool | None = typer.Option(
        None,
        "--setup-git/--no-setup-git",
        hidden=CODE_COMMANDS_HIDDEN,
        help=(
            "Also run `rvs auth setup-git`, so git signs in to Ravenstash Git repositories "
            "with rvs. Default: ask in a terminal when git is not set up for them."
        ),
    ),
    allow_insecure_storage: bool = typer.Option(
        False,
        "--allow-insecure-storage",
        hidden=True,
    ),
) -> None:
    """Authenticate through Ravenstash browser/device login."""
    _refuse_ci_federation("rvs auth login")
    _warn_deprecated_insecure_storage_flag(allow_insecure_storage)
    cfg = cfg_mod.load()
    profile_name = _target_profile(profile, cfg)
    try:
        choice = auth_mod.choose_login_store(profile_name, credential_store)
    except auth_mod.NoCredentialStoreError as exc:
        _store_refusal_fatal(exc, credential_store or "keyring")
    except auth_mod.StoreConflictError as exc:
        output.fatal(str(exc))
    command = "rvs auth login" + (
        f" --credential-store {choice.store}" if credential_store is not None else ""
    )
    _ready_store(choice.store, command)
    if choice.automatic_file:
        output.info(auth_mod.FILE_STORE_NOTICE)
    perform_device_login(
        profile=profile_name,
        api_url=api_url,
        no_browser=no_browser,
        duration=duration,
        credential_store=choice.store,
    )
    if setup_git is not False:
        _set_up_git_after_login(profile_name, asked=setup_git is True)


@code_command
def _set_up_git_after_login(profile_name: str, *, asked: bool) -> None:
    """Configure git after a login: at once when *asked*, else only after a yes in a terminal."""
    if not asked and (CODE_COMMANDS_HIDDEN or not _interactive_terminal_available()):
        return
    from ..code import setup_git as setup_git_mod

    if asked:
        setup_git_mod.report(setup_git_mod.setup_git([], unset=False, profile=profile_name))
    else:
        setup_git_mod.offer(profile_name)


def _automatic_choice_label(probe: os_keyring.Probe, store: str | None) -> str:
    if probe.presence == "locked":
        return "keyring (locked: unlock it, or log in from a terminal)"
    if probe.presence == "failed":
        return f"none (keyring check failed: {probe.detail.rstrip('.')})"
    if store == "file":
        return "file (no OS keyring here)"
    return store or "none (use RVS_TOKEN)"


@storage_app.command("doctor")
def keyring_doctor(
    profile: str | None = typer.Option(
        None, "--profile", "-p", help="Local profile whose store should be checked."
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="With CI federation, also exchange this job's OIDC token once and show the result.",
    ),
) -> None:
    """Show where the session is kept, what this machine offers, and each store's trade-off."""
    cfg = cfg_mod.load()
    profile_name = _target_profile(profile, cfg)
    statuses = auth_mod.credential_store_statuses()
    try:
        store = auth_mod.profile_store(profile_name)
        state = auth_mod.session_state(profile_name)
    except auth_mod.StoreConflictError as exc:
        output.fatal(str(exc))
    except auth_mod.FederationError as exc:
        _federation_fatal(exc)
    automatic_probe = os_keyring.probe(for_auto=True)
    automatic_store = auth_mod.automatic_login_store(automatic_probe)
    automatic_label = _automatic_choice_label(automatic_probe, automatic_store)
    # A profile without a store is checked against what its next login would use.
    check_store = store or automatic_store
    round_trip = "not run"
    round_trip_error: str | None = None
    keyring_locked = store is None and automatic_probe.presence == "locked"
    if (
        check_store is not None
        and not keyring_locked
        and state not in {auth_mod.STORE_LOCKED, auth_mod.TOKEN_ENV, auth_mod.CI_FEDERATION}
    ):
        try:
            auth_mod.preflight_store(check_store)
            round_trip = f"passed ({check_store})"
        except auth_mod.NoCredentialStoreError as exc:
            round_trip = f"failed ({check_store})"
            round_trip_error = str(exc)

    rows = [
        [
            status.name,
            "yes" if status.available else "no",
            status.backend,
            status.detail,
            _TRADE_OFFS[status.name],
        ]
        for status in statuses
    ]
    output.table(
        ["Store", "Available", "Backend", "Detail", "Trade-off"],
        rows,
        title="Credential stores",
        json_keys=["store", "available", "backend", "detail", "trade_off"],
    )
    federation_pairs: dict[str, str | None] = {}
    federation_values: dict[str, object] = {}
    federation_error: auth_mod.FederationError | None = None
    if state == auth_mod.CI_FEDERATION:
        federation_pairs, federation_values, federation_error = _federation_status(
            profile_name, check=check
        )
    pairs = {
        "Profile": profile_name,
        "Session state": state,
        **federation_pairs,
        "Profile store": store or "none",
        "Default for new logins": cfg.credential_store,
        "Automatic choice here": automatic_label,
        "RVS_CREDENTIAL_STORE": os.environ.get("RVS_CREDENTIAL_STORE"),
        "RVS_TOKEN set": "yes" if os.environ.get("RVS_TOKEN") else "no",
        "Write/read/delete check": round_trip,
        "Check error": round_trip_error,
    }
    output.kv(
        pairs,
        json_values={
            "profile": profile_name,
            "session_state": state,
            **({"ci_federation": federation_values} if federation_values else {}),
            "credential_store": store,
            "default_credential_store": cfg.credential_store,
            "automatic_choice": automatic_store,
            "keyring": automatic_probe.presence,
            "write_read_delete_check": round_trip,
            "check_error": round_trip_error,
        },
    )
    if federation_error is not None:
        _federation_fatal(federation_error)
    if store == "pass":
        output.warn(_pass_deprecation(profile_name))
    elif store == "file":
        output.info(FILE_STORE_NOTE)
    if state in auth_mod.STORE_STATES:
        error = auth_mod.store_state_error(profile_name, allow_unlock=False)
        if error is not None:
            output.warn(error.fix)
        raise typer.Exit(auth_mod.STORE_STATE_EXIT_CODE)
    if round_trip.startswith("failed"):
        raise typer.Exit(1)


@storage_app.command("setup", hidden=True)
def credential_storage_setup(
    store: str | None = typer.Option(
        None,
        "--store",
        help="Store to prepare and use for future logins: keyring, file, or vault.",
    ),
    allow_insecure_storage: bool = typer.Option(
        False,
        "--allow-insecure-storage",
        hidden=True,
    ),
) -> None:
    """Prepare a credential store (deprecated: use `rvs auth storage set`)."""
    _warn_deprecated_insecure_storage_flag(allow_insecure_storage)
    output.warn(
        "`rvs auth storage setup` is deprecated. Use `rvs auth storage set STORE` to move a "
        "session, or `rvs auth storage set STORE --default` for future logins."
    )
    if store is None:
        output.info("No setup is needed: `rvs auth login` chooses a store automatically.")
        return
    try:
        normalized = auth_mod.normalize_store(store)
    except ValueError as exc:
        output.fatal(str(exc))
    _ready_store(normalized, f"rvs auth storage setup --store {normalized}")
    # As in earlier releases, the prepared store becomes the default for new logins.
    _set_default_store(normalized)
    output.success(f"Credential storage is ready using '{normalized}'.")


@storage_app.command("unlock")
def credential_storage_unlock() -> None:
    """Unlock the rvs vault for this login session (needs a terminal)."""
    if not stores.vault.exists():
        output.fatal("The rvs vault is not set up. Run `rvs auth storage set vault` in a terminal.")
    if stores.vault.agent_running():
        output.info("The rvs vault is already unlocked.")
        return
    if not _interactive_terminal_available():
        output.fatal(
            "Unlocking the rvs vault needs a terminal. Run `rvs auth storage unlock` in one.",
            exit_code=auth_mod.STORE_STATE_EXIT_CODE,
            fields={"session_state": auth_mod.STORE_LOCKED, "credential_store": "vault"},
        )
    passphrase = typer.prompt("rvs vault passphrase", hide_input=True)
    try:
        stores.vault.unlock(passphrase)
    except stores.vault.VaultError as exc:
        output.fatal(str(exc))
    output.success("rvs vault unlocked.")


@storage_app.command("lock")
def credential_storage_lock() -> None:
    """Forget the vault key held by the session agent."""
    if stores.vault.lock():
        output.success("rvs vault locked.")
    else:
        output.info("The rvs vault is already locked.")


@storage_app.command("change-passphrase")
def credential_storage_change_passphrase() -> None:
    """Replace the rvs vault passphrase (needs a terminal)."""
    if not stores.vault.exists():
        output.fatal("The rvs vault is not set up. Run `rvs auth storage set vault` in a terminal.")
    if not _interactive_terminal_available():
        output.fatal(
            "Changing the vault passphrase needs a terminal. Run "
            "`rvs auth storage change-passphrase` in one."
        )
    old_passphrase = typer.prompt("Current rvs vault passphrase", hide_input=True)
    new_passphrase = typer.prompt(
        "New rvs vault passphrase (8 character minimum; 12+ recommended)",
        hide_input=True,
    )
    confirmation = typer.prompt("Confirm new vault passphrase", hide_input=True)
    if new_passphrase != confirmation:
        output.fatal("Vault passphrases do not match.")
    _warn_if_short_vault_passphrase(new_passphrase)
    try:
        stores.vault.change_passphrase(old_passphrase, new_passphrase)
    except stores.vault.VaultError as exc:
        output.fatal(str(exc))
    output.success("rvs vault passphrase changed.")


def _set_default_store(store: str) -> None:
    """Save the store for future logins of new profiles, after the one-time upgrade."""
    # The upgrade resets old defaults; running it first keeps this choice.
    auth_mod.ensure_storage_upgraded()
    if store in {"file", "vault"}:
        # A store this platform cannot use would make every new login fail.
        try:
            auth_mod.check_selectable_store(store)
        except auth_mod.NoCredentialStoreError as exc:
            output.fatal(str(exc))
    elif store == "keyring":
        try:
            auth_mod.check_selectable_store(store)
        except auth_mod.NoCredentialStoreError as exc:
            output.warn(str(exc))
    cfg_mod.set_credential_store(store)


@storage_app.command("set")
def storage_set(
    store: str = typer.Argument(
        ...,
        help="keyring, file, or vault (with --default, also auto).",
    ),
    default: bool = typer.Option(
        False,
        "--default",
        help="Set the store for future logins of new profiles instead of moving a session.",
    ),
    profile: str | None = typer.Option(
        None, "--profile", "-p", help="Local profile to move (default: selected profile)."
    ),
) -> None:
    """Move the profile's session to another store, without signing in again."""
    try:
        normalized = auth_mod.normalize_store(store, allow_auto=default)
    except ValueError as exc:
        output.fatal(str(exc))
    if default:
        if profile:
            output.fatal("Use either `--default` or `--profile`, not both.")
        _set_default_store(normalized)
        output.success(
            f"New logins of new profiles will use '{normalized}'. Existing sessions keep "
            "their store; move one with `rvs auth storage set STORE`."
        )
        return

    cfg = cfg_mod.load()
    profile_name = _target_profile(profile, cfg)
    _require_profile(cfg, profile_name)
    command = f"rvs auth storage set {normalized}" + (f" --profile {profile}" if profile else "")
    _ready_store(normalized, command)
    try:
        result = auth_mod.move_session(profile_name, normalized)
    except auth_mod.StoreStateError as exc:
        _store_state_fatal(exc)
    except (
        auth_mod.NoCredentialStoreError,
        auth_mod.StoreConflictError,
        RuntimeError,
        OSError,
    ) as exc:
        output.fatal(f"The session was not moved: {exc}")
    if result.source == result.target:
        output.info(f"Profile '{profile_name}' already keeps its session in '{normalized}'.")
        return
    if result.moved:
        output.success(
            f"Moved the session of profile '{profile_name}' from '{result.source}' to "
            f"'{normalized}'."
        )
    else:
        output.success(f"Profile '{profile_name}' will keep its next session in '{normalized}'.")
    if result.leftover_error:
        output.warn(
            f"The copy in '{result.source}' could not be removed ({result.leftover_error}); "
            "remove it there or run `rvs profile delete` later."
        )
    if normalized == "file":
        output.info(FILE_STORE_NOTE + _DOCTOR_HINT)


@app.command("logout")
def logout(
    profile: str | None = typer.Option(
        None,
        "--profile",
        "-p",
        help="Local profile to remove credentials from (default: selected profile).",
    ),
    all_profiles: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="Remove credentials from all configured local profiles.",
    ),
) -> None:
    """Remove stored credentials without deleting local profile metadata."""
    _refuse_ci_federation("rvs auth logout")
    if all_profiles and profile:
        output.fatal("Use either `--profile` or `--all`, not both.")

    cfg = cfg_mod.load()
    if all_profiles:
        profiles = list(cfg.profiles)
        if not profiles:
            output.info("No profiles configured.")
            return
        retired = None
        for profile_name in profiles:
            try:
                state_error = auth_mod.store_state_error(profile_name)
            except auth_mod.StoreConflictError:
                state_error = None
            if state_error is not None:
                output.warn(
                    f"Profile '{profile_name}': {state_error.detail}, so its session may stay "
                    f"in the store. {state_error.fix}"
                )
            retired = _revoke_server_session(profile_name) or retired
            auth_mod.delete_token(profile_name)
        output.success("Credentials removed for all profiles.")
        _fail_if_retired(retired)
        return

    profile_name = _target_profile(profile, cfg)
    try:
        state_error = auth_mod.store_state_error(profile_name)
    except auth_mod.StoreConflictError as exc:
        output.fatal(str(exc))
    if state_error is not None:
        # Removing only the metadata would leave a working session in the store.
        _store_state_fatal(state_error)
    retired = _revoke_server_session(profile_name)
    auth_mod.delete_token(profile_name)
    output.success(f"Credentials removed for profile '{profile_name}'.")
    _fail_if_retired(retired)


@app.command("status")
def status(
    profile: str | None = typer.Option(
        None, "--profile", "-p", help="Local profile to inspect (default: selected profile)."
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="With CI federation, exchange this job's OIDC token once and show the result.",
    ),
) -> None:
    """Show local credential state for a local profile."""
    cfg = cfg_mod.load()
    profile_name = _target_profile(profile, cfg)
    p = cfg.active_profile(profile_name)
    try:
        state = auth_mod.session_state(profile_name)
        if state == auth_mod.CI_FEDERATION:
            _ci_federation_status(profile_name, state, check=check)
            return
        store = None if state == auth_mod.TOKEN_ENV else auth_mod.profile_store(profile_name)
    except auth_mod.StoreConflictError as exc:
        output.fatal(str(exc))
    except auth_mod.FederationError as exc:
        _federation_fatal(exc)
    origin_error = (
        None if state == auth_mod.TOKEN_ENV else auth_mod.credential_origin_error(profile_name)
    )
    token: str | None = None
    state_error: auth_mod.StoreStateError | None = None
    # A read-only store still serves a valid access token, and a locked one can
    # be unlocked from a terminal; only reading tells whether the session works.
    readable = state in {auth_mod.READY, auth_mod.TOKEN_ENV, auth_mod.STORE_READ_ONLY} or (
        state == auth_mod.STORE_LOCKED and auth_mod.can_unlock(profile_name)
    )
    if readable and not origin_error:
        try:
            token = auth_mod.get_token(profile_name)
        except auth_mod.StoreStateError as exc:
            state, state_error = exc.state, exc
        else:
            if token and state == auth_mod.STORE_LOCKED:
                state = auth_mod.READY
    if state == auth_mod.READY and not token:
        state = auth_mod.SIGNED_OUT
    if state_error is None and state in auth_mod.STORE_STATES:
        state_error = auth_mod.store_state_error(profile_name, allow_unlock=False)
    source = "RVS_TOKEN" if state == auth_mod.TOKEN_ENV else (store if token else None)

    pairs: dict[str, str | None] = {
        "Local profile": profile_name,
        "Authenticated": "yes" if token else "no",
        "Session state": state,
        "Credential source": source or "none",
        "Credential store": "not used (RVS_TOKEN)" if source == "RVS_TOKEN" else store or "none",
        "Credential type": auth_mod.display_credential_type(p.credential_type) or "unknown",
        "Access expires at": p.expires_at or "unknown",
        "Session ends if unused until": p.refresh_expires_at or "unknown",
    }
    output.kv(pairs, title="Authentication status", json_values={**pairs, "session_state": state})
    if origin_error:
        output.warn(origin_error)
    if store == "pass":
        output.warn(_pass_deprecation(profile_name))
    elif store == "file" and state != auth_mod.SIGNED_OUT:
        output.info(FILE_STORE_NOTE + _DOCTOR_HINT)
    if state in auth_mod.STORE_STATES:
        output.warn(
            state_error.fix if state_error is not None else "Run `rvs auth storage doctor`."
        )
        raise typer.Exit(auth_mod.STORE_STATE_EXIT_CODE)
    if not token:
        raise typer.Exit(1)


def _ci_federation_status(profile_name: str, state: str, *, check: bool) -> None:
    """`rvs auth status` for a job that signs in with CI federation."""
    federation, values, error = _federation_status(profile_name, check=check)
    if error is not None:
        authenticated = "no"
    else:
        authenticated = "yes" if check else "not checked (run with --check)"
    pairs: dict[str, str | None] = {
        "Local profile": profile_name,
        "Authenticated": authenticated,
        "Session state": state,
        **federation,
        "Credential store": "not used (CI federation)",
    }
    output.kv(
        pairs,
        title="Authentication status",
        # The keys of the token and session states, plus the federation fields.
        json_values={**pairs, "session_state": state, **values},
    )
    if error is not None:
        _federation_fatal(error)


@app.command("whoami")
def whoami(
    profile: str | None = typer.Option(
        None, "--profile", "-p", help="Local profile to inspect (default: selected profile)."
    ),
) -> None:
    """Verify and print the signed-in Ravenstash user."""
    cfg = cfg_mod.load()
    profile_name = _target_profile(profile, cfg)
    try:
        identity = ApiClient.from_profile(profile_name).get(platform_path("me")).json()
    except ApiError as exc:
        output.fatal(f"Could not verify the current identity: {exc}")
    pairs: dict[str, str | None] = {
        "Local profile": profile_name,
        "User": identity_display(identity, with_token_account=True),
    }
    if (federation := identity_federation(identity)) is not None:
        # A CI workload acts; no person is signed in.
        pairs.update(
            {
                "Workload": _text(federation.get("workload_ref")),
                "Trust": _text(federation.get("trust_ref")),
                "Provider": _text(federation.get("provider")),
                "Access ceiling": _text(federation.get("access_ceiling")),
                "Authorization expires at": _text(federation.get("authorization_expires_at")),
            }
        )
    title = (
        "Authenticated CI workload" if federation is not None else "Authenticated Ravenstash user"
    )
    output.kv(pairs, title=title)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


@app.command("setup-git", hidden=CODE_COMMANDS_HIDDEN)
@code_command
def setup_git(
    hosts: list[str] | None = typer.Option(
        None,
        "--host",
        "--hostname",
        metavar="HOST",
        help="Configure only this Git host of the profile (repeatable). Default: all of them.",
    ),
    unset: bool = typer.Option(
        False, "--unset", help="Remove the entries `rvs auth setup-git` wrote, and nothing else."
    ),
    profile: str | None = typer.Option(
        None, "--profile", "-p", help="Local profile whose Git hosts to use (default: selected)."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Print the hosts, helper, and git config file as JSON."
    ),
    force: bool = typer.Option(False, "--force", "-f", hidden=True),
) -> None:
    """Configure git to get Git tokens for Ravenstash Code from rvs.

    For each Git host, writes three entries in the global git configuration:
    an empty credential helper, which stops helpers configured earlier from
    seeing Ravenstash Git tokens; the git-credential-rvs launcher installed
    next to this rvs; and useHttpPath=true. Running it again replaces exactly
    these entries, and --unset removes them. git then clones, fetches, and
    pushes over HTTPS with a short-lived token for each Git repository, which
    is never written to disk. Needs no sign-in. Other hosts, such as
    github.com with gh, keep the sign-in they have.
    """
    if json_output:
        output.set_json(True)
    if force:
        # gh's --force configures a host gh does not know; rvs knows its Git hosts.
        from ..code import gh_flags
        from ..code.cli import refused_flag

        refusal = gh_flags.REFUSED[("auth", "setup-git")]["--force"]
        raise refused_flag("--force", refusal)
    from ..code import setup_git as setup_git_mod

    setup_git_mod.report(setup_git_mod.setup_git(hosts or [], unset=unset, profile=profile))


@ci_app.command("check")
def ci_check(
    profile: str | None = typer.Option(
        None, "--profile", "-p", help="Local profile whose API to use (default: selected profile)."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Print the result, or the error, as JSON."
    ),
) -> None:
    """Exchange this job's OIDC token once and show what the workload may do.

    In a Kubernetes pod, the pod's service-account token is exchanged instead.
    Shows the account, workload, trust, provider, access ceiling, and
    authorization expiry. Never prints the token or the workload session.
    """
    if json_output:
        output.set_json(True)
    try:
        if auth_mod.credential_source() != "oidc":
            raise auth_mod.FederationError(
                "`rvs auth ci check` checks CI federation: set RVS_WORKLOAD to the workload "
                "reference (wk_...) and remove RVS_TOKEN.",
                code="FederationConfigInvalid",
            )
        session = auth_mod.workload_session(_target_profile(profile, cfg_mod.load()))
    except auth_mod.FederationError as exc:
        _federation_fatal(exc)
    summary = session.summary()
    if output.is_json():
        click.echo(json.dumps(summary, separators=(",", ":")))
        return
    output.kv(
        {
            "Account": f"{payload_display_name(session.account)} ({session.account['ref']})",
            "Workload": f"{session.workload['name']} ({session.workload['ref']})",
            "Scenario": session.workload["scenario"],
            "Trust": session.trust["ref"],
            "Provider": session.trust["provider"],
            "Access ceiling": session.trust["access_ceiling"],
            "Session expires at": session.expires_at.isoformat(),
            "Authorization expires at": session.authorization_expires_at.isoformat(),
            "Audience": session.audience,
            "OIDC token": _assertion_label(session.assertion_source),
            "Ravenstash API": session.api_origin,
        },
        title=(
            "Kubernetes workload sign-in"
            if session.assertion_source == control.ASSERTION_FROM_KUBERNETES
            else "CI federation"
        ),
    )


@profile_app.command("list")
def profile_list() -> None:
    """List configured local CLI profiles."""
    cfg = cfg_mod.load()
    if not cfg.profiles:
        output.info("No profiles configured. Run `rvs auth login` first.")
        return

    active_profile = _current_profile_name(cfg)
    rows: list[list[str]] = []
    for name, p in cfg.profiles.items():
        rows.append(
            [
                name,
                cfg_mod.profile_selection_source() if name == active_profile else "",
                p.api_url,
                cfg_mod.repository_domain_summary(p.native_registries),
            ]
        )
    output.table(["Local profile", "Selection", "Ravenstash API", "Repository domain"], rows)


@profile_app.command("current")
def profile_current(
    profile: str | None = typer.Option(
        None,
        "--profile",
        "-p",
        help="Local profile to inspect (default: selected profile).",
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Show every resolved native registry endpoint.",
    ),
) -> None:
    """Show the selected local CLI profile and its non-secret configuration."""
    cfg = cfg_mod.load()
    profile_name = _target_profile(profile, cfg)
    _require_profile(cfg, profile_name)
    selected = cfg.profiles[profile_name]
    output.kv(
        {
            "Local profile": profile_name,
            "Selection source": (
                "command option (--profile)" if profile else cfg_mod.profile_selection_source()
            ),
            "Ravenstash API": selected.api_url,
            **_repository_status_fields(selected.native_registries, verbose=verbose),
            "Credential store": selected.credential_store or "none",
        },
        title="Current local Ravenstash profile",
    )


def _use_profile(profile: str | None) -> None:
    cfg = cfg_mod.load()
    try:
        selected_profile = profile or _select_profile_interactive(cfg)
    except KeyboardInterrupt:
        output.fatal("Profile selection cancelled.")

    _require_profile(cfg, selected_profile)
    scope = cfg_mod.profile_selection_write_scope()
    cfg_mod.set_default_profile(selected_profile)
    output.success(f"Local profile '{selected_profile}' selected for {scope}.")
    _warn_env_profile_override()


@profile_app.command("use")
def profile_use(
    profile: str | None = typer.Argument(
        None,
        help="Local profile to use. Omit to choose from an interactive list.",
    ),
) -> None:
    """Use a local CLI profile in this shell or as the persisted default."""
    _use_profile(profile)


@profile_app.command("delete")
def profile_delete(
    profile: str | None = typer.Argument(
        None,
        help="Local profile to delete (default: selected profile).",
    ),
    all_profiles: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="Delete all configured local profiles.",
    ),
) -> None:
    """Delete one or all profiles, including stored credentials."""
    if all_profiles and profile:
        output.fatal("Use either a profile name or `--all`, not both.")

    if all_profiles:
        profiles = cfg_mod.profile_names_for_reset()
        retired = None
        try:
            cfg_mod.load()
        except cfg_mod.ConfigError as exc:
            if profiles:
                reason = (
                    "was written by a pre-release version of rvs"
                    if isinstance(exc, cfg_mod.PreReleaseConfigError)
                    else "cannot be read"
                )
                output.warn(
                    f"The local configuration {reason}, so device sessions are not "
                    "revoked on the server; their refresh tokens stay valid until they expire."
                )
        else:
            for profile_name in profiles:
                retired = _revoke_server_session(profile_name) or retired
        for profile_name in profiles:
            auth_mod.delete_token_from_all_stores(profile_name)
        cfg_mod.delete_all_profiles()
        output.success("All profiles deleted.")
        _warn_env_profile_override()
        _fail_if_retired(retired)
        return

    cfg = cfg_mod.load()
    profile_name = profile or _current_profile_name(cfg)
    _require_profile(cfg, profile_name)
    retired = _revoke_server_session(profile_name)
    auth_mod.delete_token(profile_name)
    cfg_mod.delete_profile(profile_name)
    output.success(f"Profile '{profile_name}' deleted.")
    _warn_env_profile_override()
    _fail_if_retired(retired)


@profile_app.command("rename")
def profile_rename(
    old: str = typer.Argument(..., help="Existing local profile name."),
    new: str = typer.Argument(..., help="New local profile name."),
) -> None:
    """Rename a configured profile.

    Stored keyring credentials cannot be renamed portably, so this command moves
    local metadata and asks the user to log in again for the renamed profile.
    """
    cfg = cfg_mod.load()
    _require_profile(cfg, old)
    if new in cfg.profiles:
        output.fatal(f"Profile '{new}' already exists.")

    retired = _revoke_server_session(old)
    # Remove the old session while the old profile still names its store; the
    # renamed profile keeps that store for its next login.
    auth_mod.delete_token(old)
    cfg = cfg_mod.load()
    profile = cfg.profiles[old]
    cfg.profiles[new] = profile
    del cfg.profiles[old]
    if cfg.default_profile == old:
        cfg.default_profile = new
    cfg_mod.save(cfg)
    session = cfg_mod.load_session()
    if session.profile == old:
        session.profile = new
        cfg_mod.save_session(session)
    output.success(f"Profile '{old}' renamed to '{new}'.")
    output.info(
        f"Run `rvs auth login --profile {new}` to store credentials for the renamed profile."
    )
    _fail_if_retired(retired)
