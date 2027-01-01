"""Lightweight process entry point for the CLI and its credential helpers."""

import io
import os
import sys
from pathlib import Path

from .identity import CREDENTIAL_HELPER, GIT_CREDENTIAL_HELPER, PACKAGE_NAME, PRODUCT_NAME


HOOK_COMMAND = ["integration", "claude-code", "hook"]


def _version_requested(arguments: list[str]) -> bool:
    return len(arguments) == 1 and arguments[0] in {"--version", "-V"}


def main() -> None:
    """Dispatch fast, standalone paths before importing the full CLI graph."""
    if Path(sys.argv[0]).stem == CREDENTIAL_HELPER:
        from .oci.credential_helper import main as credential_helper_main

        credential_helper_main()
        return

    if Path(sys.argv[0]).stem == GIT_CREDENTIAL_HELPER:
        from .code.credential_helper import main as git_credential_helper_main

        git_credential_helper_main()
        return

    if _version_requested(sys.argv[1:]):
        from importlib.metadata import PackageNotFoundError, version

        try:
            release = version(PACKAGE_NAME)
        except PackageNotFoundError:
            release = "dev"
        print(f"{PRODUCT_NAME} {release}")
        return

    if sys.argv[1:] == HOOK_COMMAND:
        # Runs before many Bash commands, so it skips the CLI import graph.
        from .integrations.claude_code import main as hook_main

        raise SystemExit(hook_main())

    import signal

    from .subprocesses import SignalExit, die_from_signal, interrupted_by_keyboard

    try:
        _run_app()
    except SignalExit as exc:
        # A wrapped tool died from a signal, or a wrapper received SIGTERM or
        # SIGHUP: every cleanup has run, so rvs now ends the same way.
        die_from_signal(exc.signum)
    except SystemExit as exc:
        # Typer turns Ctrl-C into exit status 130; a shell loop only stops when
        # the command died from SIGINT.
        if exc.code == 130 and interrupted_by_keyboard(exc):
            die_from_signal(signal.SIGINT)
        raise
    except KeyboardInterrupt:
        # Ctrl-C outside Typer's handling, such as while the CLI imports.
        die_from_signal(signal.SIGINT)


def _run_app() -> None:
    from .cli import app
    from .redirected_output import use_console_code_page

    use_console_code_page()

    if sys.stdin is None:
        # Python leaves out a standard input that was closed; to a command, it is empty.
        # Not `os.devnull`: on Windows, that says it is a terminal.
        sys.stdin = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    if sys.stdout is None:
        # The same for standard output (`>&-`): the command runs, and nobody reads it.
        sys.stdout = open(os.devnull, "w", encoding="utf-8")

    try:
        app()
    except Exception as exc:
        _report(exc)
        raise


def _report(exc: Exception) -> None:
    """Exit with the message of a failure that no command reported; return for any other.

    The error classes are imported only now: `rvs --help` and shell completion
    do not load the credential stores, and a command that raised one of them
    has loaded its module already.
    """
    from . import output
    from .auth import (
        STORE_STATE_EXIT_CODE,
        FederationError,
        StoreConflictError,
        StoreStateError,
    )
    from .auth.stores import StoreError
    from .client import ApiRouteRetiredError
    from .config import ConfigError
    from .subprocesses import SpawnError

    if isinstance(exc, StoreStateError):
        # A locked, unreachable, or read-only store is never replaced by another.
        output.fatal(
            str(exc),
            exit_code=STORE_STATE_EXIT_CODE,
            fields={"session_state": exc.state, "credential_store": exc.store},
        )
    if isinstance(exc, FederationError):
        # CI federation's configuration, or the exchange, failed: say why and how to fix it.
        output.fatal(str(exc), exit_code=exc.exit_code, fields=exc.error_fields())
    if isinstance(exc, (StoreConflictError, StoreError)):
        output.fatal(str(exc))
    if isinstance(exc, ConfigError):
        # The error names its own remedy: a reset, or an update for a newer schema.
        output.fatal(f"{exc}. {exc.hint}")
    if isinstance(exc, ApiRouteRetiredError):
        # Raised from paths without their own handler, such as a session refresh.
        output.fatal(str(exc))
    if isinstance(exc, SpawnError):
        # A wrapped tool could not be started: exit 127 or 126 as a shell would.
        output.fatal(str(exc), exit_code=exc.exit_code, fields=exc.error_fields())


if __name__ == "__main__":
    main()
