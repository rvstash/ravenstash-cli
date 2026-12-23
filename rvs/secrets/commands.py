"""`rvs secrets` commands.

This module imports only Typer and light modules; everything else loads inside
the command that needs it, so `rvs` starts quickly.
"""

from pathlib import Path
from typing import TYPE_CHECKING

import typer
from typer.core import TyperCommand

from ..groups import ProductGroup
from ..identity import COMMAND
from .context import (
    account_handle,
    account_type,
    ask,
    confirm,
    connect,
    environment_of,
    find_environment,
    interactive,
    learn,
    link_summary,
    linked_entry,
    missing_environment,
    note_renamed_caches,
    obj,
    open_selection,
    owner_ref,
    project_label,
)
from .errors import (
    LINK_INVALID,
    LINK_NOT_WRITTEN,
    NOT_FOUND,
    ErrorContext,
    SecretsError,
    invalid_response,
    reported,
)


if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable, Sequence

    from ..subprocesses import ChildStatus, SpawnError
    from . import changes as changes_mod
    from . import importers as importers_mod
    from .api import Bundle, Credential, SecretsApi
    from .context import ProjectNames
    from .envpolicy import ChildEnvironment
    from .formats import Encoded
    from .link import Link
    from .selection import Selection
    from .trust import TrustEntry


app = typer.Typer(
    name="secrets",
    cls=ProductGroup,
    help="Manage secrets: projects, environments, folders, and values.",
    no_args_is_help=True,
)

PROJECT_HELP = "Project: a reference (sp_...), NAMESPACE/NAME, or NAME."
ENV_HELP = "Environment slug, such as dev, or a reference (se_...)."
ACCOUNT_HELP = "Typed account handle (user:USERNAME or org:HANDLE) or a bare handle."
PATH_HELP = "Folder, such as /api. Default: the linked folder, else /."
PATHS_HELP = (
    "Folder, such as /api; repeat for several (at most 20). Default: the linked folder, else /."
)
RECURSIVE_HELP = "Include the folders below each path."
NO_EXPAND_HELP = "Deliver templates as written, without replacing their references."
NO_INCLUDES_HELP = "Only the folder's own keys, without the keys of the folders it includes."


# ── init ──────────────────────────────────────────────────────────────────────


@app.command("init")
def init(
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(
        None, "--env", "-e", help=f"{ENV_HELP} Never a protected one."
    ),
    path: str | None = typer.Option(
        None, "--path", help="Folder the link selects, such as /api. Default: /."
    ),
    trust_link: bool = typer.Option(
        False, "--trust", help="Trust the nearest rvs.toml after showing what it selects."
    ),
    clear: bool = typer.Option(
        False, "--clear", help="Delete the secrets-only rvs.toml here and forget its trust."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Answer yes to every question."),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Link this directory to a project and environment in rvs.toml.

    rvs.toml holds references only and is safe to commit. A link is used only
    on computers where it was trusted, and it never selects a protected
    environment.
    """
    context = ErrorContext()
    with reported(context):
        if clear:
            if project or environment or path or trust_link:
                from .errors import SELECTION_INVALID, usage_error

                raise usage_error(
                    "--clear cannot be combined with --project, --env, --path or --trust.",
                    code=SELECTION_INVALID,
                )
            _clear(yes=yes)
            return
        from .api import current_credential

        credential = current_credential(profile)
        context.credential_source = credential.source
        if trust_link and project is None and environment is None and path is None:
            _trust_nearest(context, credential, yes=yes, account=account, account_ref=account_ref)
            return
        _link_here(
            context,
            credential,
            project=project,
            environment=environment,
            path=path,
            yes=yes,
            account=account,
            account_ref=account_ref,
        )


def _clear(*, yes: bool) -> None:
    from .. import output
    from . import link as link_mod
    from . import trust

    directory = link_mod.working_directory()
    target = directory / link_mod.LINK_FILE_NAME
    file = link_mod.read_link_file(target)
    deletable = file is not None and file.only_secrets
    if deletable:
        # A declined question changes nothing, not even the trust entry.
        confirm(f"Delete rvs.toml in {directory}?", yes=yes)
    try:
        forgotten = trust.forget(target)
    except trust.TrustStoreError as exc:
        output.warn(f"Could not forget the trust of {target} ({exc}).")
        forgotten = False
    if file is not None and not deletable:
        raise SecretsError(
            f"rvs.toml in {directory} has other settings; remove its [secrets] table yourself.",
            code=LINK_NOT_WRITTEN,
        )
    if deletable:
        target.unlink()
    if output.is_json():
        from .writers import write_json

        write_json({"file": str(target), "deleted": file is not None, "trust_forgotten": forgotten})
    elif file is None:
        output.info(f"There is no rvs.toml in {directory}.")
    else:
        output.success(f"Deleted rvs.toml in {directory}.")


def _init_result(file: Path, trusted: bool, resolved: dict, entry: dict, path: str) -> dict:
    environment = environment_of(entry)
    return {
        "file": str(file),
        "trusted": trusted,
        "project": {
            "ref": obj(resolved.get("project")).get("ref"),
            "name": project_label(resolved),
        },
        "environment": {"ref": environment.get("ref"), "slug": environment.get("slug")},
        "path": path,
    }


def _trust_nearest(
    context: ErrorContext,
    credential: Credential,
    *,
    yes: bool,
    account: str | None,
    account_ref: str | None,
) -> None:
    from .. import output
    from . import link as link_mod
    from . import trust
    from .errors import LINK_NOT_TRUSTED, SELECTION_REQUIRED, TRUST_NOT_RECORDED, usage_error

    link = link_mod.discover()
    if link is None:
        raise usage_error(
            "No rvs.toml with a [secrets] table was found here or in a parent directory. "
            f"Run {COMMAND} secrets init --project PROJECT --env ENV to create one.",
            code=SELECTION_REQUIRED,
        )
    if credential.automation:
        # A token or CI workload session writes nothing under the rvs home,
        # except the trust of a link that init itself wrote.
        raise SecretsError(
            f"With RVS_TOKEN or a CI workload session, {COMMAND} secrets init --trust records "
            "nothing. In CI, pass --project and --env, or set "
            f"{trust.TRUST_LINK_ENV}=1 for the job. To trust the file on this computer, unset "
            "RVS_TOKEN and RVS_WORKLOAD and run the command again signed in.",
            code=LINK_NOT_TRUSTED,
        )
    api = connect(context, credential, account=account, account_ref=account_ref)
    resolved = api.resolve(link.project)
    learn(context, resolved)
    entry = linked_entry(context, link, resolved)
    note_renamed_caches(link, resolved, entry)
    confirm(
        f"{link_summary(link.directory, resolved, entry, link.path)}\n{trust.TRUST_QUESTION}",
        yes=yes,
    )
    try:
        trust.record(link, profile=credential.profile, account=owner_ref(resolved))
    except trust.TrustStoreError as exc:
        raise SecretsError(
            f"Could not record trust for rvs.toml in {link.directory} ({exc}). Fix the {COMMAND} "
            f"home, or pass --project and --env; in CI, set {trust.TRUST_LINK_ENV}=1 for the job.",
            code=TRUST_NOT_RECORDED,
        ) from None
    if output.is_json():
        from .writers import write_json

        write_json(_init_result(link.file, True, resolved, entry, link.path))
        return
    output.success(f"Trusted rvs.toml in {link.directory} for {COMMAND} secrets commands.")


def _pick_project(api: SecretsApi) -> str:
    from .. import output
    from ..interactive import select_index
    from .api import MAX_PICKER_PROJECTS

    items = api.projects(max_items=MAX_PICKER_PROJECTS)
    projects = [item["project"] for item in items if isinstance(item.get("project"), dict)]
    if not projects:
        raise SecretsError(
            "No projects are visible to this account. Create one in the Ravenstash web app, "
            "or pass --account to choose another account.",
            code=NOT_FOUND,
        )

    def label(project: dict) -> str:
        namespace = obj(project.get("namespace"))
        return f"{namespace.get('name', '?')}/{project.get('name', '?')} ({project.get('ref')})"

    def render(index: int) -> str:
        from rich.markup import escape

        lines = ["Choose a project (arrow keys, Enter):"]
        for position, project in enumerate(projects):
            marker = ">" if position == index else " "
            lines.append(f"{marker} {escape(output.plain(label(project)))}")
        return "\n".join(lines)

    index = select_index(
        item_count=len(projects),
        initial_index=0,
        render=render,
        unavailable_message="Cannot open the project selector. Pass --project and --env.",
    )
    return str(projects[index]["ref"])


def _pick_environment(resolved: dict) -> dict:
    from .. import output
    from ..interactive import select_index

    listed = resolved.get("environments")
    entries = (
        [item for item in listed if isinstance(item, dict)] if isinstance(listed, list) else []
    )
    selectable = [entry for entry in entries if not environment_of(entry).get("protected")]
    protected = [
        str(environment_of(entry).get("slug")) for entry in entries if entry not in selectable
    ]
    if protected:
        output.note(
            f"Not selectable: {', '.join(protected)} (protected; pass --env on each command)."
        )
    if not selectable:
        raise SecretsError(
            f"{project_label(resolved)} has no environment a link may select; every one is "
            "protected. Pass --project and --env on each command instead.",
            code=NOT_FOUND,
        )

    def render(index: int) -> str:
        from rich.markup import escape

        lines = ["Choose an environment (arrow keys, Enter):"]
        for position, entry in enumerate(selectable):
            environment = environment_of(entry)
            marker = ">" if position == index else " "
            text = f"{environment.get('slug')} ({environment.get('tier')})"
            lines.append(f"{marker} {escape(output.plain(text))}")
        return "\n".join(lines)

    index = select_index(
        item_count=len(selectable),
        initial_index=0,
        render=render,
        unavailable_message="Cannot open the environment selector. Pass --env.",
    )
    return selectable[index]


def _link_here(
    context: ErrorContext,
    credential: Credential,
    *,
    project: str | None,
    environment: str | None,
    path: str | None,
    yes: bool,
    account: str | None,
    account_ref: str | None,
) -> None:
    import hashlib

    from .. import output
    from . import link as link_mod
    from . import trust
    from .errors import LINKED_ENVIRONMENT_PROTECTED, SELECTION_REQUIRED, usage_error
    from .selection import ROOT_PATH, normalize_path, validate_environment, validate_project
    from .writers import write_json, write_stdout

    can_ask = interactive()
    if project is not None:
        validate_project(project)
    if environment is not None:
        validate_environment(environment)
    if not can_ask and (project is None or environment is None):
        raise usage_error(
            f"Without a terminal, {COMMAND} secrets init needs --project and --env.",
            code=SELECTION_REQUIRED,
        )
    chosen_path = normalize_path(path) if path is not None else None
    directory = link_mod.working_directory()
    existing = link_mod.read_link_file(directory / link_mod.LINK_FILE_NAME)

    api = connect(context, credential, account=account, account_ref=account_ref)
    selector = project if project is not None else _pick_project(api)
    context.project = selector
    resolved = api.resolve(selector)
    learn(context, resolved)
    if environment is not None:
        entry = find_environment(resolved, environment)
        if entry is None:
            raise missing_environment(environment, resolved)
    else:
        entry = _pick_environment(resolved)
    chosen = environment_of(entry)
    slug = chosen.get("slug") if isinstance(chosen.get("slug"), str) else None
    context.environment = slug or environment
    if chosen.get("protected"):
        shown = slug or environment
        raise SecretsError(
            f"{shown} is a protected environment, and a link file never selects one. "
            f"Pass --env {shown} on each command instead.",
            code=LINKED_ENVIRONMENT_PROTECTED,
        )
    if chosen_path is None:
        chosen_path = ROOT_PATH
        if project is None or environment is None:
            chosen_path = normalize_path(typer.prompt("Folder path", default=ROOT_PATH, err=True))

    project_ref = obj(resolved.get("project")).get("ref")
    environment_ref = chosen.get("ref")
    if not isinstance(project_ref, str) or not isinstance(environment_ref, str):
        raise invalid_response("project description")
    content = link_mod.render(
        project=project_ref,
        project_name=project_label(resolved),
        environment=environment_ref,
        environment_slug=slug,
        path=chosen_path,
    )
    if existing is not None and not existing.only_secrets:
        if not output.is_json():
            write_stdout(content)
        raise SecretsError(
            "rvs.toml has other settings; add this [secrets] table yourself, then run "
            f"{COMMAND} secrets init --trust.",
            code=LINK_NOT_WRITTEN,
            details={"table": content.decode("utf-8")} if output.is_json() else None,
        )
    if existing is None or existing.sha256 != hashlib.sha256(content).hexdigest():
        if existing is not None:
            confirm(f"Replace rvs.toml in {directory}?", yes=yes)
        link_mod.write_link(directory, content)
    written = link_mod.read_link_file(directory / link_mod.LINK_FILE_NAME)
    link = link_mod.parse_link(written) if written is not None else None
    if link is None:  # pragma: no cover - the file was just written
        raise SecretsError("rvs.toml could not be read back.", code=LINK_INVALID)
    trusted = True
    try:
        trust.record(link, profile=credential.profile, account=owner_ref(resolved))
    except trust.TrustStoreError as exc:
        trusted = False
        output.warn(
            f"Wrote rvs.toml but could not record trust ({exc}). Pass --project and --env, "
            f"or set {trust.TRUST_LINK_ENV}=1 in CI."
        )
    if output.is_json():
        write_json(_init_result(link.file, trusted, resolved, entry, chosen_path))
        return
    output.success(f"Linked {link.file} to {project_label(resolved)} / {slug} : {chosen_path}.")
    if trusted:
        output.info(f"{COMMAND} secrets commands in this directory use it on this computer.")


# ── values: get, export, run ──────────────────────────────────────────────────


def _check_paths(paths: Sequence[str] | None) -> None:
    from .api import MAX_BUNDLE_PATHS
    from .errors import PATH_INVALID, usage_error

    if paths and len(paths) > MAX_BUNDLE_PATHS:
        raise usage_error(f"Pass at most {MAX_BUNDLE_PATHS} --path values.", code=PATH_INVALID)


@app.command("get")
def get(
    key: str = typer.Argument(..., metavar="KEY", help="Name of the secret."),
    plain: bool = typer.Option(
        False, "--plain", help="Print the value itself, exactly as stored unless on a terminal."
    ),
    version: int | None = typer.Option(
        None,
        "--version",
        min=1,
        help="With --plain: print this earlier version, as stored (templates unexpanded).",
    ),
    no_expand: bool = typer.Option(False, "--no-expand", help=f"With --plain: {NO_EXPAND_HELP}"),
    no_includes: bool = typer.Option(False, "--no-includes", help=NO_INCLUDES_HELP),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Show one secret's details; --plain prints its value.

    Without --plain the value is not read. With --plain the value is written
    exactly as stored to a file or a pipe. On a terminal a newline follows it,
    and control characters other than tab and line breaks, such as ESC, are
    shown as escapes (\\x1b), with a warning.
    """
    from .. import output
    from .api import check_key, secret_body
    from .errors import USAGE_INVALID, usage_error

    context = ErrorContext()
    with reported(context):
        check_key(key)
        if version is not None and not plain:
            raise usage_error(
                f"--version needs --plain; {COMMAND} secrets history {key} lists the versions.",
                code=USAGE_INVALID,
            )
        if no_expand and not plain:
            raise usage_error(
                "--no-expand needs --plain; without it the value is not read.", code=USAGE_INVALID
            )
        if plain and output.is_json():
            raise usage_error(
                "--plain writes raw bytes and cannot be combined with --json; use "
                f"{COMMAND} secrets export --format json -o FILE.",
                code=USAGE_INVALID,
            )
        selection, api, _credential = open_selection(
            context,
            profile=profile,
            project=project,
            environment=environment,
            paths=() if path is None else (path,),
            account=account,
            account_ref=account_ref,
        )
        context.key = key
        context.environment = selection.environment_label
        where = f"{context.environment}:{selection.paths[0]}"
        if plain:
            _print_value(
                api,
                selection,
                context,
                key=key,
                version=version,
                where=where,
                expand=not no_expand,
                includes=not no_includes,
            )
            return
        context.not_found = (
            f"No secret named {key} at {where}. It may be in another folder: "
            f"{COMMAND} secrets list --recursive."
        )
        body = secret_body(selection, key)
        if no_includes:
            body["includes"] = False
        _show_secret(api.describe(body), key, context)


def _print_value(
    api: SecretsApi,
    selection: Selection,
    context: ErrorContext,
    *,
    key: str,
    version: int | None,
    where: str,
    expand: bool = True,
    includes: bool = True,
) -> None:
    from .. import output
    from .api import secret_body
    from .writers import stdout_is_terminal, terminal_text, write_stdout

    if version is None:
        bundle = api.read_bundle(
            selection,
            action="get",
            recursive=False,
            keys=[key],
            includes=includes,
            expand=expand,
        )
        matches = [entry for entry in bundle.entries if entry.key.lower() == key.lower()]
        if not matches:
            label = f"{bundle.environment_slug}:{selection.paths[0]}"
            raise SecretsError(
                f"No secret named {key} at {label if bundle.environment_slug else where}. "
                f"It may be in another folder: {COMMAND} secrets list --recursive.",
                code=NOT_FOUND,
            )
        if len(matches) > 1:
            raise invalid_response("bundle")
        key, value = matches[0].key, matches[0].value
    else:
        context.not_found = (
            f"No version {version} of {key} at {where}. See {COMMAND} secrets history {key}."
        )
        # A version is returned as stored: templates keep their references.
        body = {**secret_body(selection, key), "version": version}
        answer = api.version_value(body)
        value = answer.get("value")
        if not isinstance(value, str) or "\x00" in value:
            raise invalid_response()
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError:
        raise invalid_response() from None  # half a surrogate pair is not text
    if not stdout_is_terminal():
        write_stdout(data)
        return
    visible = terminal_text(value)
    write_stdout(visible.encode("utf-8") + b"\n")
    if len(visible) != len(value):
        output.warn(_escaped_warning([key]))


def _escaped_warning(keys: Sequence[str]) -> str:
    """The one warning after values were shown on a terminal with control characters escaped."""
    from .envpolicy import shown

    count = len(keys)
    noun = "value was" if count == 1 else "values were"
    return (
        f"{count} {noun} shown with control characters escaped, as \\x1b for ESC: "
        f"{shown(keys)}. Redirect the output to a file or a pipe to write the exact bytes."
    )


def _links_json(links: object, context: ErrorContext) -> list[dict]:
    """References or dependents as metadata: kind, environment, path, and key."""
    from .errors import place

    shown: list[dict] = []
    for link in links if isinstance(links, list) else []:
        if not isinstance(link, dict):
            continue
        ref = link.get("environment_ref")
        slug = context.environment_slug(ref) if context.environment_slug and ref else None
        shown.append(
            {
                "kind": link.get("kind"),
                "environment": {"ref": ref, "slug": slug},
                "path": link.get("path"),
                "key": link.get("key"),
                "where": place(context, link),
            }
        )
    return shown


def _links_text(links: list[dict], total: object) -> str | None:
    from .errors import listed

    names = [
        f"{link['where']} (include)" if link["kind"] == "include" else str(link["where"])
        for link in links
        if link["where"]
    ]
    return listed(names, total) or None


def _source_json(source: object, context: ErrorContext) -> dict | None:
    found = obj(source)
    if not found:
        return None
    ref = found.get("environment_ref")
    slug = context.environment_slug(ref) if context.environment_slug and ref else None
    return {"environment": {"ref": ref, "slug": slug}, "path": found.get("path")}


def _include_label(source: dict | None) -> str:
    if source is None:
        return "?"
    environment = source["environment"]
    return f"{environment['slug'] or environment['ref'] or '?'}:{source['path'] or '/'}"


def _show_secret(answer: dict, key: str, context: ErrorContext) -> None:
    """A secret's metadata: never its value, and never the text of a template."""
    from .. import output
    from .writers import write_json

    secret = obj(answer.get("secret"))
    if not isinstance(secret.get("key"), str):
        raise invalid_response()
    actor = obj(secret.get("updated_by"))
    origin = secret.get("origin") or "own"
    source = _source_json(secret.get("source"), context) if origin == "include" else None
    references = _links_json(secret.get("references"), context)
    used_by = _links_json(secret.get("used_by"), context)
    if output.is_json():
        write_json(
            {
                "key": secret["key"],
                "path": secret.get("path"),
                "masked": True,
                "kind": secret.get("kind"),
                "version": secret.get("version"),
                "origin": origin,
                "source": source,
                "references": [_without_where(link) for link in references],
                "references_total": secret.get("references_total", len(references)),
                "used_by": [_without_where(link) for link in used_by],
                "used_by_total": secret.get("used_by_total", len(used_by)),
                "comment": secret.get("comment"),
                "updated_at": secret.get("updated_at"),
                "updated_by": actor or None,
            }
        )
        return
    updated = output.utc_time(secret.get("updated_at"))
    label = actor.get("label")
    if updated and isinstance(label, str) and label:
        updated = f"{updated} by {label}"
    comment = secret.get("comment")
    kind = str(secret.get("kind") or "literal")
    output.kv(
        {
            "Key": secret["key"],
            "Path": str(secret.get("path") or "/"),
            "Kind": kind,
            "Origin": f"included from {_include_label(source)}" if origin == "include" else "own",
            "Version": str(secret.get("version") or "-"),
            "Comment": comment if isinstance(comment, str) and comment else None,
            "Updated": updated,
            "References": _links_text(references, secret.get("references_total")),
            "Used by": _links_text(used_by, secret.get("used_by_total")),
            "Value": "not shown",
        }
    )
    if secret["key"] != key:
        output.note(f"Stored as {secret['key']}; you typed {key}.")
    if origin == "include":
        output.note(
            f"{secret['key']} is included from {_include_label(source)}; change it there, or "
            "remove the include."
        )


def _without_where(link: dict) -> dict:
    return {name: value for name, value in link.items() if name != "where"}


# ── export ────────────────────────────────────────────────────────────────────


def _github_env_file() -> Path:
    """``$GITHUB_ENV`` when this is a GitHub Actions step whose output goes to the runner."""
    import os
    import stat

    from .errors import FORMAT_REFUSED
    from .writers import stdout_is_pipe

    refusal = SecretsError(
        "github-env runs only inside a GitHub Actions step whose output goes to the runner.",
        code=FORMAT_REFUSED,
    )
    name = os.environ.get("GITHUB_ENV")
    if os.environ.get("GITHUB_ACTIONS") != "true" or not name:
        raise refusal
    try:
        is_file = stat.S_ISREG(os.stat(name).st_mode)
    except OSError:
        is_file = False
    if not is_file or not stdout_is_pipe():
        raise refusal
    return Path(name)


def _not_written(target: str, exc: OSError | str) -> SecretsError:
    from .errors import OUTPUT_NOT_WRITTEN

    reason = exc if isinstance(exc, str) else exc.strerror or type(exc).__name__
    return SecretsError(f"Could not write {target} ({reason}).", code=OUTPUT_NOT_WRITTEN)


def _check_output_file(output_file: Path) -> None:
    """Refuse a -o FILE that cannot be written before anything is asked or read."""
    import os

    target = output_file.absolute()
    if target.is_dir() and not target.is_symlink():  # a link itself is replaced
        raise _not_written(str(output_file), "it is a directory")
    if not target.parent.is_dir():
        raise _not_written(str(output_file), "its directory does not exist")
    if not os.access(target.parent, os.W_OK):
        raise _not_written(str(output_file), "its directory is not writable")


def _git_warning(file: Path) -> str | None:
    """Warn when *file* sits in a Git work tree and no ignore rule covers it."""
    import subprocess

    from ..subprocesses import child_environment, find_program

    directory = file.parent
    if not any((candidate / ".git").exists() for candidate in (directory, *directory.parents)):
        return None
    git = find_program("git")
    if git is None:
        return None
    try:
        result = subprocess.run(
            [
                git,
                "-c",
                "core.fsmonitor=false",
                "check-ignore",
                "--no-index",
                "-q",
                "--",
                file.name,
            ],
            cwd=directory,
            env=child_environment({"GIT_TERMINAL_PROMPT": "0"}),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if result.returncode == 1:
        return f"{file} is not ignored by Git; do not commit it."
    return None


@app.command("export")
def export(
    format_name: str = typer.Option(
        "dotenv",
        "--format",
        help="dotenv (default), dotenv-export, json, yaml, github-env, or kubernetes.",
    ),
    output_file: Path | None = typer.Option(
        None, "--output", "-o", help="Write this file, readable only by you, instead of stdout."
    ),
    resource_name: str | None = typer.Option(
        None,
        "--resource-name",
        metavar="NAME",
        help="kubernetes: the name of the Secret (required).",
    ),
    kube_namespace: str | None = typer.Option(
        None,
        "--kube-namespace",
        metavar="NAMESPACE",
        help="kubernetes: the namespace of the Secret. Default: none in the manifest.",
    ),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    paths: list[str] | None = typer.Option(None, "--path", help=PATHS_HELP),
    recursive: bool = typer.Option(False, "--recursive", help=RECURSIVE_HELP),
    keys: list[str] | None = typer.Option(
        None,
        "--key",
        metavar="KEY",
        help="Export only this secret; repeat for each (at most 50). Each must exist.",
    ),
    no_expand: bool = typer.Option(False, "--no-expand", help=NO_EXPAND_HELP),
    no_includes: bool = typer.Option(False, "--no-includes", help=NO_INCLUDES_HELP),
    skip_invalid_names: bool = typer.Option(
        False,
        "--skip-invalid-names",
        help="dotenv-export and github-env: leave out keys that are not POSIX variable names.",
    ),
    allow_env: list[str] | None = typer.Option(
        None,
        "--allow-env",
        metavar="NAME",
        help=f"github-env: admit a secret whose name {COMMAND} secrets run refuses; "
        "repeat for each.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Replace an existing file without asking."),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Write secrets as dotenv, JSON, YAML, a Kubernetes Secret, or into a GitHub job.

    The output holds secret values: keep it out of version control and logs.
    A file or a pipe gets the exact bytes; on a terminal, control characters
    such as ESC are shown as escapes (\\x1b), with a warning. github-env adds
    the secrets to the environment of the later steps of a GitHub Actions job
    and masks every value in the job's log. kubernetes writes a Secret
    manifest for kubectl apply --server-side.
    """
    import os

    from .. import output
    from .errors import FORMAT_REFUSED, USAGE_INVALID, usage_error
    from .formats import FORMATS, GITHUB_ENV, KUBERNETES

    context = ErrorContext()
    with reported(context):
        if format_name not in FORMATS:
            raise usage_error(f"--format must be one of: {', '.join(FORMATS)}.", code=USAGE_INVALID)
        if allow_env and format_name != GITHUB_ENV:
            raise usage_error(
                "--allow-env applies only to --format github-env; the other formats keep "
                "every key.",
                code=USAGE_INVALID,
            )
        if format_name == KUBERNETES:
            _check_kubernetes_names(resource_name, kube_namespace)
        elif resource_name is not None or kube_namespace is not None:
            raise usage_error(
                "--resource-name and --kube-namespace apply only to --format kubernetes.",
                code=USAGE_INVALID,
            )
        if output.is_json() and output_file is None:
            raise usage_error(
                f"With --json, {COMMAND} secrets export needs -o FILE: the JSON result "
                "describes the file and never holds values.",
                code=USAGE_INVALID,
            )
        _check_paths(paths)
        wanted = _check_keys(keys)
        github_env: Path | None = None
        if format_name == GITHUB_ENV:
            if output_file is not None:
                raise SecretsError(
                    "github-env writes to $GITHUB_ENV and cannot write to -o.",
                    code=FORMAT_REFUSED,
                )
            github_env = _github_env_file()
        elif output_file is not None:
            # Before the read, which is audited, and before the question.
            _check_output_file(output_file)
            if os.path.lexists(output_file):
                confirm(f"Replace {output_file}?", yes=yes)
        selection, api, _credential = open_selection(
            context,
            profile=profile,
            project=project,
            environment=environment,
            paths=paths or (),
            account=account,
            account_ref=account_ref,
        )
        context.environment = selection.environment_label
        bundle = api.read_bundle(
            selection,
            action="export",
            recursive=recursive,
            keys=wanted,
            includes=not no_includes,
            expand=not no_expand,
        )
        if wanted is not None:
            _require_keys(bundle, wanted, selection)
        if github_env is not None:
            _export_github_env(
                bundle, github_env, allowed=allow_env or (), skip_invalid_names=skip_invalid_names
            )
            return
        from .writers import stdout_is_terminal

        terminal = output_file is None and stdout_is_terminal()
        if format_name == KUBERNETES:
            assert resource_name is not None
            encoded = _encode_kubernetes(bundle, resource_name, kube_namespace, terminal=terminal)
        else:
            from .formats import encode

            encoded = encode(
                format_name,
                bundle.pairs(),
                skip_invalid_names=skip_invalid_names,
                terminal=terminal,
            )
        _export_file(bundle, format_name, output_file, encoded)


def _check_keys(keys: Sequence[str] | None) -> list[str] | None:
    """The --key names, each once ignoring case; ``None`` exports every key."""
    from .api import MAX_BUNDLE_KEYS, check_key
    from .errors import USAGE_INVALID, usage_error

    if not keys:
        return None
    wanted: dict[str, str] = {}
    for key in keys:
        wanted.setdefault(check_key(key).lower(), key)
    if len(wanted) > MAX_BUNDLE_KEYS:
        raise usage_error(f"Pass at most {MAX_BUNDLE_KEYS} --key values.", code=USAGE_INVALID)
    return list(wanted.values())


def _require_keys(bundle: Bundle, wanted: Sequence[str], selection: Selection) -> None:
    """Refuse an export that lacks a --key secret, before anything is written."""
    from .envpolicy import shown

    found = {entry.key.lower() for entry in bundle.entries}
    missing = [key for key in wanted if key.lower() not in found]
    if missing:
        where = f"{bundle.environment_slug or selection.environment}:{', '.join(selection.paths)}"
        noun = "secret named" if len(missing) == 1 else "secrets named"
        raise SecretsError(
            f"No {noun} {shown(missing)} at {where}; nothing was written. They may be in "
            f"another folder: {COMMAND} secrets list --recursive.",
            code=NOT_FOUND,
            details={"keys": missing},
        )


def _check_kubernetes_names(resource_name: str | None, kube_namespace: str | None) -> None:
    """``--resource-name`` (required) and ``--kube-namespace`` of a kubernetes export."""
    from .errors import USAGE_INVALID, usage_error
    from .formats import is_dns1123_label, is_dns1123_subdomain

    if resource_name is None:
        raise usage_error(
            "--format kubernetes needs --resource-name NAME, the name of the Secret.",
            code=USAGE_INVALID,
        )
    if not is_dns1123_subdomain(resource_name):
        raise usage_error(
            "--resource-name must be a Kubernetes object name: at most 253 lowercase letters, "
            "digits, '-' or '.', starting and ending with a letter or digit.",
            code=USAGE_INVALID,
        )
    if kube_namespace is not None and not is_dns1123_label(kube_namespace):
        raise usage_error(
            "--kube-namespace must be a Kubernetes namespace name: at most 63 lowercase "
            "letters, digits or '-', starting and ending with a letter or digit.",
            code=USAGE_INVALID,
        )


def _encode_kubernetes(
    bundle: Bundle, name: str, namespace: str | None, *, terminal: bool
) -> Encoded:
    """The Secret manifest of *bundle*; the references come from the bundle answer."""
    from .formats import KubernetesTarget, encode_kubernetes

    revision = {
        ref: value
        for ref, value in bundle.revision.items()
        if isinstance(value, int) and not isinstance(value, bool)
    }
    project_ref, environment_ref = bundle.project_ref, bundle.environment_ref
    if (
        project_ref is None
        or environment_ref is None
        or not revision
        or len(revision) != len(bundle.revision)
    ):
        raise invalid_response("bundle")  # the annotations name both and every revision
    target = KubernetesTarget(
        name=name,
        namespace=namespace,
        project_ref=project_ref,
        environment_ref=environment_ref,
        revision=revision,
    )
    return encode_kubernetes(bundle.pairs(), target, terminal=terminal)


def _export_github_env(
    bundle: Bundle, target: Path, *, allowed: Sequence[str], skip_invalid_names: bool
) -> None:
    import os

    from .. import output
    from .formats import encode_github_env
    from .writers import write_stdout

    encoded = encode_github_env(
        bundle.pairs(), allowed=allowed, skip_invalid_names=skip_invalid_names
    )
    # The runner registers the masks before any later step can print a value.
    write_stdout(encoded.masks)
    try:
        with open(target, "ab+") as handle:
            # An earlier step's `printf 'A=b' >> "$GITHUB_ENV"` leaves its line open; the
            # first block would join it, and the runner would read value lines as names.
            if handle.seek(0, os.SEEK_END) > 0:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    handle.write(b"\n")
            handle.write(encoded.blocks)
            handle.flush()
    except OSError as exc:
        raise _not_written("$GITHUB_ENV", exc) from None
    for warning in encoded.warnings:
        output.warn(warning)
    noun = "secret" if encoded.count == 1 else "secrets"
    output.note(f"Added {encoded.count} {noun} to the environment of the next steps.")


def _export_file(
    bundle: Bundle, format_name: str, output_file: Path | None, encoded: Encoded
) -> None:
    from .. import output
    from ..subprocesses import terminate_after_cleanup
    from .writers import stdout_file_mode, write_file, write_json, write_stdout

    if output_file is None:
        write_stdout(encoded.data)
        for warning in encoded.warnings:
            output.warn(warning)
        if encoded.escaped:
            output.warn(_escaped_warning(encoded.escaped))
        # `export > .env` creates the file with the umask, usually readable by all.
        if (mode := stdout_file_mode()) is not None and mode & 0o077:
            output.warn(
                f"Standard output is a file that group or others can access (mode {mode:04o}). "
                f"Use -o FILE instead: {COMMAND} writes the file readable only by you."
            )
        return
    target = output_file.absolute()
    # A signal while the file is written removes the temporary file first.
    with terminate_after_cleanup():
        try:
            write_file(target, encoded.data)
        except OSError as exc:
            raise _not_written(str(output_file), exc) from None
    warnings = list(encoded.warnings)
    if (unignored := _git_warning(target)) is not None:
        warnings.append(unignored)
    if output.is_json():
        write_json(
            {
                "output": str(target),
                "format": format_name,
                "count": encoded.count,
                "skipped": encoded.skipped,
                "warnings": warnings,
                "revision": bundle.revision,
            }
        )
        return
    for warning in warnings:
        output.warn(warning)
    noun = "secret" if encoded.count == 1 else "secrets"
    output.success(f"Wrote {encoded.count} {noun} to {output_file} ({format_name}).")


# ── run ───────────────────────────────────────────────────────────────────────

WATCH_INTERVAL_DEFAULT = 10
WATCH_INTERVAL_MIN = 5
_RUN_PROGRAM = "rvs_secrets_run_program"
_RUN_STRAY = "rvs_secrets_run_stray"
RUN_USAGE = f"{COMMAND} secrets run [options] -- CMD"


class RunCommand(TyperCommand):
    """`rvs secrets run [options] -- CMD`: options end at the first ``--``.

    Click drops the separator, so the command line is split here: what comes
    before the first ``--`` is parsed as `run`'s options, and what follows is
    the program and its arguments, untouched.
    """

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:  # type: ignore[override]
        program: list[str] | None = None
        if "--" in args:
            split = args.index("--")
            args, program = args[:split], args[split + 1 :]
        super().parse_args(ctx, args)
        ctx.meta[_RUN_PROGRAM] = program
        ctx.meta[_RUN_STRAY] = bool(ctx.args)
        ctx.args = []
        return ctx.args

    def collect_usage_pieces(self, ctx: typer.Context) -> list[str]:  # type: ignore[override]
        return [*super().collect_usage_pieces(ctx), "-- CMD [ARGS]..."]


def _run_program(ctx: typer.Context) -> list[str]:
    from .errors import USAGE_INVALID, usage_error

    program = ctx.meta.get(_RUN_PROGRAM)
    if program is None or ctx.meta.get(_RUN_STRAY):
        raise usage_error(f"Put -- before the command: {RUN_USAGE}", code=USAGE_INVALID)
    if not program or not program[0]:
        raise usage_error(f"Put the command after --: {RUN_USAGE}", code=USAGE_INVALID)
    return list(program)


@app.command(
    "run",
    cls=RunCommand,
    context_settings={"allow_extra_args": True},
)
def run(
    ctx: typer.Context,
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    paths: list[str] | None = typer.Option(None, "--path", help=PATHS_HELP),
    recursive: bool = typer.Option(False, "--recursive", help=RECURSIVE_HELP),
    no_expand: bool = typer.Option(False, "--no-expand", help=NO_EXPAND_HELP),
    no_includes: bool = typer.Option(False, "--no-includes", help=NO_INCLUDES_HELP),
    preserve_env: bool = typer.Option(
        False,
        "--preserve-env",
        help="Keep inherited variables instead of replacing them with secrets of the same name.",
    ),
    allow_env: list[str] | None = typer.Option(
        None,
        "--allow-env",
        metavar="NAME",
        help="Admit a secret whose name run refuses, such as NODE_OPTIONS; repeat for each.",
    ),
    watch: bool = typer.Option(
        False,
        "--watch",
        help="Restart the program when its secrets change. Checks revisions, not values.",
    ),
    watch_interval: int | None = typer.Option(
        None,
        "--watch-interval",
        metavar="SECONDS",
        min=WATCH_INTERVAL_MIN,
        help=(
            f"With --watch: seconds between checks, at least {WATCH_INTERVAL_MIN}, or longer "
            f"when the server asks. Default: {WATCH_INTERVAL_DEFAULT}."
        ),
    ),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Start a program with the secrets of an environment in its environment.

    Put the program after the options and --, as in: --env dev -- npm start.
    No shell is involved (on Windows, a .cmd or .bat program runs in cmd.exe)
    and values never appear on a command line. The program does not receive
    the credentials this CLI signs in with, and it exits with its own status.

    With --watch, the command checks the revisions of the environments the read
    visited (the selected one, the sources of its includes, and the
    environments its templates reference) without reading values. After a
    change it reads the secrets again, which is audited like any read, and
    restarts the program when its variables differ: SIGTERM to the program,
    then SIGKILL after 10 seconds; the program stops the processes it started.
    On Windows the program and its processes are ended at once. A change
    elsewhere in those environments costs a read but no restart. When a read
    fails, the program keeps its values; failing checks come less often, up
    to every 5 minutes. Ctrl-C or SIGTERM ends the watch.
    """
    from ..subprocesses import exit_like

    context = ErrorContext()
    with reported(context):
        argv = _run_program(ctx)
        _check_paths(paths)
        if watch_interval is not None and not watch:
            from .errors import USAGE_INVALID, usage_error

            raise usage_error("--watch-interval needs --watch.", code=USAGE_INVALID)
        selection, api, _credential = open_selection(
            context,
            profile=profile,
            project=project,
            environment=environment,
            paths=paths or (),
            account=account,
            account_ref=account_ref,
        )
        context.environment = selection.environment_label

        def read(target: Selection = selection, etag: str | None = None) -> Bundle:
            return api.read_bundle(
                target,
                action="run",
                recursive=recursive,
                includes=not no_includes,
                expand=not no_expand,
                if_none_match=etag,
            )

        bundle = read()
        context.environment = bundle.environment_slug or context.environment
        allowed = allow_env or ()
        if watch:
            interval = watch_interval or WATCH_INTERVAL_DEFAULT
            # Re-reads name the project and environment by reference, which a rename keeps.
            pinned = _pinned(selection, bundle)
            status = _watch(
                api,
                context,
                bundle,
                argv,
                read=lambda etag: read(pinned, etag),
                allowed=allowed,
                preserve=preserve_env,
                interval=interval,
            )
        else:
            status = _start(bundle, argv, allowed=allowed, preserve=preserve_env)
    exit_like(status)


def _pinned(selection: Selection, bundle: Bundle) -> Selection:
    """*selection* with the references of the project and environment *bundle* read."""
    import dataclasses

    if bundle.project_ref is None or bundle.environment_ref is None:
        return selection
    return dataclasses.replace(
        selection, project=bundle.project_ref, environment=bundle.environment_ref
    )


def _prepare(
    bundle: Bundle, argv: list[str], *, allowed: Sequence[str], preserve: bool
) -> ChildEnvironment:
    """Check the bundle against the policy and build the program's environment."""
    from . import envpolicy

    return envpolicy.prepare(bundle.pairs(), argv, allowed=allowed, preserve=preserve)


def _program_argv(argv: list[str], child: ChildEnvironment) -> list[str]:
    """The command line to start, after the notes about the environment."""
    import os

    from .. import output
    from ..subprocesses import command_not_found, find_program
    from . import envpolicy

    if os.name == "nt":
        # Windows would search rvs.exe's directory and the working directory first.
        program = find_program(argv[0], child.variables)  # type: ignore[arg-type]
        if program is None:
            raise command_not_found(argv[0])
        argv = [program, *argv[1:]]
    for line in envpolicy.notes(child):
        output.note(line)
    return argv


def _spawn_failed(exc: SpawnError, child: ChildEnvironment, argv: list[str]) -> SecretsError:
    import os

    from ..subprocesses import ENVIRONMENT_TOO_LARGE
    from . import envpolicy

    if exc.code == ENVIRONMENT_TOO_LARGE and os.name != "nt":
        size = envpolicy.posix_size(child.variables, argv)  # type: ignore[arg-type]
        limit = envpolicy.argument_limit(envpolicy.arg_max())
        return envpolicy.too_large(size, limit)
    return SecretsError(str(exc), code=exc.code, exit_code=exc.exit_code)


def _start(
    bundle: Bundle, argv: list[str], *, allowed: Sequence[str], preserve: bool
) -> ChildStatus:
    """Check the bundle against the policy, then start the program and wait for it."""
    from ..subprocesses import SpawnError, spawn_and_wait

    child = _prepare(bundle, argv, allowed=allowed, preserve=preserve)
    try:
        return spawn_and_wait(_program_argv(argv, child), child.variables)
    except SpawnError as exc:
        raise _spawn_failed(exc, child, argv) from None


def _watch(
    api: SecretsApi,
    context: ErrorContext,
    bundle: Bundle,
    argv: list[str],
    *,
    read: Callable[[str | None], Bundle],
    allowed: Sequence[str],
    preserve: bool,
    interval: int,
) -> ChildStatus:
    """Start the program, then restart it whenever its secrets change (see `watch`)."""
    from .. import output
    from ..subprocesses import SpawnError
    from .envpolicy import shown
    from .watch import (
        Revisions,
        SecretsWatch,
        read_revisions,
        start_program,
        supervise,
        watched,
    )

    read_at = read_revisions(bundle)
    project_ref = bundle.project_ref
    assert project_ref is not None
    # One metadata read before the program starts: a watch that cannot see
    # changes stops here instead of running unwatched.
    listed = watched(api, project_ref, sorted(read_at))
    child = _prepare(bundle, argv, allowed=allowed, preserve=preserve)

    def prepare(changed: Bundle) -> ChildEnvironment:
        return _prepare(changed, argv, allowed=allowed, preserve=preserve)

    def start(environment: ChildEnvironment) -> subprocess.Popen[bytes]:
        try:
            return start_program(_program_argv(argv, environment), environment.variables)
        except SpawnError as exc:
            raise _spawn_failed(exc, environment, argv) from None

    def restarting() -> None:
        output.note(f"The secrets changed; restarting {argv[0]}.")

    watch = SecretsWatch(
        api=api,
        project_ref=project_ref,
        context=context,
        read=read,
        prepare=prepare,
        current=child,
        revisions=Revisions(read_at),
        interval=float(interval),
        etag=bundle.etag,
        poll_after=listed.poll_after,
    )
    slugs = [listed.slugs.get(ref, ref) for ref in read_at]
    noun = "environment" if len(slugs) == 1 else "environments"
    output.note(
        f"Watching the {noun} {shown(slugs)} every {watch.delay:g} seconds; the program "
        "restarts when its secrets change."
    )
    return supervise(start, child, watch, restarting=restarting)


# ── writes: set, delete, rollback ─────────────────────────────────────────────

MESSAGE_HELP = "Change-set message, up to 500 characters."
CHANGE_SET_HELP = "Change set reference (sc_...)."


def _write_target(
    context: ErrorContext,
    *,
    profile: str | None,
    project: str | None,
    environment: str | None,
    path: str | None,
    account: str | None,
    account_ref: str | None,
) -> tuple[Selection, SecretsApi]:
    """Select the one folder a write changes, and connect for it."""
    selection, api, _credential = open_selection(
        context,
        profile=profile,
        project=project,
        environment=environment,
        paths=() if path is None else (path,),
        account=account,
        account_ref=account_ref,
    )
    context.environment = selection.environment_label
    context.path = selection.paths[0]
    return selection, api


_SET_GLUED_OPTION = "rvs_secrets_set_glued_option"


class ValueRefusingCommand(TyperCommand):
    """`rvs secrets set`: extra words are collected only to be refused, so usage omits them.

    A short option with text glued to it, such as ``-pVALUE``, would be read as
    ``--profile VALUE``, and a later error could repeat that text. It may be a
    value, so it is taken out before Click reads the command line and refused
    like any other value on the command line.
    """

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:  # type: ignore[override]
        end = args.index("--") if "--" in args else len(args)
        glued = {
            position
            for position, text in enumerate(args[:end])
            if text.startswith("-") and not text.startswith("--") and len(text) > 2
        }
        ctx.meta[_SET_GLUED_OPTION] = bool(glued)
        kept = [text for position, text in enumerate(args) if position not in glued]
        return super().parse_args(ctx, kept)

    def collect_usage_pieces(self, ctx: typer.Context) -> list[str]:  # type: ignore[override]
        pieces: list[str] = []
        for param in self.get_params(ctx):
            if not getattr(param, "hidden", False):
                pieces.extend(param.get_usage_pieces(ctx))
        return [self.options_metavar or "", *pieces] if self.options_metavar else pieces


@app.command(
    "set",
    cls=ValueRefusingCommand,
    # An unknown option may be a value that starts with "-": it is refused, never echoed.
    context_settings={"ignore_unknown_options": True},
)
def set_secret(
    ctx: typer.Context,
    key: str = typer.Argument(..., metavar="KEY", help="Name of the secret."),
    values: list[str] | None = typer.Argument(None, hidden=True, show_default=False),
    stdin: bool = typer.Option(
        False, "--stdin", help="Read the value from standard input; trailing line ends are dropped."
    ),
    file: Path | None = typer.Option(
        None, "--file", help="Read the value from this file, byte for byte."
    ),
    comment: str | None = typer.Option(
        None, "--comment", help='Comment shown with the secret, not secret itself; "" clears it.'
    ),
    keep_value: bool = typer.Option(
        False, "--keep-value", help="With --comment: change only the comment."
    ),
    template: bool = typer.Option(
        False,
        "--template",
        help="Store a template: when it is read, the service replaces ${KEY}, ${ENV.KEY} and "
        "${ENV.FOLDER.KEY} with those secrets.",
    ),
    create_path: bool = typer.Option(
        False, "--create-path", help="Create the folder and its parents when they are missing."
    ),
    message: str | None = typer.Option(None, "--message", help=MESSAGE_HELP),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Update a secret whose name differs only by case without asking; it keeps its name.",
    ),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Store a secret, reading its value from a hidden prompt, standard input, or a file.

    Values are never accepted on the command line. Without --stdin or --file,
    the command asks for the value with hidden input. Each change makes a new
    version.
    A new value without --template is stored as a literal, exactly as written.
    """
    from . import changes, templates
    from .api import check_key
    from .context import project_names, require_composition
    from .errors import USAGE_INVALID, VALUE_ON_COMMAND_LINE, usage_error

    context = ErrorContext()
    with reported(context):
        if values or "=" in key or ctx.meta.get(_SET_GLUED_OPTION):
            # The message never repeats the arguments: they may be the value.
            raise usage_error(changes.VALUE_ON_COMMAND_LINE_MESSAGE, code=VALUE_ON_COMMAND_LINE)
        check_key(key)
        if template and keep_value:
            raise usage_error(
                "--template stores a new value; it cannot be combined with --keep-value.",
                code=USAGE_INVALID,
            )
        changes.check_comment(comment)
        changes.check_message(message)
        changes.check_value_sources(stdin=stdin, file=file, keep_value=keep_value, comment=comment)
        selection, api = _write_target(
            context,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )
        context.key = key
        if template:
            require_composition(project_names(context, api, selection))
        value = None if keep_value else changes.read_value(key, stdin=stdin, file=file)
        if template and value is not None:
            templates.check(key, value)
        item: dict[str, object] = {"op": "secret.set", "path": selection.paths[0], "key": key}
        if value is not None:
            item["value"] = value
        if template:
            item["kind"] = templates.TEMPLATE
        if comment is not None:
            item["comment"] = comment
        if create_path:
            item["create_path"] = True
        result = _set_with_case_rule(api, selection, context, item, message=message, yes=yes)
        _report_set(result, selection, key=key, comment_only=keep_value)


def _set_with_case_rule(
    api: SecretsApi,
    selection: Selection,
    context: ErrorContext,
    item: dict[str, object],
    *,
    message: str | None,
    yes: bool,
) -> changes_mod.ChangeResult:
    """Write one secret; a name that matches a stored one only by case needs a yes.

    ``--yes`` allows it at once. On a terminal the question names the stored
    key; the resend carries a new idempotency key because its body changed.
    """
    from ..client import ApiError
    from . import changes
    from .errors import CANCELLED, stored_key

    if yes:
        item["allow_case_mismatch"] = True
    try:
        return changes.send(api, selection, [item], dry_run=False, action="set", message=message)
    except ApiError as exc:
        if exc.code != "KeyCaseConflict" or yes or not interactive():
            raise
        stored = stored_key(exc.detail) or "a secret"
    place = f"{context.environment}:{selection.paths[0]}"
    if not ask(
        f"A secret named {stored} already exists at {place} (you typed {item['key']}). "
        f"Update {stored}? It keeps its name."
    ):
        raise SecretsError("Cancelled.", code=CANCELLED)
    item["allow_case_mismatch"] = True
    return changes.send(api, selection, [item], dry_run=False, action="set", message=message)


def _report_set(
    result: changes_mod.ChangeResult, selection: Selection, *, key: str, comment_only: bool
) -> None:
    from .. import output
    from . import changes
    from .writers import write_json

    item = result.items[0] if result.items else {}
    stored = item.get("key") if isinstance(item.get("key"), str) else key
    if output.is_json():
        write_json(changes.result_json(result, selection))
        _literal_notice(item, str(stored))
        return
    verb = {changes.CREATED: "Created", changes.UNCHANGED: "Unchanged"}.get(
        str(changes.status(item)), "Updated"
    )
    version = changes.version_of(item)
    details = [f"version {version}"] if version is not None else []
    if item.get("after_kind") == "template":
        details.append("template")
    suffix = f" ({', '.join(details)})" if details else ""
    what = f"the comment of {stored}" if comment_only and verb == "Updated" else stored
    output.success(f"{verb} {what} in {changes.where(selection, result)}{suffix}.")
    if stored != key:
        output.note(f"Stored as {stored}; you typed {key}.")
    _literal_notice(item, str(stored))


def _literal_notice(item: dict, key: str) -> None:
    """Say so when a new value turned a template into a literal."""
    from .. import output

    if item.get("before_kind") == "template" and item.get("after_kind") == "literal":
        output.note(
            f"{key} was a template; this version is a literal. Pass --template to keep it a "
            "template."
        )


def _included_only(
    api: SecretsApi, selection: Selection, context: ErrorContext, key: str
) -> SecretsError | None:
    """The refusal for a key the folder only includes: it is changed in its own folder.

    ``history``, ``rollback`` and ``delete`` act on the folder's own keys. When
    one finds no such key, the description says whether an include delivers it.
    """
    import httpx2 as httpx

    from ..client import ApiError
    from .api import secret_body
    from .errors import KEY_INCLUDED

    try:
        answer = api.describe(secret_body(selection, key))
    except ApiError, SecretsError, httpx.TransportError:
        return None
    secret = obj(answer.get("secret"))
    if secret.get("origin") != "include":
        return None
    source = _source_json(secret.get("source"), context)
    stored = secret.get("key") if isinstance(secret.get("key"), str) else key
    return SecretsError(
        f"{stored} is included from {_include_label(source)}; change it there, or remove the "
        "include.",
        code=KEY_INCLUDED,
        details={"keys": [stored], "source": source},
    )


def _refuse_included(
    api: SecretsApi, selection: Selection, context: ErrorContext, keys: Sequence[str]
) -> None:
    """Stop with the include refusal for the first of *keys* an include delivers."""
    from . import changes

    for key in keys[: changes.LISTED]:
        if (refusal := _included_only(api, selection, context, key)) is not None:
            raise refusal


@app.command("delete")
def delete(
    keys: list[str] = typer.Argument(..., metavar="KEY...", help="Names of the secrets."),
    message: str | None = typer.Option(None, "--message", help=MESSAGE_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Delete without asking."),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Delete secrets from one folder in a single change set.

    The command shows what it would delete and asks first. A deleted secret
    can be restored with `secrets rollback` or `secrets change revert`.
    """
    from .. import output
    from . import changes
    from .envpolicy import shown
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        names = changes.check_keys(keys)
        changes.check_message(message)
        selection, api = _write_target(
            context,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )
        if len(names) == 1:
            context.key = names[0]
        else:
            context.subject = "These secrets"
        folder = selection.paths[0]
        items = [{"op": "secret.delete", "path": folder, "key": key} for key in names]
        preview = changes.send(
            api, selection, items, dry_run=True, action="delete", message=message
        )
        missing = [str(item.get("key")) for item in preview.with_result(changes.MISSING)]
        _refuse_included(api, selection, context, missing)
        changes.stop_on_problems(preview, context=context)
        deleted = [
            str(item["key"]) for item in preview.items if isinstance(item.get("key"), str)
        ] or names
        noun = "secret" if len(deleted) == 1 else "secrets"
        confirm(
            f"They can be restored with {COMMAND} secrets rollback or "
            f"{COMMAND} secrets change revert.\n"
            f"Delete {len(deleted)} {noun} ({shown(deleted, changes.LISTED)}) from "
            f"{changes.where(selection)}?",
            yes=yes,
        )
        result = changes.send(
            api,
            selection,
            items,
            dry_run=False,
            action="delete",
            message=message,
            expected_revision=preview.revision,
        )
        if output.is_json():
            write_json(changes.result_json(result, selection))
            return
        reference = f" (change set {result.ref})" if result.ref else ""
        output.success(
            f"Deleted {len(deleted)} {noun} ({shown(deleted, changes.LISTED)}) from "
            f"{changes.where(selection, result)}{reference}."
        )


@app.command("rollback")
def rollback(
    key: str = typer.Argument(..., metavar="KEY", help="Name of the secret."),
    to: int = typer.Option(
        ..., "--to", min=1, help=f"Version to restore; {COMMAND} secrets history KEY lists them."
    ),
    message: str | None = typer.Option(None, "--message", help=MESSAGE_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Roll back without asking."),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Restore an earlier version of a secret by writing it as a new version.

    Rolling back to a version that was a deletion deletes the secret.
    """
    from .. import output
    from . import changes
    from .api import check_key
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        check_key(key)
        changes.check_message(message)
        selection, api = _write_target(
            context,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )
        context.key = key
        items = [
            {"op": "secret.rollback", "path": selection.paths[0], "key": key, "to_version": to}
        ]
        preview = changes.send(
            api, selection, items, dry_run=True, action="rollback", message=message
        )
        if preview.with_result(changes.MISSING):
            _refuse_included(api, selection, context, [key])
            raise SecretsError(
                f"{key} has no version {to}. See {COMMAND} secrets history {key}.",
                code=NOT_FOUND,
                details={"keys": [key]},
            )
        changes.stop_on_problems(preview, context=context)
        item = preview.items[0] if preview.items else {}
        stored = item.get("key") if isinstance(item.get("key"), str) else key
        after = item.get("after_version")
        writes = (
            f"this writes version {after}"
            if isinstance(after, int)
            else "this writes a new version"
        )
        deletes = changes.status(item) == changes.DELETED
        target = f"{stored} to version {to}" + (", which deletes it" if deletes else "")
        confirm(f"Roll back {target} ({writes})?", yes=yes)
        result = changes.send(
            api,
            selection,
            items,
            dry_run=False,
            action="rollback",
            message=message,
            expected_revision=preview.revision,
        )
        if output.is_json():
            write_json(changes.result_json(result, selection))
            return
        applied = result.items[0] if result.items else {}
        version = changes.version_of(applied)
        suffix = f" (version {version})" if version is not None else ""
        done = f"{stored} to version {to}" + (", which deleted it" if deletes else "")
        output.success(f"Rolled back {done} in {changes.where(selection, result)}{suffix}.")


# ── history ───────────────────────────────────────────────────────────────────


def _actor_label(actor: object) -> str:
    found = obj(actor)
    for name in ("label", "ref", "type"):
        value = found.get(name)
        if isinstance(value, str) and value:
            return value
    return "-"


@app.command("history")
def history(
    key: str = typer.Argument(..., metavar="KEY", help="Name of the secret."),
    limit: int = typer.Option(
        50, "--limit", min=1, max=100, help="Number of versions to show, newest first."
    ),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """List the versions of a secret, newest first. Values are not shown."""
    from .. import output
    from ..client import ApiError
    from .api import check_key, secret_body
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        check_key(key)
        selection, api = _write_target(
            context,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )
        context.key = key
        folder = selection.paths[0]
        context.not_found = (
            f"No secret named {key} at {context.environment}:{folder}. It may be in another "
            f"folder: {COMMAND} secrets list --recursive."
        )
        try:
            answer = api.versions({**secret_body(selection, key), "limit": limit})
        except ApiError as exc:
            if exc.status_code == 404:
                _refuse_included(api, selection, context, [key])
            raise
        versions = answer.get("items")
        if not isinstance(versions, list) or not all(isinstance(v, dict) for v in versions):
            raise invalid_response()
        if output.is_json():
            write_json(
                {
                    "key": key,
                    "path": folder,
                    "items": [
                        {
                            "version": version.get("version"),
                            "action": version.get("action"),
                            "kind": version.get("kind"),
                            "fields_written": version.get("fields_written"),
                            "change_set": version.get("change_set_ref"),
                            "actor": version.get("actor"),
                            "credential_kind": version.get("credential_kind"),
                            "created_at": version.get("created_at"),
                        }
                        for version in versions
                    ],
                }
            )
            return
        if not versions:
            output.info(f"{key} has no versions at {context.environment}:{folder}.")
            return
        kinds = any(version.get("kind") == "template" for version in versions)
        rows = [
            [
                str(version.get("version", "-")),
                str(version.get("action") or "-"),
                *([str(version.get("kind") or "-")] if kinds else []),
                ", ".join(str(field) for field in version.get("fields_written") or []) or "-",
                str(version.get("change_set_ref") or "-"),
                _actor_label(version.get("actor")),
                str(version.get("credential_kind") or "-"),
                output.utc_time(version.get("created_at")) or "-",
            ]
            for version in versions
        ]
        output.table(
            [
                "VERSION",
                "ACTION",
                *(["KIND"] if kinds else []),
                "FIELDS",
                "CHANGE SET",
                "ACTOR",
                "CREDENTIAL",
                "TIME",
            ],
            rows,
            title=f"{key} at {context.environment}:{folder}",
        )
        if isinstance(answer.get("next_cursor"), str) and answer["next_cursor"]:
            more = (
                "pass --limit 100 to see more" if limit < 100 else "only the newest 100 are shown"
            )
            output.note(f"{key} has older versions; {more}.")


# ── change sets ───────────────────────────────────────────────────────────────

change_app = typer.Typer(
    name="change", help="List, show, and revert change sets.", no_args_is_help=True
)
app.add_typer(change_app, name="change")


def _change_set_ref(value: str) -> str:
    from .. import config as cfg_mod
    from .errors import USAGE_INVALID, usage_error

    if cfg_mod.SECRET_CHANGE_SET_REF_RE.fullmatch(value) is None:
        raise usage_error(
            f"CHANGE_SET must be a change set reference (sc_...); {COMMAND} secrets change list "
            "shows them.",
            code=USAGE_INVALID,
        )
    return value


def _change_set_json(found: dict, *, detail: bool) -> dict:
    """A change set as the API describes it; the detail adds its message and items."""
    from . import changes

    environment = obj(found.get("environment"))
    client = obj(found.get("client"))
    shown = {
        "ref": found.get("ref"),
        "environment": {"ref": environment.get("ref"), "slug": environment.get("slug")},
        "source": found.get("source"),
        "client": {"name": client.get("name"), "action": client.get("action")} if client else None,
        "actor": found.get("actor"),
        "credential_kind": found.get("credential_kind"),
        "item_count": found.get("item_count"),
        "resulting_revision": found.get("resulting_revision"),
        "reverts": found.get("reverts_change_set_ref"),
        "created_at": found.get("created_at"),
    }
    if detail:
        shown["message"] = found.get("message")
        listed = found.get("items")
        shown["items"] = [
            changes.item_json(item)
            for item in (listed if isinstance(listed, list) else [])
            if isinstance(item, dict)
        ]
    return shown


def _source_label(found: dict) -> str:
    """``api (rvs import)``: where a change set came from, and the client it declared."""
    source = str(found.get("source") or "-")
    client = obj(found.get("client"))
    declared = " ".join(
        str(client[name]) for name in ("name", "action") if isinstance(client.get(name), str)
    )
    return f"{source} ({declared})" if declared else source


def _versions(item: dict) -> str:
    before, after = item.get("before_version"), item.get("after_version")
    if before is None and after is None:
        return "-"
    return f"{before if before is not None else '-'} -> {after if after is not None else '-'}"


@change_app.command("list")
def change_list(
    limit: int = typer.Option(
        20, "--limit", min=1, max=100, help="Number of change sets to show, newest first."
    ),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """List the change sets of an environment, newest first."""
    from .. import output
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        selection, api, _credential = open_selection(
            context,
            profile=profile,
            project=project,
            environment=environment,
            account=account,
            account_ref=account_ref,
        )
        resolved = api.resolve(selection.project)
        learn(context, resolved)
        chosen = environment_of(_selected_entry(context, selection, resolved))
        project_ref = obj(resolved.get("project")).get("ref")
        environment_ref = chosen.get("ref")
        if not isinstance(project_ref, str) or not isinstance(environment_ref, str):
            raise invalid_response()
        context.environment = str(chosen.get("slug") or selection.environment)
        page = api.change_sets_page(
            project_ref=project_ref, environment_ref=environment_ref, limit=limit
        )
        found = page.get("items")
        if not isinstance(found, list):
            raise invalid_response()
        items = [item for item in found if isinstance(item, dict)]
        if output.is_json():
            write_json({"items": [_change_set_json(item, detail=False) for item in items]})
            return
        if not items:
            output.info(f"No change sets in {project_label(resolved)} / {context.environment}.")
            return
        rows = [
            [
                str(item.get("ref") or "-"),
                output.utc_time(item.get("created_at")) or "-",
                _actor_label(item.get("actor")),
                _source_label(item),
                str(item.get("item_count", "-")),
                str(item.get("resulting_revision", "-")),
                f"reverts {item['reverts_change_set_ref']}"
                if isinstance(item.get("reverts_change_set_ref"), str)
                else "",
            ]
            for item in items
        ]
        output.table(
            ["CHANGE SET", "CREATED", "ACTOR", "SOURCE", "ITEMS", "REVISION", "NOTE"],
            rows,
            title=f"{project_label(resolved)} / {context.environment}",
        )
        if isinstance(page.get("next_cursor"), str) and page["next_cursor"] and limit < 100:
            output.note("Older change sets exist; pass --limit 100 to see more.")


def _connect_account(
    context: ErrorContext, profile: str | None, account: str | None, account_ref: str | None
) -> SecretsApi:
    from .api import current_credential

    credential = current_credential(profile)
    context.credential_source = credential.source
    return connect(context, credential, account=account, account_ref=account_ref)


@change_app.command("show")
def change_show(
    change_set: str = typer.Argument(..., metavar="CHANGE_SET", help=CHANGE_SET_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Show a change set and the items it changed. Values are not shown."""
    from .. import output
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        ref = _change_set_ref(change_set)
        api = _connect_account(context, profile, account, account_ref)
        context.change_set = ref
        context.not_found = (
            f"No change set {ref} is visible to {context.account or 'this account'}."
        )
        found = api.change_set_show(ref)
        if not isinstance(found.get("ref"), str):
            raise invalid_response()
        shown = _change_set_json(found, detail=True)
        if output.is_json():
            write_json(shown)
            return
        environment = shown["environment"]
        message = shown["message"]
        output.kv(
            {
                "Change set": str(shown["ref"]),
                "Environment": f"{environment.get('slug') or '-'} ({environment.get('ref') or '-'})",
                "Created": output.utc_time(shown["created_at"]),
                "Actor": _actor_label(shown["actor"]),
                "Credential": str(shown["credential_kind"] or "") or None,
                "Source": _source_label(found),
                "Message": message if isinstance(message, str) and message else None,
                "Revision": str(shown["resulting_revision"])
                if shown["resulting_revision"] is not None
                else None,
                "Reverts": str(shown["reverts"]) if shown["reverts"] else None,
            }
        )
        rows = [
            [
                str(item.get("key") or "-"),
                str(item.get("path") or "/"),
                str(item.get("op") or "-"),
                str(item.get("outcome") or "-"),
                _versions(item),
            ]
            for item in shown["items"]
        ]
        if rows:
            output.table(["KEY", "PATH", "OPERATION", "OUTCOME", "VERSIONS"], rows)


def _keys_by_ordinal(api: SecretsApi, ref: str, ordinals: list[int]) -> list[str]:
    """Name the items a refused revert lists by ordinal, from the change set itself."""
    import httpx2 as httpx

    from ..client import ApiError
    from . import changes

    try:
        found = api.change_set_show(ref)
    except ApiError, SecretsError, httpx.TransportError:
        return []
    items = found.get("items")
    by_ordinal = {
        item.get("ordinal"): item
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, dict)
    }
    names: list[str] = []
    for ordinal in ordinals:
        item = by_ordinal.get(ordinal)
        if item is not None:
            names.append(
                str(item["key"]) if isinstance(item.get("key"), str) else changes.item_target(item)
            )
    return names


def _change_set_slug(api: SecretsApi, ref: str, environment_ref: str) -> str | None:
    """The slug of the environment a change set belongs to, for a question or a refusal."""
    environment = obj(api.change_set_show(ref).get("environment"))
    slug = environment.get("slug") if environment.get("ref") == environment_ref else None
    return slug if isinstance(slug, str) else None


@change_app.command("revert")
def change_revert(
    change_set: str = typer.Argument(..., metavar="CHANGE_SET", help=CHANGE_SET_HELP),
    message: str | None = typer.Option(None, "--message", help=MESSAGE_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Revert without asking."),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Undo a change set by writing a new one that puts its items back.

    It is refused when an item changed again after that change set.
    """
    from .. import output
    from . import changes
    from .api import client_body, new_idempotency_key
    from .envpolicy import shown
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        ref = _change_set_ref(change_set)
        changes.check_message(message)
        api = _connect_account(context, profile, account, account_ref)
        context.change_set = ref
        context.not_found = (
            f"No change set {ref} is visible to {context.account or 'this account'}."
        )
        context.keys_by_ordinal = lambda ordinals: _keys_by_ordinal(api, ref, ordinals)
        context.environment_slug = lambda found: _change_set_slug(api, ref, found)
        # The revert body carries an idempotency key; a dry run ignores it and stores nothing.
        body: dict[str, object] = {
            "idempotency_key": new_idempotency_key(),
            "dry_run": True,
            "client": client_body("revert"),
        }
        if message is not None:
            body["message"] = message
        preview = changes.parse_result(api.revert(ref, body))
        changes.stop_on_problems(preview, context=context)
        names = [
            str(item["key"]) if isinstance(item.get("key"), str) else changes.item_target(item)
            for item in preview.items
        ]
        noun = "item" if len(names) == 1 else "items"
        listed = f" ({shown(names, changes.LISTED)})" if names else ""
        confirm(
            f"This writes a new change set that puts back {len(names)} {noun}{listed}.\n"
            f"Revert {ref}?",
            yes=yes,
        )
        result = changes.parse_result(
            api.revert(ref, {**body, "dry_run": False, "idempotency_key": new_idempotency_key()})
        )
        if output.is_json():
            write_json(changes.result_json(result, None) | {"reverts": ref})
            return
        slug = result.environment.get("slug")
        where = f" in {slug}" if isinstance(slug, str) and slug else ""
        made = f" with change set {result.ref}" if result.ref else ""
        output.success(f"Reverted {ref}{where}{made} ({len(result.items)} {noun}).")


# ── import ────────────────────────────────────────────────────────────────────

IMPORT_MESSAGE = f"{COMMAND} secrets import"
ON_CONFLICT = ("skip", "overwrite")
REFERENCES_LITERAL = "literal"
REFERENCES_TEMPLATE = "template"
REFERENCES = (REFERENCES_LITERAL, REFERENCES_TEMPLATE)


def _read_import(source: str) -> bytes:
    import sys

    from .errors import INPUT_INVALID
    from .importers import MAX_IMPORT_BYTES

    limit = MAX_IMPORT_BYTES + 1
    if source == "-":
        stream = getattr(sys.stdin, "buffer", None)
        return stream.read(limit) if stream is not None else sys.stdin.read().encode()
    try:
        with open(source, "rb") as handle:
            return handle.read(limit)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise SecretsError(f"Could not read {source} ({reason}).", code=INPUT_INVALID) from None


def _import_item(
    entry: importers_mod.Entry, folder: str, *, create_path: bool, references: str | None
) -> dict:
    """One ``secret.set``; with ``--references template`` a value holding ``${`` is a template."""
    item: dict[str, object] = {
        "op": "secret.set",
        "path": folder,
        "key": entry.key,
        "value": entry.value,
    }
    if references == REFERENCES_TEMPLATE and "${" in entry.value:
        from .templates import TEMPLATE

        item["kind"] = TEMPLATE
    if entry.comment is not None:
        item["comment"] = entry.comment
    if create_path:
        item["create_path"] = True
    return item


def _existing_name(item: dict) -> str:
    from . import changes

    stored = changes.problem(item).get("stored_key")
    key = str(item.get("key"))
    if isinstance(stored, str) and stored and stored != key:
        return f"{key} (stored as {stored})"
    return key


def _import_preview(
    preview: changes_mod.ChangeResult,
    *,
    title: str,
    on_conflict: str | None,
    templates: Sequence[str] = (),
) -> None:
    """Print what an import would do on standard error, names only."""
    from .. import output
    from . import changes
    from .envpolicy import shown

    def names(*results: str) -> list[str]:
        return [_existing_name(item) for item in preview.with_result(*results)]

    skipped = names(*changes.EXISTING_RESULTS) if on_conflict == "skip" else []
    rows = [("Create", names(changes.CREATED))]
    if on_conflict != "skip":
        rows += [
            ("Update", names(changes.UPDATED)),
            (
                "Case conflict, the stored name is kept"
                if on_conflict == "overwrite"
                else "Case conflict",
                names(changes.CASE_CONFLICT),
            ),
            ("Unchanged", names(changes.UNCHANGED)),
        ]
    rows += [
        ("Skip", skipped),
        ("Stored as templates", list(templates)),
        (
            "Refused",
            changes.problem_lines(preview.with_result(*changes.PROBLEM_RESULTS)),
        ),
    ]
    lines = [title]
    lines += [
        f"  {label} ({len(found)}): {shown(found, changes.LISTED)}"
        for label, found in rows
        if found
    ]
    for line in lines:
        output.err_console.print(output.plain(line), markup=False, highlight=False)


@app.command("import")
def import_secrets(
    source: str = typer.Argument(
        ..., metavar="FILE", help="dotenv, JSON, or YAML file; - reads standard input."
    ),
    format_name: str | None = typer.Option(
        None,
        "--format",
        help="dotenv, json, or yaml. Default: from the file extension; required with -.",
    ),
    on_conflict: str | None = typer.Option(
        None, "--on-conflict", help="For keys that already exist: skip or overwrite."
    ),
    references: str | None = typer.Option(
        None,
        "--references",
        help="For values containing ${: literal stores them exactly as written; template stores "
        "them as templates whose references the service replaces when they are read.",
    ),
    create_path: bool = typer.Option(
        False, "--create-path", help="Create the folder and its parents when they are missing."
    ),
    message: str | None = typer.Option(
        None, "--message", help=f"{MESSAGE_HELP} Default: {IMPORT_MESSAGE}."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would change; change nothing."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Apply without asking."),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Import the secrets of a dotenv, JSON, or YAML file into one folder.

    The file becomes one change set. The command previews it, asks, and then
    applies exactly the previewed changes. Keys that already exist need --on-conflict.
    """
    from .. import output
    from . import changes, importers
    from .context import project_names, require_composition
    from .envpolicy import shown
    from .errors import (
        CONFIRMATION_REQUIRED,
        CONFLICT_POLICY_REQUIRED,
        IMPORT_INVALID,
        REFERENCES_POLICY_REQUIRED,
        USAGE_INVALID,
        usage_error,
    )
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        if format_name is not None and format_name not in importers.FORMATS:
            raise usage_error(
                f"--format must be one of: {', '.join(importers.FORMATS)}.", code=USAGE_INVALID
            )
        if on_conflict is not None and on_conflict not in ON_CONFLICT:
            raise usage_error("--on-conflict must be skip or overwrite.", code=USAGE_INVALID)
        if references is not None and references not in REFERENCES:
            raise usage_error("--references must be literal or template.", code=USAGE_INVALID)
        if source == "-" and format_name is None:
            raise usage_error(
                "Reading standard input needs --format dotenv, json, or yaml.", code=USAGE_INVALID
            )
        changes.check_message(message)
        if not yes and not dry_run and (source == "-" or output.is_json()):
            reason = "with standard input as the file" if source == "-" else "with --json"
            raise SecretsError(
                f"{COMMAND} secrets import cannot ask {reason}. "
                "Pass --yes, or --dry-run to preview.",
                code=CONFIRMATION_REQUIRED,
            )
        parsed = importers.parse(_read_import(source), importers.format_for(source, format_name))
        label = "standard input" if source == "-" else source
        if not parsed.entries:
            raise SecretsError(
                f"{label} holds no secrets.", code=IMPORT_INVALID, details={"reason": "empty"}
            )
        templated = [entry.key for entry in parsed.entries if "${" in entry.value]
        if templated and references is None:
            count = len(templated)
            values = "value contains" if count == 1 else "values contain"
            raise SecretsError(
                f"{count} {values} ${{ ({shown(templated, changes.LISTED)}); pass --references "
                "literal or --references template.",
                code=REFERENCES_POLICY_REQUIRED,
                details={"keys": templated},
            )
        for warning in parsed.warnings:
            output.warn(warning)
        for line in parsed.notes:
            output.note(line)
        selection, api = _write_target(
            context,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )
        if references == REFERENCES_TEMPLATE:
            require_composition(project_names(context, api, selection))
        folder = selection.paths[0]
        items = [
            _import_item(entry, folder, create_path=create_path, references=references)
            for entry in parsed.entries
        ]
        as_templates = templated if references == REFERENCES_TEMPLATE else []
        sent = [items]
        context.keys_by_ordinal = lambda ordinals: [
            str(sent[0][ordinal]["key"]) for ordinal in ordinals if 0 <= ordinal < len(sent[0])
        ]
        text = message if message is not None else IMPORT_MESSAGE
        _check_import_size(selection, items, text)
        preview = changes.send(api, selection, items, dry_run=True, action="import", message=text)
        problems = preview.with_result(*changes.PROBLEM_RESULTS)
        existing = preview.with_result(*changes.EXISTING_RESULTS)
        title = (
            f"Import {len(items)} {'secret' if len(items) == 1 else 'secrets'} from {label} "
            f"into {changes.where(selection)}:"
        )
        if dry_run:
            if output.is_json():
                write_json(changes.result_json(preview, selection))
            else:
                _import_preview(
                    preview, title=title, on_conflict=on_conflict, templates=as_templates
                )
        if problems:
            raise changes.problems_error(problems, context=context)
        if existing and on_conflict is None:
            existing_keys = [_existing_name(item) for item in existing]
            raise SecretsError(
                f"These keys already exist: {shown(existing_keys, changes.LISTED)}. Pass "
                "--on-conflict skip to keep the stored secrets, or --on-conflict overwrite to "
                "replace them.",
                code=CONFLICT_POLICY_REQUIRED,
                details={"keys": [str(item.get("key")) for item in existing]},
            )
        if dry_run:
            return
        apply_items = _import_apply_items(items, preview, on_conflict=on_conflict)
        if not apply_items:
            if output.is_json():
                write_json(changes.result_json(preview, selection, items=[]) | {"dry_run": False})
            else:
                output.info("Nothing to import: every key in the file already exists.")
            return
        if not output.is_json():
            _import_preview(preview, title=title, on_conflict=on_conflict, templates=as_templates)
        confirm("Apply these changes?", yes=yes)
        sent[0] = apply_items
        result = changes.send(
            api,
            selection,
            apply_items,
            dry_run=False,
            action="import",
            message=text,
            expected_revision=preview.revision,
        )
        _report_import(result, selection)


def _check_import_size(selection: Selection, items: list[dict], message: str) -> None:
    from ..client import MAX_REQUEST_BODY_BYTES, encode_json_body
    from . import changes
    from .errors import REQUEST_TOO_LARGE

    body = changes.change_set_body(
        selection,
        items,
        dry_run=False,
        action="import",
        message=message,
        expected_revision=0,
    )
    size = len(encode_json_body(body))
    if size > MAX_REQUEST_BODY_BYTES:
        raise SecretsError(
            f"The import is {size:,} bytes once encoded, above the 1 MiB request limit. Split "
            "the file into several imports.",
            code=REQUEST_TOO_LARGE,
            details={"size": size, "limit_bytes": MAX_REQUEST_BODY_BYTES},
        )


def _import_apply_items(
    items: list[dict], preview: changes_mod.ChangeResult, *, on_conflict: str | None
) -> list[dict]:
    """The previewed items: existing keys dropped (skip), or kept under their stored name."""
    from . import changes

    results: dict[int, dict] = {}
    for position, item in enumerate(preview.items):
        ordinal = item.get("ordinal")
        results[ordinal if isinstance(ordinal, int) else position] = item
    kept: list[dict] = []
    for ordinal, item in enumerate(items):
        result = changes.status(results.get(ordinal, {}))
        if result in changes.EXISTING_RESULTS and on_conflict == "skip":
            continue
        if result == changes.CASE_CONFLICT:
            item = {**item, "allow_case_mismatch": True}
        kept.append(item)
    return kept


def _report_import(result: changes_mod.ChangeResult, selection: Selection) -> None:
    from .. import output
    from . import changes
    from .writers import write_json

    if output.is_json():
        write_json(changes.result_json(result, selection))
        return
    counts = {
        outcome: len(result.with_result(outcome))
        for outcome in (changes.CREATED, changes.UPDATED, changes.UNCHANGED)
    }
    summary = ", ".join(f"{count} {word}" for word, count in counts.items() if count)
    if result.ref is None:
        output.success(f"Nothing changed in {changes.where(selection, result)}: {summary}.")
        return
    output.success(
        f"Imported into {changes.where(selection, result)} with change set {result.ref}: {summary}."
    )


# ── status ────────────────────────────────────────────────────────────────────

_CREDENTIAL_SOURCES = {
    "token": "RVS_TOKEN",
    "oidc": "a CI workload session (RVS_WORKLOAD)",
    "session": "the signed-in session",
}
_TRUST_LABELS = {
    "store": "trusted on this computer",
    "environment_variable": "used without a trust check (RVS_SECRETS_TRUST_LINK=1)",
    "untrusted": f"not trusted; check it, then run {COMMAND} secrets init --trust",
}


def _selected_entry(context: ErrorContext, selection: Selection, resolved: dict) -> dict:
    """The selected environment in a resolve answer; a link never selects a protected one."""
    from .selection import LINK

    if selection.environment_source == LINK and selection.link is not None:
        return linked_entry(context, selection.link, resolved)
    entry = find_environment(resolved, selection.environment)
    if entry is None:
        raise missing_environment(selection.environment, resolved)
    return entry


def _link_trust(link: Link) -> tuple[str, TrustEntry | None]:
    """How a link would be used now, without asking: from the store, the variable, or not."""
    import os

    from . import trust

    entry = trust.lookup(link)
    if entry is not None:
        return trust.STORE, entry
    if os.environ.get(trust.TRUST_LINK_ENV) == "1":
        return trust.ENVIRONMENT_VARIABLE, None
    return trust.UNTRUSTED, None


def _duration(seconds: int) -> str:
    """``15 min``, ``1 h``, or ``1 h 30 min``."""
    hours, minutes = seconds // 3600, seconds % 3600 // 60
    parts = [f"{hours} h"] if hours else []
    if minutes or not hours:
        parts.append(f"{minutes} min")
    return " ".join(parts)


def _command_line_label(environment: dict) -> str:
    """How a protected environment treats a signed-in device; empty when it is not protected."""
    if not environment.get("protected"):
        return ""
    access = environment.get("cli_access")
    if access == "ask":
        window = environment.get("confirmation_window_seconds")
        if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
            return "asks in the browser"
        return f"asks in the browser ({_duration(window)})"
    if access == "allow":
        return "never asks"
    if access == "block":
        return "blocked"
    return access if isinstance(access, str) else "-"


def _access_label(access: dict) -> str:
    granted = [
        label
        for name, label in (
            ("metadata_read", "metadata"),
            ("value_read", "read values"),
            ("value_write", "write values"),
        )
        if access.get(name) is True
    ]
    text = ", ".join(granted) or "none"
    if access.get("blocked_for_session") is True:
        text += "; no values from a signed-in session"
    if access.get("credential_expiry_ok") is False:
        text += "; no values: the token expires too late"
    return text


@app.command("status")
def status(
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Show the credential, the rvs.toml link, and what commands here select. No values.

    Exits 0 when the credential works, else 1. A link that is not trusted is
    reported and never trusted here.
    """
    from .. import output
    from . import link as link_mod
    from .api import current_credential
    from .errors import SELECTION_REQUIRED, linked_environment_protected, usage_error
    from .selection import (
        DEFAULT,
        FLAG,
        LINK,
        ROOT_PATH,
        normalize_path,
        validate_environment,
        validate_project,
    )
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        chosen_path = normalize_path(path) if path is not None else None
        if project is not None:
            validate_project(project)
            if environment is None:
                raise usage_error("--project needs --env.", code=SELECTION_REQUIRED)
        if environment is not None:
            validate_environment(environment)
        credential = current_credential(profile)
        context.credential_source = credential.source
        # --project selects without a link, so an rvs.toml up the tree is not read.
        link = link_mod.discover() if project is None else None
        link_trust, trust_entry = _link_trust(link) if link is not None else (None, None)

        selector: str | None = None
        project_from = environment_from = path_from = None
        selected_environment = environment
        if project is not None:
            selector, project_from, environment_from = project, FLAG, FLAG
            path_from = FLAG if chosen_path else DEFAULT
            chosen_path = chosen_path or ROOT_PATH
        elif link is not None:
            selector, project_from = link.project, LINK
            environment_from = FLAG if environment is not None else LINK
            selected_environment = environment or link.environment
            path_from = FLAG if chosen_path else LINK
            chosen_path = chosen_path or link.path

        # Connecting checks the credential: a missing session or a failed CI
        # exchange stops here with exit status 1, and a refused one at the
        # first request.
        api = connect(
            context,
            credential,
            account=account,
            account_ref=account_ref,
            trust_entry=trust_entry if project_from == LINK else None,
        )
        result: dict = {
            "credential": {
                "kind": credential.kind,
                "source": credential.source,
                "profile": credential.profile,
            },
            "link": None if link is None else {"file": str(link.file), "trust": link_trust},
            "project": None,
            "environment": None,
            "path": None,
            "access": None,
        }
        protected_link = False
        if selector is None:
            # Nothing to resolve: one page of one project proves the credential
            # works for secrets management, so a revoked token exits 1.
            api.projects_page(limit=1)
        elif selected_environment is not None:
            context.project = selector
            resolved = api.resolve(selector)
            learn(context, resolved)
            entry = find_environment(resolved, selected_environment)
            if entry is None:
                raise missing_environment(selected_environment, resolved)
            chosen = environment_of(entry)
            protected_link = environment_from == LINK and chosen.get("protected") is True
            caller = obj(resolved.get("caller"))
            if result["credential"]["kind"] is None:
                result["credential"]["kind"] = caller.get("credential_kind")
            found = obj(resolved.get("project"))
            namespace = obj(found.get("namespace"))
            owner = obj(found.get("account"))
            access = obj(entry.get("access"))
            result["project"] = {
                "ref": found.get("ref"),
                "name": found.get("name"),
                "namespace": {"ref": namespace.get("ref"), "name": namespace.get("name")},
                "account": {
                    "ref": owner.get("ref"),
                    "handle": account_handle(owner),
                    "type": account_type(owner),
                },
                "from": project_from,
            }
            result["environment"] = {
                "ref": chosen.get("ref"),
                "slug": chosen.get("slug"),
                "tier": chosen.get("tier"),
                "protected": chosen.get("protected"),
                "cli_access": chosen.get("cli_access"),
                "confirmation_window_seconds": chosen.get("confirmation_window_seconds"),
                "from": environment_from,
            }
            result["path"] = {"value": chosen_path, "from": path_from}
            result["access"] = {
                name: access.get(name)
                for name in (
                    "metadata_read",
                    "value_read",
                    "value_write",
                    "blocked_for_session",
                    "credential_expiry_ok",
                )
            }
        if output.is_json():
            write_json(result)
            if protected_link:
                output.warn(linked_environment_protected(str(result["environment"]["slug"])))
            return
        shown_credential = result["credential"]
        rows: dict[str, str | None] = {
            "Credential": f"{shown_credential['kind'] or 'unknown kind'} from "
            f"{_CREDENTIAL_SOURCES.get(credential.source, credential.source)}, "
            f"profile {credential.profile}",
            "Link": "none"
            if link is None
            else f"{link.file} ({_TRUST_LABELS.get(str(link_trust), link_trust)})",
        }
        if result["project"] is not None:
            shown_project = result["project"]
            shown_environment = result["environment"]
            owner = shown_project["account"]
            rows["Account"] = f"{owner['handle'] or '?'} ({owner['type'] or '?'})"
            rows["Project"] = (
                f"{shown_project['namespace']['name'] or '?'}/{shown_project['name'] or '?'} "
                f"({shown_project['ref']}), from {project_from}"
            )
            protected = ", protected" if shown_environment["protected"] else ""
            rows["Environment"] = (
                f"{shown_environment['slug']} ({shown_environment['tier']}{protected}, "
                f"{shown_environment['ref']}), from {environment_from}"
            )
            if command_line := _command_line_label(shown_environment):
                rows["Command line"] = command_line
            rows["Path"] = f"{chosen_path}, from {path_from}"
            rows["Access"] = _access_label(result["access"])
        output.kv(rows)
        if protected_link:
            output.warn(linked_environment_protected(str(result["environment"]["slug"])))
        elif selector is None:
            output.info(
                f"No project selected. Pass --project and --env, or run {COMMAND} secrets init."
            )


# ── list and folder list ──────────────────────────────────────────────────────


def _listing(
    api: SecretsApi,
    selection: Selection,
    context: ErrorContext,
    *,
    recursive: bool,
    includes: bool = True,
    folder: str | None = None,
    comments: bool = False,
) -> dict:
    """One listing of *folder*, by default the selected one: metadata only, never a value.

    With *includes* false, the folder's own keys only. With *comments*, each
    key carries the first line of its comment (``comment_first_line``). The
    keys of every page are in ``items``.
    """
    from .api import selection_body

    folder = folder or selection.paths[0]
    context.not_found = (
        f"No folder {folder} in {context.environment}. Check --path, or run "
        f"{COMMAND} secrets folder list --recursive."
    )
    body = {**selection_body(selection), "path": folder, "recursive": recursive}
    if not includes:
        body["includes"] = False
    if comments:
        body["comments"] = "first_line"
    answer = api.listing(body)
    folders, secrets = answer.get("folders"), answer.get("items")
    listed_includes = answer.get("includes", [])
    if not isinstance(folders, list) or not isinstance(secrets, list):
        raise invalid_response()
    if not isinstance(listed_includes, list):
        raise invalid_response()
    if not all(isinstance(item, dict) for item in (*folders, *secrets, *listed_includes)):
        raise invalid_response()
    return answer


def _includes_json(answer: dict, context: ErrorContext, names: ProjectNames) -> list[dict]:
    """A listing's includes in order, each with its source and markers; never a value."""
    shown: list[dict] = []
    for include in answer.get("includes") or []:
        source = _source_json(include.get("source"), context)
        ref = obj(include.get("source")).get("environment_ref")
        protected = names.environment(ref).get("protected") if isinstance(ref, str) else None
        shown.append(
            {
                "path": include.get("path"),
                "position": include.get("position"),
                "source": source,
                "protected": protected if isinstance(protected, bool) else None,
                "crosses_protection": include.get("crosses_protection") is True,
                "keys_hidden": include.get("keys_hidden") is True,
            }
        )
    return sorted(shown, key=lambda item: (str(item["path"] or "").lower(), item["position"] or 0))


def _sorted_by_path(items: list[dict], name: str) -> list[dict]:
    def order(item: dict) -> tuple[str, str, str]:
        text = str(item.get(name) or "")
        return (str(item.get("path") or "").lower(), text.lower(), text)

    return sorted(items, key=order)


def _run_refused(key: str) -> bool:
    from .envpolicy import is_reserved, refused_entry

    return is_reserved(key) or refused_entry(key) is not None


def _listing_json(
    selection: Selection,
    answer: dict,
    *,
    recursive: bool,
    context: ErrorContext,
    names: ProjectNames,
) -> dict:
    environment = obj(answer.get("environment"))
    return {
        "project": selection.project,
        "environment": {
            "ref": environment.get("ref"),
            "slug": environment.get("slug"),
        },
        "path": answer.get("path") or selection.paths[0],
        "recursive": recursive,
        "revision": answer.get("revision"),
        "folders": [
            {"ref": folder.get("ref"), "path": folder.get("path")}
            for folder in _sorted_by_path(answer["folders"], "path")
        ],
        "secrets": [
            {
                "key": secret.get("key"),
                "path": secret.get("path"),
                "kind": secret.get("kind"),
                "version": secret.get("version"),
                "has_comment": secret.get("has_comment"),
                "origin": secret.get("origin") or "own",
                "source": _source_json(secret.get("source"), context)
                if secret.get("origin") == "include"
                else None,
                "overrides": secret.get("overrides") is True,
                "references_cross_protection": secret.get("references_cross_protection") is True,
                "run_refused": _run_refused(str(secret.get("key") or "")),
                "updated_at": secret.get("updated_at"),
            }
            for secret in _sorted_by_path(answer["items"], "key")
        ],
        "includes": _includes_json(answer, context, names),
    }


BLOCKED_NOTE = (
    "Reading a secret marked 'blocked' fails while a reference or an include connects a "
    "protected and an unprotected environment: change the template, or remove the include."
)


def _same_source(left: dict | None, right: dict | None) -> bool:
    if left is None or right is None:
        return False
    return (
        obj(left.get("environment")).get("ref") == obj(right.get("environment")).get("ref")
        and str(left.get("path") or "").lower() == str(right.get("path") or "").lower()
    )


def _blocked(secret: dict, includes: list[dict]) -> str | None:
    """Why reading a listed secret fails across the protected boundary, if it does.

    The include that delivers it first, as a read refuses that before references.
    """
    if secret["origin"] == "include" and any(
        include["crosses_protection"]
        and str(include["path"] or "").lower() == str(secret["path"] or "").lower()
        and _same_source(include["source"], secret["source"])
        for include in includes
    ):
        return "blocked: its include crosses the protected boundary"
    if secret["references_cross_protection"]:
        return "blocked: a reference crosses the protected boundary"
    return None


def _secret_notes(secret: dict, includes: list[dict]) -> str:
    """The NOTE of a listed secret: where an include delivers it from, or what it hides."""
    notes: list[str] = []
    if secret["origin"] == "include":
        notes.append(f"included from {_include_label(secret['source'])}")
    elif secret["overrides"]:
        # The listing says that an own key hides an included one, not which include.
        visible = [
            include
            for include in includes
            if include["path"] == secret["path"] and not include["keys_hidden"]
        ]
        if len(visible) == 1:
            notes.append(f"overrides {_include_label(visible[0]['source'])}")
        else:
            notes.append("overrides an include")
    if (blocked := _blocked(secret, includes)) is not None:
        notes.append(blocked)
    if secret["run_refused"]:
        notes.append("refused by run")
    return "; ".join(notes)


def _listing_title(selection: Selection, answer: dict) -> str:
    from . import changes

    slug = obj(answer.get("environment")).get("slug")
    environment = slug if isinstance(slug, str) and slug else changes.environment_label(selection)
    return f"{changes.project_label(selection)} / {environment} : {selection.paths[0]}"


def _open_listing(
    context: ErrorContext,
    *,
    profile: str | None,
    project: str | None,
    environment: str | None,
    path: str | None,
    account: str | None,
    account_ref: str | None,
) -> tuple[Selection, SecretsApi]:
    selection, api, _credential = open_selection(
        context,
        profile=profile,
        project=project,
        environment=environment,
        paths=() if path is None else (path,),
        account=account,
        account_ref=account_ref,
    )
    context.environment = selection.environment_label
    return selection, api


@app.command("list")
def list_secrets(
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=PATH_HELP),
    recursive: bool = typer.Option(False, "--recursive", help=RECURSIVE_HELP),
    no_includes: bool = typer.Option(False, "--no-includes", help=NO_INCLUDES_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """List the folders and secrets of a folder. Values are not read.

    Keys that included folders deliver are listed too, marked with their
    source; --no-includes lists the folder's own keys only.
    """
    from .. import output
    from .context import project_names
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        selection, api = _open_listing(
            context,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )
        names = project_names(context, api, selection)
        answer = _listing(api, selection, context, recursive=recursive, includes=not no_includes)
        shown = _listing_json(selection, answer, recursive=recursive, context=context, names=names)
        if output.is_json():
            write_json(shown)
            return
        title = _listing_title(selection, answer)
        if not shown["folders"] and not shown["secrets"]:
            output.info(f"No folders or secrets in {title}.")
            return
        folder_names = {
            str(folder.get("path")): str(folder.get("name") or "")
            for folder in answer["folders"]
            if isinstance(folder.get("path"), str)
        }
        kinds = any(secret["kind"] == "template" for secret in shown["secrets"])
        rows: list[list[str]] = []
        for folder in shown["folders"]:
            folder_path = str(folder["path"] or "")
            name = folder_names.get(folder_path) or folder_path.rsplit("/", 1)[-1]
            rows.append(
                [
                    f"{name}/",
                    *([folder_path] if recursive else []),
                    *([""] if kinds else []),
                    "",
                    "",
                    "",
                    "",
                ]
            )
        for secret in shown["secrets"]:
            rows.append(
                [
                    str(secret["key"]),
                    *([str(secret["path"] or "/")] if recursive else []),
                    *([str(secret["kind"] or "literal")] if kinds else []),
                    str(secret["version"] if secret["version"] is not None else "-"),
                    output.utc_time(secret["updated_at"]) or "-",
                    "yes" if secret["has_comment"] else "",
                    _secret_notes(secret, shown["includes"]),
                ]
            )
        columns = [
            "KEY",
            *(["PATH"] if recursive else []),
            *(["KIND"] if kinds else []),
            "VERSION",
            "UPDATED",
            "COMMENT",
        ]
        output.table([*columns, "NOTE"], rows, title=title)
        if any(_blocked(secret, shown["includes"]) for secret in shown["secrets"]):
            output.note(BLOCKED_NOTE)
        if any(secret["run_refused"] for secret in shown["secrets"]):
            output.note(
                f"{COMMAND} secrets run stops when the selection holds a secret marked "
                "'refused by run', unless --allow-env NAME admits it; RVS_* names are never "
                "admitted."
            )


# ── example-env ───────────────────────────────────────────────────────────────


def _comment_line(text: object) -> str | None:
    """A listed comment's first line as one dotenv comment; control characters become spaces."""
    import re

    if not isinstance(text, str):
        return None
    cleaned = re.sub("[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", text).strip()
    return f"# {cleaned}" if cleaned else None


def _example_keys(answers: Sequence[dict], *, comments: bool) -> dict[str, str | None]:
    """Each listed key once, with its comment; a later folder's key replaces an earlier one.

    Keys are compared ignoring case, as a bundle read compares them, so
    ``DB_HOST`` in one folder and ``db_host`` in a later one give ``db_host=``.
    """
    from .api import SECRET_KEY_RE

    keys: dict[str, tuple[str, str | None]] = {}
    for answer in answers:
        for secret in answer["items"]:
            key = secret.get("key")
            if not isinstance(key, str) or SECRET_KEY_RE.fullmatch(key) is None:
                raise invalid_response()
            if secret.get("state") == "deleted":
                continue
            comment = _comment_line(secret.get("comment_first_line")) if comments else None
            keys[key.lower()] = (key, comment)
    return dict(keys.values())


def _hidden_includes(answers: Sequence[dict]) -> int:
    """The includes that hide their keys, each counted once across the listings.

    A recursive listing of a folder lists the includes of its subfolders too,
    so ``--path /a --path /a/b --recursive`` shows /a/b's includes twice.
    """
    hidden: set[tuple[object, ...]] = set()
    for answer in answers:
        for item in answer.get("includes") or []:
            if item.get("keys_hidden"):
                source = obj(item.get("source"))
                hidden.add((item.get("path"), source.get("environment_ref"), source.get("path")))
    return len(hidden)


def _example_bytes(keys: dict[str, str | None]) -> bytes:
    from .envpolicy import sort_keys

    lines: list[str] = []
    for key in sort_keys(keys):
        if (comment := keys[key]) is not None:
            lines.append(comment)
        lines.append(f"{key}=")
    return "".join(f"{line}\n" for line in lines).encode("utf-8")


@app.command("example-env")
def example_env(
    output_file: Path | None = typer.Option(
        None, "--output", "-o", help="Write this file, such as .env.example, instead of stdout."
    ),
    no_comments: bool = typer.Option(
        False, "--no-comments", help="Leave out the first line of each secret's comment."
    ),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    paths: list[str] | None = typer.Option(None, "--path", help=PATHS_HELP),
    recursive: bool = typer.Option(False, "--recursive", help=RECURSIVE_HELP),
    no_includes: bool = typer.Option(False, "--no-includes", help=NO_INCLUDES_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Replace an existing file without asking."),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Write the keys of an environment as a dotenv file with empty values.

    Values are not read: the keys come from the same listing as `secrets list`,
    so this needs only metadata access and is not audited as a read.
    Each key is written as KEY= with the first line of its comment above it,
    for a file such as .env.example to commit.
    """
    import os

    from .. import output
    from .envpolicy import sort_keys
    from .errors import USAGE_INVALID, usage_error

    context = ErrorContext()
    with reported(context):
        if output.is_json() and output_file is None:
            raise usage_error(
                f"With --json, {COMMAND} secrets example-env needs -o FILE: the JSON result "
                "describes the file.",
                code=USAGE_INVALID,
            )
        _check_paths(paths)
        if output_file is not None:
            _check_output_file(output_file)
            if os.path.lexists(output_file):
                confirm(f"Replace {output_file}?", yes=yes)
        selection, api, _credential = open_selection(
            context,
            profile=profile,
            project=project,
            environment=environment,
            paths=paths or (),
            account=account,
            account_ref=account_ref,
        )
        context.environment = selection.environment_label
        answers = [
            _listing(
                api,
                selection,
                context,
                recursive=recursive,
                includes=not no_includes,
                folder=folder,
                comments=not no_comments,
            )
            for folder in dict.fromkeys(selection.paths)
        ]
        keys = _example_keys(answers, comments=not no_comments)
        hidden = _hidden_includes(answers)
        warnings: list[str] = []
        if hidden:
            noun = "include hides its keys" if hidden == 1 else "includes hide their keys"
            warnings.append(
                f"{hidden} {noun} from you, so the file lacks them: "
                f"{COMMAND} secrets include list names the sources."
            )
        _write_example(output_file, _example_bytes(keys), sort_keys(keys), warnings)


def _write_example(
    output_file: Path | None, data: bytes, keys: list[str], warnings: list[str]
) -> None:
    from .. import output
    from ..subprocesses import terminate_after_cleanup
    from .writers import write_file, write_json, write_stdout

    if output_file is None:
        write_stdout(data)
        for warning in warnings:
            output.warn(warning)
        return
    target = output_file.absolute()
    # It holds no value, so it gets the usual mode of a file to commit.
    with terminate_after_cleanup():
        try:
            write_file(target, data, mode=0o644)
        except OSError as exc:
            raise _not_written(str(output_file), exc) from None
    if output.is_json():
        write_json({"output": str(target), "count": len(keys), "keys": keys, "warnings": warnings})
        return
    for warning in warnings:
        output.warn(warning)
    noun = "key" if len(keys) == 1 else "keys"
    output.success(f"Wrote {len(keys)} {noun} without values to {output_file}.")


folder_app = typer.Typer(
    name="folder", help="List, create, rename, and delete folders.", no_args_is_help=True
)
app.add_typer(folder_app, name="folder")


@folder_app.command("list")
def folder_list(
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=PATH_HELP),
    recursive: bool = typer.Option(False, "--recursive", help=RECURSIVE_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """List the folders below a folder."""
    from .. import output
    from .context import project_names
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        selection, api = _open_listing(
            context,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )
        answer = _listing(api, selection, context, recursive=recursive)
        shown = _listing_json(
            selection,
            answer,
            recursive=recursive,
            context=context,
            names=project_names(context, api, selection),
        )
        if output.is_json():
            write_json(shown)
            return
        title = _listing_title(selection, answer)
        if not shown["folders"]:
            output.info(f"No folders in {title}.")
            return
        output.table(
            ["PATH", "REF"],
            [
                [str(folder["path"] or "-"), str(folder["ref"] or "-")]
                for folder in shown["folders"]
            ],
            title=title,
        )


def _folder_target(
    context: ErrorContext,
    folder: str,
    *,
    profile: str | None,
    project: str | None,
    environment: str | None,
    account: str | None,
    account_ref: str | None,
) -> tuple[Selection, SecretsApi]:
    """Select the environment a folder change applies to; *folder* is a full path."""
    from .selection import normalize_path

    normalized = normalize_path(folder, option="PATH")
    selection, api = _write_target(
        context,
        profile=profile,
        project=project,
        environment=environment,
        path=normalized,
        account=account,
        account_ref=account_ref,
    )
    return selection, api


@folder_app.command("create")
def folder_create(
    folder: str = typer.Argument(..., metavar="PATH", help="Folder to create, such as /api/v2."),
    create_path: bool = typer.Option(
        False, "--create-path", help="Create the missing parent folders too."
    ),
    message: str | None = typer.Option(None, "--message", help=MESSAGE_HELP),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Create a folder in an environment."""
    from .. import output
    from . import changes
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        changes.check_message(message)
        selection, api = _folder_target(
            context,
            folder,
            profile=profile,
            project=project,
            environment=environment,
            account=account,
            account_ref=account_ref,
        )
        item: dict[str, object] = {"op": "folder.create", "path": selection.paths[0]}
        if create_path:
            item["create_path"] = True
        result = changes.send(
            api, selection, [item], dry_run=False, action="folder.create", message=message
        )
        if output.is_json():
            write_json(changes.result_json(result, selection))
            return
        reference = f" (change set {result.ref})" if result.ref else ""
        project_part = changes.project_label(selection)
        where = f"{project_part} / {changes.environment_label(selection, result)}"
        output.success(f"Created folder {selection.paths[0]} in {where}{reference}.")


@folder_app.command("rename")
def folder_rename(
    folder: str = typer.Argument(..., metavar="PATH", help="Folder to rename, such as /api/v1."),
    name: str = typer.Argument(..., metavar="NAME", help="Its new name, such as v2."),
    message: str | None = typer.Option(None, "--message", help=MESSAGE_HELP),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Rename a folder in its parent; its folders and secrets move with it.

    The service refuses a rename that a template or an include depends on.
    Links and commands that name the old path need the new one.
    """
    from .. import output
    from . import changes
    from .errors import PATH_INVALID, usage_error
    from .selection import FOLDER_SEGMENT_RE, ROOT_PATH
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        changes.check_message(message)
        if FOLDER_SEGMENT_RE.fullmatch(name) is None:
            raise usage_error(
                "NAME must be one folder name: 1-64 letters, digits, '_' or '-'.",
                code=PATH_INVALID,
            )
        selection, api = _folder_target(
            context,
            folder,
            profile=profile,
            project=project,
            environment=environment,
            account=account,
            account_ref=account_ref,
        )
        target = selection.paths[0]
        if target == ROOT_PATH:
            raise usage_error("The root folder / cannot be renamed.", code=PATH_INVALID)
        context.subject = f"Folder {target}"
        renamed = f"{target.rsplit('/', 1)[0]}/{name}"
        item: dict[str, object] = {"op": "folder.rename", "path": target, "new_name": name}
        result = changes.send(
            api, selection, [item], dry_run=False, action="folder.rename", message=message
        )
        if output.is_json():
            write_json({**changes.result_json(result, selection), "new_path": renamed})
            return
        reference = f" (change set {result.ref})" if result.ref else ""
        where = (
            f"{changes.project_label(selection)} / {changes.environment_label(selection, result)}"
        )
        output.success(f"Renamed folder {target} to {renamed} in {where}{reference}.")


def _count(number: object, noun: str) -> str:
    count = number if isinstance(number, int) and not isinstance(number, bool) else 0
    return f"{count} {noun}{'' if count == 1 else 's'}"


@folder_app.command("delete")
def folder_delete(
    folder: str = typer.Argument(..., metavar="PATH", help="Folder to delete, such as /api."),
    recursive: bool = typer.Option(
        False, "--recursive", help="Delete its folders and secrets too, in one change set."
    ),
    message: str | None = typer.Option(None, "--message", help=MESSAGE_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Delete without asking."),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Delete a folder. A folder that is not empty needs --recursive.

    The command previews the deletion first; with --recursive it says what
    goes with the folder and asks.
    """
    from .. import output
    from . import changes
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        changes.check_message(message)
        selection, api = _folder_target(
            context,
            folder,
            profile=profile,
            project=project,
            environment=environment,
            account=account,
            account_ref=account_ref,
        )
        target = selection.paths[0]
        context.subject = f"Folder {target}"
        item: dict[str, object] = {"op": "folder.delete", "path": target}
        if recursive:
            item["recursive"] = True
        preview = changes.send(
            api, selection, [item], dry_run=True, action="folder.delete", message=message
        )
        changes.stop_on_problems(preview, context=context)
        counts = obj((preview.items[0] if preview.items else {}).get("counts"))
        contents = (
            f" with {_count(counts.get('folders'), 'folder')} and "
            f"{_count(counts.get('secrets'), 'secret')}"
        )
        if recursive:
            confirm(f"Delete {target}{contents}?", yes=yes)
        result = changes.send(
            api,
            selection,
            [item],
            dry_run=False,
            action="folder.delete",
            message=message,
            expected_revision=preview.revision,
        )
        if output.is_json():
            write_json(changes.result_json(result, selection))
            return
        reference = f" (change set {result.ref})" if result.ref else ""
        where = (
            f"{changes.project_label(selection)} / {changes.environment_label(selection, result)}"
        )
        output.success(
            f"Deleted folder {target}{contents if recursive else ''} from {where}{reference}."
        )


# ── includes ──────────────────────────────────────────────────────────────────

include_app = typer.Typer(
    name="include",
    help="List and change the folders a folder includes.",
    no_args_is_help=True,
)
app.add_typer(include_app, name="include")

SOURCE_ENV_HELP = (
    "Environment of the included folder: a slug, such as dev, or a reference (se_...)."
)
SOURCE_PATH_HELP = "The included folder, such as /shared. Default: /."
INCLUDE_PATH_HELP = "The folder that includes, such as /api. Default: the linked folder, else /."
INCLUDE_ORDER = "Own keys win; later includes win over earlier ones."


def _include_source(environment: str, path: str | None) -> dict[str, str]:
    """``{"environment", "path"}`` of ``--source-env`` and ``--source-path``, checked."""
    from .errors import SELECTION_INVALID, usage_error
    from .selection import ENVIRONMENT_SLUG_RE, ROOT_PATH, is_environment_ref, normalize_path

    if not is_environment_ref(environment) and ENVIRONMENT_SLUG_RE.fullmatch(environment) is None:
        raise usage_error(
            "--source-env must be an environment slug such as dev, or a reference (se_...).",
            code=SELECTION_INVALID,
        )
    source_path = ROOT_PATH if path is None else normalize_path(path, option="--source-path")
    return {"environment": environment, "path": source_path}


def _include_change(
    context: ErrorContext,
    item: dict,
    *,
    needs_composition: bool,
    message: str | None,
    profile: str | None,
    project: str | None,
    environment: str | None,
    path: str | None,
    account: str | None,
    account_ref: str | None,
) -> None:
    """Apply one include item as its own change set and report it; no question is asked.

    Each include change is a change set, so rvs secrets change revert undoes it.
    """
    from .. import output
    from . import changes
    from .context import project_names, require_composition
    from .selection import is_environment_ref
    from .writers import write_json

    changes.check_message(message)
    source = item["source"]
    selection, api = _write_target(
        context,
        profile=profile,
        project=project,
        environment=environment,
        path=path,
        account=account,
        account_ref=account_ref,
    )
    names = project_names(context, api, selection)
    shown_environment = (
        names.label(source["environment"])
        if is_environment_ref(source["environment"])
        else source["environment"]
    )
    context.include_source = f"{shown_environment}:{source['path']}"
    context.position = item.get("position")
    if needs_composition:
        require_composition(names)
    item = {**item, "path": selection.paths[0]}
    result = changes.send(
        api, selection, [item], dry_run=False, action=str(item["op"]), message=message
    )
    if output.is_json():
        write_json(changes.result_json(result, selection))
        return
    applied = result.items[0] if result.items else {}
    target = f"{changes.environment_label(selection, result)}:{selection.paths[0]}"
    reference = f" (change set {result.ref})" if result.ref else ""
    position = obj(applied.get("include")).get("position")
    at = f" at position {position}" if isinstance(position, int) else ""
    outcome = changes.status(applied)
    if outcome == changes.INCLUDE_ADDED:
        output.success(f"{target} now includes {context.include_source}{at}{reference}.")
    elif outcome == changes.INCLUDE_REMOVED:
        output.success(f"{target} no longer includes {context.include_source}{reference}.")
    elif outcome == changes.INCLUDE_MOVED:
        output.success(f"Moved {context.include_source}{at} in {target}{reference}.")
    else:
        output.info(f"Nothing changed in {target}.")


@include_app.command("list")
def include_list(
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=INCLUDE_PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """List the folders a folder includes, in order. Values are not read.

    A folder delivers its own keys and, for keys it does not have, the keys of
    the folders it includes; a later include wins over an earlier one.
    """
    from .. import output
    from .context import project_names
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        selection, api = _open_listing(
            context,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )
        names = project_names(context, api, selection)
        answer = _listing(api, selection, context, recursive=False)
        folder = str(answer.get("path") or selection.paths[0])
        found = [
            include
            for include in _includes_json(answer, context, names)
            if str(include["path"] or "").lower() == folder.lower()
        ]
        title = _listing_title(selection, answer)
        if output.is_json():
            listing = _listing_json(
                selection, answer, recursive=False, context=context, names=names
            )
            write_json(
                {
                    "project": listing["project"],
                    "environment": listing["environment"],
                    "path": folder,
                    "includes": found,
                }
            )
            return
        if not found:
            output.info(f"{title} includes no folders.")
            return
        rows = []
        for include in found:
            notes = []
            if include["protected"]:
                notes.append("protected")
            if include["crosses_protection"]:
                notes.append("crosses the protected boundary; remove it to read this folder")
            if include["keys_hidden"]:
                notes.append("keys hidden")
            rows.append(
                [
                    str(include["position"] or "-"),
                    _include_label(include["source"]),
                    "; ".join(notes),
                ]
            )
        output.table(["POSITION", "SOURCE", "NOTE"], rows, title=title)
        output.note(INCLUDE_ORDER)


@include_app.command("add")
def include_add(
    source_env: str = typer.Option(..., "--source-env", help=SOURCE_ENV_HELP),
    source_path: str | None = typer.Option(None, "--source-path", help=SOURCE_PATH_HELP),
    position: int | None = typer.Option(
        None, "--position", min=1, help="Position among the includes, from 1. Default: last."
    ),
    message: str | None = typer.Option(None, "--message", help=MESSAGE_HELP),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=INCLUDE_PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Include another folder of the project: its keys are delivered here too.

    The folder's own keys win, and a later include wins over an earlier one.
    It needs write access here and read access to the included environment.
    """
    context = ErrorContext()
    with reported(context):
        item: dict[str, object] = {
            "op": "include.add",
            "source": _include_source(source_env, source_path),
        }
        if position is not None:
            item["position"] = position
        _include_change(
            context,
            item,
            needs_composition=True,
            message=message,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )


@include_app.command("remove")
def include_remove(
    source_env: str = typer.Option(..., "--source-env", help=SOURCE_ENV_HELP),
    source_path: str | None = typer.Option(None, "--source-path", help=SOURCE_PATH_HELP),
    message: str | None = typer.Option(None, "--message", help=MESSAGE_HELP),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=INCLUDE_PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Stop including a folder. Its keys are no longer delivered here."""
    context = ErrorContext()
    with reported(context):
        _include_change(
            context,
            {"op": "include.remove", "source": _include_source(source_env, source_path)},
            needs_composition=False,
            message=message,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )


@include_app.command("move")
def include_move(
    source_env: str = typer.Option(..., "--source-env", help=SOURCE_ENV_HELP),
    source_path: str | None = typer.Option(None, "--source-path", help=SOURCE_PATH_HELP),
    to: int = typer.Option(..., "--to", min=1, help="New position among the includes, from 1."),
    message: str | None = typer.Option(None, "--message", help=MESSAGE_HELP),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    environment: str | None = typer.Option(None, "--env", "-e", help=ENV_HELP),
    path: str | None = typer.Option(None, "--path", help=INCLUDE_PATH_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Move an include to another position; a later include wins over an earlier one."""
    context = ErrorContext()
    with reported(context):
        _include_change(
            context,
            {
                "op": "include.move",
                "source": _include_source(source_env, source_path),
                "position": to,
            },
            needs_composition=True,
            message=message,
            profile=profile,
            project=project,
            environment=environment,
            path=path,
            account=account,
            account_ref=account_ref,
        )


# ── projects and environments ─────────────────────────────────────────────────

AMBIGUOUS_CREATE = f"The request may have succeeded; check with {COMMAND} secrets project list."
TIERS = ("development", "staging", "production")

project_app = typer.Typer(
    name="project", help="List, show, and create projects.", no_args_is_help=True
)
app.add_typer(project_app, name="project")
environment_app = typer.Typer(
    name="environment", help="List and create environments.", no_args_is_help=True
)
app.add_typer(environment_app, name="environment")


def _project_target(
    context: ErrorContext,
    *,
    profile: str | None,
    project: str | None,
    account: str | None,
    account_ref: str | None,
) -> tuple[SecretsApi, str]:
    """The project a project-level command works on: --project, else a trusted link."""
    from . import link as link_mod
    from .errors import SELECTION_REQUIRED, usage_error
    from .selection import validate_project

    if project is not None:
        validate_project(project)
        api = _connect_account(context, profile, account, account_ref)
        context.project = project
        return api, project
    if link_mod.discover() is None:
        raise usage_error(
            f"No project selected. Pass --project, or run {COMMAND} secrets init.",
            code=SELECTION_REQUIRED,
        )
    selection, api, _credential = open_selection(
        context,
        profile=profile,
        project=None,
        environment=None,
        account=account,
        account_ref=account_ref,
    )
    return api, selection.project


def _project_row(item: dict) -> dict:
    found = obj(item.get("project"))
    namespace = obj(found.get("namespace"))
    environments = item.get("environments")
    return {
        "ref": found.get("ref"),
        "name": found.get("name"),
        "namespace": {"ref": namespace.get("ref"), "name": namespace.get("name")},
        "description": found.get("description"),
        "environment_count": len(environments) if isinstance(environments, list) else None,
    }


@project_app.command("list")
def project_list(
    namespace: str | None = typer.Option(
        None, "--namespace", help="Only this namespace: a name, or a reference (in_...)."
    ),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """List the projects this account can see."""
    from .. import config as cfg_mod
    from .. import output
    from .errors import SELECTION_INVALID, usage_error
    from .selection import NAMESPACE_NAME_RE
    from .writers import write_json

    context = ErrorContext()
    with reported(context):
        namespace_ref = None
        if namespace is not None:
            if cfg_mod.is_internal_namespace_ref(namespace):
                namespace_ref = namespace
            elif NAMESPACE_NAME_RE.fullmatch(namespace) is None:
                raise usage_error(
                    "--namespace must be a namespace name or a reference (in_...).",
                    code=SELECTION_INVALID,
                )
        api = _connect_account(context, profile, account, account_ref)
        items = api.projects(namespace_ref=namespace_ref)
        rows = [_project_row(item) for item in items]
        if namespace is not None and namespace_ref is None:
            wanted = namespace.casefold()
            rows = [
                row
                for row in rows
                if isinstance(row["namespace"]["name"], str)
                and row["namespace"]["name"].casefold() == wanted
            ]
        rows.sort(
            key=lambda row: (
                str(row["namespace"]["name"] or "").lower(),
                str(row["name"] or "").lower(),
            )
        )
        if output.is_json():
            write_json({"items": rows})
            return
        if not rows:
            if namespace is not None:
                output.info(f"No projects in namespace {namespace}.")
            else:
                output.info(f"No projects are visible to {context.account or 'this account'}.")
            return
        output.table(
            ["PROJECT", "REF", "ENVIRONMENTS", "DESCRIPTION"],
            [
                [
                    f"{row['namespace']['name'] or '?'}/{row['name'] or '?'}",
                    str(row["ref"] or "-"),
                    str(row["environment_count"] if row["environment_count"] is not None else "-"),
                    str(row["description"] or ""),
                ]
                for row in rows
            ],
        )


ENVIRONMENT_COLUMNS = [
    "ENVIRONMENT",
    "NAME",
    "TIER",
    "PROTECTED",
    "COMMAND LINE",
    "YOUR ACCESS",
    "REF",
]


def _environment_rows(resolved: dict) -> list[list[str]]:
    listed = resolved.get("environments")
    rows: list[list[str]] = []
    for entry in listed if isinstance(listed, list) else []:
        if not isinstance(entry, dict):
            continue
        found = environment_of(entry)
        access = obj(entry.get("access"))
        rows.append(
            [
                str(found.get("slug") or "-"),
                str(found.get("name") or ""),
                str(found.get("tier") or "-"),
                "yes" if found.get("protected") else "",
                _command_line_label(found),
                _access_label(access),
                str(found.get("ref") or "-"),
            ]
        )
    return rows


def _resolve_project(
    *,
    profile: str | None,
    project: str | None,
    account: str | None,
    account_ref: str | None,
) -> tuple[ErrorContext, dict]:
    context = ErrorContext()
    with reported(context):
        api, selector = _project_target(
            context, profile=profile, project=project, account=account, account_ref=account_ref
        )
        resolved = api.resolve(selector)
        learn(context, resolved)
        if not isinstance(obj(resolved.get("project")).get("ref"), str):
            raise invalid_response()
    return context, resolved


@project_app.command("show")
def project_show(
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Show a project, its environments, and your access to each."""
    from .. import output
    from .writers import write_json

    _context, resolved = _resolve_project(
        profile=profile, project=project, account=account, account_ref=account_ref
    )
    if output.is_json():
        write_json(resolved)
        return
    found = obj(resolved.get("project"))
    owner = obj(found.get("account"))
    description = found.get("description")
    web_url = found.get("web_url")
    output.kv(
        {
            "Project": f"{project_label(resolved)} ({found.get('ref')})",
            "Account": f"{account_handle(owner) or '?'} ({account_type(owner) or '?'})",
            "Description": description if isinstance(description, str) and description else None,
            "Web": web_url if isinstance(web_url, str) and web_url else None,
        }
    )
    rows = _environment_rows(resolved)
    if rows:
        output.table(ENVIRONMENT_COLUMNS, rows, optional=("NAME", "TIER"))


@environment_app.command("list")
def environment_list(
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """List a project's environments and your access to each."""
    from .. import output
    from .writers import write_json

    _context, resolved = _resolve_project(
        profile=profile, project=project, account=account, account_ref=account_ref
    )
    if output.is_json():
        write_json(resolved)
        return
    rows = _environment_rows(resolved)
    if not rows:
        output.info(f"{project_label(resolved)} has no environments.")
        return
    output.table(
        ENVIRONMENT_COLUMNS,
        rows,
        title=project_label(resolved),
        optional=("NAME", "TIER"),
    )


def _create(send: Callable[[], dict]) -> dict:
    """Send a create; after an ambiguous transport failure, say it may have succeeded."""
    import httpx2 as httpx

    from .errors import NETWORK_ERROR

    try:
        return send()
    except httpx.TransportError as exc:
        raise SecretsError(
            f"Could not reach the Ravenstash API ({type(exc).__name__}). {AMBIGUOUS_CREATE}",
            code=NETWORK_ERROR,
        ) from None


def _access_summary(resolved: dict) -> str | None:
    """Name the protected environments the creator cannot use yet."""
    listed = resolved.get("environments")
    entries = (
        [entry for entry in listed if isinstance(entry, dict)] if isinstance(listed, list) else []
    )
    protected = [
        str(environment_of(entry).get("slug"))
        for entry in entries
        if environment_of(entry).get("protected")
    ]
    if not protected:
        return None
    covered = [
        str(environment_of(entry).get("slug"))
        for entry in entries
        if obj(entry.get("access")).get("value_read") or obj(entry.get("access")).get("value_write")
    ]
    names = " and ".join(protected) if len(protected) <= 2 else ", ".join(protected)
    verb = "is" if len(protected) == 1 else "are"
    access = (
        f"Your access covers {' and '.join(covered) if len(covered) <= 2 else ', '.join(covered)}"
        if covered
        else "You have no access to its values yet"
    )
    return (
        f"{names} {verb} protected. {access}; to work in {names}, give yourself access in "
        "the browser."
    )


@project_app.command("create")
def project_create(
    name: str = typer.Argument(
        ..., metavar="NAMESPACE/NAME", help="Namespace (a name or in_...) and project name."
    ),
    description: str | None = typer.Option(None, "--description", help="Project description."),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Create a project with its dev, staging, and prod environments.

    Creating a project needs a signed-in session. prod is protected: give
    yourself access to it in the browser.
    """
    from .. import output
    from .errors import SELECTION_INVALID, usage_error
    from .selection import validate_project
    from .writers import write_json

    context = ErrorContext(management=True)
    with reported(context):
        namespace, separator, project_name = name.partition("/")
        if not separator:
            raise usage_error(
                "Name the project as NAMESPACE/NAME, such as platform/payments-api.",
                code=SELECTION_INVALID,
            )
        validate_project(name)
        api = _connect_account(context, profile, account, account_ref)
        context.namespace = namespace
        context.project = project_name
        resolved = _create(
            lambda: api.create_project(
                namespace=namespace, name=project_name, description=description
            ),
        )
        found = obj(resolved.get("project"))
        if not isinstance(found.get("ref"), str):
            raise invalid_response()
        if output.is_json():
            write_json(resolved)
            return
        output.success(f"Created {project_label(resolved)} ({found['ref']}).")
        if (summary := _access_summary(resolved)) is not None:
            output.note(summary)


@environment_app.command("create")
def environment_create(
    slug: str = typer.Argument(..., metavar="SLUG", help="Environment slug, such as qa."),
    tier: str = typer.Option(..., "--tier", help="development, staging, or production."),
    name: str | None = typer.Option(None, "--name", help="Display name. Default: the slug."),
    position: int | None = typer.Option(None, "--position", min=1, help="Position in lists."),
    project: str | None = typer.Option(None, "--project", help=PROJECT_HELP),
    profile: str | None = typer.Option(None, "--profile", "-p"),
    account: str | None = typer.Option(None, "--account", help=ACCOUNT_HELP),
    account_ref: str | None = typer.Option(
        None, "--account-ref", help="Typed account reference.", hidden=True
    ),
) -> None:
    """Create an environment in a project.

    A production environment is created protected: nobody can use its values
    until access is given in the browser.
    """
    from .. import output
    from .errors import SELECTION_INVALID, usage_error
    from .selection import ENVIRONMENT_SLUG_RE, is_project_ref
    from .writers import write_json

    context = ErrorContext(management=True)
    with reported(context):
        if ENVIRONMENT_SLUG_RE.fullmatch(slug) is None:
            raise usage_error(
                "SLUG must be 1-64 lowercase letters, digits or '-', starting and ending with a "
                "letter or digit.",
                code=SELECTION_INVALID,
            )
        if tier not in TIERS:
            raise usage_error(f"--tier must be one of: {', '.join(TIERS)}.", code=SELECTION_INVALID)
        api, selector = _project_target(
            context, profile=profile, project=project, account=account, account_ref=account_ref
        )
        project_ref = selector
        if not is_project_ref(selector):
            resolved = api.resolve(selector)
            learn(context, resolved)
            found_ref = obj(resolved.get("project")).get("ref")
            if not isinstance(found_ref, str):
                raise invalid_response()
            project_ref = found_ref
        context.environment = slug
        answer = _create(
            lambda: api.create_environment(
                project_ref, slug=slug, tier=tier, name=name, position=position
            ),
        )
        created = obj(answer.get("environment"))
        if not isinstance(created.get("ref"), str):
            raise invalid_response()
        if output.is_json():
            write_json(answer)
            return
        shown = str(created.get("slug") or slug)
        if created.get("protected"):
            output.success(
                f"Created {shown} ({created.get('tier') or tier}, protected). No one can use "
                "its values yet; give access in the browser."
            )
        else:
            output.success(f"Created {shown} ({created.get('tier') or tier}).")
