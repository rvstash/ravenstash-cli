"""Wiring of the `rvs ci` command group."""

from ..code.cli import CodeTyper
from ..identity import COMMAND
from . import cache, env, runs, secret, settings, variable, workflows
from .check import check


app = CodeTyper(
    help=(
        "Run workflows for Git repositories: turn CI on, follow runs, and manage secrets and "
        "variables.\n\nCommands and options follow gh. To sign in from another CI system, use "
        f"`{COMMAND} auth ci`."
    ),
)

app.command("enable")(settings.enable)
app.command("disable")(settings.disable)
app.command("status")(settings.status)
app.command("check")(check)
app.add_typer(runs.app)
app.add_typer(workflows.app)
app.add_typer(secret.app)
app.add_typer(variable.app)
app.add_typer(cache.app)
app.add_typer(env.app)
