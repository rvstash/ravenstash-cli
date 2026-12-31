"""`rvs art audit [PATH ...]`."""

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, cast

import typer

from ... import config as cfg_mod
from ... import output
from ...account.commands import ensure_active_account, resolve_account
from ...client import ApiClient
from ...native.pin import display_path, selection_is_pin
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
from .service import (
    has_format,
    merge_packages,
    project_pin,
    repositories_with,
    resolve_option,
    resolve_pin,
    resolve_selection,
    run_audits,
)


if TYPE_CHECKING:
    from ...native.pin import ProjectPin
    from .model import ReadResult
    from .service import LaneTarget, TargetChoice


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
        help="Repository to audit every format against, or mirror for its own format, instead of the target the project pins or the `rvs art select` choice.",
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
        help="Audit the components of a CycloneDX JSON SBOM instead.",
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
    """Audit the dependencies of a project against the repositories it installs from.

    Reads npm, PyPI, Cargo, NuGet, Go, and Composer projects.

    The target of a format is --target, else the one the project pins (`rvs art native init`), else your `rvs art select` choice.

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
    roots = paths or [Path()]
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
                not_audited[kind] += _listed(result)
        found = {
            kind: inputs_mod.FormatInputs(results=[result], requested=bool(kinds))
            for kind, result in listed.items()
            if kind in formats
        }
    else:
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
        _nothing_to_audit(sbom or roots, formats, not_audited)

    reports = [_format_report(kind, found[kind], omitted_kinds) for kind in found]
    discovered: set[AuditFormat] = {
        kind for kind, value in found.items() if kind in OPTIONAL_FORMATS and not value.requested
    }
    if discovered or any(report.packages for report in reports):
        reports, unused = _audit(
            found,
            discovered,
            omitted_kinds,
            target=target,
            account=account,
            profile=profile,
            sbom=sbom is not None,
        )
        for item in unused:
            count = sum(_listed(result) for result in item.inputs.results)
            # An SBOM's components of any format that is not audited are counted.
            if count and (item.known or sbom is not None):
                not_audited[item.format] += count
            if item.known:
                for error in item.inputs.errors:
                    output.note(f"{item.format} was not audited: {error}")
        if not reports:
            left_out = {item.format for item in unused}
            others: tuple[AuditFormat, ...] = tuple(
                kind for kind in formats if kind not in left_out
            )
            _nothing_to_audit(sbom or roots, others, not_audited)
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


def _listed(result: ReadResult) -> int:
    return len(result.packages) + len(result.not_from_registry) + len(result.not_pinned)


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


@dataclass
class _Part:
    """The inputs of one format whose projects pin the same target, or none."""

    format: AuditFormat
    pin: ProjectPin | None
    inputs: inputs_mod.FormatInputs
    choice: TargetChoice | None = None


@dataclass
class _Unused:
    """Inputs of a format that says nothing about this account."""

    format: AuditFormat
    inputs: inputs_mod.FormatInputs
    # Whether the account has the format at all: without it, the audit is the same as if the
    # format did not exist.
    known: bool


def _audit(
    found: dict[AuditFormat, inputs_mod.FormatInputs],
    discovered: set[AuditFormat],
    omitted_kinds: frozenset[str],
    *,
    target: str | None,
    account: str | None,
    profile: str | None,
    sbom: bool,
) -> tuple[list[FormatReport], list[_Unused]]:
    """Audit every input against its target: one report for each format and target.

    Not every account has every format. One that was only *discovered* in the project fails
    nobody's audit while the project names no target and the account has no repository of it.
    """
    try:
        account_ref = str(resolve_account(account, profile)["ref"]) if account else None
        profile_name, selected = ensure_active_account(profile, account_ref)
        client = ApiClient.from_profile(profile_name)
        parts = [
            _Part(kind, pin, inputs)
            for kind, value in found.items()
            for pin, inputs in _by_pin(kind, value, profile_name)
        ]
        unused = _choose_targets(
            client,
            parts,
            discovered,
            omitted_kinds,
            profile_name=profile_name,
            account_ref=selected.account_ref,
            target=target,
            sbom=sbom,
        )
    except SystemExit as exc:
        # Sign-in, account, and --target problems stop the audit before it
        # runs: that is an incomplete audit (2), never "findings" (1).
        if exc.code == 1:
            raise SystemExit(EXIT_INCOMPLETE) from exc
        raise
    left_out = {id(item.inputs) for item in unused}
    reports: list[FormatReport] = []
    lanes: list[tuple[FormatReport, LaneTarget]] = []
    for part in _merged([part for part in parts if id(part.inputs) not in left_out]):
        report = _format_report(part.format, part.inputs, omitted_kinds)
        reports.append(report)
        if part.choice is None or not report.packages:
            continue
        if part.choice.target is None:
            report.errors.append(str(part.choice.error))
            continue
        report.target, report.target_source = part.choice.target, part.choice.source
        output.note(
            f"{part.format}: {', '.join(report.sources)} -> {report.target.display} "
            f"({plural(len(report.packages), 'package')})"
        )
        lanes.append((report, report.target))
    if lanes:
        outcomes = run_audits(
            client, [(report.format, lane, report.packages) for report, lane in lanes]
        )
        for (report, _lane), outcome in zip(lanes, outcomes, strict=True):
            report.result = outcome.result
            report.errors.extend(outcome.errors)
    return reports, unused


def _choose_targets(
    client: ApiClient,
    parts: list[_Part],
    discovered: set[AuditFormat],
    omitted_kinds: frozenset[str],
    *,
    profile_name: str,
    account_ref: str,
    target: str | None,
    sbom: bool,
) -> list[_Unused]:
    """Give each part with packages its target, and return the parts to leave out."""
    pending = [
        part
        for part in parts
        if _format_report(part.format, part.inputs, omitted_kinds).packages
        or (part.format in discovered and part.pin is None)
    ]
    option: dict[AuditFormat, TargetChoice] = {}
    if target is not None and pending:
        asked = {part.format for part in pending}
        kinds: list[AuditFormat] = [kind for kind in AUDIT_FORMATS if kind in asked]
        option = resolve_option(client, target, account_ref, kinds)
    unused: list[_Unused] = []
    for part in pending:
        kind = part.format
        part.choice = option.get(kind) or _project_target(
            client, profile_name, account_ref, kind, part.pin, sbom=sbom
        )
        if (
            part.choice.error
            and part.choice.source != "pin"
            and kind in discovered
            and not repositories_with(client, account_ref, kind)
        ):
            known = has_format(client, account_ref, kind)
            if not known or len(parts) > 1:
                unused.append(_Unused(kind, part.inputs, known))
    return unused


def _merged(parts: list[_Part]) -> list[_Part]:
    """Audit projects together that have one target, whether they pin it or it is selected."""
    merged: dict[tuple[object, ...], _Part] = {}
    for part in parts:
        choice = part.choice
        if choice is None:
            key: tuple[object, ...] = (part.format, part.pin and part.pin.target)
        elif choice.target is None:
            key = (part.format, choice.error)
        else:
            key = (part.format, choice.target.kind, choice.target.ref)
        first = merged.setdefault(key, part)
        if first is part:
            continue
        first.inputs.results.extend(part.inputs.results)
        first.inputs.failures.extend(part.inputs.failures)
        if choice is not None and choice.source == "pin":
            first.choice = choice
    return list(merged.values())


def _by_pin(
    kind: AuditFormat, found: inputs_mod.FormatInputs, profile_name: str
) -> list[tuple[ProjectPin | None, inputs_mod.FormatInputs]]:
    """Split the inputs of a format by the target that the project of each one pins."""
    pins: dict[Path | None, ProjectPin | None] = {}
    parts: dict[object, tuple[ProjectPin | None, inputs_mod.FormatInputs]] = {}

    def part_of(folder: Path | None) -> inputs_mod.FormatInputs:
        if folder not in pins:
            pins[folder] = project_pin(kind, folder, profile_name)
        pin = pins[folder]
        empty = inputs_mod.FormatInputs(requested=found.requested)
        return parts.setdefault(pin and pin.target, (pin, empty))[1]

    for result in found.results:
        part_of(result.folder).results.append(result)
    for failure in found.failures:
        part_of(failure.folder).failures.append(failure)
    return list(parts.values())


def _project_target(
    client: ApiClient,
    profile_name: str,
    account_ref: str,
    kind: AuditFormat,
    pin: ProjectPin | None,
    *,
    sbom: bool,
) -> TargetChoice:
    """The target that the project pins, or else the selection."""
    if pin is None:
        return resolve_selection(
            client, profile_name=profile_name, account_ref=account_ref, kind=kind, sbom=sbom
        )
    choice = resolve_pin(client, account_ref=account_ref, kind=kind, pin=pin)
    saved = cfg_mod.selected_artifact_target(
        profile_name, account_ref, cast("cfg_mod.Format", kind)
    )
    if choice.target is not None and saved is not None and not selection_is_pin(saved, pin):
        output.note(
            f"{kind}: using {choice.target.display}, the target this project pins in "
            f"{display_path(pin.source.path)}, instead of your selection {saved.display_selector}."
        )
    return choice


def _nothing_to_audit(
    source: Path | list[Path], formats: tuple[AuditFormat, ...], not_audited: Counter[str]
) -> NoReturn:
    """Say that an SBOM, or the project folders, have nothing of *formats*."""
    # Not every account has the optional formats, so only their projects hear of them.
    common: tuple[AuditFormat, ...] = tuple(
        kind for kind in formats if kind not in OPTIONAL_FORMATS
    )
    if isinstance(source, Path):
        formats = common or formats
        others = ", ".join(f"{kind} {count}" for kind, count in sorted(not_audited.items()))
        output.fatal(
            f"Nothing to audit: {source} has no {joined(formats, 'or')} components"
            + (f" (it has: {others})." if others else "."),
            exit_code=EXIT_INCOMPLETE,
        )
    folders = [root for root in source if root.is_dir()]
    below = [path for root in folders for path in inputs_mod.lockfiles_below(root, formats)]
    present = {*common, *inputs_mod.optional_formats_in(folders, below)}
    formats = tuple(kind for kind in formats if kind in present)
    where = ", ".join(str(root) for root in source)
    message = (
        f"Nothing to audit: no {joined(formats, 'or')} lockfile or installed packages in {where}."
    )
    if below:
        message += (
            " Lockfiles in subfolders: "
            + ", ".join(str(path) for path in below)
            + ". Pass --recursive or the folder to audit."
        )
    output.fatal(message, exit_code=EXIT_INCOMPLETE)
