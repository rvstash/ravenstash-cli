"""Render audit results and decide the exit status."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ... import output
from .service import normalized_name


if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from .model import AuditFormat, Package, Skipped
    from .service import LaneTarget


FAIL_ON_CHOICES = ("critical", "high", "moderate", "low", "blocked", "none")
# Server severities; `medium` is npm's `moderate`, and an unrated finding counts as moderate.
_SEVERITY_RANK = {"critical": 4, "high": 3, "moderate": 2, "medium": 2, "unknown": 2, "low": 1}
_UNCHECKED = ("checking", "check_incomplete", "not_checked")
_STALE_AFTER = timedelta(hours=24)
_LISTED_NAMES = 8
EXIT_FINDINGS = 1
EXIT_INCOMPLETE = 2


@dataclass
class FormatReport:
    """Everything known about the inputs of one format that share a target."""

    format: AuditFormat
    sources: list[str] = field(default_factory=list)
    target: LaneTarget | None = None
    # Where the target comes from: `option`, `pin`, or `selection`.
    target_source: str | None = None
    # Packages sent, after deduplication and --omit.
    packages: list[Package] = field(default_factory=list)
    omitted: int = 0
    not_from_registry: list[Skipped] = field(default_factory=list)
    not_pinned: list[Skipped] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    result: dict[str, Any] | None = None

    def package_results(self) -> list[dict[str, Any]]:
        if self.result is None:
            return []
        local = {
            (normalized_name(self.format, item.name), item.version): item for item in self.packages
        }
        merged: list[dict[str, Any]] = []
        for entry in self.result.get("packages") or []:
            version = str(entry.get("version") or "")
            # The name as sent first: the server's normalized name may differ in case.
            flags = next(
                (
                    local[key]
                    for key in (
                        (normalized_name(self.format, str(name)), version)
                        for name in (entry.get("name"), entry.get("normalized_name"))
                        if name
                    )
                    if key in local
                ),
                None,
            )
            merged.append(
                {
                    **entry,
                    "dev": flags.dev if flags else False,
                    "optional": flags.optional if flags else False,
                }
            )
        return merged


def severity_label(value: object) -> str:
    label = str(value or "unknown").lower()
    return "moderate" if label == "medium" else label


def _severity_rank(value: object) -> int:
    return _SEVERITY_RANK.get(str(value or "unknown").lower(), _SEVERITY_RANK["unknown"])


def _is_allowed(finding: dict[str, Any]) -> bool:
    """Whether an allow rule or release accepted this finding.

    A package decision of ``allowed`` only says policy lets the version install;
    its findings still count, as they do for ``npm audit``.
    """
    return finding.get("allowed") is True


def _unchecked(package: dict[str, Any]) -> bool:
    """Not checked yet or not by this plan; a version the target does not serve
    is counted as not served instead."""
    return package.get("check_status") in _UNCHECKED and package.get("source") != "not_served"


def _findings(package: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in package.get("findings") or [] if isinstance(item, dict)]


def exit_status(reports: Sequence[FormatReport], fail_on: str | None) -> int:
    """Follow npm audit and pip-audit: findings exit 1, an incomplete audit exits 2."""
    if any(report.errors for report in reports):
        return EXIT_INCOMPLETE
    if fail_on == "none":
        return 0
    for report in reports:
        for package in report.package_results():
            if fail_on == "blocked":
                if package.get("decision") == "blocked":
                    return EXIT_FINDINGS
                continue
            for finding in _findings(package):
                if _is_allowed(finding):
                    continue
                if (
                    fail_on is None
                    or _severity_rank(finding.get("severity")) >= _SEVERITY_RANK[fail_on]
                ):
                    return EXIT_FINDINGS
    return 0


# ── summaries ──


def _names(items: Iterable[str]) -> str:
    values = list(items)
    shown = ", ".join(values[:_LISTED_NAMES])
    if len(values) > _LISTED_NAMES:
        shown += f" and {len(values) - _LISTED_NAMES} more"
    return shown


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def summarize(report: FormatReport) -> dict[str, Any]:
    packages = report.package_results()
    severities: Counter[str] = Counter()
    with_findings = allowed = 0
    for package in packages:
        findings = _findings(package)
        if findings:
            with_findings += 1
        for finding in findings:
            if _is_allowed(finding):
                allowed += 1
            else:
                severities[severity_label(finding.get("severity"))] += 1
    return {
        "sent": len(report.packages),
        "with_findings": with_findings,
        "findings_by_severity": dict(severities),
        "allowed_findings": allowed,
        "blocked": sum(1 for item in packages if item.get("decision") == "blocked"),
        "not_served": sum(1 for item in packages if item.get("source") == "not_served"),
        "not_checked": sum(1 for item in packages if _unchecked(item)),
        "invalid_version": sum(
            1 for item in packages if item.get("check_status") == "invalid_version"
        ),
        "custom_source": sum(1 for item in packages if item.get("source") == "custom"),
        "not_from_registry": len(report.not_from_registry),
        "not_pinned": len(report.not_pinned),
        "omitted": report.omitted,
    }


# ── output ──


def render(
    reports: Sequence[FormatReport],
    *,
    not_audited: Counter[str],
    status: int,
    now: datetime | None = None,
) -> None:
    if output.is_json():
        output.kv(
            {},
            title="Dependency audit",
            json_values={
                "results": [_report_json(report) for report in reports],
                "not_audited": dict(not_audited),
                "exit_code": status,
            },
        )
        _warnings(reports, now=now)
        return
    for report in reports:
        _render_text(report)
    if not_audited:
        output.info(
            "Not audited: "
            + ", ".join(f"{kind} {count}" for kind, count in sorted(not_audited.items()))
            + " (outside the audited formats)."
        )
    _warnings(reports, now=now)


def _report_json(report: FormatReport) -> dict[str, Any]:
    result = report.result or {}
    return {
        "format": report.format,
        "status": "error" if report.errors else "ok",
        "inputs": report.sources,
        "target": report.target.as_json() if report.target else None,
        "target_source": report.target_source,
        "errors": report.errors,
        "informational": bool(report.target and report.target.kind == "mirror"),
        "advisory_revision": result.get("advisory_revision"),
        "advisories_synced_at": result.get("advisories_synced_at"),
        "package_analysis": result.get("package_analysis"),
        "upsell": result.get("upsell"),
        "packages": report.package_results(),
        "not_from_registry": [
            {"name": item.name, "reason": item.detail} for item in report.not_from_registry
        ],
        "not_pinned": [
            {"name": item.name, "requirement": item.detail} for item in report.not_pinned
        ],
        "notes": report.notes,
        "summary": summarize(report),
    }


def _finding_advisory(finding: dict[str, Any]) -> str:
    text = str(finding.get("id") or "-")
    aliases = [str(item) for item in finding.get("aliases") or [] if item != finding.get("id")]
    if aliases:
        text += f" ({', '.join(aliases[:2])})"
    if finding.get("kev"):
        text += " KEV"
    kind = finding.get("kind")
    if kind == "malware":
        text += " malware"
    elif kind == "content":
        text += " in the package's own files"
    component = finding.get("component")
    if kind == "bundled_component" and isinstance(component, dict):
        text += f" in bundled {component.get('name')}@{component.get('version')}"
    return text


def _render_text(report: FormatReport) -> None:
    target = report.target.display if report.target else "no target"
    informational = report.target is not None and report.target.kind == "mirror"
    output.section(f"{report.format} · {target}" + (" (informational)" if informational else ""))
    for error in report.errors:
        output.error(f"{report.format}: {error}")
    packages = report.package_results()
    rows: list[list[str]] = []
    for package in sorted(
        packages, key=lambda item: (str(item.get("name")), str(item.get("version")))
    ):
        findings = sorted(
            _findings(package), key=lambda item: -_severity_rank(item.get("severity"))
        )
        label = str(package.get("name") or "")
        if package.get("dev"):
            label += " (dev)"
        decision = str(package.get("decision") or "none")
        if not findings and decision in ("flagged", "blocked"):
            # Repository policy, or findings this plan or this audit does not
            # list (such as those of declared dependencies), decided it.
            rows.append(
                [
                    label,
                    str(package.get("version") or ""),
                    str(package.get("source") or ""),
                    "-",
                    f"{decision} by the repository's security policy; see the package page",
                    "-",
                    decision,
                ]
            )
            continue
        for index, finding in enumerate(findings):
            first = index == 0
            rows.append(
                [
                    label if first else "",
                    str(package.get("version") or "") if first else "",
                    str(package.get("source") or "") if first else "",
                    severity_label(finding.get("severity")),
                    _finding_advisory(finding),
                    ", ".join(str(item) for item in finding.get("fixed_versions") or []) or "-",
                    "allowed" if _is_allowed(finding) else str(package.get("decision") or "none"),
                ]
            )
    if rows:
        output.table(
            ["Package", "Version", "Source", "Severity", "Advisory", "Fixed in", "Decision"], rows
        )
    summary = summarize(report)
    if report.result is not None:
        counts = summary["findings_by_severity"]
        found = ", ".join(
            f"{counts[label]} {label}"
            for label in ("critical", "high", "moderate", "low", "unknown")
            if counts.get(label)
        ) or ", ".join(f"{count} {label}" for label, count in sorted(counts.items()))
        if summary["with_findings"]:
            line = (
                f"{plural(summary['sent'], 'package')} audited: "
                f"{summary['with_findings']} with findings" + (f" ({found})" if found else "") + "."
            )
        else:
            line = f"{plural(summary['sent'], 'package')} audited: no known findings."
        output.info(line)
        if summary["allowed_findings"]:
            output.info(
                f"{plural(summary['allowed_findings'], 'finding')} allowed by the repository."
            )
    elif report.packages and not report.errors:
        output.info(f"{plural(len(report.packages), 'package')} found.")
    elif not report.packages and not report.errors:
        output.info("No registry packages to audit.")
    _render_counts(report, packages, summary)
    if informational:
        output.info("Results from a mirror are informational: mirrors apply no repository policy.")
    result = report.result or {}
    revision = result.get("advisory_revision")
    synced = output.utc_time(result.get("advisories_synced_at"))
    if revision or synced:
        output.info(
            "Advisory data: "
            + ", ".join(
                part
                for part in (
                    f"revision {revision}" if revision else "",
                    f"synced {synced}" if synced else "",
                )
                if part
            )
            + "."
        )
    for note in report.notes:
        output.info(note)


def _render_counts(
    report: FormatReport, packages: list[dict[str, Any]], summary: dict[str, Any]
) -> None:
    target = report.target.display if report.target else "the target"
    if summary["not_served"]:
        names = (
            f"{item.get('name')}@{item.get('version')}"
            for item in packages
            if item.get("source") == "not_served"
        )
        output.info(
            f"{plural(summary['not_served'], 'package')} not served by {target}, "
            f"so not checked: {_names(names)}."
        )
    if summary["not_checked"]:
        names = (
            f"{item.get('name')}@{item.get('version')} "
            f"({str(item.get('check_reason') or item.get('check_status')).replace('_', ' ')})"
            for item in packages
            if _unchecked(item)
        )
        output.info(f"{plural(summary['not_checked'], 'package')} not checked: {_names(names)}.")
    if summary["invalid_version"]:
        names = (
            f"{item.get('name')}@{item.get('version')}"
            for item in packages
            if item.get("check_status") == "invalid_version"
        )
        output.info(
            f"{plural(summary['invalid_version'], 'package')} with a version Ravenstash "
            f"cannot read, not checked: {_names(names)}."
        )
    if summary["custom_source"]:
        count = summary["custom_source"]
        verb = "comes" if count == 1 else "come"
        output.info(
            f"{plural(count, 'package')} {verb} from custom sources; public advisories are "
            "not applied to them."
        )
    if report.not_from_registry:
        names = (f"{item.name} ({item.detail})" for item in report.not_from_registry)
        output.info(
            f"{plural(len(report.not_from_registry), 'package')} not from a registry, "
            f"not sent: {_names(names)}."
        )
    if report.not_pinned:
        names = (f"{item.name} {item.detail}".strip() for item in report.not_pinned)
        output.info(
            f"{plural(len(report.not_pinned), 'requirement')} without a pinned version, "
            f"not audited: {_names(names)}."
        )
    if report.omitted:
        output.info(f"{plural(report.omitted, 'package')} omitted with --omit.")


def _warnings(reports: Sequence[FormatReport], *, now: datetime | None) -> None:
    moment = now or datetime.now(UTC)
    upsold: set[str] = set()
    for report in reports:
        summary = summarize(report)
        result = report.result or {}
        if (
            report.target is not None
            and summary["sent"]
            and (summary["not_served"] * 2 > summary["sent"])
        ):
            advice = (
                "the target this project pins. A project locked before it was pinned can still "
                "install from another registry: run `rvs art native init` again, or pass --target."
                if report.target_source == "pin"
                else "it is probably not the target this project installs from. Select another "
                "with `rvs art select` or pass --target."
            )
            output.warn(
                f"{summary['not_served']} of {summary['sent']} {report.format} packages are not "
                f"served by {report.target.display}; {advice}"
            )
        synced = _parse_time(result.get("advisories_synced_at"))
        if synced is not None and moment - synced > _STALE_AFTER:
            output.warn(
                f"The {report.format} advisory data was last synced "
                f"{output.utc_time(result.get('advisories_synced_at'))}, more than 24 hours ago."
            )
        upsell = result.get("upsell")
        account = report.target.account_ref if report.target else ""
        if isinstance(upsell, dict) and upsell.get("message") and account not in upsold:
            upsold.add(account)
            message = str(upsell["message"])
            billing_url = upsell.get("billing_url")
            if isinstance(billing_url, str) and billing_url and billing_url not in message:
                message += f" {billing_url}"
            output.note(message)
