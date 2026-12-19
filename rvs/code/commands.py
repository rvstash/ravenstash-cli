"""The `rvs code` command group: Git hosting with gh's nouns, verbs, and flags.

Each group lives in its own module and exposes ``app`` (a
:class:`~rvs.code.cli.CodeTyper`); register it here, in gh's order.
"""

from . import (
    branch,
    browse,
    commit,
    config,
    issue,
    label,
    pr,
    rawapi,
    release,
    repo,
    status,
    tag,
    webhook,
)
from .cli import CodeTyper


app = CodeTyper(
    name="code",
    help=(
        "Work with Ravenstash Git repositories: repositories, pull requests, issues, "
        "and more. Clone, fetch, and push with plain git."
    ),
)

app.add_typer(repo.app, name="repo")
app.add_typer(pr.app, name="pr")
app.add_typer(issue.app, name="issue")
app.add_typer(label.app, name="label")
app.add_typer(release.app, name="release")
app.add_typer(status.app, name="status")
app.add_typer(branch.app, name="branch")
app.add_typer(commit.app, name="commit")
app.command("compare")(commit.compare)
app.add_typer(tag.app, name="tag")
app.add_typer(webhook.app, name="webhook")
app.command("browse")(browse.browse)
app.add_typer(config.app, name="config")
app.command("api")(rawapi.api)
