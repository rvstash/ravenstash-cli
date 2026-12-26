"""Files `rvs secrets import` reads: dotenv, JSON, and YAML.

A file becomes a list of entries (key, value, and an optional comment), or it
is refused whole: nothing is renamed, coerced, or skipped. A refusal names the
line and the key when they are known and a reason code; it never contains a
value or an excerpt of the file, so its text is safe in a terminal, a log, or
an agent transcript.

JSON is a flat object of strings and integers, or an array of
``{key, value, comment?}`` elements, the shape another secrets manager exports;
it is recognized by its shape. YAML is read as an event stream without implicit
typing, so every scalar keeps its source text.
"""

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..identity import COMMAND
from .api import MAX_COMMENT_CHARACTERS, MAX_VALUE_BYTES, SECRET_KEY_RE
from .envpolicy import shown
from .errors import IMPORT_INVALID, SecretsError


if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence


DOTENV = "dotenv"
JSON = "json"
YAML = "yaml"
FORMATS = (DOTENV, JSON, YAML)

MAX_IMPORT_BYTES = 1_048_576
MAX_IMPORT_KEYS = 1_000
LISTED_KEYS = 20

# The shapes a file can have; the array shape is recognized, never named.
DOTENV_SHAPE = "dotenv"
JSON_OBJECT_SHAPE = "json-object"
JSON_ARRAY_SHAPE = "json-array"
YAML_SHAPE = "yaml"

LITERAL_NEWLINE_WARNING = (
    "Some values contain a literal \\n. If this file came from another tool's dotenv "
    "export, multi-line values were flattened there; import its JSON export instead."
)

_EXPORT = re.compile(r"export[ \t]+")
_KEY_PART = re.compile(r"([^\s=#'\"]+)[ \t]*(=)[ \t]*")
_AFTER_QUOTE = re.compile(r"[ \t]*(?:#[^\n]*)?(?=\n|$)")
_COMMENT_START = re.compile(r"[ \t]#")
_DOUBLE_QUOTED_ESCAPES = {"\\": "\\", '"': '"', "n": "\n", "r": "\r", "t": "\t"}
_YAML_NULLS = frozenset({"", "~", "null", "Null", "NULL"})
# Line breaks YAML 1.1 readers accept besides CR and LF; a YAML 1.2 reader keeps them.
_YAML_LINE_BREAK = re.compile("[\x85\u2028\u2029]")


@dataclass(frozen=True)
class Entry:
    """One secret from a file; ``comment`` is ``None`` when the file has none for it."""

    key: str
    value: str
    comment: str | None = None
    line: int | None = None


@dataclass
class Parsed:
    entries: list[Entry]
    shape: str
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def invalid(
    message: str,
    *,
    reason: str,
    line: int | None = None,
    key: str | None = None,
    entry: int | None = None,
) -> SecretsError:
    """An ``ImportInvalid`` refusal: ``{line?, entry?, key?, reason}`` in its details, never a value."""
    details: dict[str, object] = {"reason": reason}
    if line is not None:
        details["line"] = line
    if entry is not None:
        details["entry"] = entry
    if key is not None:
        details["key"] = key
    return SecretsError(message, code=IMPORT_INVALID, details=details)


def format_for(name: str, requested: str | None) -> str:
    """``--format``, else the file extension: ``.json``; ``.yaml`` or ``.yml``; else dotenv."""
    if requested is not None:
        return requested
    lowered = name.lower()
    if lowered.endswith(".json"):
        return JSON
    if lowered.endswith((".yaml", ".yml")):
        return YAML
    return DOTENV


def parse(data: bytes, format_name: str, *, max_value_bytes: int = MAX_VALUE_BYTES) -> Parsed:
    """Parse an import file; refuse it whole on the first problem."""
    if len(data) > MAX_IMPORT_BYTES:
        raise invalid(
            f"The file is {len(data):,} bytes; an import reads at most {MAX_IMPORT_BYTES:,}. "
            "Split it into several files.",
            reason="file_too_large",
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        line = data.count(b"\n", 0, exc.start) + 1
        raise invalid(
            f"Line {line} is not valid UTF-8; secrets must be UTF-8 text.",
            reason="not_utf8",
            line=line,
        ) from None
    if format_name == JSON:
        parsed = parse_json(text)
    elif format_name == YAML:
        parsed = parse_yaml(text)
    else:
        parsed = parse_dotenv(text)
    check_entries(parsed.entries, max_value_bytes)
    return parsed


# ── checks every format shares ────────────────────────────────────────────────


def _check_key(key: object, *, line: int | None = None, entry: int | None = None) -> str:
    if isinstance(key, str) and SECRET_KEY_RE.fullmatch(key):
        return key
    # A key that breaks the grammar may be part of a value: it is never shown.
    where = f"Line {line}" if line is not None else f"Entry {entry}" if entry else "The file"
    raise invalid(
        f"{where} has a key that is not a secret name (up to 255 letters, digits, '_', '.' "
        "or '-', starting with a letter or '_').",
        reason="key_invalid",
        line=line,
        entry=entry,
    )


def _not_text(what: str, key: str, line: int | None) -> SecretsError:
    at = f" (line {line})" if line is not None else ""
    return invalid(
        f"The {what} of {key}{at} holds an unpaired surrogate escape such as \\ud800, "
        "which is not text.",
        reason="not_utf8",
        line=line,
        key=key,
    )


def _check_value(key: str, value: str, line: int | None, max_bytes: int) -> None:
    at = f" (line {line})" if line is not None else ""
    if "\x00" in value:
        raise invalid(
            f"The value of {key}{at} contains a NUL character, which secrets cannot hold.",
            reason="value_nul",
            line=line,
            key=key,
        )
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        # JSON and YAML escapes can spell one half of a surrogate pair.
        raise _not_text("value", key, line) from None
    if size > max_bytes:
        raise invalid(
            f"The value of {key}{at} is {size:,} bytes; the limit is {max_bytes:,}.",
            reason="value_too_large",
            line=line,
            key=key,
        )


def _is_text(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def check_entries(entries: Sequence[Entry], max_value_bytes: int) -> None:
    """Values, comments, the key count, and names that differ only by case."""
    if len(entries) > MAX_IMPORT_KEYS:
        raise invalid(
            f"The file holds {len(entries):,} keys; an import holds at most "
            f"{MAX_IMPORT_KEYS:,}. Split it into several files.",
            reason="too_many_keys",
        )
    seen: dict[str, Entry] = {}
    for entry in entries:
        _check_value(entry.key, entry.value, entry.line, max_value_bytes)
        if entry.comment is not None and not _is_text(entry.comment):
            raise _not_text("comment", entry.key, entry.line)
        if entry.comment is not None and len(entry.comment) > MAX_COMMENT_CHARACTERS:
            raise invalid(
                f"The comment of {entry.key} is longer than {MAX_COMMENT_CHARACTERS:,} characters.",
                reason="comment_too_long",
                line=entry.line,
                key=entry.key,
            )
        folded = entry.key.lower()
        earlier = seen.get(folded)
        if earlier is not None:
            if earlier.line is not None and entry.line is not None:
                where = f" (lines {earlier.line} and {entry.line})"
            else:
                where = ""
            names = earlier.key if earlier.key == entry.key else f"{earlier.key} and {entry.key}"
            raise invalid(
                f"{names} name the same secret{where}; keys are compared ignoring case. "
                "Keep one of them.",
                reason="duplicate_key",
                line=entry.line,
                key=entry.key,
            )
        seen[folded] = entry


# ── dotenv ────────────────────────────────────────────────────────────────────


def parse_dotenv(text: str) -> Parsed:
    """``[export ]KEY=VALUE`` lines; no interpolation, nothing renamed.

    A byte order mark is dropped and CRLF becomes LF. A lone CR stays inside
    quotes and is refused elsewhere: a file with CR line ends would otherwise
    read as one line. Blank lines and ``#`` lines are skipped. Single-quoted
    values are literal and may span lines (``'\\''`` writes a quote);
    double-quoted values know only the escapes ``\\\\``, ``\\"``, ``\\n``,
    ``\\r`` and ``\\t``; unquoted values end at the line end or at a ``#``
    after whitespace, and surrounding blanks are dropped. Only blanks or a
    comment may follow a closing quote.
    """
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    entries: list[Entry] = []
    literal_newline = False
    position = 0
    line = 1
    length = len(text)
    while position < length:
        end = text.find("\n", position)
        if end == -1:
            end = length
        row = text[position:end]
        stripped = row.lstrip(" \t")
        if not stripped.strip("\r") or stripped.startswith("#"):
            _refuse_carriage_return(row, line)
            position = end + 1
            line += 1
            continue
        start_line = line
        cursor = position + len(row) - len(stripped)
        if (export := _EXPORT.match(text, cursor, end)) is not None:
            cursor = export.end()
        key_part = _KEY_PART.match(text, cursor, end)
        if key_part is None:
            raise invalid(f"Line {start_line} is not KEY=VALUE.", reason="syntax", line=start_line)
        key = _check_key(key_part.group(1), line=start_line)
        cursor = key_part.end()
        quote = text[cursor : cursor + 1]
        if quote == "'":
            value, cursor, line = _single_quoted(text, cursor + 1, line, start_line, key)
            literal_newline = literal_newline or "\\n" in value
        elif quote == '"':
            value, cursor, line = _double_quoted(text, cursor + 1, line, start_line, key)
        else:
            rest = text[key_part.end(2) : end]
            _refuse_carriage_return(rest, line, key)
            comment = _COMMENT_START.search(rest)
            value = (rest[: comment.start()] if comment else rest).strip(" \t")
            literal_newline = literal_newline or "\\n" in value
            entries.append(Entry(key, value, line=start_line))
            position = end + 1
            line += 1
            continue
        line_end = text.find("\n", cursor)
        _refuse_carriage_return(text[cursor : length if line_end == -1 else line_end], line, key)
        trailing = _AFTER_QUOTE.match(text, cursor)
        if trailing is None:
            raise invalid(
                f"Line {line} has text after the closing quote of {key}; only a comment may "
                "follow it.",
                reason="text_after_quote",
                line=line,
                key=key,
            )
        entries.append(Entry(key, value, line=start_line))
        position = trailing.end() + 1
        line += 1
    warnings = [LITERAL_NEWLINE_WARNING] if literal_newline else []
    return Parsed(entries, DOTENV_SHAPE, warnings)


def _refuse_carriage_return(outside_quotes: str, line: int, key: str | None = None) -> None:
    """Refuse a CR outside quotes, which only a file with CR line ends would hold."""
    if "\r" in outside_quotes:
        raise invalid(
            f"Line {line} has a carriage return outside quotes, as a file with CR line ends "
            "does. Save it with LF or CRLF line ends.",
            reason="carriage_return",
            line=line,
            key=key,
        )


def _unterminated(key: str, start_line: int) -> SecretsError:
    return invalid(
        f"The quoted value of {key} that starts on line {start_line} has no closing quote.",
        reason="unterminated_quote",
        line=start_line,
        key=key,
    )


def _single_quoted(
    text: str, cursor: int, line: int, start_line: int, key: str
) -> tuple[str, int, int]:
    """A literal value up to the next quote; ``'\\''`` continues it with a quote."""
    parts: list[str] = []
    while True:
        close = text.find("'", cursor)
        if close == -1:
            raise _unterminated(key, start_line)
        parts.append(text[cursor:close])
        line += text.count("\n", cursor, close)
        cursor = close + 1
        if text.startswith("\\''", cursor):
            parts.append("'")
            cursor += 3
            continue
        return "".join(parts), cursor, line


def _double_quoted(
    text: str, cursor: int, line: int, start_line: int, key: str
) -> tuple[str, int, int]:
    parts: list[str] = []
    length = len(text)
    while True:
        if cursor >= length:
            raise _unterminated(key, start_line)
        character = text[cursor]
        if character == '"':
            return "".join(parts), cursor + 1, line
        if character == "\\":
            escaped = _DOUBLE_QUOTED_ESCAPES.get(text[cursor + 1 : cursor + 2])
            if escaped is None:
                raise invalid(
                    f"The value of {key} (line {line}) has a backslash escape other than "
                    '\\\\, \\", \\n, \\r and \\t.',
                    reason="escape_invalid",
                    line=line,
                    key=key,
                )
            parts.append(escaped)
            cursor += 2
            continue
        if character == "\n":
            line += 1
        parts.append(character)
        cursor += 1


# ── JSON ──────────────────────────────────────────────────────────────────────


class _Object(dict):
    """A JSON object that remembers the first name repeated in it, ignoring case."""

    repeated: tuple[str, str] | None = None


def _object_hook(pairs: list[tuple[str, Any]]) -> _Object:
    found = _Object()
    folded: dict[str, str] = {}
    for name, value in pairs:
        earlier = folded.get(name.lower())
        if earlier is not None and found.repeated is None:
            found.repeated = (earlier, name)
        folded.setdefault(name.lower(), name)
        found[name] = value
    return found


def _refuse_constant(_name: str) -> Any:
    raise ValueError("NaN and Infinity are not JSON values")


def parse_json(text: str) -> Parsed:
    try:
        document = json.loads(
            text.removeprefix("\ufeff"),
            object_pairs_hook=_object_hook,
            parse_constant=_refuse_constant,
        )
    except json.JSONDecodeError as exc:
        raise invalid(
            f"Line {exc.lineno} is not valid JSON ({exc.msg}).", reason="syntax", line=exc.lineno
        ) from None
    except ValueError, RecursionError:
        raise invalid(
            "The file is not valid JSON, or a number in it is too large.", reason="syntax"
        ) from None
    if isinstance(document, dict):
        return Parsed(_json_object(document), JSON_OBJECT_SHAPE)
    if isinstance(document, list):
        entries = _json_array(document)
        notes = [note] if (note := _included_note(document)) is not None else []
        return Parsed(entries, JSON_ARRAY_SHAPE, notes=notes)
    raise invalid(
        "A JSON import is an object of names and values, or an array of "
        "{key, value, comment} entries.",
        reason="shape",
    )


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, float):
        return "a number with a fraction or exponent"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, dict):
        return "an object"
    return "not a string"


def _json_object(document: dict[str, Any]) -> list[Entry]:
    repeated = getattr(document, "repeated", None)
    if repeated is not None:
        first, second = repeated
        keys = [name for name in (first, second) if SECRET_KEY_RE.fullmatch(name)]
        names = " and ".join(dict.fromkeys(keys)) or "Two names"
        raise invalid(
            f"{names} name the same secret; keys are compared ignoring case. Keep one of them.",
            reason="duplicate_key",
            key=keys[-1] if keys else None,
        )
    entries: list[Entry] = []
    for name, value in document.items():
        key = _check_key(name)
        if isinstance(value, str):
            entries.append(Entry(key, value))
        elif isinstance(value, int) and not isinstance(value, bool):
            entries.append(Entry(key, str(value)))
        else:
            raise invalid(
                f"The value of {key} is {_json_type(value)}; values must be strings or integers.",
                reason="value_type",
                key=key,
            )
    return entries


def _entry_name(element: dict[str, Any], index: int) -> str:
    key = element.get("key")
    return key if isinstance(key, str) and SECRET_KEY_RE.fullmatch(key) else f"entry {index}"


def _hidden_values(names: list[str]) -> SecretsError:
    count = len(names)
    exported = (
        "entry was exported without its value"
        if count == 1
        else "entries were exported without their values"
    )
    return invalid(
        f"{count} {exported} (the exporting identity could not read them): {shown(names, LISTED_KEYS)}. "
        "Export again with an identity that can read every value.",
        reason="values_hidden",
    )


def _included_note(document: list[Any]) -> str | None:
    """Entries with an empty ``secretPath`` came from a folder the exported one includes."""
    included = [
        _entry_name(element, index)
        for index, element in enumerate(document, start=1)
        if isinstance(element, dict) and element.get("secretPath") == ""
    ]
    if not included:
        return None
    count = len(included)
    noun = "entry was" if count == 1 else "entries were"
    pronoun = "it becomes an own key" if count == 1 else "they become own keys"
    return (
        f"{count} {noun} delivered by an include in the exported folder "
        f"({shown(included, LISTED_KEYS)}); {pronoun} of this folder. To share them instead, "
        f"keep them in their own folder and run {COMMAND} secrets include add."
    )


def _json_array(document: list[Any]) -> list[Entry]:
    """``[{key, value, comment?}, ...]``: refused when values are hidden or personal."""
    elements: list[dict[str, Any]] = []
    for index, element in enumerate(document, start=1):
        if not isinstance(element, dict):
            raise invalid(
                f"Entry {index} of the array is not an object with key and value.",
                reason="shape",
            )
        if getattr(element, "repeated", None) is not None:
            raise invalid(
                f"Entry {index} of the array names a field twice.", reason="duplicate_field"
            )
        elements.append(element)
    hidden = [
        _entry_name(element, index)
        for index, element in enumerate(elements, start=1)
        if element.get("secretValueHidden") is True
    ]
    if hidden:
        raise _hidden_values(hidden)
    personal = [
        _entry_name(element, index)
        for index, element in enumerate(elements, start=1)
        if "type" in element and element["type"] != "shared"
    ]
    if personal:
        count = len(personal)
        noun = "entry is a personal override" if count == 1 else "entries are personal overrides"
        raise invalid(
            f"{count} {noun}: {shown(personal, LISTED_KEYS)}. Export again without personal overrides.",
            reason="personal_override",
        )
    folders = {
        element["secretPath"]
        for element in elements
        if isinstance(element.get("secretPath"), str) and element["secretPath"]
    }
    if len(folders) > 1:
        raise invalid(
            "The entries come from several folders; import one folder at a time with --path.",
            reason="several_folders",
        )
    entries: list[Entry] = []
    for index, element in enumerate(elements, start=1):
        key = _check_key(element.get("key"), entry=index)
        value = element.get("value")
        if not isinstance(value, str):
            raise invalid(
                f"The value of {key} is {_json_type(value)}; values must be strings.",
                reason="value_type",
                key=key,
            )
        comment = element.get("comment")
        if comment is not None and not isinstance(comment, str):
            raise invalid(
                f"The comment of {key} is {_json_type(comment)}; comments must be strings.",
                reason="comment_type",
                key=key,
            )
        entries.append(Entry(key, value, comment))
    return entries


# ── YAML ──────────────────────────────────────────────────────────────────────


def parse_yaml(text: str) -> Parsed:
    """Exactly one mapping of scalars, each kept as its source text.

    The event stream is read without a constructor, so nothing is typed:
    ``0123``, ``on``, ``1e3`` and ``12:30`` stay as written. Aliases, anchors,
    tags, merge keys, nesting, a null value, and further documents are refused;
    so are names repeated ignoring case, which a YAML reader would merge.
    """
    if (found := _YAML_LINE_BREAK.search(text)) is not None:
        character = found.group()
        line = text.count("\n", 0, found.start()) + 1
        raise invalid(
            f"Line {line} holds a raw U+{ord(character):04X} line break, which YAML "
            f"readers handle differently; write it as \\u{ord(character):04x} inside a "
            "double-quoted value.",
            reason="line_break",
            line=line,
        )
    return Parsed(_yaml_entries(_yaml_events(text)), YAML_SHAPE)


def _yaml_events(text: str) -> Iterator[Any]:
    """Parse events one at a time, so a refusal stops the parser at the first problem.

    The pure-Python scanner slows down sharply on deep flow nesting, which the
    first nested event already refuses.
    """
    import yaml

    events = yaml.parse(text, Loader=yaml.SafeLoader)
    while True:
        try:
            event = next(events)
        except StopIteration:
            return
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
            line = mark.line + 1 if mark is not None else None
            # The parser's own text quotes the document, so it is never shown.
            where = f"Line {line}" if line is not None else "The file"
            raise invalid(f"{where} is not valid YAML.", reason="syntax", line=line) from None
        yield event


def _line(event: Any) -> int:
    return event.start_mark.line + 1


def _yaml_refusal(event: Any, what: str, reason: str) -> SecretsError:
    line = _line(event)
    return invalid(
        f"Line {line}: {what}. A YAML import is one mapping of names to plain or quoted values.",
        reason=reason,
        line=line,
    )


def _yaml_scalar(event: Any, *, role: str) -> None:
    import yaml

    if isinstance(event, yaml.AliasEvent):
        raise _yaml_refusal(event, "aliases are not read", "alias")
    if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
        raise _yaml_refusal(event, f"the {role} is nested", "nested")
    if not isinstance(event, yaml.ScalarEvent):  # pragma: no cover - the parser's grammar
        raise _yaml_refusal(event, f"the {role} is not a scalar", "shape")
    if event.anchor is not None:
        raise _yaml_refusal(event, "anchors are not read", "anchor")
    if event.tag is not None:
        raise _yaml_refusal(event, "tags are not read", "tag")


def _yaml_entries(events: Iterable[Any]) -> list[Entry]:
    import yaml

    stream = iter(events)
    entries: list[Entry] = []
    documents = 0
    for event in stream:
        if isinstance(event, (yaml.StreamStartEvent, yaml.StreamEndEvent, yaml.DocumentEndEvent)):
            continue
        if isinstance(event, yaml.DocumentStartEvent):
            documents += 1
            if documents > 1:
                raise _yaml_refusal(event, "a second document starts", "documents")
            continue
        if not isinstance(event, yaml.MappingStartEvent):
            if isinstance(event, yaml.ScalarEvent) and event.value == "" and event.style is None:
                continue  # an empty document
            raise _yaml_refusal(event, "the document is not a mapping", "shape")
        if event.anchor is not None:
            raise _yaml_refusal(event, "anchors are not read", "anchor")
        if event.tag is not None:
            raise _yaml_refusal(event, "tags are not read", "tag")
        entries.extend(_yaml_mapping(stream))
    return entries


def _yaml_mapping(stream: Iterable[Any]) -> list[Entry]:
    import yaml

    entries: list[Entry] = []
    iterator = iter(stream)
    for event in iterator:
        if isinstance(event, yaml.MappingEndEvent):
            return entries
        _yaml_scalar(event, role="name")
        line = _line(event)
        if event.style is None and event.value == "<<":
            raise _yaml_refusal(event, "merge keys are not read", "merge_key")
        key = _check_key(event.value, line=line)
        value_event = next(iterator)
        _yaml_scalar(value_event, role=f"value of {key}")
        if value_event.style is None and value_event.value in _YAML_NULLS:
            raise invalid(
                f"{key} is null at line {line}; write '' for an empty value or remove the key.",
                reason="null",
                line=line,
                key=key,
            )
        entries.append(Entry(key, value_event.value, line=line))
    return entries  # pragma: no cover - the parser always closes a mapping


__all__ = [
    "DOTENV",
    "FORMATS",
    "JSON",
    "LITERAL_NEWLINE_WARNING",
    "MAX_IMPORT_BYTES",
    "MAX_IMPORT_KEYS",
    "YAML",
    "Entry",
    "Parsed",
    "format_for",
    "parse",
    "parse_dotenv",
    "parse_json",
    "parse_yaml",
]
