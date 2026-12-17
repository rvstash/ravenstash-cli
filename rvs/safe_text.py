"""Server text made safe to print, with the standard library only.

The API client and the Git credential helper use it without loading the Rich
console of :mod:`rvs.output`, which re-exports :func:`plain`.
"""

import re


# C0 and C1 controls other than tab and newline, including ESC and DEL.
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def plain(value: object) -> str:
    """Return *value* as text with terminal control characters made visible-safe."""
    return _CONTROL_CHARACTERS.sub("\ufffd", str(value))
