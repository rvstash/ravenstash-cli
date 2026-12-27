"""`rvs art audit [PATH ...]`."""

from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, cast

import typer

from ... import output
from ...account.commands import ensure_active_account, resolve_account
from ...client import ApiClient
from ..formats import OPTIONAL_FORMATS, joined
from . import inputs as inputs_mod
from .model import AUDIT_FORMATS, AuditFormat, ReaderError
from .report import (
    EXIT_INCOMPLETE,
    FAIL_ON_CHOICES,
    FormatReport,
    exit_status,
    plural,
    render,
)
from .sbom import read_cyclonedx
from .service import merge_packages, repositories_with, resolve_targets, run_audits


if TYPE_CHECKING:
    from .model import ReadResult
    from .service import LaneTarget


_OMIT_CHOICES = ("dev", "optional")


def audit(
    paths: list[Path] | None = typer.Argument(
        None,
        help="Project folders to audit (default: the current folder). A file is read as a lockfile.",
        show_default=False,
    ),
    target: str | None = typer.Option(
        None,
        "--target",
        "-t",
        help="Repository to audit every format against, or mirror for its own format, instead of the `rvs art select` choices.",
    ),
    kinds: list[str] | None = typer.Option(
        None,
        "--format",
        "-f",
        help=f"Audit only these formats: {' | '.join(AUDIT_FORMATS)}. Repeat or use commas.",
    ),
    lockfiles: list[Path] | None = typer.Option(
        None,
        "--lockfile",
        help="Read this lockfile or requirements file (*.txt, *.in); repeatable. Its format is not discovered.",
    ),
    sbom: Path | None = typer.Option(
        None,
        "--sbom",
        help="Audit the npm, PyPI, and Composer components of a CycloneDX JSON SBOM instead.",
    ),
    env: bool = typer.Option(
        False, "--env", help="Audit installed packages even when a lockfile exists."
    ),
    python: str | None = typer.Option(
        None,
        "--python",
        help="Python environment to read: a virtual environment folder or an interpreter.",
    ),
    recursive: bool = typer.Option(
        False,
        "--recursive",
        "-r",
        help="Also audit lockfiles in subfolders (skips node_modules, .venv, venv, .git, ...).",
    ),
    omit: list[str] | None = typer.Option(
        None, "--omit", help="Leave out dependencies of this kind: dev | optional."
    ),
    fail_on: str | None = typer.Option(
        None,
        "--fail-on",
        help="Exit 1 only for findings at or above: critical | high | moderate | low; "
        "blocked for blocked versions only; none to only report.",
    ),
    account: str | None = typer.Option(
        None, "--account", help="Typed account handle (user:USERNAME or org:HANDLE)."
    ),
    profile: str | None = typer.Option(None, "--profile", "-p"),
) -> None:
    """Audit a project's npm, PyPI, and Composer dependencies against the selected repositories.

    Reads lockfiles, installed packages, or a CycloneDX SBOM and sends only package names and versions.

    Exit status: 0 without failing findings, 1 with findings (see --fail-on), 2 when a format could not be audited.
    """
    formats = _audit_formats(kinds)
    omitted_kinds = _omit(omit)
    if fail_on is not None and fail_on not in FAIL_ON_CHOICES:
        output.fatal(f"--fail-on must be one of {', '.join(FAIL_ON_CHOICES)}.", exit_code=2)
    if sbom is not None and (paths or lockfiles or env or recursive or python):
        output.fatal(
            "--sbom replaces folder discovery; do not combine it with paths, --lockfile, "
            "--env, --python, or --recursive.",
            exit_code=2,
        )

    not_audited: Counter[str] = Counter()
    found: dict[AuditFormat, inputs_mod.FormatInputs]
    if sbom is not None:
        try:
            contents = read_cyclonedx(sbom)
        except ReaderError as exc:
            output.fatal(str(exc), exit_code=EXIT_INCOMPLETE)
        not_audited = contents.not_audited
        listed = {
            kind: result
            for kind, result in contents.results.items()
            if result.packages or result.not_from_registry or result.not_pinned
        }
        for kind, result in listed.items():
            if kind not in formats:
                # Components of a format --format leaves out are counted, not dropped.
                not_audited[kind] += (
                    len(result.packages) + len(result.not_from_registry) + len(result.not_pinned)
                )
        found = {
            kind: inputs_mod.FormatInputs(results=[result], requested=bool(kinds))
            for kind, result in listed.items()
            if kind in formats
        }
        if not found:
            others = ", ".join(f"{kind} {count}" for kind, count in sorted(not_audited.items()))
            output.fatal(
                f"Nothing to audit: {sbom} has no {joined(formats, 'or')} components"
                + (f" (it has: {others})." if others else "."),
                exit_code=EXIT_INCOMPLETE,
            )
    else:
        roots = paths or [Path()]
        options = inputs_mod.Options(
            formats=formats,
            env=env,
            python=python,
            recursive=recursive,
            explicit_formats=bool(kinds),
        )
        try:
            collected = inputs_mod.collect(roots, lockfiles or [], options)
        except ReaderError as exc:
            output.fatal(str(exc), exit_code=EXIT_INCOMPLETE)
        found = {kind: value for kind, value in collected.items() if value.found}
        if not found:
            _nothing_to_audit(roots, formats)

    reports = [_format_report(kind, found[kind], omitted_kinds) for kind in found]
    pending = [report for report in reports if report.packages]
    if pending:
        maybe_unused: set[AuditFormat] = {
            kind
            for kind, value in found.items()
            if kind in OPTIONAL_FORMATS and not value.requested and len(found) > 1
        }
        for unused in _audit(
            pending, maybe_unused, target=target, account=account, profile=profile
        ):
            reports.remove(unused)
            not_audited[unused.format] += (
                len(unused.packages) + len(unused.not_from_registry) + len(unused.not_pinned)
            )
    status = exit_status(reports, fail_on)
    render(reports, not_audited=not_audited, status=status)
    raise typer.Exit(status)


def _audit_formats(kinds: list[str] | None) -> tuple[AuditFormat, ...]:
    requested: list[AuditFormat] = []
    for value in kinds or []:
        for item in value.split(","):
            item = item.strip()
            if item not in AUDIT_FORMATS:
                output.fatal(
                    f"rvs art audit reads {joined(AUDIT_FORMATS)} projects, not '{item}'.",
                    exit_code=2,
                )
            if item not in requested:
                requested.append(cast("AuditFormat", item))
    return tuple(requested) or AUDIT_FORMATS


def _omit(values: list[str] | None) -> frozenset[str]:
    result: set[str] = set()
    for value in values or []:
        for item in value.split(","):
            item = item.strip()
            if item not in _OMIT_CHOICES:
                output.fatal(
                    f"--omit accepts {', '.join(_OMIT_CHOICES)}, not '{item}'.", exit_code=2
                )
            result.add(item)
    return frozenset(result)


def _format_report(
    kind: AuditFormat, found: inputs_mod.FormatInputs, omitted_kinds: frozenset[str]
) -> FormatReport:
    results: list[ReadResult] = found.results
    merged = merge_packages(kind, (item for result in results for item in result.packages))
    kept = [item for item in merged if not item.omitted(omitted_kinds)]
    return FormatReport(
        format=kind,
        sources=[result.source for result in results],
        packages=kept,
        omitted=len(merged) - len(kept),
        not_from_registry=[item for result in results for item in result.not_from_registry],
        not_pinned=[item for result in results for item in result.not_pinned],
        notes=[note for result in results for note in result.notes],
        errors=list(found.errors),
    )


def _audit(
    reports: list[FormatReport],
    maybe_unused: set[AuditFormat],
    *,
    target: str | None,
    account: str | None,
    profile: str | None,
) -> list[FormatReport]:
    """Fill in *reports*, and return those that say nothing about this account.

    Not every account has every format. One of *maybe_unused* that was only discovered in the
    project fails nobody's audit while the account has no repository of that format.
    """
    try:
        account_ref = str(resolve_account(account, profile)["ref"]) if account else None
        profile_name, selected = ensure_active_account(profile, account_ref)
        client = ApiClient.from_profile(profile_name)
        targets, errors = resolve_targets(
            client,
            profile_name=profile_name,
            account_ref=selected.account_ref,
            formats=[report.format for report in reports],
            target=target,
        )
    except SystemExit as exc:
        # Sign-in, account, and --target problems stop the audit before it
        # runs: that is an incomplete audit (2), never "findings" (1).
        if exc.code == 1:
            raise SystemExit(EXIT_INCOMPLETE) from exc
        raise
    lanes: list[tuple[AuditFormat, LaneTarget, list]] = []
    unused: list[FormatReport] = []
    for report in reports:
        report.target = targets.get(report.format)
        if (
            report.format in errors
            and report.format in maybe_unused
            and not repositories_with(client, selected.account_ref, report.format)
        ):
            unused.append(report)
            continue
        if report.format in errors:
            report.errors.append(errors[report.format])
            continue
        assert report.target is not None
        output.note(
            f"{report.format}: {', '.join(report.sources)} -> {report.target.display} "
            f"({plural(len(report.packages), 'package')})"
        )
        lanes.append((report.format, report.target, report.packages))
    if not lanes:
        return unused
    outcomes = run_audits(client, lanes)
    for report in reports:
        outcome = outcomes.get(report.format)
        if outcome is not None:
            report.result = outcome.result
            report.errors.extend(outcome.errors)
    return unused


def _nothing_to_audit(roots: list[Path], formats: tuple[AuditFormat, ...]) -> None:
    folders = [root for root in roots if root.is_dir()]
    below = [path for root in folders for path in inputs_mod.lockfiles_below(root)]
    where = ", ".join(str(root) for root in roots)
    kinds = joined(formats, "or")
    message = f"Nothing to audit: no {kinds} lockfile or installed packages in {where}."
    if below:
        message += (
            " Lockfiles in subfolders: "
            + ", ".join(str(path) for path in below)
            + ". Pass --recursive or the folder to audit."
        )
    output.fatal(message, exit_code=EXIT_INCOMPLETE)
