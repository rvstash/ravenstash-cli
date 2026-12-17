"""Lightweight process entry point for the CLI and its credential helpers."""

import sys
from pathlib import Path

from .identity import PACKAGE_NAME, PRODUCT_NAME


HOOK_COMMAND = ["integration", "claude-code", "hook"]


def _version_requested(arguments: list[str]) -> bool:
    return len(arguments) == 1 and arguments[0] in {"--version", "-V"}


def main() -> None:
    """Dispatch fast, standalone paths before importing the full CLI graph."""
    if Path(sys.argv[0]).stem == "docker-credential-rvs":
        from .oci.credential_helper import main as credential_helper_main

        credential_helper_main()
        return

    if Path(sys.argv[0]).stem == "git-credential-rvs":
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
    from .auth import (
        STORE_STATE_EXIT_CODE,
        FederationError,
        StoreConflictError,
        StoreStateError,
    )
    from .auth.stores import StoreError
    from .cli import app
    from .client import ApiRouteRetiredError
    from .config import ConfigError

    try:
        app()
    except StoreStateError as exc:
        from . import output

        # A locked, unreachable, or read-only store is never replaced by another.
        output.fatal(
            str(exc),
            exit_code=STORE_STATE_EXIT_CODE,
            fields={"session_state": exc.state, "credential_store": exc.store},
        )
    except FederationError as exc:
        from . import output

        # CI federation's configuration, or the exchange, failed: say why and how to fix it.
        output.fatal(str(exc), exit_code=exc.exit_code, fields=exc.error_fields())
    except (StoreConflictError, StoreError) as exc:
        from . import output

        output.fatal(str(exc))
    except ConfigError as exc:
        from . import output

        # The error names its own remedy: a reset, or an update for a newer schema.
        output.fatal(f"{exc}. {exc.hint}")
    except ApiRouteRetiredError as exc:
        # Raised from paths without their own handler, such as a session refresh.
        from . import output

        output.fatal(str(exc))


if __name__ == "__main__":
    main()
