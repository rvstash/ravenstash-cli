"""The reference grammar of template secrets, checked before a template is sent.

A template is a value of kind ``template``. The service replaces each
reference with the target's value when the template is read; rvs never
expands anything. rvs only checks the user's own input, so a syntax error is
reported with its character position, never with the text around it.

| Form | Target |
|---|---|
| ``${KEY}`` | ``KEY`` in the template's own folder |
| ``${ENV.KEY}`` | ``KEY`` in the root folder of environment ``ENV`` |
| ``${ENV.SEG.KEY}`` | ``KEY`` in folder ``/SEG`` of ``ENV``, up to 20 folder segments |

Every ``${`` starts a reference; there is no escape. ``$``, ``$$``, ``$NAME``,
``{`` and ``}`` on their own are plain text.
"""

import re
from dataclasses import dataclass

from .errors import SecretsError
from .selection import ENVIRONMENT_SLUG_RE, FOLDER_SEGMENT_RE


TEMPLATE = "template"
LITERAL = "literal"
OPEN = "${"
CLOSE = "}"
MAX_SEGMENTS = 22
MAX_REFERENCES = 100
REFERENCE_SYNTAX_INVALID = "ReferenceSyntaxInvalid"
LIMIT_EXCEEDED = "LimitExceeded"
# A target key never contains a dot: dots separate the segments.
TARGET_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,254}$")
_BODY_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_WHITESPACE_RE = re.compile(r"\s")

# What each ``reason`` means, for messages.
REASONS = {
    "whitespace": "whitespace inside the braces",
    "empty": "an empty reference or segment",
    "unclosed": "a ${ without a closing }",
    "cross_project": "a reference to another project",
    "modifier": "a character a reference cannot hold, such as a default or a function",
    "too_many_segments": f"more than {MAX_SEGMENTS} segments",
    "invalid_environment": "an environment that is not a lowercase slug",
    "invalid_folder_segment": "a folder name that is not 1-64 letters, digits, '_' or '-'",
    "invalid_key": "a key that is not a secret name without dots",
}


class TemplateSyntaxError(ValueError):
    """The first invalid reference: its ``reason`` and the 1-based position of its ``${``."""

    def __init__(self, reason: str, position: int) -> None:
        super().__init__(reason)
        self.reason = reason
        self.position = position


class TooManyReferencesError(ValueError):
    """More than :data:`MAX_REFERENCES` references in one template."""


@dataclass(frozen=True)
class Reference:
    """One reference: ``environment`` and ``path`` are ``None`` for the template's own folder."""

    environment: str | None
    path: str | None
    key: str


def _body_reason(body: str) -> str | None:
    """The reason *body* (the text between the braces) is not a reference, if any."""
    if body == "":
        return "empty"
    if _WHITESPACE_RE.search(body):
        return "whitespace"
    if body.startswith("@"):
        return "cross_project"
    if _BODY_RE.fullmatch(body) is None:
        return "modifier"
    segments = body.split(".")
    if "" in segments:
        return "empty"
    if len(segments) > MAX_SEGMENTS:
        return "too_many_segments"
    *head, key = segments
    if head:
        environment, *folders = head
        if ENVIRONMENT_SLUG_RE.fullmatch(environment) is None:
            return "invalid_environment"
        if any(FOLDER_SEGMENT_RE.fullmatch(segment) is None for segment in folders):
            return "invalid_folder_segment"
    if TARGET_KEY_RE.fullmatch(key) is None:
        return "invalid_key"
    return None


def parse(text: str) -> list[Reference]:
    """The references of *text*, in order.

    Raises :class:`TemplateSyntaxError` for the first invalid reference and
    :class:`TooManyReferencesError` past :data:`MAX_REFERENCES`.
    """
    found: list[Reference] = []
    position = 0
    while (start := text.find(OPEN, position)) >= 0:
        close = text.find(CLOSE, start + len(OPEN))
        if close < 0:
            raise TemplateSyntaxError("unclosed", start + 1)
        body = text[start + len(OPEN) : close]
        if (reason := _body_reason(body)) is not None:
            raise TemplateSyntaxError(reason, start + 1)
        *head, key = body.split(".")
        if head:
            environment, *folders = head
            found.append(Reference(environment, "/" + "/".join(folders), key))
        else:
            found.append(Reference(None, None, key))
        if len(found) > MAX_REFERENCES:
            raise TooManyReferencesError()
        position = close + 1
    return found


def check(key: str, text: str) -> None:
    """Refuse a template that would not parse; the message names a position, never the text."""
    try:
        parse(text)
    except TemplateSyntaxError as exc:
        described = REASONS.get(exc.reason, exc.reason)
        raise SecretsError(
            f"{key} is not a valid template ({described}, at character {exc.position}). Fix "
            "the reference, or store the value as a literal.",
            code=REFERENCE_SYNTAX_INVALID,
            details={"reason": exc.reason, "position": exc.position},
        ) from None
    except TooManyReferencesError:
        raise SecretsError(
            f"{key} holds more than {MAX_REFERENCES} references, the limit for one template.",
            code=LIMIT_EXCEEDED,
            details={"name": "references_per_value", "limit": MAX_REFERENCES},
        ) from None


__all__ = [
    "LITERAL",
    "MAX_REFERENCES",
    "MAX_SEGMENTS",
    "REASONS",
    "TEMPLATE",
    "Reference",
    "TemplateSyntaxError",
    "TooManyReferencesError",
    "check",
    "parse",
]
