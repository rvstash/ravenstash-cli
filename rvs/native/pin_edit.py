"""Write a project pin into uv or npm configuration, changing nothing else.

Edits are made on the text, so comments and formatting outside the pin stay as
they are, and each result is parsed again and compared with the intended
change before anything is written. A file rvs cannot edit this way (an inline
TOML index array, for example) is left alone with instructions instead.
"""

import copy
import re
import tomllib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .pin import address_host, parse_npmrc, uv_indexes, uv_settings


if TYPE_CHECKING:
    from pathlib import Path


# The comment rvs writes above a pin. Its prefix finds it again on the next run.
COMMENT_PREFIX = "# Ravenstash "
PIN_INDEX_NAME = "ravenstash"


class PinEditError(ValueError):
    """The pin cannot be written safely; the message says what to do instead."""


@dataclass
class PinEdit:
    text: str
    # One line per change to show before writing.
    changes: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.changes)


def pin_comment(description: str) -> str:
    """The comment that explains a pin, such as `repository acme/frontend`."""
    return (
        f"{COMMENT_PREFIX}{description}: installs of this project download through it. "
        "Written by `rvs art native init`; change it with the same command."
    )


def _toml_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _comment_start(lines: list[str], line: int) -> int:
    """Return where rvs's own comment above *line* starts (or *line*)."""
    start = line
    while start > 0 and lines[start - 1].startswith(COMMENT_PREFIX):
        start -= 1
    return start


def _splice(lines: list[str], edits: list[tuple[int, int, list[str]]]) -> list[str]:
    """Replace each `[start, end)` range of *lines*; ranges must not overlap."""
    result = list(lines)
    for start, end, new in sorted(edits, key=lambda item: item[0], reverse=True):
        result[start:end] = new
    return result


def _append(lines: list[str], block: list[str], newline: str) -> list[str]:
    """Add *block* at the end, separated from earlier content by one blank line."""
    result = list(lines)
    if result and not result[-1].endswith(("\n", "\r")):
        result[-1] += newline
    if result and result[-1].strip():
        result.append(newline)
    return [*result, *block]


# uv -------------------------------------------------------------------------

_HEADER_RE = re.compile(r"^\s*\[")


def _index_header_re(path: Path) -> re.Pattern[str]:
    table = r"index" if path.name == "uv.toml" else r"tool\s*\.\s*uv\s*\.\s*index"
    return re.compile(rf"^\s*\[\[\s*{table}\s*\]\]\s*(#.*)?$")


def _block_end(lines: list[str], header: int) -> int:
    """Return the line after the table at *header*, leaving out its trailing blank
    and comment lines, which belong to whatever follows."""
    end = header + 1
    while end < len(lines) and not _HEADER_RE.match(lines[end]):
        end += 1
    while end > header + 1 and (
        not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")
    ):
        end -= 1
    return end


def _key_line(lines: list[str], start: int, end: int, key: str) -> int | None:
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    return next((number for number in range(start, end) if pattern.match(lines[number])), None)


def _legacy_index_url_line(path: Path, lines: list[str]) -> int | None:
    """Return the line of uv's legacy `index-url` setting."""
    settings = None if path.name == "uv.toml" else re.compile(r"^\s*\[\s*tool\s*\.\s*uv\s*\]")
    inside = settings is None
    for number, line in enumerate(lines):
        if _HEADER_RE.match(line):
            inside = settings is not None and bool(settings.match(line))
        elif inside and re.match(r"^\s*index-url\s*=", line):
            return number
    return None


def _referenced_indexes(path: Path, data: dict) -> set[str]:
    """Return the index names that `[tool.uv.sources]` entries use."""
    sources = uv_settings(path, data).get("sources")
    names: set[str] = set()
    if isinstance(sources, dict):
        for value in sources.values():
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, dict) and isinstance(item.get("index"), str):
                    names.add(item["index"])
    return names


def edit_uv_config(
    path: Path,
    text: str,
    *,
    ours: int | None,
    url: str,
    publish_url: str | None,
    comment: str,
    replace_foreign: bool,
) -> PinEdit:
    """Pin *url* as uv's default index in *text*, the contents of *path*.

    *ours* is the position, among the file's indexes, of an existing pin to
    move: only its `url`, its `publish-url`, and the comment above it change.
    Without one, a `ravenstash` index is added at the end. Another default
    index, or the legacy `index-url`, is a conflict unless *replace_foreign*,
    which removes it.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PinEditError(f"{path.name} is not valid TOML: {exc}") from exc
    settings = uv_settings(path, data)
    indexes = uv_indexes(settings)
    lines = text.splitlines(keepends=True)
    newline = _newline(text)
    header_re = _index_header_re(path)
    headers = [number for number, line in enumerate(lines) if header_re.match(line)]
    raw = settings.get("index")
    if raw is not None and (not isinstance(raw, list) or len(headers) != len(raw)):
        raise PinEditError(
            f"{path.name} defines uv indexes in a form rvs does not edit, such as an inline "
            "array. Add the index that `rvs art native config uv` prints by hand."
        )
    foreign = [
        position
        for position, index in enumerate(indexes)
        if index.get("default") is True and position != ours
    ]
    legacy = settings.get("index-url") if isinstance(settings.get("index-url"), str) else None
    if (foreign or legacy) and not replace_foreign:
        current = indexes[foreign[0]].get("url") if foreign else legacy
        raise PinEditError(
            f"{path.name} already names another default index, on {address_host(str(current))}. "
            "Pass --replace to remove it and pin Ravenstash instead."
        )
    edits: list[tuple[int, int, list[str]]] = []
    changes: list[str] = []
    referenced = _referenced_indexes(path, data)
    for position in foreign:
        name = indexes[position].get("name")
        if isinstance(name, str) and name in referenced:
            raise PinEditError(
                f"[tool.uv.sources] uses the default index '{name}' of {path.name}; "
                "change those sources first, then run init again."
            )
        header = headers[position]
        edits.append((_comment_start(lines, header), _block_end(lines, header), []))
        changes.append(
            f"remove the default index on {address_host(str(indexes[position].get('url')))}"
        )
    if legacy:
        number = _legacy_index_url_line(path, lines)
        if number is None:
            raise PinEditError(f"rvs cannot find `index-url` in {path.name}; remove it by hand.")
        edits.append((number, number + 1, []))
        changes.append(f"remove index-url, on {address_host(legacy)}")

    expected = [index for position, index in enumerate(indexes) if position not in foreign]
    if ours is not None:
        header = headers[ours]
        end = _block_end(lines, header)
        entry = dict(indexes[ours])
        entry["url"] = url
        if publish_url:
            entry["publish-url"] = publish_url
        else:
            entry.pop("publish-url", None)
        url_line = _key_line(lines, header + 1, end, "url")
        if url_line is None:
            raise PinEditError(f"rvs cannot find the index url in {path.name}; edit it by hand.")
        indent = lines[url_line][: len(lines[url_line]) - len(lines[url_line].lstrip())]
        publish_line = _key_line(lines, header + 1, end, "publish-url")
        body = list(lines[header + 1 : end])
        body[url_line - header - 1] = f"{indent}url = {_toml_string(url)}{newline}"
        publish = (
            [f"{indent}publish-url = {_toml_string(publish_url)}{newline}"] if publish_url else []
        )
        if publish_line is not None:
            body[publish_line - header - 1 : publish_line - header] = publish
        else:
            position = url_line - header
            body[position:position] = publish
        start = _comment_start(lines, header)
        block = [comment + newline, lines[header], *body]
        if block != lines[start:end]:
            edits.append((start, end, block))
            changes.append(f"set the default index to {url}")
        expected[[p for p in range(len(indexes)) if p not in foreign].index(ours)] = entry
        new_lines = _splice(lines, edits)
    else:
        # An index --replace removes may carry the name; any other one keeps it.
        if any(
            index.get("name") == PIN_INDEX_NAME
            for position, index in enumerate(indexes)
            if position not in foreign
        ):
            raise PinEditError(
                f"{path.name} already has an index named '{PIN_INDEX_NAME}' that is not a "
                "Ravenstash pin of this profile. Rename or remove it, then run init again."
            )
        header = "[[index]]" if path.name == "uv.toml" else "[[tool.uv.index]]"
        block = [
            comment,
            header,
            f"name = {_toml_string(PIN_INDEX_NAME)}",
            f"url = {_toml_string(url)}",
            "default = true",
            'authenticate = "always"',
            *([f"publish-url = {_toml_string(publish_url)}"] if publish_url else []),
        ]
        entry = {"name": PIN_INDEX_NAME, "url": url, "default": True, "authenticate": "always"}
        if publish_url:
            entry["publish-url"] = publish_url
        expected.append(entry)
        changes.append(f"add the default index {url}")
        new_lines = _append(_splice(lines, edits), [line + newline for line in block], newline)
    if not changes:
        return PinEdit(text)
    new_text = "".join(new_lines)
    _verify_uv(path, data, new_text, expected, drop_legacy=legacy is not None)
    return PinEdit(new_text, changes)


def _verify_uv(
    path: Path, before: dict, new_text: str, indexes: list[dict], *, drop_legacy: bool
) -> None:
    """Check that only the index list, and a removed `index-url`, changed."""
    try:
        after = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise PinEditError(
            f"rvs could not edit {path.name} safely ({exc}); add the index by hand."
        ) from exc
    expected = copy.deepcopy(before)
    settings = (
        expected if path.name == "uv.toml" else expected.setdefault("tool", {}).setdefault("uv", {})
    )
    settings["index"] = indexes
    if drop_legacy:
        settings.pop("index-url", None)
    if after != expected:
        raise PinEditError(
            f"rvs could not edit {path.name} without changing other settings; "
            "add the index that `rvs art native config uv` prints by hand."
        )


# npm ------------------------------------------------------------------------

_REGISTRY_LINE_RE = re.compile(r"^\s*registry\s*=")


def edit_npmrc(
    path: Path, text: str, *, url: str, comment: str, ours: bool, replace_foreign: bool
) -> PinEdit:
    """Pin *url* as the `registry=` of the npmrc *text*.

    *ours* says the current registry is a Ravenstash pin of this profile, which
    is rewritten in place; any other registry line needs *replace_foreign*.
    Only the top-level settings, before any `[section]`, are npm's.
    """
    lines = text.splitlines(keepends=True)
    newline = _newline(text)
    section = next(
        (number for number, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines)
    )
    registry_lines = [number for number in range(section) if _REGISTRY_LINE_RE.match(lines[number])]
    if registry_lines and not ours and not replace_foreign:
        current = dict(parse_npmrc(text)).get("registry") or ""
        raise PinEditError(
            f"{path.name} already sets a registry, on {address_host(current)}. "
            "Pass --replace to pin Ravenstash instead."
        )
    block = [comment + newline, f"registry={url}{newline}"]
    if registry_lines:
        last = registry_lines[-1]
        start = _comment_start(lines, last)
        if len(registry_lines) == 1 and lines[start : last + 1] == block:
            return PinEdit(text)
        edits = [(_comment_start(lines, number), number + 1, []) for number in registry_lines[:-1]]
        edits.append((start, last + 1, block))
        new_lines = _splice(lines, edits)
        changes = [f"set registry={url}"]
    else:
        new_lines = _append(lines[:section], block, newline)
        if section < len(lines):
            new_lines.append(newline)
        new_lines.extend(lines[section:])
        changes = [f"add registry={url}"]
    new_text = "".join(new_lines)
    before = [entry for entry in parse_npmrc(text) if entry[0] != "registry"]
    after = parse_npmrc(new_text)
    if (
        [entry for entry in after if entry[0] != "registry"] != before
        or dict(after).get("registry") != url
        or not new_text.endswith("".join(lines[section:]))
    ):
        raise PinEditError(f"rvs could not edit {path.name} safely; set registry={url} by hand.")
    return PinEdit(new_text, changes)
