"""Credential-free native addresses, OCI references and setup templates."""

import contextlib
import json
import sys
from typing import Literal

import click
import httpx2 as httpx
import typer

from .. import output
from ..client import ApiError
from .discovery import discover
from .native_config import render


native_app = typer.Typer(
    help="Set up native package tools: print instructions, or pin a project.",
    no_args_is_help=True,
)


def endpoint(
    target: str | None = typer.Option(None, "--target", "-t"),
    kind: str | None = typer.Option(None, "--format", "-f"),
    access: Literal["read", "publish"] | None = typer.Option(None, "--access"),
    account: str | None = typer.Option(None, "--account"),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Print native read and publish endpoints without credentials."""
    try:
        with contextlib.redirect_stdout(sys.stderr):
            found = discover(target, profile, account, kind)
            selected = found.select_format(kind)
            selected_access = access or "read"
            address = found.endpoint(selected, selected_access)
        result = {
            "target": found.target.display_selector,
            "format": selected,
            "access": selected_access,
            "endpoint": address,
        }
        publish_address = None
        if access is None and found.target.target_type == "repository":
            publish_address = found.endpoint(selected, "publish")
            result["publish_endpoint"] = publish_address
        if output.is_json():
            click.echo(json.dumps(result))
        elif access is not None:
            click.echo(address)
        else:
            click.echo(f"Read: {address}")
            if publish_address is not None:
                click.echo(f"Publish: {publish_address}")
    except (ApiError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        output.fatal_exception(exc)


def reference(
    operand: str | None = typer.Argument(None, help="OCI path, path:tag or path@sha256:digest."),
    target: str | None = typer.Option(None, "--target", "-t"),
    kind: str | None = typer.Option(None, "--format", "-f"),
    account: str | None = typer.Option(None, "--account"),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Print one canonical repository-qualified OCI reference."""
    try:
        with contextlib.redirect_stdout(sys.stderr):
            # References are OCI-only, so an omitted target means the OCI selection.
            found = discover(target, profile, account, kind or (None if target else "oci"))
            selected = found.select_format(kind, ("oci",))
            value = found.reference(selected, operand)
        result = {"target": found.target.display_selector, "format": selected, "reference": value}
        click.echo(json.dumps(result) if output.is_json() else value)
    except (ApiError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        output.fatal_exception(exc)


@native_app.command("config")
def config(
    tool: str = typer.Argument(...),
    target: str | None = typer.Option(None, "--target", "-t"),
    kind: str | None = typer.Option(None, "--format", "-f"),
    access: str | None = typer.Option(None, "--access"),
    account: str | None = typer.Option(None, "--account"),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Print templates without creating credentials, running tools or writing files."""
    try:
        from .native_config import TOOLS

        with contextlib.redirect_stdout(sys.stderr):
            tool_kind = "oci" if tool == "oras" else TOOLS.get("mvn" if tool == "maven" else tool)
            found = discover(target, profile, account, kind or tool_kind)
            result = render(found, tool, kind, access)
        if output.is_json():
            click.echo(json.dumps(result))
        else:
            for snippet in result["snippets"]:
                click.echo(
                    f"# {snippet['kind']}: {snippet.get('filename', snippet.get('shell'))}\n{snippet['text']}\n"
                )
            if tool in {"cargo", "composer", "dotnet", "npm", "pnpm", "uv"}:
                click.echo(
                    f"# `rvs art native init {tool}` writes the project part of this setup "
                    "(no credentials) after you confirm."
                )
    except (ApiError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        output.fatal_exception(exc)


@native_app.command("init")
def init(
    tools: list[str] | None = typer.Argument(
        None,
        help="uv, npm, pnpm, cargo, dotnet, or composer. Detected from the project files when "
        "omitted.",
    ),
    target: str | None = typer.Option(
        None,
        "--target",
        "-t",
        help=(
            "Repository or mirror to pin. Without it: the existing pin, else a list in a "
            "terminal, or the saved selection with --yes."
        ),
    ),
    account: str | None = typer.Option(None, "--account"),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Write without asking. Needs --target or a saved selection.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the changes; write nothing."),
    replace: bool = typer.Option(
        False, "--replace", help="Replace another default index or registry the project sets."
    ),
) -> None:
    """Pin this project to one Ravenstash repository or mirror, in its own config files.

    Writes the uv index (pyproject.toml or uv.toml), the npm registry (.npmrc),
    the Cargo registry (.cargo/config.toml), the NuGet source (nuget.config), or
    the Composer repository (composer.json) with no credentials, and moves the
    lockfile's package addresses to the target once. Commit the result: `rvs uv`,
    `rvs npm`, `rvs pnpm`, `rvs cargo`, `rvs dotnet`, and `rvs composer` then use
    this target for everyone, ahead of each person's own selection.
    """
    from .native_init import InitError, run_init

    try:
        result = run_init(
            tools or [],
            target=target,
            profile=profile,
            account=account,
            yes=yes,
            dry_run=dry_run,
            replace=replace,
        )
    except InitError as exc:
        output.fatal(str(exc))
    except (ApiError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        output.fatal_exception(exc)
    if output.is_json():
        click.echo(json.dumps(result))
