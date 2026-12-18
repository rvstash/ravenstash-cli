"""Change sets: the one way `rvs secrets` writes.

Every write is one change set for one environment. Commands that delete, roll
back, revert, or import first send a dry run, stop before any question when the
service refuses an item, ask (or take ``--yes``), and then apply what was
shown, guarded by the environment revision the dry run saw. Results name keys,
folders, and versions; they never carry a value.

Values for `set` come from standard input, a file, or a hidden prompt, never
from the command line.
"""

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..identity import COMMAND
from .api import (
    MAX_COMMENT_CHARACTERS,
    MAX_VALUE_BYTES,
    check_key,
    new_idempotency_key,
    selection_body,
)
from .context import can_prompt
from .errors import (
    INPUT_INVALID,
    NOT_FOUND,
    USAGE_INVALID,
    VALIDATION_ERROR,
    ErrorContext,
    SecretsError,
    invalid_response,
    usage_error,
)
from .writers import is_terminal


if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from .api import SecretsApi
    from .selection import Selection


CLI_LABEL = "cli"
IMPORT_LABEL = "import"
MAX_ITEMS = 1_000
MAX_MESSAGE_CHARACTERS = 500
# A hidden prompt reads one line; a terminal may cut a longer one.
MAX_PROMPT_BYTES = 999
LISTED = 20

# Dry-run results that stop a command before its question.
PROBLEM_RESULTS = frozenset({"missing", "conflict", "invalid"})
# Dry-run results of `secret.set` that mean the key is already stored.
EXISTING_RESULTS = frozenset({"update", "unchanged", "case_conflict"})
SECRET_OPS = frozenset(
    {"secret.set", "secret.delete", "secret.rename", "secret.restore", "secret.rollback"}
)

VALUE_ON_COMMAND_LINE_MESSAGE = (
    f"Values are never accepted on the command line. Run {COMMAND} secrets set KEY and paste "
    "the value, or pipe it with --stdin."
)


# ── command-line checks ───────────────────────────────────────────────────────


def check_keys(keys: Sequence[str]) -> list[str]:
    """Distinct secret names, at most one change set's worth."""
    seen: dict[str, str] = {}
    for key in keys:
        check_key(key)
        earlier = seen.get(key.lower())
        if earlier is not None:
            same = earlier if earlier == key else f"{earlier} and {key}"
            raise usage_error(
                f"{same} name the same secret; keys are compared ignoring case.",
                code=USAGE_INVALID,
            )
        seen[key.lower()] = key
    if len(keys) > MAX_ITEMS:
        raise usage_error(
            f"Pass at most {MAX_ITEMS:,} keys; one change set holds {MAX_ITEMS:,} items.",
            code=USAGE_INVALID,
        )
    return list(keys)


def check_message(message: str | None) -> str | None:
    if message is not None and len(message) > MAX_MESSAGE_CHARACTERS:
        raise usage_error(
            f"--message is longer than {MAX_MESSAGE_CHARACTERS} characters.", code=USAGE_INVALID
        )
    return message


def check_comment(comment: str | None) -> str | None:
    if comment is not None and len(comment) > MAX_COMMENT_CHARACTERS:
        raise usage_error(
            f"--comment is longer than {MAX_COMMENT_CHARACTERS:,} characters.", code=USAGE_INVALID
        )
    return comment


# ── values for `set` ──────────────────────────────────────────────────────────


def check_value_sources(*, stdin: bool, file: Path | None, keep_value: bool, comment: str | None):
    """Refuse flag combinations that cannot work, before anything is read or sent."""
    if keep_value:
        if comment is None:
            raise usage_error(
                "--keep-value changes only the comment; pass --comment too.", code=USAGE_INVALID
            )
        if stdin or file is not None:
            raise usage_error(
                "--keep-value sends no value; drop --stdin and --file.", code=USAGE_INVALID
            )
    if stdin and file is not None:
        raise usage_error("Pass --stdin or --file, not both.", code=USAGE_INVALID)
    if stdin and is_terminal(sys.stdin):
        raise usage_error("--stdin needs piped input; omit it to be prompted.", code=USAGE_INVALID)


def _value_from(data: bytes, source: str) -> str:
    try:
        value = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SecretsError(
            f"The value from {source} is not valid UTF-8; secrets must be UTF-8 text.",
            code=INPUT_INVALID,
        ) from None
    if "\x00" in value:
        raise SecretsError(
            f"The value from {source} contains a NUL character, which secrets cannot hold.",
            code=INPUT_INVALID,
        )
    if len(data) > MAX_VALUE_BYTES:
        raise SecretsError(
            f"The value from {source} is {len(data):,} bytes; the limit is {MAX_VALUE_BYTES:,}.",
            code=INPUT_INVALID,
        )
    return value


def _read_limited(stream: Any, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while size <= limit:
        chunk = stream.read(min(65_536, limit + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def read_value(key: str, *, stdin: bool, file: Path | None) -> str:
    """Read the value to store: ``--stdin``, ``--file``, or a hidden one-line prompt.

    ``--stdin`` drops trailing CR and LF, as a pipe from ``echo`` or a
    password generator adds them; ``--file`` keeps the bytes exactly, a byte
    order mark included. Messages never contain the value.
    """
    # A little room for the line ends --stdin removes.
    limit = MAX_VALUE_BYTES + 4_096
    if stdin:
        stream = getattr(sys.stdin, "buffer", None)
        if stream is None:  # pragma: no cover - every supported stdin has a buffer
            data = sys.stdin.read().encode("utf-8")
        else:
            data = _read_limited(stream, limit)
        if len(data) > limit:
            raise SecretsError(
                f"Standard input holds more than {MAX_VALUE_BYTES:,} bytes; the limit is "
                f"{MAX_VALUE_BYTES:,}.",
                code=INPUT_INVALID,
            )
        return _value_from(data.rstrip(b"\r\n"), "standard input")
    if file is not None:
        try:
            with open(file, "rb") as handle:
                data = _read_limited(handle, MAX_VALUE_BYTES)
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            raise SecretsError(f"Could not read {file} ({reason}).", code=INPUT_INVALID) from None
        if len(data) > MAX_VALUE_BYTES:
            raise SecretsError(
                f"{file} is larger than {MAX_VALUE_BYTES:,} bytes, the limit for one value.",
                code=INPUT_INVALID,
            )
        return _value_from(data, str(file))
    if not can_prompt():
        raise SecretsError(
            f"No value to set, and {COMMAND} cannot ask for one without a terminal. Pipe it "
            "with --stdin, or pass --file FILE.",
            code=INPUT_INVALID,
        )
    import getpass

    try:
        typed = getpass.getpass(f"Value for {key} (input hidden): ")
    except UnicodeDecodeError:
        raise SecretsError(
            "The typed value is not valid text; use --file or --stdin.", code=INPUT_INVALID
        ) from None
    except EOFError:
        raise SecretsError("No value was typed.", code=INPUT_INVALID) from None
    data = typed.encode("utf-8", "surrogateescape")
    if len(data) > MAX_PROMPT_BYTES:
        raise SecretsError(
            "Long values can be cut off by the terminal; use --file or --stdin.",
            code=INPUT_INVALID,
        )
    return _value_from(data, "the prompt")


# ── change sets ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ChangeResult:
    """A change-set answer: the change set (``None`` for a dry run or no-op) and items."""

    change_set: dict[str, Any] | None
    dry_run: bool
    replayed: bool
    revision: int | None
    items: tuple[dict[str, Any], ...]

    @property
    def ref(self) -> str | None:
        ref = (self.change_set or {}).get("ref")
        return ref if isinstance(ref, str) else None

    @property
    def environment(self) -> dict[str, Any]:
        environment = (self.change_set or {}).get("environment")
        return environment if isinstance(environment, dict) else {}

    @property
    def new_revision(self) -> int | None:
        """The revision after an apply, else the one the dry run saw."""
        resulting = (self.change_set or {}).get("resulting_revision")
        return resulting if isinstance(resulting, int) else self.revision

    def with_result(self, *results: str) -> list[dict[str, Any]]:
        return [item for item in self.items if item.get("result") in results]


def parse_result(payload: dict[str, Any]) -> ChangeResult:
    """Check a change-set answer's shape."""
    items = payload.get("items")
    change_set = payload.get("change_set")
    revision = payload.get("revision")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise invalid_response()
    if change_set is not None and not isinstance(change_set, dict):
        raise invalid_response()
    return ChangeResult(
        change_set=change_set,
        dry_run=payload.get("dry_run") is True,
        replayed=payload.get("replayed") is True,
        revision=revision if isinstance(revision, int) and not isinstance(revision, bool) else None,
        items=tuple(items),
    )


def change_set_body(
    selection: Selection,
    items: Sequence[dict[str, Any]],
    *,
    dry_run: bool,
    label: str,
    message: str | None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """A change set for the selected environment; an apply gets a fresh idempotency key."""
    body: dict[str, Any] = {**selection_body(selection), "dry_run": dry_run}
    if not dry_run:
        body["idempotency_key"] = new_idempotency_key()
    if expected_revision is not None:
        body["expected_revision"] = expected_revision
    if message is not None:
        body["message"] = message
    body["client_label"] = label
    body["items"] = list(items)
    return body


def send(
    api: SecretsApi,
    selection: Selection,
    items: Sequence[dict[str, Any]],
    *,
    dry_run: bool,
    label: str = CLI_LABEL,
    message: str | None = None,
    expected_revision: int | None = None,
) -> ChangeResult:
    body = change_set_body(
        selection,
        items,
        dry_run=dry_run,
        label=label,
        message=message,
        expected_revision=expected_revision,
    )
    return parse_result(api.change_set(body))


# ── dry-run problems ──────────────────────────────────────────────────────────


def item_target(item: dict[str, Any]) -> str:
    """``KEY at PATH`` for a secret, ``PATH`` for a folder."""
    path = item.get("path") if isinstance(item.get("path"), str) else "/"
    key = item.get("key")
    if item.get("op") in SECRET_OPS or isinstance(key, str):
        return f"{key} at {path}"
    return str(path)


def item_reason(item: dict[str, Any]) -> str:
    """Why the preview refused an item: its code, else its type, never a value."""
    result = item.get("result")
    code = item.get("code")
    if result == "conflict":
        return code if isinstance(code, str) and code else "conflict"
    if result == "invalid":
        if isinstance(code, str) and code:
            reason = item.get("reason")
            return f"{code} ({reason})" if isinstance(reason, str) and reason else code
        kind = item.get("type")
        return kind if isinstance(kind, str) and kind else "invalid"
    return str(result)


def _problem_code(problems: Sequence[dict[str, Any]]) -> str:
    first = problems[0]
    if first.get("result") == "missing":
        return NOT_FOUND
    code = first.get("code")
    if first.get("result") == "conflict":
        return code if isinstance(code, str) and code else "Conflict"
    # Templates and includes name their own code; other invalid items are validation errors.
    return code if isinstance(code, str) and code else VALIDATION_ERROR


def problem_lines(problems: Sequence[dict[str, Any]], limit: int = LISTED) -> list[str]:
    lines = [f"{item_target(item)}: {item_reason(item)}" for item in problems[:limit]]
    if len(problems) > limit:
        lines.append(f"+{len(problems) - limit} more")
    return lines


def _composition_problem(item: dict[str, Any], context: ErrorContext) -> str | None:
    """The copy for one item refused for a template or include, from its details."""
    from dataclasses import replace

    from .errors import composition_message

    key = item.get("key")
    path = item.get("path")
    named = replace(
        context,
        key=key if isinstance(key, str) and key else None,
        path=path if isinstance(path, str) and path else context.path,
        subject=None if isinstance(key, str) and key else context.subject,
    )
    return composition_message(item.get("code"), item, named, reading=False)


def problems_error(
    problems: Sequence[dict[str, Any]],
    *,
    message: str | None = None,
    context: ErrorContext | None = None,
):
    """Exit 1 listing up to 20 refused items, never a value.

    One item refused for a template or an include gets that refusal's copy.
    """
    folder_not_empty = next(
        (item for item in problems if item.get("code") == "FolderNotEmpty"), None
    )
    if folder_not_empty is not None and message is None:
        message = (
            f"Folder {folder_not_empty.get('path') or 'this folder'} is not empty. "
            "Pass --recursive to delete it with its contents."
        )
    if message is None and context is not None and len(problems) == 1:
        message = _composition_problem(problems[0], context)
    if message is None:
        lines = "\n".join(f"  {line}" for line in problem_lines(problems))
        message = f"Nothing was changed; the preview refused these items:\n{lines}"
    details: dict[str, object] = {
        "items": [
            {
                "path": item.get("path"),
                "key": item.get("key"),
                "result": item.get("result"),
                "reason": item_reason(item),
                **{name: item[name] for name in _PROBLEM_DETAILS if item.get(name) is not None},
            }
            for item in problems[:LISTED]
        ]
    }
    if len(problems) > LISTED:
        details["more"] = len(problems) - LISTED
    keys = [item["key"] for item in problems if isinstance(item.get("key"), str)]
    if keys:
        details["keys"] = keys
    return SecretsError(message, code=_problem_code(problems), details=details)


def stop_on_problems(
    result: ChangeResult, *, message: str | None = None, context: ErrorContext | None = None
) -> None:
    """Stop before any question when the dry run refused an item."""
    problems = result.with_result(*PROBLEM_RESULTS)
    if problems:
        raise problems_error(problems, message=message, context=context)


# ── results ───────────────────────────────────────────────────────────────────

# Metadata a change-set item may carry besides its target and versions; never a value.
_PROBLEM_DETAILS = (
    "targets",
    "cycle",
    "links",
    "limit",
    "environment_refs",
    "dependents",
    "dependents_count",
)
_RESULT_EXTRAS = (
    "stored_key",
    "code",
    "type",
    "reason",
    "folders",
    "secrets",
    "before_kind",
    "after_kind",
    "source",
    "position",
    "before_position",
    "used_by_count",
    "keys_visible",
    "keys_visible_count",
    "keys_winner_changed",
    "keys_winner_changed_count",
    "keys_removed",
    "keys_removed_count",
    "targets",
    "cycle",
    "links",
    "limit",
    "environment_refs",
    "dependents",
    "dependents_count",
)


def _item_json(item: dict[str, Any]) -> dict[str, Any]:
    shown: dict[str, Any] = {
        "op": item.get("op"),
        "path": item.get("path"),
        "key": item.get("key"),
        "result": item.get("result"),
        "before_version": item.get("before_version"),
        "after_version": item.get("after_version"),
    }
    for extra in _RESULT_EXTRAS:
        if item.get(extra) is not None:
            shown[extra] = item[extra]
    return shown


def environment_json(result: ChangeResult, selection: Selection | None) -> dict[str, Any] | None:
    """The environment as the change set names it, else as the command selected it."""
    from .selection import LINK, is_environment_ref

    if result.environment:
        return {"ref": result.environment.get("ref"), "slug": result.environment.get("slug")}
    if selection is None:
        return None
    link = selection.link
    if is_environment_ref(selection.environment):
        slug = (
            link.environment_slug
            if link is not None and selection.environment_source == LINK
            else None
        )
        return {"ref": selection.environment, "slug": slug}
    return {"ref": None, "slug": selection.environment}


def result_json(
    result: ChangeResult,
    selection: Selection | None,
    items: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The JSON result of a write; ``change_set`` is ``None`` for dry runs and no-ops."""
    return {
        "change_set": result.ref,
        "environment": environment_json(result, selection),
        "dry_run": result.dry_run,
        "replayed": result.replayed,
        "revision": result.new_revision,
        "items": [_item_json(item) for item in (result.items if items is None else items)],
    }


def project_label(selection: Selection) -> str:
    """The project's name for messages, without a request: the link's cache or the selector."""
    from .selection import LINK

    link = selection.link
    if selection.environment_source == LINK or (
        link is not None and selection.project == link.project
    ):
        if link is not None and link.project_name:
            return link.project_name.rsplit("/", 1)[-1]
    return selection.project.rsplit("/", 1)[-1]


def environment_label(selection: Selection, result: ChangeResult | None = None) -> str:
    """The environment's slug when the server named it, else the link's cache or selector."""
    if result is not None:
        slug = result.environment.get("slug")
        if isinstance(slug, str) and slug:
            return slug
    return selection.environment_label


def where(selection: Selection, result: ChangeResult | None = None) -> str:
    """``payments-api / dev : /``."""
    return (
        f"{project_label(selection)} / {environment_label(selection, result)} : "
        f"{selection.paths[0]}"
    )


def version_of(item: dict[str, Any]) -> int | None:
    for name in ("after_version", "before_version"):
        version = item.get(name)
        if isinstance(version, int) and not isinstance(version, bool):
            return version
    return None


__all__ = [
    "CLI_LABEL",
    "EXISTING_RESULTS",
    "IMPORT_LABEL",
    "MAX_ITEMS",
    "PROBLEM_RESULTS",
    "VALUE_ON_COMMAND_LINE_MESSAGE",
    "ChangeResult",
    "change_set_body",
    "check_comment",
    "check_keys",
    "check_message",
    "check_value_sources",
    "environment_label",
    "parse_result",
    "problems_error",
    "read_value",
    "result_json",
    "send",
    "stop_on_problems",
    "version_of",
    "where",
]
