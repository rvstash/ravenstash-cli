"""`rvs art package publish`: check a package, ask, and upload it."""

import json
import tempfile
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import click
import typer

from ... import output
from ...publishing import PublishItem, clean_display, confirm_context
from ...subprocesses import terminate_after_cleanup
from ..formats import joined
from ..routing import registry_address
from ..targets import registry_context
from .composer import ComposerPublisher
from .go import GoPublisher
from .model import PackageError, PackagePublisher, PreparedPackage, UploadError


if TYPE_CHECKING:
    from .upload import Digest


PUBLISHERS: tuple[PackagePublisher, ...] = (GoPublisher(), ComposerPublisher())
_FORMATS = tuple(publisher.kind for publisher in PUBLISHERS)
# The formats rvs publishes with their own tool, and the command that does it.
_NATIVE_PUBLISH = {
    "pypi": "rvs uv publish",
    "npm": "rvs npm publish",
    "maven": "rvs mvn deploy",
    "cargo": "rvs cargo publish",
    "nuget": "rvs dotnet nuget push",
}


def choose_publisher(source: Path, kind: str | None) -> PackagePublisher:
    """Return the publisher for *kind*, or for the format that *source* shows."""
    if kind is not None:
        kind = kind.strip().lower()
        for publisher in PUBLISHERS:
            if publisher.kind == kind:
                return publisher
        if command := _NATIVE_PUBLISH.get(kind):
            raise PackageError(f"Publish {kind} packages with `{command}`.")
        raise PackageError(f"--format must be {joined(_FORMATS, 'or')}.")
    if source.is_dir():
        found = [item for item in PUBLISHERS if (source / item.manifest).is_file()]
    else:
        names = _member_names(source)
        found = [item for item in PUBLISHERS if item.recognizes_archive(names)]
    if len(found) == 1:
        return found[0]
    if found:
        kinds = joined(tuple(item.kind for item in found))
        raise PackageError(f"{source} looks like a package of {kinds}. Choose one with --format.")
    manifests = joined(tuple(item.manifest for item in PUBLISHERS), "or")
    raise PackageError(f"{source} has no {manifests}, so rvs cannot tell its format.")


def _member_names(source: Path) -> list[str]:
    try:
        with zipfile.ZipFile(source) as archive:
            return archive.namelist()
    except (OSError, zipfile.BadZipFile) as exc:
        raise PackageError(f"{source} is not a readable ZIP file.") from exc


def _item(kind: str, package: PreparedPackage, checked: Digest) -> PublishItem:
    files = "1 file" if package.file_count == 1 else f"{package.file_count:,} files"
    return PublishItem(
        f"{kind.capitalize()} {package.name} {package.version}",
        (f"{output.decimal_bytes(checked.size)}, {files} in the archive", *package.notes),
        1,
    )


def publish(
    path: Path = typer.Argument(
        ..., metavar="PATH", help="The package's directory, or its ZIP file."
    ),
    version: str | None = typer.Option(
        None, "--version", help="Version to publish; Go versions start with `v`."
    ),
    kind: str | None = typer.Option(
        None,
        "--format",
        "-f",
        help=f"Package format: {' | '.join(_FORMATS)}; needed only when PATH fits several.",
    ),
    repo: str | None = typer.Option(
        None,
        "--target",
        "-t",
        help=(
            "Repository (namespace/repository or in/ar_...); defaults to the target chosen "
            "with `rvs art select`."
        ),
    ),
    account: str | None = typer.Option(None, "--account"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Publish without asking."),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Publish a Go module or a Composer package, whose own tools cannot publish.

    Publishing the same file again does no harm. A published version never changes.
    """
    if not path.exists():
        output.fatal(f"{path} does not exist.")
    with (
        terminate_after_cleanup(),
        tempfile.TemporaryDirectory(prefix="rvs-publish-") as temp_dir,
    ):
        try:
            publisher = choose_publisher(path, kind)
            package = publisher.prepare(path, version, Path(temp_dir))
            _publish(publisher.kind, package, repo=repo, profile=profile, yes=yes)
        except (PackageError, UploadError, OSError) as exc:
            output.fatal_exception(exc)


def _publish(
    kind: str, package: PreparedPackage, *, repo: str | None, profile: str | None, yes: bool
) -> None:
    # Imported here: it loads the HTTP client, which `rvs` starts without.
    from .upload import digest, upload

    # One open file from the checksum to the upload, so both see the same bytes.
    with package.archive.open("rb") as stream:
        checked = digest(stream)
        context = registry_context(
            kind=kind,
            target=repo,
            profile=profile,
            require_private=True,
            operations=("publish",),
        )
        if context.push_base_url is None:
            output.fatal(f"'{context.target.display_selector}' is read-only.")
        confirm_context(context, [_item(kind, package, checked)], yes=yes)
        base = registry_address(kind, context.push_base_url, context.native_path, publish=True)
        try:
            result = upload(f"{base}/{package.upload_path}", context.token, stream, checked)
        except UploadError as exc:
            if exc.status_code in {402, 403, 413}:
                from ..usage import print_limit_hint

                print_limit_hint(context.profile_name, context.account_ref, publishing=True)
            raise
    if output.is_json():
        click.echo(
            json.dumps(
                {
                    "result": result,
                    "target": context.target.display_selector,
                    "format": kind,
                    "package": package.name,
                    "version": package.version,
                    "sha256": checked.sha256,
                    "size": checked.size,
                    "file_count": package.file_count,
                    "lines": list(package.published_lines),
                }
            )
        )
        return
    name = clean_display(f"{package.name}@{package.version}")
    where = f"'{context.target.display_selector}'"
    if result == "published":
        output.success(f"Published {name} to {where}.")
    else:
        output.success(f"{name} is already in {where}, with the same content.")
    for line in package.published_lines:
        output.value(line)
