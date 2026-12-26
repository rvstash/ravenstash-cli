"""`rvs code release`: releases of a Git repository and their files, as `gh release`."""

import fnmatch
from pathlib import Path
from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..identity import COMMAND
from . import discussion, errors, fields, meta, paging, release_files
from .browse import show_web, web_address
from .cli import (
    CodeTyper,
    account_option,
    choice,
    confirm,
    flag,
    flag_option,
    interactive,
    profile_option,
    repo_option,
    yes_option,
)
from .discussion import fuzzy_ago, listing, print_line, print_text, time_cell
from .errors import CodeError, UsageError, code_command
from .gitlocal import edit_text
from .gitobjects import ARCHIVE_ROUTES
from .selectors import RepoContext, select_repository


app = CodeTyper(name="release", help="Manage releases of a Git repository.")

FEATURE = meta.FEATURE_RELEASES
ORDERS = ("asc", "desc")
CHANGED_HINT = "Another change to the release came first; run the command again."
VERIFYING_HINT = (
    f"Ravenstash is still checking the file; delete it once `{COMMAND} code release view` shows it."
)


# ── Fields ───────────────────────────────────────────────────────────────────

ASSET_FIELDS = fields.field_set(
    "release-asset",
    {
        "contentType": fields.key("content_type"),
        "createdAt": fields.key("created_at"),
        "digest": lambda a: f"sha256:{a['sha256']}" if a.get("sha256") else None,
        "downloadCount": lambda a: a.get("download_count") or 0,
        "id": fields.key("id"),
        "label": lambda a: a.get("label") or "",
        "name": fields.key("name"),
        "size": fields.key("size"),
        "state": lambda a: fields.upper(a.get("state")),
        "updatedAt": fields.key("updated_at"),
        "url": fields.key("browser_download_url"),
    },
)

RELEASE_FIELDS = fields.field_set(
    "release",
    {
        "assets": lambda r: [ASSET_FIELDS.project(asset) for asset in r.get("assets") or []],
        "author": lambda r: fields.person(r.get("author")),
        "body": lambda r: r.get("body") or "",
        "createdAt": fields.key("created_at"),
        "id": fields.key("id"),
        "isDraft": lambda r: bool(r.get("draft")),
        "isLatest": lambda r: bool(r.get("latest")),
        "isPrerelease": lambda r: bool(r.get("prerelease")),
        "name": lambda r: r.get("name") or "",
        "publishedAt": fields.key("published_at"),
        "tagName": fields.key("tag_name"),
        "targetCommitish": fields.key("target_commitish"),
        "url": fields.key("html_url"),
    },
)


# ── Shared ───────────────────────────────────────────────────────────────────


def tag_path(context: RepoContext, tag: str) -> str:
    """``.../releases/tags/<tag>``: a tag may hold ``/``, so each part is one segment."""
    try:
        return context.path("releases", "tags", *tag.split("/"))
    except ValueError:
        raise UsageError(f'"{tag}" is not a valid tag name.') from None


def find_release(context: RepoContext, tag: str | None) -> dict[str, Any]:
    """The release of *tag*, or the latest release without one."""
    path = tag_path(context, tag) if tag else context.path("releases", "latest")
    try:
        return context.client.get(path).json()
    except ApiError as exc:
        translated = errors.from_api_error(exc)
        if exc.status_code == 404:
            translated.message = (
                f"Release {tag} was not found in {context.full_name}."
                if tag
                else f"{context.full_name} has no published release."
            )
            translated.hint = f"List the releases with `{COMMAND} code release list`."
        raise translated from exc


def _update(context: RepoContext, release: dict[str, Any], patch: dict[str, Any]) -> dict:
    try:
        return context.client.patch(context.path("releases", release["id"]), json=patch).json()
    except ApiError as exc:
        raise discussion.with_hint(exc, CHANGED_HINT) from exc


def _kind(release: dict[str, Any]) -> str:
    if release.get("draft"):
        return "Draft"
    if release.get("latest"):
        return "Latest"
    if release.get("prerelease"):
        return "Pre-release"
    return ""


def _title(release: dict[str, Any]) -> str:
    return str(release.get("name") or release.get("tag_name") or "")


def _make_latest(latest: bool | None) -> str | None:
    if latest is None:
        return None
    return "true" if latest else "false"


def _emit(release: dict[str, Any]) -> None:
    if output.is_json():
        fields.print_json(RELEASE_FIELDS.project(release))
    else:
        output.value(str(release.get("html_url") or release.get("tag_name")), key="url")


def _notes(notes: str | None, notes_file: str | None) -> str | None:
    return discussion.body_text(notes, notes_file, body_flag="--notes", file_flag="--notes-file")


def _upload_all(
    context: RepoContext,
    release: dict[str, Any],
    files: list[release_files.LocalFile],
    *,
    clobber: bool,
) -> list[dict[str, Any]]:
    existing = {str(asset.get("name")): asset for asset in release.get("assets") or []}
    taken = [item.name for item in files if item.name in existing]
    if taken and not clobber:
        raise CodeError(
            f"Release {release['tag_name']} already has {', '.join(taken)}.",
            code="AssetExists",
            hint="Pass --clobber to replace them.",
        )
    uploaded = []
    for item in files:
        if item.name in existing:
            _delete_asset(context, release, existing[item.name])
        uploaded.append(release_files.upload(context, release, item))
    return uploaded


def _delete_asset(context: RepoContext, release: dict[str, Any], asset: dict[str, Any]) -> None:
    try:
        context.client.delete(release_files.assets_path(context, release, asset["id"]))
    except ApiError as exc:
        raise discussion.with_hint(exc, VERIFYING_HINT) from exc


# ── create ───────────────────────────────────────────────────────────────────


def _generated(
    context: RepoContext, tag: str, target: str | None, start_tag: str | None
) -> dict[str, Any]:
    payload = {"tag_name": tag, "target_commitish": target, "previous_tag_name": start_tag}
    return context.client.post(
        context.path("releases", "generate-notes"),
        json={key: value for key, value in payload.items() if value is not None},
    ).json()


def _prompt_notes(context: RepoContext, tag: str, target: str | None) -> str:
    output.err_console.print("Release notes:", markup=False, highlight=False)
    for index, label in enumerate(
        ("Write my own", "Write using generated notes as template", "Leave blank"), start=1
    ):
        output.err_console.print(f"  {index}. {label}", markup=False, highlight=False)
    chosen = typer.prompt("Choice", default=1, type=int, err=True)
    if chosen == 1:
        return edit_text("")
    if chosen == 2:
        return edit_text(str(_generated(context, tag, target, None).get("body") or ""))
    if chosen == 3:
        return ""
    raise UsageError("Choose 1, 2, or 3.")


@app.command("create")
@code_command
def release_create(
    tag: str | None = typer.Argument(None, metavar="[TAG]", help="The release's tag."),
    files: list[str] | None = typer.Argument(
        None, metavar="[FILES]...", help="Files to upload; FILE#LABEL sets a display label."
    ),
    title: str | None = typer.Option(None, "--title", "-t", help="Release title."),
    notes: str | None = typer.Option(None, "--notes", "-n", help="Release notes."),
    notes_file: str | None = typer.Option(
        None,
        "--notes-file",
        "-F",
        help='Read release notes from a file ("-" reads standard input).',
    ),
    generate_notes: bool = typer.Option(
        False, "--generate-notes", help="Generate the title and notes from merged pull requests."
    ),
    notes_start_tag: str | None = typer.Option(
        None, "--notes-start-tag", help="Tag to use as the starting point for generated notes."
    ),
    draft: bool = typer.Option(
        False, "--draft", "-d", help="Save the release as a draft instead of publishing it."
    ),
    prerelease: bool = typer.Option(
        False, "--prerelease", "-p", help="Mark the release as a prerelease."
    ),
    latest: str | None = flag_option(
        "--latest",
        'Mark this release as "Latest" (default: by date and version); =false never.',
    ),
    target: str | None = typer.Option(
        None, "--target", help="Target branch or full commit SHA (default: the default branch)."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Create a new release, and upload files to it.

    With files, the release stays a draft until every file is uploaded. A tag
    that does not exist yet is created from --target when the release is
    published.
    """
    if notes_start_tag and not generate_notes:
        raise UsageError("--notes-start-tag goes with --generate-notes.")
    text = _notes(notes, notes_file)
    local = release_files.local_files(files or [])
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    if tag is None:
        if not interactive():
            raise UsageError("Without a terminal, pass the release's tag.")
        tag = str(typer.prompt("Tag name", err=True)).strip()
        if not tag:
            raise UsageError("The release needs a tag.")
    generated: dict[str, Any] = {}
    if generate_notes:
        generated = _generated(context, tag, target, notes_start_tag)
    elif interactive() and title is None and text is None:
        title = str(typer.prompt("Title (optional)", default="", err=True)) or None
        text = _prompt_notes(context, tag, target)
    body = "\n\n".join(part for part in (text, generated.get("body")) if part)
    payload: dict[str, Any] = {
        "tag_name": tag,
        "name": title or generated.get("name") or None,
        "body": body or None,
        "draft": draft or bool(local),
        "prerelease": prerelease,
        "make_latest": _make_latest(flag(latest, "--latest")),
        "target_commitish": target,
    }
    release = context.client.post(
        context.path("releases"),
        json={key: value for key, value in payload.items() if value is not None},
    ).json()
    if local:
        try:
            _upload_all(context, release, local, clobber=False)
        except CodeError:
            output.warn(
                f"Release {tag} was saved as a draft. Upload the rest with "
                f"`{COMMAND} code release upload {tag} FILE...`"
                + (
                    ""
                    if draft
                    else f", then publish it with `{COMMAND} code release edit {tag} --draft=false`."
                )
            )
            raise
        if not draft:
            release = _update(context, release, {"draft": False})
        else:
            release = context.client.get(context.path("releases", release["id"])).json()
    _emit(release)


app.command("new", hidden=True)(release_create)


# ── list ─────────────────────────────────────────────────────────────────────


@app.command("list")
@code_command
def release_list(
    limit: int = paging.limit_option(noun="releases"),
    exclude_drafts: bool = typer.Option(False, "--exclude-drafts", help="Exclude draft releases."),
    exclude_pre_releases: bool = typer.Option(
        False, "--exclude-pre-releases", help="Exclude pre-releases."
    ),
    order: str = typer.Option(
        "desc", "--order", "-O", help="Order of releases returned: asc or desc."
    ),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """List releases in a Git repository, newest first."""
    selection = fields.selection(json_fields, RELEASE_FIELDS)
    choice(order, "--order", ORDERS)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    path = context.path("releases")
    if order == "desc" and not exclude_drafts and not exclude_pre_releases:
        releases = paging.list_items(context.client, path, limit=limit)
    else:
        releases = paging.filtered_items(
            context.client,
            path,
            # Oldest first needs every release: the server lists the newest first.
            limit=None if order == "asc" else limit,
            keep=lambda release: (
                not (exclude_drafts and release.get("draft"))
                and not (exclude_pre_releases and release.get("prerelease"))
            ),
        )
        if order == "asc":
            releases.reverse()
        releases = releases[:limit]
    if selection.active:
        selection.emit_list(releases)
        return
    if not releases:
        output.note(f"No releases found in {context.full_name}.")
        return
    listing(
        ["TITLE", "TYPE", "TAG NAME", "PUBLISHED"],
        [
            [
                _title(release),
                _kind(release),
                str(release.get("tag_name") or ""),
                time_cell(release.get("published_at") or release.get("created_at")),
            ]
            for release in releases
        ],
    )


app.command("ls", hidden=True)(release_list)


# ── view ─────────────────────────────────────────────────────────────────────


def _print_release(release: dict[str, Any]) -> None:
    print_line(_title(release), style="bold")
    kind = _kind(release)
    verb = "created" if release.get("draft") else "released"
    when = release.get("created_at") if release.get("draft") else release.get("published_at")
    author = discussion.login(release.get("author"))
    print_line(f"{kind + ' • ' if kind else ''}{author} {verb} this {fuzzy_ago(when)}")
    print_line()
    print_text(str(release.get("body") or "No release notes."))
    assets = release.get("assets") or []
    if assets:
        print_line()
        print_line("Assets", style="bold")
        rows = []
        for asset in assets:
            state = "" if asset.get("state") == "ready" else str(asset.get("state") or "")
            rows.append(
                [str(asset.get("name")), output.decimal_bytes(int(asset.get("size") or 0)), state]
            )
        listing(["NAME", "SIZE", "STATE"], rows)
    if release.get("html_url"):
        print_line()
        print_line(f"View on Ravenstash: {release['html_url']}")


@app.command("view")
@code_command
def release_view(
    tag: str | None = typer.Argument(None, metavar="[TAG]", help="Default: the latest release."),
    web: bool = typer.Option(False, "--web", "-w", help="Open the release in the browser."),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """View information about a release (the latest one without a tag)."""
    selection = fields.selection(json_fields, RELEASE_FIELDS)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    release = find_release(context, tag)
    if web:
        show_web(web_address(release, what=f"release {release['tag_name']}"))
        return
    if selection.active:
        selection.emit(release)
        return
    _print_release(release)


# ── edit ─────────────────────────────────────────────────────────────────────


@app.command("edit")
@code_command
def release_edit(
    tag: str = typer.Argument(..., metavar="TAG", help="The release's tag."),
    title: str | None = typer.Option(None, "--title", "-t", help="Release title."),
    notes: str | None = typer.Option(None, "--notes", "-n", help="Release notes."),
    notes_file: str | None = typer.Option(
        None,
        "--notes-file",
        "-F",
        help='Read release notes from a file ("-" reads standard input).',
    ),
    draft: str | None = flag_option("--draft", "Save the release as a draft; =false publishes it."),
    prerelease: str | None = flag_option(
        "--prerelease", "Mark the release as a prerelease; =false unmarks it."
    ),
    latest: str | None = flag_option("--latest", 'Mark the release as "Latest"; =false never.'),
    new_tag: str | None = typer.Option(None, "--tag", help="The name of the tag."),
    target: str | None = typer.Option(None, "--target", help="Target branch or full commit SHA."),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Edit a release; --draft=false publishes a draft."""
    text = _notes(notes, notes_file)
    patch: dict[str, Any] = {
        "name": title,
        "body": text,
        "draft": flag(draft, "--draft"),
        "prerelease": flag(prerelease, "--prerelease"),
        "make_latest": _make_latest(flag(latest, "--latest")),
        "tag_name": new_tag,
        "target_commitish": target,
    }
    patch = {key: value for key, value in patch.items() if value is not None}
    if not patch:
        raise UsageError(
            "Pass at least one change: --title, --notes, --notes-file, --draft, --prerelease, "
            "--latest, --tag, or --target."
        )
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    release = find_release(context, tag)
    _emit(_update(context, release, patch))


# ── delete ───────────────────────────────────────────────────────────────────


@app.command("delete")
@code_command
def release_delete(
    tag: str = typer.Argument(..., metavar="TAG", help="The release's tag."),
    yes: bool = yes_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Delete a release and its files; its tag, if it has one, stays in the Git repository."""
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    release = find_release(context, tag)
    confirm(f"Delete release {tag} in {context.full_name}?", yes=yes, what="Deleting a release")
    try:
        context.client.delete(context.path("releases", release["id"]))
    except ApiError as exc:
        raise discussion.with_hint(exc, CHANGED_HINT) from exc
    output.success(f"Deleted release {tag}")
    if _tag_exists(release):
        output.note(f"The {tag} tag stays in the Git repository.")


def _tag_exists(release: dict[str, Any]) -> bool:
    """Whether the release's tag is in the Git repository: a draft may have none yet."""
    tag = release.get("tag")
    exists = tag.get("exists") if isinstance(tag, dict) else None
    return exists if isinstance(exists, bool) else not release.get("draft")


# ── upload / download / delete-asset ─────────────────────────────────────────


@app.command("upload")
@code_command
def release_upload(
    tag: str = typer.Argument(..., metavar="TAG", help="The release's tag."),
    files: list[str] = typer.Argument(
        ..., metavar="FILES...", help="Files to upload; FILE#LABEL sets a display label."
    ),
    clobber: bool = typer.Option(
        False, "--clobber", help="Overwrite existing files of the same name."
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Upload files to a release."""
    local = release_files.local_files(files)
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    release = find_release(context, tag)
    uploaded = _upload_all(context, release, local, clobber=clobber)
    if output.is_json():
        fields.print_json([ASSET_FIELDS.project(asset) for asset in uploaded])
        return
    output.success(
        f"Uploaded {len(uploaded)} file{'' if len(uploaded) == 1 else 's'} to release {tag}"
    )


def _download_archive(
    context: RepoContext,
    release: dict[str, Any],
    archive: str,
    *,
    directory: str | None,
    output_file: str | None,
    clobber: bool,
    skip_existing: bool,
    allow_escape_sequences: bool,
) -> None:
    """gh's ``--archive``: the source of the release's tag, as `repo download` gets it."""
    tag_name = str(release["tag_name"])
    link = context.client.get(context.ref_path(ARCHIVE_ROUTES[archive], ref=tag_name)).json()
    label = f"the {archive} archive of {tag_name}"
    if output_file == "-":
        release_files.save(
            str(link["url"]),
            None,
            api_url=context.client.api_url,
            label=label,
            allow_escape_sequences=allow_escape_sequences,
        )
        return
    if output_file:
        destination = Path(output_file)
    else:
        folder = release_files.make_folder(directory or ".")
        destination = folder / release_files.safe_name(str(link.get("filename")))
    if destination.exists():
        if skip_existing:
            return
        if not clobber:
            raise CodeError(
                f"{destination} already exists.",
                code="FileExists",
                hint="Pass --clobber to overwrite it, or --skip-existing.",
            )
    release_files.save(
        str(link["url"]), destination, api_url=context.client.api_url, label=destination.name
    )
    if output.is_json():
        fields.print_json({"files": [str(destination)]})
        return
    output.success(f"Downloaded {destination}")


@app.command("download")
@code_command
def release_download(
    tag: str | None = typer.Argument(None, metavar="[TAG]", help="Default: the latest release."),
    patterns: list[str] | None = typer.Option(
        None, "--pattern", "-p", help="Download only files that match a glob pattern."
    ),
    directory: str | None = typer.Option(
        None, "--dir", "-D", help='The directory to download files into (default ".").'
    ),
    output_file: str | None = typer.Option(
        None, "--output", "-O", help='The file to write a single file to ("-" for standard output).'
    ),
    clobber: bool = typer.Option(
        False, "--clobber", help="Overwrite existing files of the same name."
    ),
    skip_existing: bool = typer.Option(
        False, "--skip-existing", help="Skip downloading when files of the same name exist."
    ),
    archive: str | None = typer.Option(
        None,
        "--archive",
        "-A",
        metavar="FORMAT",
        help="Download the source of the release's tag as an archive: zip or tar.gz.",
    ),
    allow_escape_sequences: bool = typer.Option(
        False,
        "--allow-escape-sequences",
        help="With --output -, print terminal escape sequences of a file as they are.",
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Download the files of a release (the latest one without a tag).

    With --output - on a terminal, escape sequences in a file are neutralized
    unless --allow-escape-sequences.
    """
    if archive is not None:
        choice(archive, "--archive", tuple(ARCHIVE_ROUTES))
        if patterns:
            raise UsageError("Pass either --archive or --pattern, not both.")
    elif tag is None and not patterns:
        raise UsageError("Pass --pattern to download from the latest release, or name its tag.")
    if clobber and skip_existing:
        raise UsageError("Pass either --clobber or --skip-existing, not both.")
    if directory is not None and output_file is not None:
        raise UsageError("Pass either --dir or --output, not both.")
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    release = find_release(context, tag)
    if archive is not None:
        _download_archive(
            context,
            release,
            archive,
            directory=directory,
            output_file=output_file,
            clobber=clobber,
            skip_existing=skip_existing,
            allow_escape_sequences=allow_escape_sequences,
        )
        return
    assets = [
        asset
        for asset in release.get("assets") or []
        if asset.get("state") == "ready"
        and (not patterns or any(fnmatch.fnmatch(str(asset.get("name")), p) for p in patterns))
    ]
    if not assets:
        raise CodeError(
            "No files match the file pattern."
            if patterns
            else f"Release {release['tag_name']} has no files.",
            code=errors.NOT_FOUND,
        )
    if output_file is not None and len(assets) > 1:
        raise UsageError(
            f"{len(assets)} files match; --output takes one.",
            hint="Pass a narrower --pattern, or --dir.",
        )
    folder = release_files.make_folder(directory or ".") if output_file is None else Path()
    saved = []
    for asset in assets:
        name = release_files.safe_name(str(asset.get("name")))
        if output_file == "-":
            release_files.download(
                context, release, asset, None, allow_escape_sequences=allow_escape_sequences
            )
            continue
        destination = Path(output_file) if output_file else folder / name
        if destination.exists():
            if skip_existing:
                continue
            if not clobber:
                raise CodeError(
                    f"{destination} already exists.",
                    code="FileExists",
                    hint="Pass --clobber to overwrite it, or --skip-existing.",
                )
        release_files.download(context, release, asset, destination)
        saved.append(str(destination))
    if output_file == "-":
        return
    if output.is_json():
        fields.print_json({"files": saved})
        return
    if saved:
        output.success(f"Downloaded {', '.join(saved)}")


@app.command("delete-asset")
@code_command
def release_delete_asset(
    tag: str = typer.Argument(..., metavar="TAG", help="The release's tag."),
    asset_name: str = typer.Argument(..., metavar="ASSET-NAME", help="The file's name."),
    yes: bool = yes_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Delete a file of a release."""
    context = select_repository(repo, account=account, profile=profile, feature=FEATURE)
    release = find_release(context, tag)
    asset = next(
        (item for item in release.get("assets") or [] if item.get("name") == asset_name), None
    )
    if asset is None:
        raise CodeError(
            f"Release {tag} has no file named {asset_name}.",
            code=errors.NOT_FOUND,
            hint=f"List its files with `{COMMAND} code release view {tag}`.",
        )
    confirm(
        f"Delete {asset_name} in release {tag} in {context.full_name}?",
        yes=yes,
        what="Deleting a release file",
    )
    _delete_asset(context, release, asset)
    output.success(f"Deleted {asset_name} from release {tag}")
