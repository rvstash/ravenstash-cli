"""Read the components of the audited formats from a CycloneDX JSON SBOM by their package URLs."""

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from .composer import is_branch
from .model import AUDIT_FORMATS, AuditFormat, Package, ReaderError, ReadResult, Skipped


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


_DEVELOPMENT_PROPERTIES = frozenset(
    {"cdx:npm:package:development", "cdx:composer:package:isDevRequirement"}
)


# The types of package URLs that are not the name of the format.
_FORMAT_OF_TYPE = {"golang": "go"}
# What tools call the standard library of Go, which no registry has.
_GO_STANDARD_LIBRARY = frozenset({"std", "stdlib"})


@dataclass(frozen=True)
class PackageUrl:
    type: str
    namespace: str
    name: str
    version: str
    qualifiers: dict[str, str]


def parse_purl(value: str) -> PackageUrl | None:
    """Parse ``pkg:type/namespace/name@version?qualifiers#subpath``, or return None."""
    if not value.lower().startswith("pkg:"):
        return None
    remainder = value[4:].lstrip("/")
    remainder = remainder.split("#", 1)[0]
    remainder, _, query = remainder.partition("?")
    qualifiers: dict[str, str] = {}
    for pair in query.split("&") if query else []:
        key, _, item = pair.partition("=")
        qualifiers[key.lower()] = unquote(item)
    last_slash = remainder.rfind("/")
    at = remainder.find("@", last_slash + 1)
    version = unquote(remainder[at + 1 :]) if at >= 0 else ""
    path = remainder[:at] if at >= 0 else remainder
    segments = [unquote(item) for item in path.split("/") if item]
    if len(segments) < 2:
        return None
    return PackageUrl(
        type=segments[0].lower(),
        namespace="/".join(segments[1:-1]),
        name=segments[-1],
        version=version,
        qualifiers=qualifiers,
    )


@dataclass
class SbomContents:
    results: dict[AuditFormat, ReadResult]
    # Components of formats rvs does not audit, counted by package URL type.
    not_audited: Counter[str] = field(default_factory=Counter)


def _components(items: object) -> Iterator[dict[str, Any]]:
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            yield item
            yield from _components(item.get("components"))


def _is_development(component: dict[str, Any]) -> bool:
    for item in component.get("properties") or []:
        if (
            isinstance(item, dict)
            and item.get("name") in _DEVELOPMENT_PROPERTIES
            and str(item.get("value")).lower() == "true"
        ):
            return True
    return False


def read_cyclonedx(path: Path) -> SbomContents:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ReaderError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("bomFormat") != "CycloneDX":
        raise ReaderError(f"{path} is not a CycloneDX JSON SBOM.")
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    assert isinstance(metadata, dict)
    subject = metadata.get("component") if isinstance(metadata.get("component"), dict) else {}
    assert isinstance(subject, dict)
    subject_ref = subject.get("bom-ref")
    direct_refs: set[str] = set()
    for dependency in data.get("dependencies") or []:
        if isinstance(dependency, dict) and subject_ref and dependency.get("ref") == subject_ref:
            direct_refs.update(str(item) for item in dependency.get("dependsOn") or [])

    contents = SbomContents({kind: ReadResult(str(path)) for kind in AUDIT_FORMATS})
    for component in _components(data.get("components")):
        purl = parse_purl(str(component.get("purl") or ""))
        if purl is None:
            contents.not_audited["no package URL"] += 1
            continue
        kind = _FORMAT_OF_TYPE.get(purl.type, purl.type)
        if kind not in AUDIT_FORMATS:
            contents.not_audited[purl.type] += 1
            continue
        result = contents.results[kind]  # type: ignore[index]
        name = f"{purl.namespace}/{purl.name}" if purl.namespace else purl.name
        if "vcs_url" in purl.qualifiers:
            result.not_from_registry.append(Skipped(name, "Git"))
            continue
        if purl.qualifiers.get("download_url", "").startswith("file:"):
            result.not_from_registry.append(Skipped(name, "local path"))
            continue
        if kind == "go" and name in _GO_STANDARD_LIBRARY:
            result.not_from_registry.append(Skipped(name, "standard library"))
            continue
        if not purl.version:
            result.not_pinned.append(Skipped(name, "no version"))
            continue
        if kind == "composer" and is_branch(purl.version):
            result.not_from_registry.append(Skipped(name, f"branch {purl.version}"))
            continue
        result.packages.append(
            Package(
                name,
                purl.version,
                direct=str(component.get("bom-ref")) in direct_refs,
                dev=_is_development(component),
                optional=component.get("scope") == "optional",
            )
        )
    return contents
