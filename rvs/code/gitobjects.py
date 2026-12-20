"""Branches, commits, tags, and comparisons: their ``--json`` fields and human output.

A commit's fields follow gh's commits of ``pr view --json commits``
(``oid``, ``messageHeadline``, ``authoredDate``, ...) and add ``author`` and
``committer`` as Git records them, ``parents``, and ``signature``: Code's
verification of the commit's signature (``null`` until Code has checked it).
A changed file has the fields of ``pr diff --json``.
"""

from typing import Any

from .. import output
from . import diffs, fields
from .discussion import print_line
from .pulls import FILE_FIELDS


# ── Mappings ─────────────────────────────────────────────────────────────────


def signature(value: object) -> dict[str, Any] | None:
    """Code's verification of a signature; ``None`` until Code has checked it."""
    if not isinstance(value, dict):
        return None
    return {
        "format": value.get("format"),
        "keyFingerprint": value.get("key_fingerprint"),
        "reason": value.get("reason"),
        "signedByRavenstash": bool(value.get("signed_by_ravenstash")),
        "signer": value.get("signer"),
        "state": value.get("state"),
    }


def identity(value: object) -> dict[str, Any]:
    person = value if isinstance(value, dict) else {}
    return {"date": person.get("date"), "email": person.get("email"), "name": person.get("name")}


def commit(value: dict[str, Any]) -> dict[str, Any]:
    message = str(value.get("message") or "")
    headline, _, rest = message.partition("\n")
    author = value.get("author") or {}
    committer = value.get("committer") or {}
    return {
        "abbreviatedOid": value.get("short_sha"),
        "author": identity(author),
        "authoredDate": author.get("date") if isinstance(author, dict) else None,
        "committedDate": committer.get("date") if isinstance(committer, dict) else None,
        "committer": identity(committer),
        "messageBody": rest.strip(),
        "messageHeadline": value.get("summary") or headline,
        "oid": value.get("sha"),
        "parents": [{"oid": sha} for sha in value.get("parents") or []],
        "signature": signature(value.get("verification")),
    }


def _rewritten_from(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "kind": value.get("kind"),
        "originals": [
            {"oid": item.get("sha"), "signature": signature(item.get("verification"))}
            for item in value.get("originals") or []
            if isinstance(item, dict)
        ],
        "pullRequestNumber": value.get("pull_request_number"),
    }


def commit_detail(value: dict[str, Any]) -> dict[str, Any]:
    return {
        **commit(value),
        "files": [FILE_FIELDS.project(item) for item in value.get("files") or []],
        "isTruncated": bool(value.get("truncated")),
        "rewrittenAs": [
            {
                "kind": item.get("kind"),
                "oid": item.get("sha"),
                "pullRequestNumber": item.get("pull_request_number"),
            }
            for item in value.get("rewritten_as") or []
            if isinstance(item, dict)
        ],
        "rewrittenFrom": _rewritten_from(value.get("rewritten_from")),
    }


def branch(value: dict[str, Any]) -> dict[str, Any]:
    tip = value.get("commit")
    return {
        "commit": commit(tip) if isinstance(tip, dict) else None,
        "isDefault": bool(value.get("default")),
        "isProtected": bool(value.get("protected")),
        "name": value.get("name"),
    }


def tag(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "commit": {"oid": value.get("commit_sha")},
        "date": value.get("date"),
        "isProtected": bool(value.get("protected")),
        "message": value.get("message"),
        "name": value.get("name"),
        "oid": value.get("sha"),
        "signature": signature(value.get("verification")),
    }


def comparison(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "aheadBy": value.get("ahead_by"),
        "baseOid": value.get("base_sha"),
        "baseRef": value.get("base_ref"),
        "behindBy": value.get("behind_by"),
        "commits": [commit(item) for item in value.get("commits") or [] if isinstance(item, dict)],
        "files": [FILE_FIELDS.project(item) for item in value.get("files") or []],
        "headOid": value.get("head_sha"),
        "headRef": value.get("head_ref"),
        "isTruncated": bool(value.get("truncated")),
        "mergeBaseOid": value.get("merge_base_sha"),
        "status": value.get("status"),
        "totalCommits": value.get("total_commits"),
    }


# Source archive formats and the routes that sign their download addresses.
ARCHIVE_ROUTES = {"tar.gz": "tarball", "zip": "zipball"}


def archive_link(value: dict[str, Any]) -> dict[str, Any]:
    """A signed source-archive link; its ``url`` is a credential until ``expiresAt``."""
    return {
        "commit": {"oid": value.get("commit_sha")},
        "expiresAt": value.get("expires_at"),
        "filename": value.get("filename"),
        "format": value.get("format"),
        "ref": value.get("ref"),
        "url": value.get("url"),
    }


def _field_set(name: str, mapping: Any, sample: dict[str, Any]) -> fields.FieldSet:
    return fields.field_set(
        name, {key: (lambda k: lambda item: mapping(item)[k])(key) for key in mapping(sample)}
    )


COMMIT_FIELDS = _field_set("commit", commit, {})
COMMIT_VIEW_FIELDS = _field_set("commit-view", commit_detail, {})
BRANCH_FIELDS = _field_set("branch", branch, {})
TAG_FIELDS = _field_set("tag", tag, {})
COMPARISON_FIELDS = _field_set("comparison", comparison, {})
ARCHIVE_FIELDS = _field_set("archive-link", archive_link, {})


# ── Human output ─────────────────────────────────────────────────────────────


def signature_text(value: object) -> str:
    """``verified (alice)``, ``unverified: reason``, ``unsigned``, or ``not checked yet``."""
    if not isinstance(value, dict):
        return "not checked yet"
    state = str(value.get("state") or "unknown")
    if state == "verified":
        signer = value.get("signer")
        text = f"verified ({signer})" if signer else "verified"
    elif value.get("reason"):
        text = f"{state}: {value.get('reason')}"
    else:
        text = state
    if value.get("signed_by_ravenstash"):
        text += ", signed by Ravenstash"
    return text


def person_text(value: object) -> str:
    person = value if isinstance(value, dict) else {}
    name = str(person.get("name") or "")
    email = person.get("email")
    return f"{name} <{email}>" if email else name


def commit_rows(items: list[dict[str, Any]]) -> list[list[str]]:
    """Rows of ``COMMIT  MESSAGE  AUTHOR  DATE`` for a commit table."""
    return [
        [
            str(item.get("short_sha") or str(item.get("sha") or "")[:7]),
            str(item.get("summary") or ""),
            str((item.get("author") or {}).get("name") or ""),
            output.utc_time((item.get("committer") or {}).get("date")) or "",
        ]
        for item in items
    ]


COMMIT_COLUMNS = ["COMMIT", "MESSAGE", "AUTHOR", "DATE"]


def print_file_stats(files: list[dict[str, Any]], *, truncated: bool) -> None:
    """``  path | +A -D (status)`` per file and git's summary line."""
    additions = sum(int(item.get("additions") or 0) for item in files)
    deletions = sum(int(item.get("deletions") or 0) for item in files)
    for item in files:
        path = str(item.get("path") or "")
        if item.get("old_path"):
            path = f"{item['old_path']} => {path}"
        change = "binary" if item.get("binary") else f"+{item.get('additions') or 0} -"
        if not item.get("binary"):
            change += str(item.get("deletions") or 0)
        print_line(f" {path} | {change} ({item.get('status')})")
    count = len(files)
    print_line(
        f" {count} file{'s' if count != 1 else ''} changed, {additions} insertion"
        f"{'s' if additions != 1 else ''}(+), {deletions} deletion"
        f"{'s' if deletions != 1 else ''}(-)"
    )
    if truncated:
        output.warn("Some changes are left out: Code stopped listing them at its size limit.")


def print_patch(files: list[dict[str, Any]], *, truncated: bool) -> None:
    diffs.write_text(diffs.remote_diff(files, name_only=False, color=diffs.stdout_is_terminal()))
    if truncated:
        output.warn("Some changes are left out: Code stopped listing them at its size limit.")
