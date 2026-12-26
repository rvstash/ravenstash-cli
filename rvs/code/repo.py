"""`rvs code repo`: create, list, view, clone, fork, and manage Git repositories, as `gh repo`."""

import base64
import sys
from pathlib import Path
from typing import Any, NoReturn

import typer

from .. import output
from ..api import code_path
from ..client import ApiError
from ..identity import COMMAND
from . import deploy_key, errors, gitlocal, release_files, repositories
from .browse import show_web
from .cli import (
    REPO_METAVAR,
    CodeTyper,
    PassthroughCommand,
    account_option,
    choice,
    confirm,
    confirm_typed_name,
    flag,
    flag_option,
    https_option,
    interactive,
    only_one,
    passthrough,
    profile_option,
    repo_option,
    ssh_option,
    yes_option,
)
from .client import code_client, repository_path
from .discussion import listing, time_cell
from .errors import CodeError, UsageError, code_command
from .fields import (
    REPOSITORY_FIELDS,
    JsonSelection,
    full_name,
    json_option,
    print_json,
)
from .fields import selection as json_selection
from .gitobjects import ARCHIVE_FIELDS, ARCHIVE_ROUTES
from .meta import (
    FEATURE_BROWSE,
    FEATURE_FORKS,
    FEATURE_IMPORTS,
    FEATURE_REPOSITORIES,
    git_hosts,
    has_feature,
    require_feature,
)
from .paging import filtered_items, limit_option, list_items
from .selectors import (
    RepoContext,
    parse_selector,
    resolve_namespace,
    select_repository,
    selected_account_ref,
    stable_path,
)


app = CodeTyper(name="repo", help="Create, clone, fork, and manage Git repositories.")

DEFAULT_TIMEOUT = "30m"
_IMPORT_DONE = {"succeeded", "failed", "canceled"}
_FORK_DONE = {"succeeded", "failed", "canceled"}


def _profile_name(profile: str | None) -> str:
    from ..config import current_profile_name

    return profile or current_profile_name()


def _repository_argument(help: str = "Git repository; default: the current checkout's.") -> Any:
    return typer.Argument(None, metavar="[REPOSITORY]", help=help, show_default=False)


def _done(message: str, repository: dict[str, Any] | None = None) -> None:
    """The result of a change: the Git repository under root ``--json``, else one line."""
    if output.is_json() and repository is not None:
        JsonSelection(REPOSITORY_FIELDS).emit(repository)
        return
    output.success(message)


# ── visibility ───────────────────────────────────────────────────────────────

# New Git repositories are private, and visibility changes only in the browser,
# where an Admin sees what becomes readable and types the name to confirm.
_VISIBILITY_HINT = "An Admin makes a Git repository public in its settings in the browser"


def _refuse_visibility(option: str, message: str, settings_url: str | None = None) -> NoReturn:
    """Refuse a gh visibility option as a usage error that points to the settings page."""
    hint = f"{_VISIBILITY_HINT}: {settings_url}" if settings_url else f"{_VISIBILITY_HINT}."
    details: dict[str, Any] = {"option": option}
    if settings_url:
        details["settings_url"] = settings_url
    raise UsageError(f"{option} is not supported: {message}", hint=hint, details=details)


def _settings_url(repository: str | None, account: str | None, profile: str | None) -> str | None:
    """The settings page of the Git repository, when it can be found; never an error."""
    try:
        ctx = select_repository(repository, account=account, profile=profile)
    except Exception:
        # Only the address is missing then; the refusal stands either way.
        return None
    web = ctx.repository.get("html_url")
    return f"{web.rstrip('/')}/settings" if isinstance(web, str) and web else None


# ── settings ─────────────────────────────────────────────────────────────────


def _issues_hint(repository: dict[str, Any]) -> str:
    web = repository.get("html_url")
    where = f": {str(web).rstrip('/')}/settings" if isinstance(web, str) and web else ""
    return f"Turn issues on or off in the Git repository's settings in the browser{where}"


def _patch_settings(
    client: Any, path: str, repository: dict[str, Any], body: dict[str, Any]
) -> Any:
    """PATCH *body*; a server without ``issues_enabled`` gets a hint to the settings page."""
    try:
        return client.patch(path, json=body).json()
    except ApiError as exc:
        if (
            "issues_enabled" in body
            and exc.status_code == 422
            and "issues_enabled" in str(exc.detail)
        ):
            raise CodeError(
                "This Ravenstash server cannot turn issues on or off through the API yet.",
                code=errors.FEATURE_NOT_ENABLED,
                hint=_issues_hint(repository),
            ) from exc
        raise


def _apply_settings(
    client: Any, repository: dict[str, Any], settings: dict[str, Any]
) -> dict[str, Any]:
    """The settings `repo create` takes and Code's create does not: set right after it."""
    body = {**settings, "expected_revision": repository.get("revision")}
    try:
        return _patch_settings(client, repository_path(str(repository["ref"])), repository, body)
    except CodeError as exc:
        exc.message = f"Created {full_name(repository)}, but not its settings: {exc.message}"
        raise


# ── create ───────────────────────────────────────────────────────────────────


def _read_source_token() -> str:
    """The import source token, from stdin only (a hidden prompt in a terminal)."""
    from .cli import stdin_is_terminal

    if stdin_is_terminal():
        token = typer.prompt("Source token", hide_input=True, err=True)
    else:
        token = sys.stdin.read()
    token = token.strip()
    if not token:
        raise UsageError("--source-token-stdin read no token from stdin.")
    return token


def _check_import_url(url: str) -> str:
    from urllib.parse import urlsplit

    parts = urlsplit(url.strip())
    if parts.scheme not in {"https", "http"} or not parts.hostname:
        raise UsageError(
            f'"{url}" is not an HTTPS Git URL.', hint="Pass the source's HTTPS clone URL."
        )
    if parts.username or parts.password:
        raise UsageError(
            "Do not put credentials in the --import-from URL.",
            hint="Pass --source-username, and the token on stdin with --source-token-stdin.",
        )
    return url.strip()


def _wait_for_import(ctx_client: Any, repository: dict[str, Any], timeout: float) -> None:
    name = full_name(repository)
    path = repository_path(str(repository["ref"]), "import")
    state = repositories.poll(
        lambda: ctx_client.get(path).json(),
        finished=lambda item: item.get("state") in _IMPORT_DONE,
        describe=lambda item: f"Importing into {name}: {item.get('phase') or item.get('state')}",
        timeout=timeout,
    )
    if state is None:
        raise CodeError(
            f"The import into {name} is still running after "
            f"{repositories.format_duration(timeout)}.",
            code="ImportStillRunning",
            hint=f"Follow it with `{COMMAND} code repo view {name}`.",
        )
    if state["state"] == "failed":
        raise CodeError(
            f"The import into {name} failed: {state.get('error_message') or 'no reason given'}",
            code=str(state.get("error_code") or "ImportFailed"),
            hint="Retry it from the web app.",
            details={"import": state},
        )
    if state["state"] == "canceled":
        raise CodeError(f"The import into {name} was canceled.", code="ImportCanceled")


def _print_next_steps(repository: dict[str, Any], protocol: str) -> None:
    """The web address and clone commands, each only when the answer has what it needs.

    The Git repository exists by now: a missing display field never fails the command.
    """
    if output.is_json():
        return
    web = repository.get("html_url")
    if isinstance(web, str) and web:
        output.console.print(f"  {web}", markup=False, highlight=False)
    try:
        url = repositories.clone_url(repository, protocol)
    except CodeError:
        return
    output.info(f"Clone it with: git clone {url}")
    output.info(f"Or add it to an existing checkout: git remote add origin {url}")


@app.command("create")
@code_command
def create(
    name: str | None = typer.Argument(
        None,
        metavar="[NAMESPACE/]NAME",
        help="Name of the new Git repository; default namespace: your account's. "
        "internal:NAMESPACE/NAME or global:HANDLE/NAME picks the realm; without a "
        "prefix, an internal namespace of that name wins over a global one.",
        show_default=False,
    ),
    description: str | None = typer.Option(
        None, "--description", "-d", help="Description of the Git repository."
    ),
    homepage: str | None = typer.Option(
        None, "--homepage", help="Website of the project (an https address)."
    ),
    disable_issues: bool = typer.Option(False, "--disable-issues", help="Turn issues off."),
    add_readme: bool = typer.Option(False, "--add-readme", help="Add a README file."),
    gitignore: str | None = typer.Option(
        None, "--gitignore", "-g", help="Start with this .gitignore template."
    ),
    license_: str | None = typer.Option(
        None, "--license", "-l", help="Start with this license (key or SPDX ID)."
    ),
    clone: bool = typer.Option(False, "--clone", "-c", help="Clone the new Git repository."),
    private: bool = typer.Option(
        False, "--private", help="Make the new Git repository private (always the case)."
    ),
    public: bool = typer.Option(
        False,
        "--public",
        help="Not supported: new Git repositories are private; an Admin makes one public "
        "in its settings.",
    ),
    source: Path | None = typer.Option(
        None,
        "--source",
        "-s",
        help="Add the new Git repository as a remote of this local checkout.",
        show_default=False,
    ),
    remote: str | None = typer.Option(
        None, "--remote", "-r", help="Name of the remote for --source (default: origin)."
    ),
    push: bool = typer.Option(False, "--push", help="Push the --source checkout's branch."),
    import_from: str | None = typer.Option(
        None, "--import-from", metavar="URL", help="Import this HTTPS Git URL once."
    ),
    source_username: str | None = typer.Option(
        None, "--source-username", help="User name for the import source."
    ),
    source_token_stdin: bool = typer.Option(
        False, "--source-token-stdin", help="Read the import source's token from stdin."
    ),
    wait: bool = typer.Option(False, "--wait", help="Wait for the import to finish."),
    timeout: str = typer.Option(
        DEFAULT_TIMEOUT, "--timeout", help="How long --wait waits, such as 30m or 1h."
    ),
    https: bool = https_option(),
    ssh: bool = ssh_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Create a Git repository, empty, from templates, or by importing one.

    New Git repositories are private, so --private changes nothing; an Admin
    makes one public in its settings in the browser.
    """
    del private  # gh's flag; private is the only choice.
    if public:
        _refuse_visibility("--public", "new Git repositories are private.")
    protocol = gitlocal.effective_git_protocol(https=https, ssh=ssh)
    if not name:
        raise UsageError(
            f"Pass the new Git repository's name: {COMMAND} code repo create [NAMESPACE/]NAME."
        )
    namespace_name, _, repo_name = name.rpartition("/")
    if not namespace_name and any(name.startswith(f"{realm}:") for realm in ("internal", "global")):
        raise UsageError(
            f"{name.partition(':')[0]}: needs a namespace: "
            f"{COMMAND} code repo create {name.partition(':')[0]}:NAMESPACE/NAME."
        )
    repositories.check_name(repo_name)
    if import_from is None:
        for given, option in (
            (source_username, "--source-username"),
            (source_token_stdin, "--source-token-stdin"),
            (wait, "--wait"),
        ):
            if given:
                raise UsageError(f"{option} works only with --import-from.")
    else:
        for given, option in (
            (add_readme, "--add-readme"),
            (gitignore, "--gitignore"),
            (license_, "--license"),
            (source, "--source"),
        ):
            if given:
                raise UsageError(f"--import-from cannot be combined with {option}.")
        if clone and not wait:
            raise UsageError("--clone with --import-from needs --wait.")
        import_from = _check_import_url(import_from)
    if source is not None and clone:
        raise UsageError("--source cannot be combined with --clone.")
    if source is None and (remote is not None or push):
        raise UsageError("--remote and --push work only with --source.")
    wait_seconds = repositories.parse_duration(timeout)
    checkout = gitlocal.checkout_root(source) if source is not None else None
    if source is not None and checkout is None:
        raise UsageError(f"{source} is not a git checkout.")
    profile_name = _profile_name(profile)
    require_feature(FEATURE_REPOSITORIES, profile_name)
    if import_from is not None:
        require_feature(FEATURE_IMPORTS, profile_name)
    token = _read_source_token() if source_token_stdin else None

    client = code_client(profile_name)
    namespace = resolve_namespace(
        client, namespace_name or None, profile_name=profile_name, account=account
    )
    body: dict[str, Any] = {"namespace_ref": namespace["ref"], "name": repo_name}
    if description is not None:
        body["description"] = description
    if add_readme:
        body["add_readme"] = True
    if gitignore:
        body["gitignore_template"] = gitignore
    if license_:
        body["license_template"] = license_
    if import_from is not None:
        body["import"] = {
            key_: value
            for key_, value in {
                "source_url": import_from,
                "source_username": source_username,
                "source_token": token,
            }.items()
            if value is not None
        }
    repository = client.post(code_path("repositories"), json=body).json()
    created = full_name(repository)
    if not output.is_json():
        output.success(f"Created Git repository {created}")
    settings: dict[str, Any] = {}
    if homepage is not None:
        settings["website"] = homepage
    if disable_issues:
        settings["issues_enabled"] = False
    if settings:
        repository = _apply_settings(client, repository, settings)
    if import_from is not None:
        if not wait:
            if output.is_json():
                JsonSelection(REPOSITORY_FIELDS).emit(repository)
            else:
                output.info(
                    f"Importing {import_from}; follow it with `{COMMAND} code repo view {created}`."
                )
            return
        _wait_for_import(client, repository, wait_seconds)
        repository = client.get(repository_path(str(repository["ref"]))).json()
        if not output.is_json():
            output.success(f"Imported {import_from} into {created}")
    if clone:
        repositories.clone(client, repository, protocol=protocol, profile=profile_name)
    elif checkout is not None:
        remote_name = remote or "origin"
        url = repositories.clone_url(repository, protocol)
        gitlocal.run_git(["remote", "add", remote_name, url], cwd=checkout)
        if not output.is_json():
            output.success(f"Added remote {remote_name}: {url}")
        if push:
            if protocol == "https":
                repositories.advise_git_setup(url)
            gitlocal.run_git_or_exit(["push", "--set-upstream", remote_name, "HEAD"], cwd=checkout)
    elif not output.is_json():
        _print_next_steps(repository, protocol)
    if output.is_json():
        JsonSelection(REPOSITORY_FIELDS).emit(repository)


# ── list ─────────────────────────────────────────────────────────────────────


def _info(repository: dict[str, Any]) -> str:
    parts = [str(repository.get("visibility") or "private")]
    if repository.get("is_fork"):
        parts.append("fork")
    if repository.get("state") == "archived":
        parts.append("archived")
    if repository.get("state") == "deleted":
        until = output.utc_time(repository.get("restore_until"))
        parts.append(f"deleted, restorable until {until}" if until else "deleted")
    return ", ".join(parts)


@app.command("list")
@code_command
def list_(
    namespace: str | None = typer.Argument(
        None, metavar="[NAMESPACE]", help="List only this namespace's Git repositories."
    ),
    limit: int = limit_option(noun="Git repositories"),
    archived: bool = typer.Option(False, "--archived", help="Show only archived ones."),
    no_archived: bool = typer.Option(False, "--no-archived", help="Omit archived ones."),
    deleted: bool = typer.Option(
        False, "--deleted", help="Show only deleted ones that can still be restored."
    ),
    fork: bool = typer.Option(False, "--fork", help="Show only forks."),
    source: bool = typer.Option(False, "--source", help="Show only non-forks."),
    visibility: str | None = typer.Option(
        None, "--visibility", help="Show only this visibility: public or private."
    ),
    topic: list[str] | None = typer.Option(
        None, "--topic", help="Show only Git repositories with this topic."
    ),
    json_fields: str | None = json_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List Git repositories: the selected account's, or every account's you belong to."""
    selection = json_selection(json_fields, REPOSITORY_FIELDS)
    only_one(("--archived", archived), ("--no-archived", no_archived), ("--deleted", deleted))
    if fork and source:
        raise UsageError("Pass either --fork or --source, not both.")
    if visibility is not None:
        choice(visibility.casefold(), "--visibility", ("public", "private"))
    profile_name = _profile_name(profile)
    require_feature(FEATURE_REPOSITORIES, profile_name)
    client = code_client(profile_name)
    acting = selected_account_ref(profile_name, account)
    params: dict[str, Any] = {
        "account_ref": acting,
        "state": "archived"
        if archived
        else "active"
        if no_archived
        else "deleted"
        if deleted
        else None,
    }
    label = "your accounts"
    if namespace:
        found = resolve_namespace(client, namespace, profile_name=profile_name, account=acting)
        # The namespace names its account; another selected account would hide a
        # global namespace found in every account.
        params["account_ref"] = None
        params["namespace_ref"] = found["ref"]
        label = str(found["name"])
    topics = {item.casefold() for value in topic or [] for item in value.split(",") if item.strip()}
    wanted = visibility.casefold() if visibility else None

    def keep(item: dict[str, Any]) -> bool:
        if fork and not item.get("is_fork"):
            return False
        if source and item.get("is_fork"):
            return False
        if wanted and str(item.get("visibility")).casefold() != wanted:
            return False
        return not topics or topics <= {str(t).casefold() for t in item.get("topics") or []}

    path = code_path("repositories")
    if fork or source or wanted or topics:
        items = filtered_items(client, path, params, limit=limit, keep=keep)
    else:
        items = list_items(client, path, params, limit=limit)
    if selection.active:
        names = selection.fields or tuple(REPOSITORY_FIELDS.names())
        if repositories.FORK_DETAIL_FIELDS & set(names):
            for item in items:
                repositories.add_fork_details_for(client, item, names)
        selection.emit_list(items)
        return
    if not items:
        output.note(f"No Git repositories match in {label}.")
        return
    rows = [
        [
            full_name(item),
            str(item.get("description") or ""),
            _info(item),
            time_cell(item.get("pushed_at") or item.get("updated_at"), output.utc_time),
        ]
        for item in items
    ]
    listing(["NAME", "DESCRIPTION", "INFO", "UPDATED"], rows)


# ── view ─────────────────────────────────────────────────────────────────────


def _readme(ctx: RepoContext, branch: str | None) -> str | None:
    """The README GitHub would show at *branch* (the default branch); ``None`` without one.

    The server picks it: the root's, else ``.github/``'s, else ``docs/``'s.
    """
    params = {"ref": branch} if branch else None
    try:
        file = ctx.client.get(ctx.path("readme"), params=params).json()
    except ApiError as exc:
        if exc.status_code in {404, 409}:
            return None
        raise
    content = file.get("content")
    if file.get("too_large"):
        return f"The README ({file.get('path')}) is larger than 1 MiB; open it in the browser."
    if file.get("encoding") != "base64" or not isinstance(content, str):
        return None
    return base64.b64decode(content).decode("utf-8", errors="replace")


@app.command("view")
@code_command
def view(
    repository: str | None = _repository_argument(),
    web: bool = typer.Option(False, "--web", "-w", help="Open the Git repository in the browser."),
    branch: str | None = typer.Option(
        None, "--branch", "-b", help="Show the README of this branch."
    ),
    https: bool = https_option(),
    ssh: bool = ssh_option(),
    json_fields: str | None = json_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Show a Git repository's details and README."""
    selection = json_selection(json_fields, REPOSITORY_FIELDS)
    protocol = gitlocal.effective_git_protocol(https=https, ssh=ssh)
    ctx = select_repository(repository, account=account, profile=profile)
    repo = ctx.repository
    if web:
        from .browse import browse_url

        show_web(browse_url(ctx, None, branch=branch, commit=None))
        return
    if selection.active:
        names = selection.fields or tuple(REPOSITORY_FIELDS.names())
        selection.emit(repositories.add_fork_details_for(ctx.client, repo, names))
        return
    repositories.add_fork_details(ctx.client, repo)
    try:
        clone_line = repositories.clone_url(repo, protocol)
    except CodeError:
        clone_line = None
    parent = repo.get("parent") if repo.get("is_fork") else None
    pairs: dict[str, str | None] = {
        "description": repo.get("description") or None,
        "url": repo.get("html_url"),
        "clone": clone_line,
        "stable": f"{stable_path(repo)}",
        "default branch": repo.get("default_branch"),
        "visibility": repo.get("visibility"),
        "state": repo.get("state"),
        "topics": ", ".join(repo.get("topics") or []) or None,
        "homepage": repo.get("website") or None,
    }
    if isinstance(parent, dict):
        pairs["fork of"] = (
            f"{parent.get('namespace_name')}/{parent.get('name')}"
            if parent.get("readable") and parent.get("name")
            else "a Git repository you cannot read"
        )
        if repo.get("fork_state"):
            pairs["fork copy"] = str(repo.get("fork_state"))
    if repo.get("import_state"):
        pairs["import"] = str(repo.get("import_state"))
    output.console.print(ctx.full_name, style="bold", markup=False, highlight=False)
    output.kv(pairs)
    busy = repo.get("import_state") == "importing" or repo.get("fork_state") == "copying"
    if busy or not has_feature(FEATURE_BROWSE, ctx.profile):
        return
    readme = _readme(ctx, branch)
    output.console.print()
    if readme is None:
        output.console.print("This Git repository has no README.", style="dim")
    else:
        output.console.print(readme.rstrip("\n"), markup=False, highlight=False)


# ── download ─────────────────────────────────────────────────────────────────


@app.command("download")
@code_command
def download(
    repository: str | None = _repository_argument(),
    archive: str = typer.Option(
        "tar.gz", "--archive", "-A", metavar="FORMAT", help="The archive format: tar.gz or zip."
    ),
    ref: str | None = typer.Option(
        None, "--ref", "-r", help="A branch, tag, or commit. Default: the default branch."
    ),
    directory: str | None = typer.Option(
        None, "--dir", "-D", help='The directory to save the archive in (default ".").'
    ),
    output_file: str | None = typer.Option(
        None, "--output", "-O", help='The file to write the archive to ("-" for standard output).'
    ),
    clobber: bool = typer.Option(False, "--clobber", help="Overwrite an existing file."),
    json_fields: str | None = json_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Download the source of a branch, tag, or commit as a tar.gz or zip archive.

    Code signs a download address that works for 60 seconds without a
    credential. It is printed only when --json asks for the url field, and
    then nothing is downloaded.
    """
    selection = json_selection(json_fields, ARCHIVE_FIELDS)
    choice(archive, "--archive", tuple(ARCHIVE_ROUTES))
    only_one(("--dir", directory is not None), ("--output", output_file is not None))
    ctx = select_repository(repository, account=account, profile=profile, feature=FEATURE_BROWSE)
    wanted = ref or str(ctx.repository.get("default_branch") or "")
    if not wanted:
        raise UsageError(f"{ctx.full_name} has no default branch; pass --ref.")
    link = ctx.client.get(ctx.ref_path(ARCHIVE_ROUTES[archive], ref=wanted)).json()
    if selection.fields is not None:
        # Only an explicit field list prints the link; the root --json downloads.
        selection.emit(link)
        return
    if output_file == "-":
        release_files.save(
            str(link["url"]),
            None,
            api_url=ctx.client.api_url,
            label=f"the {archive} archive of {wanted}",
        )
        return
    if output_file:
        destination = Path(output_file)
    else:
        folder = release_files.make_folder(directory or ".")
        destination = folder / release_files.safe_name(str(link.get("filename")))
    if destination.exists() and not clobber:
        raise CodeError(
            f"{destination} already exists.",
            code="FileExists",
            hint="Pass --clobber to overwrite it.",
        )
    release_files.save(
        str(link["url"]), destination, api_url=ctx.client.api_url, label=destination.name
    )
    if output.is_json():
        print_json(
            {
                "file": str(destination),
                "format": link.get("format"),
                "ref": link.get("ref"),
                "commit": {"oid": link.get("commit_sha")},
            }
        )
        return
    output.success(f"Downloaded {destination} ({wanted} at {str(link.get('commit_sha'))[:12]})")


# ── clone ────────────────────────────────────────────────────────────────────


@app.command("clone", cls=PassthroughCommand)
@code_command
def clone(
    ctx: typer.Context,
    repository: str = typer.Argument(
        ..., metavar="REPOSITORY", help="NAMESPACE/REPO, a stable reference, or a clone URL."
    ),
    directory: str | None = typer.Argument(None, metavar="[DIRECTORY]"),
    https: bool = https_option(),
    ssh: bool = ssh_option(),
    stable: bool = typer.Option(
        False, "--stable", help="Clone by the stable in/cr_... path, which never changes."
    ),
    upstream_remote_name: str | None = typer.Option(
        None,
        "--upstream-remote-name",
        "-u",
        help='Remote name of a fork\'s parent Git repository (default "upstream").',
    ),
    no_upstream: bool = typer.Option(
        False, "--no-upstream", help="Do not add an upstream remote when cloning a fork."
    ),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Clone a Git repository; arguments after -- go to git clone.

    A fork's clone also gets its parent as the upstream remote, unless
    --no-upstream. The clone URL follows --https/--ssh, else
    `rvs code config get git_protocol`.
    """
    only_one(
        ("--upstream-remote-name", upstream_remote_name is not None),
        ("--no-upstream", no_upstream),
    )
    protocol = gitlocal.effective_git_protocol(https=https, ssh=ssh)
    selected = select_repository(repository, account=account, profile=profile)
    repositories.clone(
        selected.client,
        selected.repository,
        protocol=protocol,
        stable=stable,
        directory=directory,
        git_flags=passthrough(ctx),
        upstream_name=None if no_upstream else upstream_remote_name or "upstream",
        profile=selected.profile,
    )


# ── edit ─────────────────────────────────────────────────────────────────────


def _topics(values: list[str] | None) -> list[str]:
    return [item.strip() for value in values or [] for item in value.split(",") if item.strip()]


@app.command("edit")
@code_command
def edit(
    repository: str | None = _repository_argument(),
    description: str | None = typer.Option(
        None, "--description", "-d", help="Description of the Git repository."
    ),
    homepage: str | None = typer.Option(None, "--homepage", help="Website of the project."),
    default_branch: str | None = typer.Option(
        None, "--default-branch", help="Branch pull requests target by default."
    ),
    add_topic: list[str] | None = typer.Option(
        None, "--add-topic", help="Add topics (repeat or separate with commas)."
    ),
    remove_topic: list[str] | None = typer.Option(
        None, "--remove-topic", help="Remove topics (repeat or separate with commas)."
    ),
    enable_merge_commit: str | None = flag_option(
        "--enable-merge-commit", "Allow merge commits (=false to forbid)."
    ),
    enable_squash_merge: str | None = flag_option(
        "--enable-squash-merge", "Allow squash merges (=false to forbid)."
    ),
    enable_rebase_merge: str | None = flag_option(
        "--enable-rebase-merge", "Allow rebase merges (=false to forbid)."
    ),
    enable_fast_forward: str | None = flag_option(
        "--enable-fast-forward", "Allow fast-forward merges (=false to forbid)."
    ),
    enable_issues: str | None = flag_option(
        "--enable-issues", "Turn issues on (=false to turn them off)."
    ),
    visibility: str | None = typer.Option(
        None,
        "--visibility",
        metavar="VALUE",
        help="Not supported: an Admin changes visibility in the Git repository's settings.",
    ),
    accept_visibility_change: bool = typer.Option(
        False, "--accept-visibility-change-consequences", hidden=True
    ),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Change a Git repository's settings.

    Visibility changes only in the Git repository's settings in the browser,
    where an Admin sees what becomes readable.
    """
    if visibility is not None or accept_visibility_change:
        option = (
            "--visibility" if visibility is not None else "--accept-visibility-change-consequences"
        )
        _refuse_visibility(
            option,
            "visibility changes only in the Git repository's settings in the browser.",
            _settings_url(repository, account, profile),
        )
    merges = {
        "allow_merge_commit": flag(enable_merge_commit, "--enable-merge-commit"),
        "allow_squash_merge": flag(enable_squash_merge, "--enable-squash-merge"),
        "allow_rebase_merge": flag(enable_rebase_merge, "--enable-rebase-merge"),
        "allow_fast_forward": flag(enable_fast_forward, "--enable-fast-forward"),
    }
    added, removed = _topics(add_topic), _topics(remove_topic)
    body: dict[str, Any] = {name: value for name, value in merges.items() if value is not None}
    issues = flag(enable_issues, "--enable-issues")
    if issues is not None:
        body["issues_enabled"] = issues
    if description is not None:
        body["description"] = description
    if homepage is not None:
        body["website"] = homepage
    if default_branch is not None:
        body["default_branch"] = default_branch
    if not body and not added and not removed:
        raise UsageError(
            "Pass at least one setting to change.",
            hint=f"Run `{COMMAND} code repo edit --help` for the settings.",
        )
    ctx = select_repository(repository, account=account, profile=profile)
    current = ctx.repository
    if added or removed:
        topics = [topic for topic in current.get("topics") or [] if topic not in removed]
        topics += [topic for topic in dict.fromkeys(added) if topic not in topics]
        body["topics"] = topics
    body["expected_revision"] = current.get("revision")
    updated = _patch_settings(ctx.client, ctx.path(), current, body)
    _done(f"Edited Git repository {ctx.full_name}", updated)


# ── rename ───────────────────────────────────────────────────────────────────


def _update_remote(ctx: RepoContext, renamed: dict[str, Any]) -> None:
    """Point the inferred remote at the new name, unless it uses the stable path."""
    remote = ctx.resolved.remote
    if remote is None:
        return
    current = next((item for item in gitlocal.remotes() or [] if item.name == remote), None)
    if current is None:
        return
    if ctx.resolved.selector.stable:
        return
    try:
        url = repositories.clone_url(renamed, repositories.protocol_of(current.fetch_url))
    except CodeError:
        return
    gitlocal.run_git(["remote", "set-url", remote, url])
    if not output.is_json():
        output.success(f'Updated the "{remote}" remote')


@app.command("rename")
@code_command
def rename(
    new_name: str | None = typer.Argument(None, metavar="[NEW-NAME]", show_default=False),
    repo: str | None = repo_option(),
    yes: bool = yes_option("Skip typing the Git repository's name to confirm."),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Rename a Git repository; its stable path and clone URLs by path keep working."""
    if new_name is not None:
        repositories.check_name(new_name)
    elif not interactive():
        raise UsageError(f"Pass the new name: {COMMAND} code repo rename NEW-NAME.")
    ctx = select_repository(repo, account=account, profile=profile)
    if new_name is None:
        new_name = repositories.check_name(
            typer.prompt(f"Rename {ctx.full_name} to", err=True).strip()
        )
    confirm_typed_name(ctx.full_name, action="rename", yes=yes)
    renamed = ctx.client.post(
        ctx.path("rename"),
        json={"name": new_name, "expected_revision": ctx.repository.get("revision")},
    ).json()
    _done(f"Renamed Git repository {ctx.full_name} to {full_name(renamed)}", renamed)
    _update_remote(ctx, renamed)


# ── archive, unarchive ───────────────────────────────────────────────────────


@app.command("archive")
@code_command
def archive(
    repository: str | None = _repository_argument(),
    yes: bool = yes_option("Skip typing the Git repository's name to confirm."),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Archive a Git repository: it becomes read-only."""
    ctx = select_repository(repository, account=account, profile=profile)
    if ctx.repository.get("state") == "archived":
        output.warn(f"Git repository {ctx.full_name} is already archived.")
        return
    confirm_typed_name(ctx.full_name, action="archive", yes=yes)
    archived = ctx.client.post(
        ctx.path("archive"), json={"expected_revision": ctx.repository.get("revision")}
    ).json()
    _done(f"Archived Git repository {ctx.full_name}", archived)


@app.command("unarchive")
@code_command
def unarchive(
    repository: str | None = _repository_argument(),
    yes: bool = yes_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Unarchive a Git repository."""
    ctx = select_repository(repository, account=account, profile=profile)
    if ctx.repository.get("state") != "archived":
        output.warn(f"Git repository {ctx.full_name} is not archived.")
        return
    confirm(f"Unarchive {ctx.full_name}?", yes=yes, what="Unarchiving")
    unarchived = ctx.client.post(
        ctx.path("unarchive"), json={"expected_revision": ctx.repository.get("revision")}
    ).json()
    _done(f"Unarchived Git repository {ctx.full_name}", unarchived)


# ── delete, restore ──────────────────────────────────────────────────────────


@app.command("delete")
@code_command
def delete(
    repository: str | None = _repository_argument(),
    yes: bool = yes_option("Skip typing the Git repository's name to confirm."),
    accept_fork_deletion: bool = typer.Option(
        False,
        "--accept-cascading-deletion-of-private-forks",
        help="Accepted for gh's scripts; changes nothing: forks are copies and stay.",
    ),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Delete a Git repository; it can be restored for a while. Its forks stay."""
    del accept_fork_deletion  # gh's flag; a Code fork survives its parent.
    ctx = select_repository(repository, account=account, profile=profile)
    confirm_typed_name(ctx.full_name, action="delete", yes=yes)
    params: dict[str, Any] = {"confirm_name": ctx.full_name}
    if ctx.repository.get("revision") is not None:
        params["expected_revision"] = ctx.repository["revision"]
    ctx.client.delete(ctx.path(), params=params)
    output.success(f"Deleted Git repository {ctx.full_name}")
    if not output.is_json():
        output.info(
            f"Restore it with `{COMMAND} code repo restore {stable_path(ctx.repository)}` "
            "while it is restorable."
        )


def _deleted_repository(
    ctx_client: Any, repository: str, profile_name: str, account: str | None
) -> str:
    """The reference of the deleted Git repository *repository* names."""
    selector = parse_selector(repository, git_hosts(profile_name))
    if selector.via == "ref":
        return selector.path
    if selector.via == "stable":
        return selector.path.split("/", 1)[1]
    namespace, _, name = selector.path.partition("/")
    items = list_items(
        ctx_client,
        code_path("repositories"),
        {"state": "deleted", "account_ref": selected_account_ref(profile_name, account)},
        limit=None,
    )
    matches = [
        item
        for item in items
        if str(item["namespace"]["name"]).casefold() == namespace.casefold()
        and str(item["name"]).casefold() == name.casefold()
        and selector.realm in {None, item["namespace"]["realm"]}
    ]
    if not matches:
        raise CodeError(
            f"No deleted Git repository {selector.path} can be restored.",
            code=errors.NOT_FOUND,
            hint=f"List them with `{COMMAND} code repo list --deleted`.",
        )
    if len(matches) > 1:
        raise UsageError(
            f"Several deleted Git repositories were named {selector.path}.",
            code=errors.AMBIGUOUS_REPOSITORY,
            hint=f"Pass one stable path: {COMMAND} code repo restore in/cr_...",
            lines=[
                f"{stable_path(item)}  deleted {output.utc_time(item.get('deleted_at')) or ''}"
                for item in matches
            ],
            details={"matches": [stable_path(item) for item in matches]},
        )
    return str(matches[0]["ref"])


@app.command("restore")
@code_command
def restore(
    repository: str = typer.Argument(
        ...,
        metavar="REPOSITORY",
        help="NAMESPACE/REPO or the stable in/cr_... path the delete printed.",
    ),
    name: str | None = typer.Option(
        None, "--name", help="Restore under this name (when the old one is taken)."
    ),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Restore a deleted Git repository."""
    if name is not None:
        repositories.check_name(name)
    profile_name = _profile_name(profile)
    require_feature(FEATURE_REPOSITORIES, profile_name)
    client = code_client(profile_name)
    ref = _deleted_repository(client, repository, profile_name, account)
    body = {"name": name} if name else None
    restored = client.post(repository_path(ref, "restore"), json=body).json()
    _done(f"Restored Git repository {full_name(restored)}", restored)


# ── fork, sync ───────────────────────────────────────────────────────────────


def _wait_for_fork(client: Any, fork: dict[str, Any], timeout: float) -> None:
    name = full_name(fork)
    path = repository_path(str(fork["ref"]), "fork")
    job = repositories.poll(
        lambda: client.get(path).json(),
        finished=lambda item: item.get("state") in _FORK_DONE,
        describe=lambda item: f"Copying {name}: {item.get('phase') or item.get('state')}",
        timeout=timeout,
    )
    if job is None:
        raise CodeError(
            f"The copy of {name} is still running.",
            code="ForkStillCopying",
            hint=f"Clone it later with `{COMMAND} code repo clone {name}`.",
        )
    if job["state"] != "succeeded":
        raise CodeError(
            f"The copy of {name} {job['state']}: {job.get('error_message') or 'no reason given'}",
            code=str(job.get("error_code") or "ForkFailed"),
            hint="Retry it from the web app.",
        )


def _fork_remote_plan(remote_name: str) -> bool:
    """Check that the fork's remote can be added; whether ``origin`` moves to ``upstream``.

    As in gh, an existing ``origin`` is renamed ``upstream``; any other name must be free.
    """
    existing = {item.name for item in gitlocal.remotes() or []}
    if remote_name not in existing:
        return False
    if remote_name != "origin":
        raise UsageError(f'A remote named "{remote_name}" already exists.')
    if "upstream" in existing:
        raise UsageError(
            'Both "origin" and "upstream" remotes exist.',
            hint="Pass --remote-name with another name.",
        )
    return True


def _add_fork_remote(
    fork: dict[str, Any], remote_name: str, upstream_url: str, *, rename_origin: bool
) -> None:
    if rename_origin:
        gitlocal.run_git(["remote", "rename", "origin", "upstream"])
        if not output.is_json():
            output.success('Renamed remote "origin" to "upstream"')
    url = repositories.clone_url(fork, repositories.protocol_of(upstream_url))
    gitlocal.run_git(["remote", "add", remote_name, url])
    if not output.is_json():
        output.success(f'Added remote "{remote_name}": {url}')


@app.command("fork", cls=PassthroughCommand)
@code_command
def fork(
    ctx: typer.Context,
    repository: str | None = _repository_argument(),
    clone: bool = typer.Option(
        False, "--clone", help="Clone the fork; arguments after -- go to git clone."
    ),
    remote: bool = typer.Option(
        False, "--remote", help="Add the fork as a remote of the current checkout."
    ),
    remote_name: str = typer.Option(
        "origin", "--remote-name", help="Name of the fork's remote (origin moves to upstream)."
    ),
    namespace: str | None = typer.Option(
        None, "--namespace", help="Namespace of the fork (default: your account's)."
    ),
    fork_name: str | None = typer.Option(None, "--fork-name", help="Name of the fork."),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Fork a Git repository into one of your namespaces."""
    if clone and remote:
        raise UsageError("Pass either --clone or --remote, not both.")
    if fork_name is not None:
        repositories.check_name(fork_name)
    # A handle is looked up once, for the source and the fork's namespace.
    account = selected_account_ref(_profile_name(profile), account) if account else None
    source = select_repository(repository, account=account, profile=profile, feature=FEATURE_FORKS)
    if remote and source.resolved.remote is None:
        raise UsageError(
            "--remote works only when forking the current checkout's Git repository.",
            hint="Run it in the checkout without a REPOSITORY, or use --clone.",
        )
    rename_origin = _fork_remote_plan(remote_name) if remote else False
    target = resolve_namespace(
        source.client, namespace, profile_name=source.profile, account=account
    )
    body: dict[str, Any] = {"namespace_ref": target["ref"]}
    if fork_name:
        body["name"] = fork_name
    created = source.client.post(source.path("forks"), json=body).json()
    forked = created["repository"]
    name = full_name(forked)
    if not output.is_json():
        output.success(f"Created fork {name}")
    if clone:
        _wait_for_fork(source.client, forked, repositories.parse_duration(DEFAULT_TIMEOUT))
        forked = source.client.get(repository_path(str(forked["ref"]))).json()
        repositories.clone(
            source.client,
            forked,
            protocol=gitlocal.effective_git_protocol(),
            git_flags=passthrough(ctx),
            parent=source.repository,
            profile=source.profile,
        )
    elif remote:
        current = next(
            item for item in gitlocal.remotes() or [] if item.name == source.resolved.remote
        )
        _add_fork_remote(forked, remote_name, current.fetch_url, rename_origin=rename_origin)
    if output.is_json():
        JsonSelection(REPOSITORY_FIELDS).emit(forked)


def _check_sync_source(
    ctx: RepoContext, source: str, *, account: str | None, profile: str | None
) -> None:
    """gh's ``--source``: Code syncs a fork from its parent, so it must name the parent."""
    detail = ctx.client.get(ctx.path()).json()
    parent = detail.get("parent") if isinstance(detail, dict) else None
    parent_ref = parent.get("ref") if isinstance(parent, dict) else None
    named = select_repository(source, account=account, profile=profile)
    if parent_ref and named.repository.get("ref") == parent_ref:
        return
    parent_name = (
        f"{parent.get('namespace_name')}/{parent.get('name')}"
        if isinstance(parent, dict) and parent.get("name")
        else None
    )
    raise UsageError(
        f"--source {source} is not the parent of {ctx.full_name}: "
        "a Code fork syncs only from its parent.",
        hint=f"Its parent is {parent_name}." if parent_name else "Drop --source.",
        details={"option": "--source"},
    )


@app.command("sync")
@code_command
def sync(
    repository: str | None = _repository_argument("The fork; default: the current checkout's."),
    branch: str | None = typer.Option(
        None, "--branch", "-b", help="Branch to sync (default: the fork's default branch)."
    ),
    force: bool = typer.Option(
        False, "--force", help="Discard the fork's own commits on the branch."
    ),
    source: str | None = typer.Option(
        None,
        "--source",
        "-s",
        metavar=REPO_METAVAR,
        help="The source Git repository: a fork syncs only from its parent.",
    ),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Sync a fork's branch with its parent's on the server."""
    ctx = select_repository(repository, account=account, profile=profile, feature=FEATURE_FORKS)
    if not ctx.repository.get("is_fork"):
        raise UsageError(f"{ctx.full_name} is not a fork.")
    if source is not None:
        _check_sync_source(ctx, source, account=account, profile=profile)
    status = ctx.client.get(
        ctx.path("fork-sync"), params={"branch": branch} if branch else None
    ).json()
    target = f"{ctx.full_name}:{status['branch']}"
    source = f"{status.get('parent_full_name')}:{status.get('parent_branch')}"
    state = status.get("status")
    if state == "unavailable":
        raise CodeError(
            f"The {target} branch cannot be synced: its parent branch is unavailable.",
            code="SyncUnavailable",
        )
    if state == "up_to_date" or (state == "ahead" and not force):
        if output.is_json():
            output.value(state, key="status")
        else:
            output.success(f'The "{target}" branch is up to date with "{source}"')
        return
    if state == "diverged" and not force:
        raise CodeError(
            f'The "{target}" branch has commits "{source}" lacks.',
            code="SyncDiverged",
            hint="Pass --force to discard them, or merge in a checkout and push.",
        )
    action = "fast_forward" if state == "behind" and not force else "discard"
    synced = ctx.client.post(
        ctx.path("fork-sync"),
        json={
            "action": action,
            "branch": status["branch"],
            "expected_head_oid": status["head_oid"],
        },
    ).json()
    if output.is_json():
        print_json(synced)
        return
    output.success(f'Synced the "{target}" branch from "{source}"')


# ── templates ────────────────────────────────────────────────────────────────

gitignore_app = CodeTyper(
    name="gitignore", help="List .gitignore templates for new Git repositories."
)
license_app = CodeTyper(name="license", help="List licenses for new Git repositories.")


@gitignore_app.command("list")
@code_command
def gitignore_list(profile: str | None = profile_option()) -> None:
    """List the .gitignore templates `repo create --gitignore` takes."""
    profile_name = _profile_name(profile)
    payload = code_client(profile_name).get(code_path("repository-templates/gitignore")).json()
    templates = [str(item) for item in payload.get("templates") or []]
    if output.is_json():
        print_json(templates)
        return
    for template in templates:
        output.console.print(template, markup=False, highlight=False)


@license_app.command("list")
@code_command
def license_list(profile: str | None = profile_option()) -> None:
    """List the licenses `repo create --license` takes."""
    profile_name = _profile_name(profile)
    payload = code_client(profile_name).get(code_path("repository-templates/licenses")).json()
    licenses = payload.get("licenses") or []
    if output.is_json():
        print_json(licenses)
        return
    listing(
        ["LICENSE KEY", "SPDX ID", "LICENSE NAME"],
        [
            [str(item.get("key")), str(item.get("spdx_id")), str(item.get("name"))]
            for item in licenses
        ],
    )


app.add_typer(gitignore_app, name="gitignore")
app.add_typer(license_app, name="license")


app.add_typer(deploy_key.app, name="deploy-key")
