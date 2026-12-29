"""Choose each format's target and send the audit request to Ravenstash."""

import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, cast

import httpx2 as httpx
from packaging.utils import canonicalize_name

from ... import config as cfg_mod
from ...api import artifacts_path, collection_all
from ...client import MAX_RETRY_AFTER_SECONDS, ApiError
from ..formats import OPTIONAL_FORMATS, joined
from ..targets import (
    matching_remote_caches,
    parse_target,
    remote_target_name,
    repository_formats,
    repository_target_name,
    resolve_repository_entry,
)
from .model import AuditFormat, Package


if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from ...client import ApiClient


# Request limits of the audit API.
MAX_LANES_PER_REQUEST = 4
MAX_PACKAGES_PER_LANE = 5000
# The API accepts request bodies up to 1 MiB; stay well below it.
MAX_BODY_BYTES = 900_000
# Room for the lane's format, target, and the surrounding JSON.
_LANE_OVERHEAD_BYTES = 512
# Audits of thousands of packages take longer than ordinary reads.
_AUDIT_TIMEOUT_SECONDS = 120.0
# An account runs a few audits at a time; a lane that finds none free answers
# `RateLimited`. Such lanes, and requests answered 429 or 503 or not answered
# at all, are sent again after these waits (or the server's Retry-After).
_RETRY_DELAYS_SECONDS = (1.0, 3.0)
_RETRYABLE_STATUSES = frozenset({429, 503})
_BUSY_CODE = "RateLimited"


@dataclass(frozen=True)
class LaneTarget:
    """The repository or private mirror one format is audited against."""

    kind: Literal["repository", "mirror"]
    # An ID-based repository target (in/ar_...) or a remote-cache ID (rc_...).
    ref: str
    display: str
    account_ref: str

    def wire(self) -> dict[str, str]:
        if self.kind == "repository":
            return {"repository": self.ref}
        return {"remote_repository": self.ref, "account": self.account_ref}

    def as_json(self) -> dict[str, str]:
        return {"kind": self.kind, "ref": self.ref, "display": self.display}


# ── packages ──


def normalized_name(kind: AuditFormat, name: str) -> str:
    """Normalize a name per ecosystem; npm names are case-sensitive and kept."""
    if kind == "pypi":
        return canonicalize_name(name)
    return name.strip().lower() if kind in {"composer", "nuget"} else name.strip()


def merge_packages(kind: AuditFormat, packages: Iterable[Package]) -> list[Package]:
    """Send each name and version once: direct if any occurrence is direct, and dev
    or optional only if every occurrence is."""
    merged: dict[tuple[str, str], Package] = {}
    for item in packages:
        key = (normalized_name(kind, item.name), item.version.strip())
        existing = merged.get(key)
        if existing is None:
            merged[key] = Package(
                # NuGet shows a name as its author writes it.
                item.name.strip() if kind == "nuget" else key[0],
                key[1],
                direct=item.direct,
                dev=item.dev,
                optional=item.optional,
                dev_optional=item.dev_optional,
            )
            continue
        existing.direct = existing.direct or item.direct
        # Left out under both omits only if every occurrence is.
        existing.dev_optional = _any_scope(existing) and _any_scope(item)
        existing.dev = existing.dev and item.dev
        existing.optional = existing.optional and item.optional
    return sorted(merged.values(), key=lambda item: (item.name, item.version))


def _any_scope(item: Package) -> bool:
    return item.dev or item.optional or item.dev_optional


# ── targets ──


def repositories_with(client: ApiClient, account_ref: str, kind: AuditFormat) -> list[str]:
    """Name the account's repositories that have the format; none when that cannot be read."""
    try:
        repositories = collection_all(
            client, artifacts_path("repositories"), {"account_ref": account_ref, "format": kind}
        )
        return sorted(repository_target_name(item) for item in repositories)
    except ApiError, httpx.HTTPError, KeyError, TypeError, ValueError:
        return []


def _mirrors(client: ApiClient, account_ref: str, kind: AuditFormat) -> list[dict]:
    """The account's mirrors of the format; none where the API does not know the format yet."""
    try:
        return collection_all(
            client, artifacts_path("remote-caches"), {"account_ref": account_ref, "format": kind}
        )
    except ApiError as exc:
        if kind in OPTIONAL_FORMATS and exc.status_code == 422:
            return []
        raise


def has_format(client: ApiClient, account_ref: str, kind: AuditFormat) -> bool:
    """Whether the account has the format: its official mirror comes with it.

    Yes when that cannot be read, so that nobody is told less than the audit knows.
    """
    try:
        return bool(_mirrors(client, account_ref, kind))
    except ApiError, httpx.HTTPError, KeyError, TypeError, ValueError:
        return True


def _no_selection_message(client: ApiClient, account_ref: str, kind: AuditFormat) -> str:
    message = (
        f"No {kind} repository or mirror is selected, and audits use no default. "
        f"Run `rvs art select NAMESPACE/REPOSITORY --format {kind}`, or pass --target."
    )
    if names := repositories_with(client, account_ref, kind):
        shown = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
        message += f" Repositories with the {kind} format: {shown}."
    return message


def resolve_targets(
    client: ApiClient,
    *,
    profile_name: str,
    account_ref: str,
    formats: Sequence[AuditFormat],
    target: str | None,
) -> tuple[dict[AuditFormat, LaneTarget], dict[AuditFormat, str]]:
    """Return each format's target, or the reason it has none.

    A repository ``--target`` applies to every format. A mirror has one format,
    so a mirror ``--target`` applies to that format and the others keep their
    `rvs art select` choices. Without ``--target`` each format uses its
    selection; there is no fallback to a default mirror.
    """
    targets: dict[AuditFormat, LaneTarget] = {}
    errors: dict[AuditFormat, str] = {}
    if target is not None:
        spec = parse_target(target)
        if spec.target_type == "repository":
            try:
                repository = resolve_repository_entry(client, spec.selector, account_ref)
            except (ApiError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                return {}, dict.fromkeys(formats, str(exc))
            display = repository_target_name(repository)
            enabled = repository_formats(repository)
            for kind in formats:
                if kind in enabled:
                    targets[kind] = LaneTarget(
                        "repository",
                        f"in/{repository['ref']}",
                        display,
                        str(repository["account"]["ref"]),
                    )
                else:
                    errors[kind] = f"'{display}' has no {kind} format."
            return targets, errors
        searched: list[AuditFormat] = []
        for kind in formats:
            try:
                remotes = _mirrors(client, account_ref, kind)
                if remotes or kind not in OPTIONAL_FORMATS:
                    searched.append(kind)
                matches = matching_remote_caches(remotes, spec.target_type, spec.selector)
            except (ApiError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                errors[kind] = str(exc)
                continue
            if len(matches) > 1:
                errors[kind] = f"'{target}' matches several {kind} mirrors; use its rc_... ID."
            elif matches:
                remote = matches[0]
                targets[kind] = LaneTarget(
                    "mirror",
                    str(remote["ref"]),
                    remote_target_name(remote),
                    str(remote["account"]["ref"]),
                )
        if not targets and not errors:
            return {}, {
                kind: f"'{target}' is not a mirror of this account for "
                f"{joined(tuple(searched or formats), 'or')}."
                for kind in formats
            }
        for kind in formats:
            if kind not in targets and kind not in errors:
                _selected(client, profile_name, account_ref, kind, targets, errors)
        return targets, errors
    for kind in formats:
        _selected(client, profile_name, account_ref, kind, targets, errors)
    return targets, errors


def _selected(
    client: ApiClient,
    profile_name: str,
    account_ref: str,
    kind: AuditFormat,
    targets: dict[AuditFormat, LaneTarget],
    errors: dict[AuditFormat, str],
) -> None:
    """Record the `rvs art select` choice of *kind*, or why there is none."""
    saved = cfg_mod.selected_artifact_target(
        profile_name, account_ref, cast("cfg_mod.Format", kind)
    )
    if saved is None:
        errors[kind] = _no_selection_message(client, account_ref, kind)
    elif saved.target_type == "repository":
        targets[kind] = LaneTarget(
            "repository", saved.stable_selector, saved.display_selector, saved.account_ref
        )
    elif saved.remote_cache_ref:
        targets[kind] = LaneTarget(
            "mirror", saved.remote_cache_ref, saved.display_selector, saved.account_ref
        )
    else:
        errors[kind] = (
            f"The {kind} selection '{saved.display_selector}' has no permanent ID; "
            "select it again with `rvs art select`."
        )


# ── request ──


@dataclass
class LaneOutcome:
    """The merged audit result of one format, or why it could not be audited."""

    result: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Chunk:
    kind: AuditFormat
    target: LaneTarget
    packages: tuple[Package, ...]
    # Serialized size of the packages array, in bytes.
    size: int = 0


def _lane_error(entry: dict[str, Any]) -> str:
    error = entry.get("error") if isinstance(entry.get("error"), dict) else {}
    assert isinstance(error, dict)
    message = str(error.get("message") or "The audit failed.")
    code = error.get("code")
    return f"{message} ({code})" if code and code not in message else message


def _request_error(exc: Exception) -> str:
    if isinstance(exc, ApiError) and exc.status_code in {404, 405} and exc.code is None:
        return "This Ravenstash API does not offer dependency audits yet."
    return str(exc)


def _wire_package(item: Package) -> dict[str, object]:
    return {"name": item.name, "version": item.version, "direct": item.direct}


def _encoded_size(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":")).encode())


def _split_lane(kind: AuditFormat, target: LaneTarget, packages: Sequence[Package]) -> list[_Chunk]:
    """Split one lane by package count and by the serialized size of its body."""
    budget = MAX_BODY_BYTES - _LANE_OVERHEAD_BYTES
    chunks: list[_Chunk] = []
    current: list[Package] = []
    size = 0
    for item in packages:
        item_size = _encoded_size(_wire_package(item)) + 1
        if current and (len(current) >= MAX_PACKAGES_PER_LANE or size + item_size > budget):
            chunks.append(_Chunk(kind, target, tuple(current), size))
            current, size = [], 0
        current.append(item)
        size += item_size
    if current:
        chunks.append(_Chunk(kind, target, tuple(current), size))
    return chunks


def _batches(chunks: Sequence[_Chunk]) -> list[list[_Chunk]]:
    """Pack lane chunks into requests of at most four lanes and MAX_BODY_BYTES."""
    batches: list[list[_Chunk]] = []
    current: list[_Chunk] = []
    size = 0
    for chunk in chunks:
        chunk_size = chunk.size + _LANE_OVERHEAD_BYTES
        if current and (
            len(current) >= MAX_LANES_PER_REQUEST or size + chunk_size > MAX_BODY_BYTES
        ):
            batches.append(current)
            current, size = [], 0
        current.append(chunk)
        size += chunk_size
    if current:
        batches.append(current)
    return batches


def run_audits(
    client: ApiClient, lanes: Sequence[tuple[AuditFormat, LaneTarget, Sequence[Package]]]
) -> dict[AuditFormat, LaneOutcome]:
    """Audit every lane, splitting large lanes and bodies, and merge the results per format.

    An audit only reads, so a request is sent again after a wait when Ravenstash
    is busy or briefly unreachable, and so is a lane that answers `RateLimited`.
    """
    chunks = [
        chunk for kind, target, packages in lanes for chunk in _split_lane(kind, target, packages)
    ]
    outcomes: dict[AuditFormat, LaneOutcome] = {kind: LaneOutcome() for kind, _, _ in lanes}
    for batch in _batches(chunks):
        pending = list(batch)
        for delay in (*_RETRY_DELAYS_SECONDS, None):
            pending, retry_after = _send_batch(
                client, pending, outcomes, may_retry=delay is not None
            )
            if not pending or delay is None:
                break
            if retry_after is not None and retry_after <= MAX_RETRY_AFTER_SECONDS:
                delay = retry_after
            time.sleep(delay)
    return outcomes


def _is_busy(entry: dict[str, Any]) -> bool:
    error = entry.get("error")
    return (
        entry.get("status") == "error"
        and isinstance(error, dict)
        and error.get("code") == _BUSY_CODE
    )


def _send_batch(
    client: ApiClient,
    batch: Sequence[_Chunk],
    outcomes: dict[AuditFormat, LaneOutcome],
    *,
    may_retry: bool,
) -> tuple[list[_Chunk], float | None]:
    """Send one request and record its lanes.

    Return the lanes to send again, when *may_retry*, and the server's
    ``Retry-After`` if it gave one.
    """
    body = {
        "lanes": [
            {
                "format": chunk.kind,
                **chunk.target.wire(),
                "packages": [_wire_package(item) for item in chunk.packages],
            }
            for chunk in batch
        ]
    }
    try:
        payload = client.post(
            artifacts_path("audits"), json=body, timeout=_AUDIT_TIMEOUT_SECONDS
        ).json()
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list) or len(results) != len(batch):
            raise ValueError("Ravenstash returned an unreadable audit response.")
    except (ApiError, httpx.HTTPError, ValueError) as exc:
        if may_retry and _temporary(exc):
            return list(batch), exc.retry_after if isinstance(exc, ApiError) else None
        for chunk in batch:
            _add_error(outcomes[chunk.kind], _request_error(exc))
        return [], None
    again: list[_Chunk] = []
    for chunk, entry in zip(batch, results, strict=True):
        outcome = outcomes[chunk.kind]
        if not isinstance(entry, dict):
            _add_error(outcome, "Ravenstash returned an unreadable audit result.")
        elif entry.get("status") == "ok" and isinstance(entry.get("result"), dict):
            _merge(outcome, entry["result"])
        elif may_retry and _is_busy(entry):
            again.append(chunk)
        else:
            _add_error(outcome, _lane_error(entry))
    return again, None


def _temporary(exc: Exception) -> bool:
    if isinstance(exc, ApiError):
        return exc.status_code in _RETRYABLE_STATUSES
    return isinstance(exc, httpx.TransportError)


def _add_error(outcome: LaneOutcome, message: str) -> None:
    if message not in outcome.errors:
        outcome.errors.append(message)


def _merge(outcome: LaneOutcome, result: dict[str, Any]) -> None:
    packages = [item for item in result.get("packages") or [] if isinstance(item, dict)]
    if outcome.result is None:
        outcome.result = {**result, "packages": packages}
        return
    merged = outcome.result
    merged["packages"] = [*merged.get("packages", []), *packages]
    # The oldest sync time of any part is the one the warning must use.
    synced = result.get("advisories_synced_at")
    if isinstance(synced, str) and (
        not isinstance(merged.get("advisories_synced_at"), str)
        or synced < merged["advisories_synced_at"]
    ):
        merged["advisories_synced_at"] = synced
    # Parts audited across an advisory sync report the older data.
    revision = result.get("advisory_revision")
    if isinstance(revision, int) and (
        not isinstance(merged.get("advisory_revision"), int)
        or revision < merged["advisory_revision"]
    ):
        merged["advisory_revision"] = revision
    if merged.get("upsell") is None and result.get("upsell") is not None:
        merged["upsell"] = result["upsell"]
