"""Server text made safe to print, with the standard library only.

The API client and the Git credential helper use it without loading the Rich
console of :mod:`rvs.output`, which re-exports :func:`plain`.
"""

import os
import re


# C0 and C1 controls other than tab and newline, including ESC and DEL, and the bidirectional
# embeddings, overrides, and isolates, which show the text after them in another order.
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
# How a line starts a command of the runner: `##[name]` anywhere in it, or `::name::` at its
# start, after white space. A carriage return starts a line too.
_RUNNER_COMMANDS = re.compile(r"##(?=\[)|(?:\A|(?<=[\r\n]))[^\S\r\n]*:(?=:)")


def plain(value: object) -> str:
    """Return *value* as text with terminal control characters made visible-safe."""
    return _CONTROL_CHARACTERS.sub("\ufffd", str(value))


def plain_json(text: str) -> str:
    """JSON *text* with the same values: what a terminal or a runner acts on becomes an escape."""
    text = _CONTROL_CHARACTERS.sub(lambda found: f"\\u{ord(found[0]):04x}", text)
    return text.replace("##[", r"#\u0023[") if _in_job() else text


def _in_job() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def without_commands(text: str) -> str:
    """*text* as a job may print it: in GitHub Actions, no line of it is a command of the runner.

    The runner reads commands from what a job prints. A name or a log that `rvs` shows there
    can come from a stranger, so a space breaks their marks: ``## [`` and ``: :``.
    """
    return _RUNNER_COMMANDS.sub(lambda found: f"{found[0]} ", text) if _in_job() else text
