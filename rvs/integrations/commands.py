"""`rvs integration`: adapters that third-party tools call."""

import typer


app = typer.Typer(
    help="Adapters that let third-party tools route work through rvs.",
    no_args_is_help=True,
)
claude_code_app = typer.Typer(
    help="Claude Code integration, used by the Ravenstash plugin for Claude Code.",
    no_args_is_help=True,
)
app.add_typer(claude_code_app, name="claude-code")


@claude_code_app.command("hook")
def hook() -> None:
    """Read one Claude Code hook event on stdin and print the hook decision.

    Package installs in the Bash tool are rerouted through rvs according to the
    plugin's artifacts_install_routing option (redirect, rewrite, advise, or
    off); commands that would expose a Ravenstash credential are denied. At
    session start it reports the local session state. It makes no network
    call and reads no credential.
    """
    from .claude_code import main

    raise typer.Exit(main())
