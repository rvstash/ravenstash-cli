"""``--json FIELDS`` with gh's field names, and the shared field mappings.

Each object type a command prints is a :class:`FieldSet`: gh's field names
mapped from the API's snake_case object. A command validates its option
first, before any request, then prints with the selection::

    selection = fields.selection(json_fields, REPOSITORY_FIELDS)
    ...
    if selection.active:
        selection.emit(repository)      # or selection.emit_list(items)
        return

``--json name,url`` prints those fields; a bare ``--json`` lists the fields and
exits 2, as does an unknown field; root ``rvs --json`` prints every field.
``--jq EXPRESSION`` filters what :func:`print_json` prints.
Views print one object and listings an array, as gh does. Fields are only
added: every field set has a JSON Schema snapshot under ``tests/code_schemas``.
"""

import json
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import typer

from .. import output
from ..safe_text import plain_json
from . import jqfilter
from .cli import BARE_JSON
from .errors import UsageError


Extractor = Callable[[dict[str, Any]], Any]


ObjectMapping = Callable[[dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class FieldSet:
    """The ``--json`` fields of one object type, keyed by gh's names.

    A field set made by :func:`mapped_field_set` maps an object once and picks
    the selected fields from the result.
    """

    name: str
    extractors: Mapping[str, Extractor]
    mapping: ObjectMapping | None = None

    def names(self) -> list[str]:
        return sorted(self.extractors, key=str.casefold)

    def project(self, item: dict[str, Any], fields: tuple[str, ...] | None = None) -> dict:
        selected = fields if fields is not None else tuple(self.names())
        if self.mapping is not None:
            mapped = self.mapping(item)
            return {name: mapped[name] for name in selected}
        return {name: self.extractors[name](item) for name in selected}


REGISTRY: dict[str, FieldSet] = {}


def field_set(
    name: str, extractors: Mapping[str, Extractor], *, mapping: ObjectMapping | None = None
) -> FieldSet:
    """Create and register a field set; *name* also names its schema snapshot."""
    if name in REGISTRY:
        raise ValueError(f"Field set {name!r} is already registered")
    fieldset = FieldSet(name, dict(extractors), mapping)
    REGISTRY[name] = fieldset
    return fieldset


def mapped_field_set(name: str, mapping: ObjectMapping) -> FieldSet:
    """A field set whose fields are the keys *mapping* returns (for an empty object too).

    An object is mapped once however many fields are selected.
    """
    extractors = {key: (lambda k: lambda item: mapping(item)[k])(key) for key in mapping({})}
    return field_set(name, extractors, mapping=mapping)


def json_option() -> Any:
    return typer.Option(
        None,
        "--json",
        metavar="FIELDS",
        help="Output JSON with the specified fields; without fields, list them.",
    )


def print_json(data: Any) -> None:
    """Print JSON on stdout: indented in a terminal, one line otherwise, as gh does.

    With ``--jq``, print the expression's results instead.
    """
    if jqfilter.emit(data):
        return
    indent = 2 if getattr(sys.stdout, "isatty", lambda: False)() else None
    output.console.print(
        plain_json(json.dumps(data, indent=indent, default=str, ensure_ascii=False)),
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


@dataclass(frozen=True)
class JsonSelection:
    fieldset: FieldSet
    fields: tuple[str, ...] | None = None

    @property
    def active(self) -> bool:
        """Whether the command prints JSON: ``--json FIELDS`` or root ``--json``."""
        return self.fields is not None or output.is_json()

    def project(self, item: dict[str, Any]) -> dict[str, Any]:
        return self.fieldset.project(item, self.fields)

    def emit(self, item: dict[str, Any]) -> None:
        print_json(self.project(item))

    def emit_list(self, items: list[dict[str, Any]]) -> None:
        print_json([self.project(item) for item in items])


def _field_list(fieldset: FieldSet) -> list[str]:
    return [f"  {name}" for name in fieldset.names()]


def selection(value: str | None, fieldset: FieldSet) -> JsonSelection:
    """Validate a command's ``--json`` value against *fieldset*; exit 2 on a bad one."""
    if value is None:
        return JsonSelection(fieldset)
    if value == BARE_JSON or not value.strip():
        raise UsageError(
            "Specify one or more comma-separated fields for `--json`:",
            details={"fields": fieldset.names()},
            lines=_field_list(fieldset),
        )
    requested = [name.strip() for name in value.split(",") if name.strip()]
    unknown = [name for name in requested if name not in fieldset.extractors]
    if unknown:
        raise UsageError(
            f'Unknown JSON field: "{unknown[0]}"',
            hint="Available fields are listed above.",
            details={"field": unknown[0], "fields": fieldset.names()},
            lines=["Available fields:", *_field_list(fieldset)],
        )
    return JsonSelection(fieldset, tuple(dict.fromkeys(requested)))


# ── Shared mappings ──────────────────────────────────────────────────────────


def moment(value: object) -> object:
    """A time in UTC and whole seconds, as gh writes it: jq's date functions read no other."""
    try:
        found = datetime.fromisoformat(value) if isinstance(value, str) else None
        if found is None or found.tzinfo is None:
            return value
        return found.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError, OverflowError:
        return value


def key(name: str) -> Extractor:
    """The server's value of *name*, or ``None``; a time (``..._at``) as :func:`moment` writes it."""
    if name.endswith("_at"):
        return lambda item: moment(item.get(name))
    return lambda item: item.get(name)


def upper(value: object) -> object:
    """gh spells enumerations in capitals (``OPEN``, ``PRIVATE``); unknown values pass."""
    return value.upper() if isinstance(value, str) else value


def person(value: object) -> dict[str, Any] | None:
    """A Code person as gh's ``author``: ``login`` is the handle or ``app/<name>``.

    ``handle`` is Ravenstash's word for the same value, and ``None`` for an app
    or a deploy key, which has no handle.
    """
    if not isinstance(value, dict):
        return None
    handle = value.get("handle")
    label = value.get("display_label")
    if isinstance(handle, str) and handle:
        login = handle
    elif isinstance(label, str) and label:
        login = f"app/{label}"
    else:
        login = value.get("principal_id")
    return {
        "handle": handle if isinstance(handle, str) and handle else None,
        "id": value.get("principal_id"),
        "is_bot": not (isinstance(handle, str) and handle),
        "login": login,
        "name": label if isinstance(label, str) else None,
    }


def people(values: object) -> list[dict[str, Any]]:
    """A list of Code people as gh's ``author`` objects, such as ``reviewRequests``."""
    items = values if isinstance(values, list) else []
    return [found for value in items if (found := person(value)) is not None]


def assignees(values: object) -> list[dict[str, Any]]:
    """gh's ``assignees`` of a pull request or issue: ``id``, ``login``, and ``name``,
    with Ravenstash's ``handle``."""
    return [
        {
            "handle": found["handle"],
            "id": found["id"],
            "login": found["login"],
            "name": found["name"],
        }
        for found in people(values)
    ]


def labels(values: object) -> list[dict[str, Any]]:
    """gh's ``labels`` of a pull request or issue."""
    items = values if isinstance(values, list) else []
    return [
        {
            "color": value.get("color"),
            "description": value.get("description") or "",
            "id": value.get("id"),
            "name": value.get("name"),
        }
        for value in items
        if isinstance(value, dict)
    ]


def milestone(value: object) -> dict[str, Any] | None:
    """gh's ``milestone`` of a pull request or issue."""
    if not isinstance(value, dict):
        return None
    return {
        "dueOn": value.get("due_on"),
        "number": value.get("number"),
        "state": upper(value.get("state")),
        "title": value.get("title"),
    }


def comment(value: dict[str, Any]) -> dict[str, Any]:
    """gh's comment of a pull request or issue conversation."""
    return {
        "author": person(value.get("author")),
        "body": value.get("body") or "",
        "createdAt": moment(value.get("created_at")),
        "id": value.get("id"),
        "includesCreatedEdit": value.get("edited_at") is not None,
        "isMinimized": bool(value.get("hidden")),
    }


def comments(values: object) -> list[dict[str, Any]]:
    """The comments of a conversation that were not deleted, as gh's ``comments``."""
    items = values if isinstance(values, list) else []
    return [comment(item) for item in items if isinstance(item, dict) and not item.get("deleted")]


def full_name(repository: dict[str, Any]) -> str:
    """``<namespace>/<repo>`` of an API Git repository object."""
    return f"{repository['namespace']['name']}/{repository['name']}"


def _parent(repository: dict[str, Any]) -> dict[str, Any] | None:
    parent = repository.get("parent")
    if not isinstance(parent, dict):
        return None
    namespace = parent.get("namespace_name")
    name = parent.get("name")
    return {
        "id": parent.get("ref"),
        "name": name,
        "nameWithOwner": f"{namespace}/{name}" if namespace and name else None,
        "owner": {"login": namespace} if namespace else None,
        "realm": parent.get("realm"),
        "url": parent.get("html_url"),
    }


def _namespace(repository: dict[str, Any]) -> dict[str, Any]:
    namespace = repository["namespace"]
    return {"name": namespace["name"], "realm": namespace["realm"], "ref": namespace["ref"]}


REPOSITORY_FIELDS = field_set(
    "repository",
    {
        "account": lambda r: {"handle": r["account"]["handle"], "ref": r["account"]["ref"]},
        "archivedAt": key("archived_at"),
        "cloneUrl": key("clone_https_url"),
        "createdAt": key("created_at"),
        "defaultBranchRef": lambda r: {"name": r.get("default_branch")},
        "deletedAt": key("deleted_at"),
        "description": lambda r: r.get("description") or "",
        "fastForwardAllowed": key("allow_fast_forward"),
        "forkCount": key("forks_count"),
        "forkState": key("fork_state"),
        "homepageUrl": lambda r: r.get("website") or "",
        "id": key("ref"),
        "importState": key("import_state"),
        "isArchived": lambda r: r.get("state") == "archived",
        "isFork": lambda r: bool(r.get("is_fork")),
        "isPrivate": lambda r: r.get("visibility") == "private",
        "mergeCommitAllowed": key("allow_merge_commit"),
        "name": key("name"),
        "nameWithOwner": full_name,
        "namespace": _namespace,
        "owner": lambda r: {"id": r["namespace"]["ref"], "login": r["namespace"]["name"]},
        "parent": _parent,
        "pushedAt": key("pushed_at"),
        "rebaseMergeAllowed": key("allow_rebase_merge"),
        "realm": lambda r: r["namespace"]["realm"],
        "repositoryRef": key("ref"),
        "repositoryTopics": lambda r: [{"name": topic} for topic in r.get("topics") or []],
        "restoreUntil": key("restore_until"),
        "squashMergeAllowed": key("allow_squash_merge"),
        "sshUrl": key("clone_ssh_url"),
        "stableCloneUrl": key("stable_url"),
        "stargazerCount": lambda r: r.get("birds_count") or 0,
        "state": lambda r: upper(r.get("state")),
        "updatedAt": key("updated_at"),
        "url": key("html_url"),
        "viewerCanAdminister": lambda r: (
            "code.repository.settings.manage" in (r.get("capabilities") or [])
        ),
        "visibility": lambda r: upper(r.get("visibility")),
    },
)


COMMENT_FIELDS = mapped_field_set("comment", comment)
