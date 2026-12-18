"""Export formats of `rvs secrets export`: the exact bytes each one writes.

Keys are sorted ignoring case. ``dotenv``, ``json``, ``yaml`` and ``kubernetes``
keep every key and value byte for byte; ``dotenv-export`` and ``github-env``
need POSIX variable names. ``github-env`` applies the policy of `rvs secrets
run`, because the runner turns its file into the environment of every later
step. Warnings and refusals name keys, never values.

For a terminal (``terminal=True``), the control characters a format would
write as they are become escapes (see :func:`~rvs.secrets.writers.terminal_text`):
``\\x1b`` in ``dotenv`` and ``dotenv-export``, and ``\\x0d`` for a carriage
return without a line feed in ``dotenv-export`` (``dotenv`` writes ``\\r``).
``json`` shows DEL and the C1 and bidirectional controls as JSON escapes, and
``yaml`` and ``kubernetes`` the bidirectional controls as YAML escapes; these
read back the same.
"""

import base64
import re
import secrets as token_source
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..identity import COMMAND
from .envpolicy import (
    check_names,
    is_posix_name,
    is_reserved,
    refused_entry,
    shown,
    sort_keys,
)
from .errors import FORMAT_REFUSED, PROTECTED_VARIABLE, SecretsError
from .writers import BIDI_CONTROLS, TERMINAL_CONTROLS, terminal_text


if TYPE_CHECKING:
    from collections.abc import Collection, Sequence


DOTENV = "dotenv"
DOTENV_EXPORT = "dotenv-export"
JSON = "json"
YAML = "yaml"
GITHUB_ENV = "github-env"
KUBERNETES = "kubernetes"
FORMATS = (DOTENV, DOTENV_EXPORT, JSON, YAML, GITHUB_ENV, KUBERNETES)

GITHUB_DELIMITER_PREFIX = "RVS_EOF_"
GITHUB_RESERVED_PREFIXES = ("GITHUB_", "RUNNER_", "ACTIONS_")
_MASK_COMMAND = "::add-mask::"

# YAML double-quoted escapes: the five named ones, then \uXXXX for every other
# C0 and C1 control, DEL, the line and paragraph separators, the byte order
# mark, and the two noncharacters YAML readers refuse.
_YAML_NAMED = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_YAML_ESCAPED_CHARACTERS = [
    *_YAML_NAMED,
    *map(chr, range(0x20)),
    *map(chr, range(0x7F, 0xA0)),
    *"\u2028\u2029\ufeff\ufffe\uffff",
]
# str.translate escapes in C: a callback per character took seconds on large values.
_YAML_ESCAPES = {
    ord(character): _YAML_NAMED.get(character) or f"\\u{ord(character):04X}"
    for character in _YAML_ESCAPED_CHARACTERS
}
# On a terminal, the controls that JSON and YAML do not escape anyway.
_JSON_TERMINAL_ESCAPES = {code: f"\\u{code:04x}" for code in TERMINAL_CONTROLS if code >= 0x7F}
_YAML_TERMINAL_ESCAPES = {code: f"\\u{code:04X}" for code in BIDI_CONTROLS}
_DOTENV_SINGLE_QUOTE_UNSAFE = re.compile("[\\\\'\n\r]")
_DOTENV_NAMED = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r"}
_DOTENV_ESCAPES = str.maketrans(_DOTENV_NAMED)


@dataclass
class Encoded:
    """What an export writes, and what it says about it."""

    data: bytes
    count: int
    skipped: int = 0
    warnings: list[str] = field(default_factory=list)
    # For a terminal: the keys whose values it is shown with control characters escaped.
    escaped: list[str] = field(default_factory=list)


@dataclass
class GithubEnv:
    """The mask commands for standard output, then the blocks for ``$GITHUB_ENV``."""

    masks: bytes
    blocks: bytes
    count: int
    skipped: int = 0
    warnings: list[str] = field(default_factory=list)


def sorted_pairs(pairs: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    return sorted(pairs, key=lambda pair: (pair[0].lower(), pair[0]))


def run_refused_warning(keys: Sequence[str]) -> str | None:
    """The one warning of a lossless format about names `run` refuses."""
    refused = sort_keys(key for key in keys if is_reserved(key) or refused_entry(key))
    if not refused:
        return None
    return (
        f"These keys are refused by {COMMAND} secrets run because they can load code or "
        f"redirect tools: {shown(refused)}. Whatever loads this file into a process environment "
        "applies them."
    )


def _posix_only(
    pairs: list[tuple[str, str]], *, format_name: str, skip_invalid_names: bool
) -> tuple[list[tuple[str, str]], int, list[str]]:
    invalid = sort_keys(key for key, _value in pairs if not is_posix_name(key))
    if not invalid:
        return pairs, 0, []
    if not skip_invalid_names:
        raise SecretsError(
            f"{format_name} needs POSIX variable names, and these keys contain . or -: "
            f"{shown(invalid, 20)}. Pass --skip-invalid-names to leave them out.",
            code=FORMAT_REFUSED,
            details={"keys": invalid},
        )
    kept = [(key, value) for key, value in pairs if is_posix_name(key)]
    count = len(invalid)
    noun = "secret whose name is" if count == 1 else "secrets whose names are"
    warning = f"Skipped {count} {noun} not a POSIX variable name: {shown(invalid)}."
    return kept, count, [warning]


# ── the lossless formats and dotenv-export ────────────────────────────────────


def dotenv_line(key: str, value: str) -> tuple[str, bool]:
    """One ``KEY=...`` line, and whether it is double-quoted.

    Single quotes hold a value only when it has no ``'``, ``\\``, LF or CR:
    common dotenv readers (python-dotenv, pydantic-settings) decode ``\\\\``
    and ``\\'`` inside single quotes too, so a backslash there would change
    the value or end the quote early.
    """
    if not _DOTENV_SINGLE_QUOTE_UNSAFE.search(value):
        return f"{key}='{value}'\n", False
    return f'{key}="{value.translate(_DOTENV_ESCAPES)}"\n', True


def encode_dotenv(pairs: Sequence[tuple[str, str]]) -> Encoded:
    lines: list[str] = []
    expanding: list[str] = []
    for key, value in sorted_pairs(pairs):
        line, double_quoted = dotenv_line(key, value)
        lines.append(line)
        if double_quoted and "$" in value:
            expanding.append(key)
    warnings: list[str] = []
    if expanding:
        warnings.append(
            "Some tools expand $ in double-quoted dotenv values; use run or json for these "
            f"keys: {shown(sort_keys(expanding))}."
        )
    return Encoded("".join(lines).encode("utf-8"), len(lines), warnings=warnings)


def encode_dotenv_export(pairs: Sequence[tuple[str, str]], *, skip_invalid_names: bool) -> Encoded:
    kept, skipped, warnings = _posix_only(
        sorted_pairs(pairs), format_name=DOTENV_EXPORT, skip_invalid_names=skip_invalid_names
    )
    lines = [f"export {key}={shell_quote(value)}\n" for key, value in kept]
    return Encoded("".join(lines).encode("utf-8"), len(lines), skipped, warnings)


def shell_quote(value: str) -> str:
    """Single-quote *value* for POSIX ``sh``: each ``'`` becomes ``'\\''``."""
    return "'" + value.replace("'", "'\\''") + "'"


def encode_json(pairs: Sequence[tuple[str, str]]) -> Encoded:
    from .writers import json_bytes

    ordered = sorted_pairs(pairs)
    return Encoded(json_bytes(dict(ordered), indent=2), len(ordered))


def yaml_scalar(text: str) -> str:
    """A YAML double-quoted scalar that reads back as exactly *text*."""
    return '"' + text.translate(_YAML_ESCAPES) + '"'


def encode_yaml(pairs: Sequence[tuple[str, str]]) -> Encoded:
    ordered = sorted_pairs(pairs)
    if not ordered:
        return Encoded(b"{}\n", 0)
    lines = [f"{yaml_scalar(key)}: {yaml_scalar(value)}\n" for key, value in ordered]
    return Encoded("".join(lines).encode("utf-8"), len(lines))


def encode(
    format_name: str,
    pairs: Sequence[tuple[str, str]],
    *,
    skip_invalid_names: bool,
    terminal: bool = False,
) -> Encoded:
    """Encode *pairs* in one of the file formats (not ``github-env``).

    With *terminal*, the result is what a terminal is shown: control
    characters that the format writes as they are become escapes, and
    ``escaped`` names the values that held one. ``json`` and ``yaml`` escapes
    are the format's own, which read back the same, so they name no value.
    """
    if format_name == DOTENV:
        encoded = encode_dotenv(pairs)
    elif format_name == DOTENV_EXPORT:
        encoded = encode_dotenv_export(pairs, skip_invalid_names=skip_invalid_names)
    elif format_name == JSON:
        encoded = encode_json(pairs)
    elif format_name == YAML:
        encoded = encode_yaml(pairs)
    else:
        # kubernetes needs its target: encode_kubernetes.
        raise ValueError(f"not a file format: {format_name}")
    # dotenv-export leaves out, with --skip-invalid-names, keys that are not POSIX names.
    written = [
        (key, value) for key, value in pairs if format_name != DOTENV_EXPORT or is_posix_name(key)
    ]
    warning = run_refused_warning([key for key, _value in written])
    if warning:
        encoded.warnings.append(warning)
    if terminal:
        _for_terminal(format_name, encoded, written)
    return encoded


def _for_terminal(format_name: str, encoded: Encoded, written: Sequence[tuple[str, str]]) -> None:
    """Escape the control characters that *format_name* writes as they are."""
    text = encoded.data.decode("utf-8")
    if format_name == JSON:
        encoded.data = text.translate(_JSON_TERMINAL_ESCAPES).encode("utf-8")
        return
    if format_name in (YAML, KUBERNETES):
        # Keys, values and names are double-quoted scalars, which read \uXXXX back.
        encoded.data = text.translate(_YAML_TERMINAL_ESCAPES).encode("utf-8")
        return
    # Keys and the text around values hold no control character, and a value ends
    # before a quote: escaping the whole text escapes exactly what the values hold.
    encoded.data = terminal_text(text).encode("utf-8")
    encoded.escaped = sort_keys(
        key
        for key, value in written
        if len(terminal_text(shown := _as_written(format_name, key, value))) != len(shown)
    )


def _as_written(format_name: str, key: str, value: str) -> str:
    """*value* as ``dotenv`` or ``dotenv-export`` writes it, which escapes some controls."""
    return dotenv_line(key, value)[0] if format_name == DOTENV else shell_quote(value)


# ── kubernetes ────────────────────────────────────────────────────────────────

# Kubernetes names: a Secret's name is a DNS-1123 subdomain (at most 253
# characters), its namespace a DNS-1123 label (at most 63). A data key is at
# most 253 letters, digits, '-', '_' and '.'; the values of a Secret take at most
# 1 MiB, counted before base64.
_DNS1123_LABEL = "[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
DNS1123_SUBDOMAIN_RE = re.compile(rf"{_DNS1123_LABEL}(?:\.{_DNS1123_LABEL})*")
DNS1123_LABEL_RE = re.compile(_DNS1123_LABEL)
DNS1123_SUBDOMAIN_MAX = 253
DNS1123_LABEL_MAX = 63
KUBERNETES_KEY_RE = re.compile("[-._a-zA-Z0-9]+")
KUBERNETES_KEY_MAX = 253
KUBERNETES_SECRET_MAX = 1_048_576

# The CLI that wrote the manifest: its channel's command (``rvs``, ``rvs-insiders``).
KUBERNETES_MANAGED_BY = COMMAND
KUBERNETES_ANNOTATION_PREFIX = "ravenstash.com/secrets-"


def is_dns1123_subdomain(name: str) -> bool:
    return len(name) <= DNS1123_SUBDOMAIN_MAX and DNS1123_SUBDOMAIN_RE.fullmatch(name) is not None


def is_dns1123_label(name: str) -> bool:
    return len(name) <= DNS1123_LABEL_MAX and DNS1123_LABEL_RE.fullmatch(name) is not None


@dataclass(frozen=True)
class KubernetesTarget:
    """The Secret a ``kubernetes`` export describes, and where its values come from."""

    name: str
    namespace: str | None
    project_ref: str
    environment_ref: str
    # Every environment the bundle read, with its revision.
    revision: dict[str, int]


def encode_kubernetes(
    pairs: Sequence[tuple[str, str]], target: KubernetesTarget, *, terminal: bool = False
) -> Encoded:
    """A ``v1`` ``Secret`` manifest: every value in standard base64, keys sorted.

    Every variable scalar is double-quoted, so a name such as ``true`` or
    ``123`` stays a string. Keys over the Kubernetes limit and values over the
    1 MiB that the API server accepts are refused; nothing is dropped.
    """
    ordered = sorted_pairs(pairs)
    unfit = sort_keys(
        key
        for key, _value in ordered
        if len(key) > KUBERNETES_KEY_MAX or KUBERNETES_KEY_RE.fullmatch(key) is None
    )
    if unfit:
        raise SecretsError(
            f"Kubernetes Secret keys are at most {KUBERNETES_KEY_MAX} letters, digits, '-', '_' "
            f"or '.'; these keys are not: {shown(unfit, 20)}. Rename them, or narrow --path.",
            code=FORMAT_REFUSED,
            details={"keys": unfit},
        )
    revisions = ",".join(f"{ref}={target.revision[ref]}" for ref in sorted(target.revision))
    lines = [
        "apiVersion: v1\n",
        "kind: Secret\n",
        "metadata:\n",
        f"  name: {yaml_scalar(target.name)}\n",
    ]
    if target.namespace is not None:
        lines.append(f"  namespace: {yaml_scalar(target.namespace)}\n")
    lines += [
        "  labels:\n",
        f"    app.kubernetes.io/managed-by: {yaml_scalar(KUBERNETES_MANAGED_BY)}\n",
        "  annotations:\n",
        f"    {KUBERNETES_ANNOTATION_PREFIX}project: {yaml_scalar(target.project_ref)}\n",
        f"    {KUBERNETES_ANNOTATION_PREFIX}environment: {yaml_scalar(target.environment_ref)}\n",
        f"    {KUBERNETES_ANNOTATION_PREFIX}revision: {yaml_scalar(revisions)}\n",
        "type: Opaque\n",
    ]
    lines.append("data:\n" if ordered else "data: {}\n")
    size = 0  # The API server counts the decoded bytes of the values.
    for key, value in ordered:
        raw = value.encode("utf-8")
        size += len(raw)
        encoded = base64.b64encode(raw).decode("ascii")
        lines.append(f"  {yaml_scalar(key)}: {yaml_scalar(encoded)}\n")
    if size > KUBERNETES_SECRET_MAX:
        raise SecretsError(
            f"The values of the Kubernetes Secret would take {size:,} bytes; Kubernetes "
            f"stores at most {KUBERNETES_SECRET_MAX:,} bytes of values in one Secret. Narrow "
            "--path, or export the folders into several Secrets.",
            code=FORMAT_REFUSED,
        )
    data = "".join(lines).encode("utf-8")
    encoded_secret = Encoded(data, len(ordered))
    if warning := run_refused_warning([key for key, _value in ordered]):
        encoded_secret.warnings.append(warning)
    if terminal:
        _for_terminal(KUBERNETES, encoded_secret, ordered)
    return encoded_secret


# ── github-env ────────────────────────────────────────────────────────────────


def mask_commands(values: Sequence[str]) -> bytes:
    """``::add-mask::`` for every non-blank line of every value, ``%`` escaped."""
    lines: list[str] = []
    seen: set[str] = set()
    for value in values:
        for line in value.split("\n"):
            if not line.strip() or line in seen:
                continue
            seen.add(line)
            lines.append(f"{_MASK_COMMAND}{line.replace('%', '%25')}\n")
    return "".join(lines).encode("utf-8")


def heredoc_delimiter(value: str) -> str:
    """A random delimiter that does not occur in *value*."""
    while True:
        delimiter = GITHUB_DELIMITER_PREFIX + token_source.token_hex(20)
        if delimiter not in value:
            return delimiter


def encode_github_env(
    pairs: Sequence[tuple[str, str]],
    *,
    allowed: Collection[str],
    skip_invalid_names: bool,
) -> GithubEnv:
    """Check every secret, then build the masks and the ``$GITHUB_ENV`` blocks.

    Nothing is produced unless every secret passes: values with a carriage
    return, ``GITHUB_*``, ``RUNNER_*``, ``ACTIONS_*`` and ``RVS_*`` keys, names `run` refuses
    that ``--allow-env`` does not admit, and (without ``--skip-invalid-names``)
    names that are not POSIX variable names.
    """
    ordered = sorted_pairs(pairs)
    with_cr = sort_keys(key for key, value in ordered if "\r" in value)
    if with_cr:
        raise SecretsError(
            "github-env cannot carry values that contain a carriage return: "
            f"{shown(with_cr, 20)}. Use {COMMAND} secrets run for these keys.",
            code=FORMAT_REFUSED,
            details={"keys": with_cr},
        )
    runner = sort_keys(
        key for key, _value in ordered if key.upper().startswith(GITHUB_RESERVED_PREFIXES)
    )
    if runner:
        raise SecretsError(
            "Secrets named GITHUB_*, RUNNER_* or ACTIONS_* would change the GitHub Actions "
            f"runner and are never written to $GITHUB_ENV: {shown(runner, 20)}. Rename them.",
            code=PROTECTED_VARIABLE,
            details={"keys": runner},
        )
    check_names([key for key, _value in ordered], allowed)
    kept, skipped, warnings = _posix_only(
        ordered, format_name=GITHUB_ENV, skip_invalid_names=skip_invalid_names
    )
    blocks = []
    for key, value in kept:
        delimiter = heredoc_delimiter(value)
        blocks.append(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")
    return GithubEnv(
        masks=mask_commands([value for _key, value in kept]),
        blocks="".join(blocks).encode("utf-8"),
        count=len(kept),
        skipped=skipped,
        warnings=warnings,
    )


__all__ = [
    "FORMATS",
    "Encoded",
    "GithubEnv",
    "KubernetesTarget",
    "dotenv_line",
    "encode",
    "encode_github_env",
    "encode_kubernetes",
    "heredoc_delimiter",
    "is_dns1123_label",
    "is_dns1123_subdomain",
    "mask_commands",
    "run_refused_warning",
    "yaml_scalar",
]
