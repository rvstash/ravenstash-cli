"""`rvs ci env`: the environments that jobs deploy to.

Their rules change only in the browser, where a person confirms it, so rvs
shows them and opens the page.
"""

from typing import TYPE_CHECKING, Any

import typer

from .. import output
from ..code import fields
from ..code.browse import show_web, web_address
from ..code.cli import CodeTyper, account_option, profile_option, repo_option
from ..code.discussion import fuzzy_ago, listing, login, print_line, time_cell
from ..identity import COMMAND
from . import context as ci_context
from . import render
from .errors import ci_command
from .fields import ENVIRONMENT_FIELDS


if TYPE_CHECKING:
    from collections.abc import Callable


app = CodeTyper(name="env", help="Show the environments that jobs deploy to, and their rules.")


def rules(environment: dict[str, Any]) -> list[str]:
    """The protection rules of an environment in words."""
    lines: list[str] = []
    for rule in environment.get("protection_rules") or []:
        kind = rule.get("type")
        if kind == "required_reviewers":
            names = ", ".join(render.reviewer(item) for item in rule.get("reviewers") or [])
            own = "; nobody approves a run of their own" if rule.get("prevent_self_review") else ""
            lines.append(f"A job waits for the approval of one of: {names}{own}")
        elif kind == "wait_timer":
            minutes = int(rule.get("wait_timer") or 0)
            lines.append(f"A job waits {minutes} minute{'' if minutes == 1 else 's'}")
        elif kind == "branch_policy":
            lines.append(_branch_rule(environment.get("deployment_branch_policy") or {}))
        else:
            lines.append(str(kind))
    return lines


def _branch_rule(policy: dict[str, Any]) -> str:
    if policy.get("protected_branches"):
        return "Only protected branches deploy to it"
    names = [
        f"{item.get('name')}{' (tag)' if item.get('type') == 'tag' else ''}"
        for item in policy.get("policies") or []
    ]
    return f"Only these branches and tags deploy to it: {', '.join(names) or 'none'}"


@app.command("list")
@ci_command
def env_list(
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List environments."""
    selection = fields.selection(json_fields, ENVIRONMENT_FIELDS)
    ci = ci_context.select(repo, account, profile)
    found = ci.items("environments")
    if selection.active:
        selection.emit_list(found)
        return
    if not found:
        output.note(f"No environments in {ci.full_name}. The first job that names one makes it.")
        return
    listing(
        ["NAME", "RULES", "LAST DEPLOYMENT", "ID"],
        [
            [
                str(item.get("name")),
                str(len(item.get("protection_rules") or []) or "none"),
                _deployment(item, time_cell),
                str(item.get("ref")),
            ]
            for item in found
        ],
        optional=("ID",),
    )


app.command("ls", hidden=True)(env_list)


def _deployment(environment: dict[str, Any], when: Callable[[object], str] = fuzzy_ago) -> str:
    latest = environment.get("latest_deployment")
    if not isinstance(latest, dict):
        return "none"
    sha = str(latest.get("sha") or "")[:7]
    return f"{render.state({'status': latest.get('state')})} {sha} {when(latest.get('created_at'))}"


@app.command("view")
@ci_command
def env_view(
    environment: str = typer.Argument(
        ..., metavar="ENVIRONMENT", help="The environment: its name or we_... reference."
    ),
    web: bool = typer.Option(
        False, "--web", "-w", help="Open its page in the browser, where its rules change."
    ),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show an environment: its rules, its latest deployment, and its page."""
    selection = fields.selection(json_fields, ENVIRONMENT_FIELDS)
    ci = ci_context.select(repo, account, profile)
    found = ci_context.find_environment(ci, environment)
    if web:
        show_web(web_address(found, what=f"environment {found['name']}"))
        return
    if selection.active:
        selection.emit(found)
        return
    print_line(f"{found['name']} ({found['ref']})")
    render.section("RULES", rules(found) or ["None: every job can deploy to it at once."])
    latest = found.get("latest_deployment")
    if isinstance(latest, dict):
        lines = [f"{_deployment(found)} from {latest.get('ref')}"]
        for label, key in (("Started by", "creator"), ("Approved by", "approved_by")):
            if latest.get(key):
                lines.append(f"{label} {login(latest[key])}")
        for key in ("environment_url", "html_url"):
            if latest.get(key):
                lines.append(str(latest[key]))
        render.section("LAST DEPLOYMENT", lines)
    print_line()
    # Its reference, because a name may hold what a shell would run.
    print_line(f"To see its secrets, run `{COMMAND} ci secret list --env {found['ref']}`.")
    if found.get("html_url"):
        print_line(f"Change its rules in the browser: {found['html_url']}")
