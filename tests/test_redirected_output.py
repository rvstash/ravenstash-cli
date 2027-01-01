"""Redirected output on Windows is written in the code page of the console."""

import io
import sys

import pytest
from rich.console import Console
from rvs import output, redirected_output


def _stream(monkeypatch: pytest.MonkeyPatch, *, terminal: bool = False) -> io.BytesIO:
    written = io.BytesIO()
    stream = io.TextIOWrapper(written, encoding="cp1252", write_through=True)
    monkeypatch.setattr(stream, "isatty", lambda: terminal, raising=False)
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(redirected_output.os, "name", "nt")
    monkeypatch.setattr(redirected_output, "_utf8_mode", lambda: False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    return written


@pytest.mark.parametrize("encoding", ["cp437", "cp850", "cp65001"])
def test_redirected_text_is_readable_in_the_console(
    monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    written = _stream(monkeypatch)
    monkeypatch.setattr(redirected_output, "_console_encoding", lambda: encoding)

    redirected_output.use_console_code_page()
    sys.stdout.write("keyring\u2026 caf\u00e9 \u2014 \u65e5")

    expected = (
        "keyring\u2026 caf\u00e9 \u2014 \u65e5"
        if encoding == "cp65001"
        else "keyring~ caf\u00e9 - ?"
    )
    assert written.getvalue().decode(encoding) == expected


@pytest.mark.parametrize(
    "case", ["terminal", "no console", "chosen encoding", "UTF-8 mode", "not Windows"]
)
def test_other_output_keeps_its_encoding(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    _stream(monkeypatch, terminal=case == "terminal")
    encoding = None if case == "no console" else "cp437"
    monkeypatch.setattr(redirected_output, "_console_encoding", lambda: encoding)
    if case == "chosen encoding":
        monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    if case == "UTF-8 mode":
        monkeypatch.setattr(redirected_output, "_utf8_mode", lambda: True)
    if case == "not Windows":
        monkeypatch.setattr(redirected_output.os, "name", "posix")

    redirected_output.use_console_code_page()

    assert sys.stdout.encoding == "cp1252"


def test_tables_keep_ascii_frames_in_a_utf8_console(monkeypatch: pytest.MonkeyPatch) -> None:
    # A program that reads `rvs` may use the ANSI code page, which cannot read every frame.
    written = _stream(monkeypatch)
    monkeypatch.setattr(redirected_output, "_console_encoding", lambda: "cp65001")
    redirected_output.use_console_code_page()
    monkeypatch.setattr(output, "console", Console(file=sys.stdout))

    output.table(["Name"], [["caf\u00e9"]])

    text = written.getvalue().decode("utf-8")
    assert "caf\u00e9" in text
    assert text.replace("caf\u00e9", "").isascii()
