"""Write a project pin into the configuration of Cargo, NuGet, or Composer.

As in `pin_edit.py`, only the text of the pin changes, and each result is parsed again and
compared before anything is written.
"""

import json
import re
import tomllib
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

from .dotnet import NUGET_ORG_HOSTS
from .pin import address_host
from .pin_edit import (
    _HEADER_RE,
    PIN_INDEX_NAME,
    PinEdit,
    PinEditError,
    _append,
    _block_end,
    _comment_start,
    _newline,
    _splice,
    _toml_string,
)


if TYPE_CHECKING:
    from pathlib import Path


_CRATES_IO = "crates-io"


# Cargo ----------------------------------------------------------------------


def edit_cargo_config(
    path: Path, text: str, *, ours: str | None, url: str, comment: str, replace_foreign: bool
) -> PinEdit:
    """Put the registry *url* in the place of crates.io in a `.cargo/config.toml`.

    *ours* is the name of the registry that is a pin already: only its address changes.
    """
    by_hand = "Write the configuration that `rvs art native config cargo` prints by hand."
    data = _toml(path, text)
    lines = text.splitlines(keepends=True)
    newline = _newline(text)
    registries = _table(data, "registries")
    if ours is not None:
        header = _toml_header(lines, "registries", ours)
        number = None
        if header is not None:
            block = range(header + 1, _block_end(lines, header))
            number = next((at for at in block if re.match(r"\s*index\s*=", lines[at])), None)
        if header is None or number is None:
            raise PinEditError(f"rvs cannot find the registry '{ours}' in {path.name}. {by_hand}")
        indent = lines[number][: len(lines[number]) - len(lines[number].lstrip())]
        edits = [(number, number + 1, [f"{indent}index = {_toml_string(url)}{newline}"])]
        start = _comment_start(lines, header)
        if start < header:
            edits.append((start, header, [comment + newline]))
        registries[ours]["index"] = url
        changes = [f"set the registry that replaces crates.io to {url}"]
        return _toml_result(path, _splice(lines, edits), data, changes, by_hand)

    source = _table(data, "source")
    foreign = source.get(_CRATES_IO)
    edits = []
    changes = []
    if foreign is not None:
        name = foreign.get("replace-with") if isinstance(foreign, dict) else None
        if not replace_foreign:
            raise PinEditError(
                f"{path.name} already replaces crates.io"
                + (f" with '{name}'" if isinstance(name, str) else "")
                + ". Pass --replace to pin Ravenstash instead."
            )
        header = _toml_header(lines, "source", _CRATES_IO)
        if header is None:
            raise PinEditError(f"rvs cannot edit how {path.name} replaces crates.io. {by_hand}")
        edits.append((_comment_start(lines, header), _block_end(lines, header), []))
        changes.append("remove the present replacement of crates.io")
    present = registries.get(PIN_INDEX_NAME)
    there = isinstance(present, dict) and present.get("index") == url
    if (present is not None and not there) or PIN_INDEX_NAME in source:
        raise PinEditError(
            f"{path.name} already names a registry '{PIN_INDEX_NAME}' with another address. Pin "
            "that one, or rename or remove it, then run init again."
        )
    registry = [
        f"[registries.{PIN_INDEX_NAME}]",
        f"index = {_toml_string(url)}",
        'credential-provider = "cargo:token"',
        "",
    ]
    block_lines = [
        comment,
        *([] if there else registry),
        f"[source.{_CRATES_IO}]",
        f'replace-with = "{PIN_INDEX_NAME}"',
    ]
    if not there:
        data.setdefault("registries", {})[PIN_INDEX_NAME] = {
            "index": url,
            "credential-provider": "cargo:token",
        }
    data.setdefault("source", {})[_CRATES_IO] = {"replace-with": PIN_INDEX_NAME}
    changes.append(f"put the registry {url} in the place of crates.io")
    new_lines = _append(_splice(lines, edits), [line + newline for line in block_lines], newline)
    return _toml_result(path, new_lines, data, changes, by_hand)


def _toml(path: Path, text: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PinEditError(f"{path.name} is not valid TOML: {exc}") from exc


def _toml_header(lines: list[str], table: str, name: str) -> int | None:
    key = rf"(?:{re.escape(name)}|\"{re.escape(name)}\"|'{re.escape(name)}')"
    pattern = re.compile(rf"^\s*\[\s*{table}\s*\.\s*{key}\s*\]\s*(#.*)?$")
    return next(
        (at for at, line in enumerate(lines) if _HEADER_RE.match(line) and pattern.match(line)),
        None,
    )


def _toml_result(
    path: Path, lines: list[str], expected: dict[str, Any], changes: list[str], by_hand: str
) -> PinEdit:
    text = "".join(lines)
    try:
        same = tomllib.loads(text) == expected
    except tomllib.TOMLDecodeError:
        same = False
    if not same:
        raise PinEditError(f"rvs could not edit {path.name} without other changes. {by_hand}")
    return PinEdit(text, changes)


def _table(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


# NuGet ----------------------------------------------------------------------

_NUGET_ORG = "https://api.nuget.org/v3/index.json"
# These name sources, so they would stay behind when the sources go.
_OUR_COMMENT = re.compile(r"<!-- Ravenstash (?:(?!-->).)*-->", re.DOTALL)
_ABOUT_SOURCES = ("disabledPackageSources", "packageSourceCredentials", "packageSourceMapping")


def edit_nuget_config(
    path: Path, text: str, *, ours: str | None, url: str, comment: str, replace_foreign: bool
) -> PinEdit:
    """Make *url* the only package source of a `nuget.config`; *ours* is the pin to move."""
    by_hand = "Write the sources that `rvs art native config dotnet` prints by hand."
    newline = _newline(text)
    if not text.strip():
        lines = [
            '<?xml version="1.0" encoding="utf-8"?>',
            "<configuration>",
            *_nuget_sources(url, comment),
            *_nuget_audit_sources(),
            "</configuration>",
        ]
        return PinEdit("".join(line + newline for line in lines), [f"add the only source {url}"])
    root = _xml(path, text)
    sources = root.find("packageSources")
    named = [] if sources is None else [item.get("value") or "" for item in sources.iter("add")]
    if ours is not None:
        start, end = _section(path, text, "packageSources")
        block = text[start:end]
        new_block = block.replace(escape(ours), escape(url))
        if (said := _OUR_COMMENT.search(text, 0, start)) is not None:
            new_block = _nuget_comment(comment) + text[said.end() : start] + new_block
            start = said.start()
        changes = [f"set the source to {url}"]
        wanted = [url if value == ours else value for value in named]
    else:
        foreign = {address_host(value) for value in named} - NUGET_ORG_HOSTS
        if foreign and not replace_foreign:
            hosts = ", ".join(sorted(foreign))
            raise PinEditError(
                f"{path.name} already names package sources, on {hosts}. Pass --replace to make "
                "Ravenstash the only source instead."
            )
        behind = [tag for tag in _ABOUT_SOURCES if root.find(tag) is not None]
        if behind:
            raise PinEditError(
                f"{path.name} has settings about its present sources ({', '.join(behind)}). "
                "Remove them, then run init again."
            )
        lines = _nuget_sources(url, comment)
        if root.find("auditSources") is None:
            # The target has no list of vulnerable packages, and NuGet would warn about it.
            lines += _nuget_audit_sources()
        new_block = newline.join(lines)
        if sources is None:
            opening = re.search(r"<configuration(\s[^>]*)?>", text)
            if opening is None:
                raise PinEditError(f"rvs cannot edit {path.name}. {by_hand}")
            start = end = opening.end()
            new_block = newline + new_block
        else:
            start, end = _section(path, text, "packageSources")
            new_block = new_block.lstrip()
        changes = [f"remove the source on {address_host(value)}" for value in named]
        changes.append(f"add the only source {url}")
        wanted = [url]
    new_text = text[:start] + new_block + text[end:]
    after = _xml(path, new_text)
    found = [item.get("value") for item in after.iterfind("packageSources/add")]
    if found != wanted or _other_sections(after) != _other_sections(root):
        raise PinEditError(f"rvs could not edit {path.name} without other changes. {by_hand}")
    return PinEdit(new_text, changes)


def _nuget_sources(url: str, comment: str) -> list[str]:
    return [
        f"  {_nuget_comment(comment)}",
        "  <packageSources>",
        "    <clear />",
        f"    <add key={quoteattr(PIN_INDEX_NAME)} value={quoteattr(url)} />",
        "  </packageSources>",
    ]


def _nuget_comment(comment: str) -> str:
    # `--` ends a comment in XML.
    said = comment.removeprefix("# ").replace("--", "- -")
    return f"<!-- {said} -->"


def _nuget_audit_sources() -> list[str]:
    return [
        "  <auditSources>",
        "    <clear />",
        f'    <add key="nuget.org" value="{_NUGET_ORG}" />',
        "  </auditSources>",
    ]


def _section(path: Path, text: str, tag: str) -> tuple[int, int]:
    found = list(re.finditer(rf"<{tag}\s*/>|<{tag}(\s[^>]*)?>.*?</{tag}\s*>", text, re.DOTALL))
    if len(found) != 1:
        raise PinEditError(
            f"rvs cannot edit the sources of {path.name}. Write the ones that "
            "`rvs art native config dotnet` prints by hand."
        )
    return found[0].span()


def _xml(path: Path, text: str) -> ET.Element:
    try:
        # A byte order mark is not a part of the document.
        root = ET.fromstring(text.removeprefix("\ufeff").encode())
    except (ET.ParseError, ValueError, LookupError) as exc:
        raise PinEditError(f"{path.name} is not valid XML: {exc}") from exc
    if root.tag != "configuration":
        raise PinEditError(f"{path.name} is not a NuGet configuration.")
    return root


def _other_sections(root: ET.Element) -> list[str]:
    return [
        ET.canonicalize(ET.tostring(item, encoding="unicode"), strip_text=True)
        for item in root
        if item.tag not in {"auditSources", "packageSources"}
    ]


# Composer -------------------------------------------------------------------

_PACKAGIST = ("packagist.org", "packagist")


def edit_composer_json(
    path: Path, text: str, *, ours: str | None, url: str, replace_foreign: bool
) -> PinEdit:
    """Put the repository *url* in the place of packagist.org in a `composer.json`.

    *ours* is the address that is a pin already. The other repositories stay behind it.
    """
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise PinEditError(f"{path.name} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PinEditError(f"{path.name} is not a JSON object.")
    present = data.get("repositories")
    if present is not None and not isinstance(present, dict | list):
        raise PinEditError(f"`repositories` in {path.name} is neither a list nor an object.")
    pairs: list[tuple[str | None, Any]] = (
        list(present.items())
        if isinstance(present, dict)
        else [(None, item) for item in present or []]
    )
    changes: list[str] = []
    if ours is not None:
        pairs = [
            (
                name,
                {**item, "url": url}
                if isinstance(item, dict) and item.get("url") == ours
                else item,
            )
            for name, item in pairs
        ]
        changes.append(f"set the repository to {url}")
    else:
        others = [item["url"] for _name, item in pairs if _is_registry(item)]
        if others and any(_switches_packagist_off(name, item) for name, item in pairs):
            # Another registry is in the place of packagist.org.
            if not replace_foreign:
                hosts = ", ".join(sorted({address_host(address) for address in others}))
                raise PinEditError(
                    f"{path.name} already replaces packagist.org, with {hosts}. Pass --replace to "
                    "pin Ravenstash instead."
                )
            pairs = [(name, item) for name, item in pairs if not _is_registry(item)]
            changes += [f"remove the repository on {address_host(value)}" for value in others]
        pairs.insert(0, (PIN_INDEX_NAME, {"type": "composer", "url": url}))
        changes.append(f"put the repository {url} in the place of packagist.org")
    if not any(_switches_packagist_off(name, item) for name, item in pairs):
        pairs.append((_PACKAGIST[0], False))
    repositories: Any
    if isinstance(present, dict):
        repositories = dict(pairs)
        if len(repositories) != len(pairs):
            raise PinEditError(
                f"{path.name} already names a repository '{PIN_INDEX_NAME}'. Rename or remove it, "
                "then run init again."
            )
    else:
        repositories = [
            {name: item} if name == _PACKAGIST[0] and item is False else item
            for name, item in pairs
        ]
    new_text = _with_json_value(text, "repositories", repositories)
    if json.loads(new_text) != {**data, "repositories": repositories}:
        raise PinEditError(
            f"rvs could not edit {path.name} without other changes. Write the repositories that "
            "`rvs art native config composer` prints by hand."
        )
    return PinEdit(new_text, changes)


def _is_registry(item: object) -> bool:
    return (
        isinstance(item, dict)
        and item.get("type") == "composer"
        and isinstance(item.get("url"), str)
    )


def _switches_packagist_off(name: str | None, item: object) -> bool:
    if name in _PACKAGIST:
        return item is False
    return isinstance(item, dict) and any(item.get(key) is False for key in _PACKAGIST)


def _with_json_value(text: str, key: str, value: object) -> str:
    """Set the member *key* of the object *text*, and keep every other character."""
    decoder = json.JSONDecoder()
    space = re.compile(r"\s*")
    newline = _newline(text)
    indent = re.search(r'\n([ \t]+)"', text)
    unit = indent[1] if indent else "    "
    # Composer writes addresses without escapes, and other letters as they are.
    written = json.dumps(value, indent=unit, ensure_ascii=False).replace("\n", newline + unit)

    def after_space(position: int) -> int:
        found = space.match(text, position)
        assert found is not None
        return found.end()

    position = after_space(after_space(0) + 1)
    end = position
    empty = text[position] == "}"
    while text[position] != "}":
        name, position = decoder.raw_decode(text, position)
        start = after_space(after_space(position) + 1)
        _value, end = decoder.raw_decode(text, start)
        if name == key:
            return text[:start] + written + text[end:]
        position = after_space(end)
        if text[position] == ",":
            position = after_space(position + 1)
    member = f"{newline}{unit}{json.dumps(key)}: {written}"
    if empty:
        return text[:end] + member + newline + text[end:]
    return text[:end] + "," + member + text[end:]
