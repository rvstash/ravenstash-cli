"""Text that `rvs` writes to a file or a pipe on Windows."""

import codecs
import os
import sys


# One character for one, so that the columns of a table stay in line.
_ASCII = {"\u2026": "~", "\u2014": "-", "\u2013": "-", "\u00b7": "-"}


def use_console_code_page() -> None:
    """Write redirected output in the code page of the console, as Windows programs do.

    PowerShell reads the output of a program in that code page, also for `>`. Python writes
    a pipe or a file in the ANSI code page instead, where every character outside ASCII has
    another number. A terminal gets Unicode, and needs nothing.
    """
    if os.name != "nt" or os.environ.get("PYTHONIOENCODING") or _utf8_mode():
        return
    encoding = _console_encoding()
    if encoding is None:
        return
    codecs.register_error("rvs-ascii", _ascii)
    for stream in (sys.stdout, sys.stderr):
        # A process without a console has None here, and tests have streams of their own.
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding=encoding, errors="rvs-ascii")


def _utf8_mode() -> bool:
    return bool(sys.flags.utf8_mode)


def _console_encoding() -> str | None:
    import ctypes

    code_page = ctypes.windll.kernel32.GetConsoleOutputCP()  # type: ignore[attr-defined]
    if code_page == 0:
        return None  # There is no console, so nothing reads in its code page.
    # "cp65001" is UTF-8 to Python. Rich does not know that name, and so draws tables with
    # ASCII: the frames stay readable for a program that reads in another code page.
    encoding = f"cp{code_page}"
    try:
        codecs.lookup(encoding)
    except LookupError:
        return None
    return encoding


def _ascii(error: UnicodeError) -> tuple[str, int]:
    if not isinstance(error, UnicodeEncodeError):
        raise error
    text = error.object[error.start : error.end]
    return "".join(_ASCII.get(character, "?") for character in text), error.end
