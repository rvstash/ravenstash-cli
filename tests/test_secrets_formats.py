"""Export formats of `rvs secrets export`: golden files and byte-exact round trips."""

import base64
import dataclasses
import json
import os
import random
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from rvs.secrets import formats, writers
from rvs.secrets.errors import SecretsError


GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "export" / "golden.json").read_text(encoding="ascii")
)
CANARIES: list[tuple[str, str]] = [(key, value) for key, value in GOLDEN["canaries"]]
POSIX_CANARIES = [(key, value) for key, value in CANARIES if formats.is_posix_name(key)]
PLANTED = "planted-value-6b1f0c4e"
SH = shutil.which("sh") if os.name != "nt" else None
needs_sh = pytest.mark.skipif(SH is None, reason="needs a POSIX sh")


def random_values(seed: int, count: int = 40) -> list[tuple[str, str]]:
    """Values drawn from the characters that make encoders fail."""
    alphabet = [
        *"aZ09 _-.'\"\\$%#=:`{}[]",
        "\n",
        "\r",
        "\t",
        "\x1b",
        "\x07",
        "\x7f",
        "\x85",
        "\u2028",
        "\u2029",
        "\ufeff",
        "\u202e",
        "\u00e9",
        "\U0001f511",
        "\ufffe",
    ]
    generator = random.Random(seed)
    return [
        (
            f"K{index:03d}",
            "".join(generator.choice(alphabet) for _ in range(generator.randrange(30))),
        )
        for index in range(count)
    ]


def parse_dotenv(text: str) -> dict[str, str]:
    """Read what the encoder writes, one quoted value per line, as python-dotenv does.

    python-dotenv (and pydantic-settings, which uses it) decodes ``\\\\`` and
    ``\\'`` inside single quotes, and ``\\\\``, ``\\"``, ``\\n``, ``\\r``, ``\\t``
    and a few more inside double quotes.
    """
    double_escapes = {"\\\\": "\\", '\\"': '"', "\\n": "\n", "\\r": "\r", "\\t": "\t"}
    parsed: dict[str, str] = {}
    for line in text.split("\n")[:-1]:
        key, _equals, rest = line.partition("=")
        if rest.startswith("'"):
            match = re.fullmatch(r"'((?:\\'|[^'])*)'", rest)
            assert match is not None, line
            parsed[key] = re.sub(r"\\[\\']", lambda found: found.group()[1], match.group(1))
            continue
        match = re.fullmatch(r'"((?:[^"\\]|\\.)*)"', rest)
        assert match is not None, line
        parsed[key] = re.sub(r"\\.", lambda found: double_escapes[found.group()], match.group(1))
    return parsed


def source_in_sh(data: bytes, keys: list[str], tmp_path: Path) -> list[bytes]:
    """Source a dotenv-export file in POSIX sh and print each value byte for byte."""
    script = tmp_path / "exported.sh"
    script.write_bytes(data)
    printed = " ".join(f'"${key}"' for key in keys)
    result = subprocess.run(
        [str(SH), "-c", f'. "$1" && printf "%s\\0" {printed}', "sh", str(script)],
        capture_output=True,
        check=True,
        env={"PATH": os.environ.get("PATH", ""), "LC_ALL": "C"},
    )
    return result.stdout.split(b"\0")[:-1]


def runner_environment(text: str) -> dict[str, str]:
    """Read a ``$GITHUB_ENV`` file as the GitHub Actions runner does.

    ``NAME<<DELIMITER`` starts a block, the value is every byte up to the line
    break before a line equal to the delimiter, and ``NAME=VALUE`` is one line.
    """
    values: dict[str, str] = {}
    index = 0

    def read_line() -> tuple[str | None, int]:
        nonlocal index
        if index >= len(text):
            return None, 0
        end = text.find("\n", index)
        if end < 0:
            line, index = text[index:], len(text)
            return line, 0
        line = text[index:end]
        index = end + 1
        if line.endswith("\r"):
            return line[:-1], 2
        return line, 1

    while True:
        line, _newline = read_line()
        if line is None:
            return values
        if not line:
            continue
        equals, heredoc = line.find("="), line.find("<<")
        if equals >= 0 and (heredoc < 0 or equals < heredoc):
            values[line[:equals]] = line[equals + 1 :]
            continue
        name, delimiter = line.split("<<", 1)
        assert name and delimiter
        start = end = index
        while True:
            value_line, newline = read_line()
            assert value_line is not None, "matching delimiter not found"
            if value_line == delimiter:
                break
            assert newline, "the value must end with a line break"
            end = index - newline
        values[name] = text[start:end] if end > start else ""


# ── golden files ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("format_name", ["dotenv", "dotenv-export", "json", "yaml"])
def test_every_format_matches_its_golden_file(format_name: str) -> None:
    encoded = formats.encode(format_name, CANARIES, skip_invalid_names=True)

    assert encoded.data == GOLDEN[format_name].encode("utf-8")


def test_keys_are_sorted_ignoring_case() -> None:
    encoded = formats.encode(
        "dotenv", [("b", "1"), ("A", "2"), ("a_", "3")], skip_invalid_names=False
    )

    assert encoded.data == b"A='2'\na_='3'\nb='1'\n"


def test_dotenv_single_quotes_unless_a_quote_backslash_or_line_break_needs_escapes() -> None:
    assert formats.dotenv_line("K", 'a b$c"#') == ("K='a b$c\"#'\n", False)
    assert formats.dotenv_line("K", "it's") == ('K="it\'s"\n', True)
    assert formats.dotenv_line("K", 'a\\"\r\n') == ('K="a\\\\\\"\\r\\n"\n', True)


@pytest.mark.parametrize(
    ("value", "line"),
    [
        ("a\\\\b", 'K="a\\\\\\\\b"\n'),
        ("C:\\tools\\", 'K="C:\\\\tools\\\\"\n'),
        ("\\'", 'K="\\\\\'"\n'),
        ("a b$c\\n", 'K="a b$c\\\\n"\n'),
    ],
    ids=["double-backslash", "trailing-backslash", "backslash-quote", "literal-backslash-n"],
)
def test_dotenv_double_quotes_every_value_with_a_backslash(value: str, line: str) -> None:
    # A dotenv reader decodes \\ and \' inside single quotes, so 'a\\b' would
    # read back as a\b and 'C:\tools\' would never close.
    from rvs.secrets.importers import parse_dotenv as import_dotenv

    assert formats.dotenv_line("K", value) == (line, True)
    assert parse_dotenv(line) == {"K": value}
    assert [(entry.key, entry.value) for entry in import_dotenv(line).entries] == [("K", value)]


def test_dotenv_warns_about_dollar_signs_in_double_quotes_only() -> None:
    encoded = formats.encode(
        "dotenv", [("A", "it's $HOME"), ("B", "$HOME"), ("C", "x\n$y")], skip_invalid_names=False
    )

    assert encoded.warnings == [
        "Some tools expand $ in double-quoted dotenv values; use run or json for these keys: A, C."
    ]


@pytest.mark.parametrize("format_name", ["dotenv", "dotenv-export", "json", "yaml"])
def test_file_formats_warn_once_about_names_run_refuses(format_name: str) -> None:
    pairs = [("NODE_OPTIONS", "--x"), ("LD_PRELOAD", "/x.so"), ("RVS_TOKEN", "t"), ("OK", "v")]

    encoded = formats.encode(format_name, pairs, skip_invalid_names=False)

    assert encoded.count == 4
    assert encoded.warnings[-1] == (
        "These keys are refused by rvs secrets run because they can load code or redirect "
        "tools: LD_PRELOAD, NODE_OPTIONS, RVS_TOKEN. Whatever loads this file into a process "
        "environment applies them."
    )


def test_empty_bundles_still_write_valid_documents() -> None:
    assert formats.encode("dotenv", [], skip_invalid_names=False).data == b""
    assert formats.encode("dotenv-export", [], skip_invalid_names=False).data == b""
    assert json.loads(formats.encode("json", [], skip_invalid_names=False).data) == {}
    assert yaml.safe_load(formats.encode("yaml", [], skip_invalid_names=False).data) == {}


def test_dotenv_export_refuses_or_skips_names_that_are_not_posix() -> None:
    pairs = [("a.b", "1"), ("c-d", "2"), ("OK", "3")]

    with pytest.raises(SecretsError) as raised:
        formats.encode("dotenv-export", pairs, skip_invalid_names=False)
    assert (raised.value.code, raised.value.exit_code) == ("FormatRefused", 1)
    assert str(raised.value) == (
        "dotenv-export needs POSIX variable names, and these keys contain . or -: a.b, c-d. "
        "Pass --skip-invalid-names to leave them out."
    )

    encoded = formats.encode("dotenv-export", pairs, skip_invalid_names=True)
    assert encoded.data == b"export OK='3'\n"
    assert (encoded.count, encoded.skipped) == (1, 2)
    assert encoded.warnings == [
        "Skipped 2 secrets whose names are not a POSIX variable name: a.b, c-d."
    ]


def test_the_run_warning_names_only_the_keys_written() -> None:
    pairs = [("DYLD_X.y", "1"), ("LD_PRELOAD", "2"), ("OK", "3")]

    encoded = formats.encode("dotenv-export", pairs, skip_invalid_names=True)

    [skipped, refused] = encoded.warnings
    assert skipped.startswith("Skipped 1 secret")
    assert "LD_PRELOAD" in refused
    assert "DYLD_X.y" not in refused


def test_yaml_escapes_controls_separators_and_the_byte_order_mark() -> None:
    assert formats.yaml_scalar('\\"\n\r\t') == '"\\\\\\"\\n\\r\\t"'
    assert formats.yaml_scalar("\x00\x1b\x7f\x85\x9f") == '"\\u0000\\u001B\\u007F\\u0085\\u009F"'
    assert formats.yaml_scalar("\u2028\u2029\ufeff\ufffe") == '"\\u2028\\u2029\\uFEFF\\uFFFE"'
    assert formats.yaml_scalar("é\U0001f511\u202e") == '"é\U0001f511\u202e"'


# ── round trips ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("seed", range(5))
def test_dotenv_reads_back_byte_for_byte(seed: int) -> None:
    pairs = CANARIES + random_values(seed)

    data = formats.encode("dotenv", pairs, skip_invalid_names=False).data

    assert parse_dotenv(data.decode("utf-8")) == dict(pairs)


@pytest.mark.parametrize("seed", range(5))
def test_yaml_reads_back_byte_for_byte(seed: int) -> None:
    pairs = CANARIES + random_values(seed)

    data = formats.encode("yaml", pairs, skip_invalid_names=False).data

    assert b"\n" not in data.replace(b'"\n"', b"").replace(b'"\n', b"")
    assert yaml.safe_load(data) == dict(pairs)


@pytest.mark.parametrize("seed", range(5))
def test_json_reads_back_byte_for_byte(seed: int) -> None:
    pairs = CANARIES + random_values(seed)

    data = formats.encode("json", pairs, skip_invalid_names=False).data

    assert data.endswith(b"}\n") and data.startswith(b"{\n  ")
    assert json.loads(data) == dict(pairs)


@needs_sh
@pytest.mark.parametrize("seed", range(3))
def test_dotenv_export_reproduces_every_value_in_sh(seed: int, tmp_path: Path) -> None:
    pairs = formats.sorted_pairs(POSIX_CANARIES + random_values(seed))

    data = formats.encode("dotenv-export", pairs, skip_invalid_names=False).data
    printed = source_in_sh(data, [key for key, _value in pairs], tmp_path)

    assert printed == [value.encode("utf-8") for _key, value in pairs]


def test_a_bundle_at_the_value_cap_survives_every_format(tmp_path: Path) -> None:
    # 64 values of 65,536 bytes: 4 MiB with LF, CRLF and non-ASCII characters.
    unit = "line\nwin\r\ncafé ' \" $ \\ \U0001f511"
    value = unit * (65_536 // len(unit.encode()))
    value += "x" * (65_536 - len(value.encode()))
    assert len(value.encode()) == 65_536
    pairs = [(f"BIG_{index:02d}", value) for index in range(64)]

    assert parse_dotenv(
        formats.encode("dotenv", pairs, skip_invalid_names=False).data.decode()
    ) == dict(pairs)
    assert yaml.safe_load(formats.encode("yaml", pairs, skip_invalid_names=False).data) == dict(
        pairs
    )
    assert json.loads(formats.encode("json", pairs, skip_invalid_names=False).data) == dict(pairs)
    if SH is not None:
        data = formats.encode("dotenv-export", pairs, skip_invalid_names=False).data
        printed = source_in_sh(data, [key for key, _value in pairs], tmp_path)
        assert printed == [value.encode()] * 64
    lf_only = value.replace("\r", "")
    encoded = formats.encode_github_env(
        [(key, lf_only) for key, _value in pairs], allowed=(), skip_invalid_names=False
    )
    assert runner_environment(encoded.blocks.decode()) == {key: lf_only for key, _value in pairs}


# ── on a terminal ─────────────────────────────────────────────────────────────

ACTED_ON = frozenset(map(chr, writers.TERMINAL_CONTROLS))
BIDI = frozenset(map(chr, writers.BIDI_CONTROLS))
LONE_CR = re.compile("\r(?!\n)")


def held_controls(text: str) -> set[str]:
    """The characters of *text* a terminal acts on, a carriage return alone as "\r"."""
    return (set(text) & ACTED_ON) | ({"\r"} if LONE_CR.search(text) else set())


def test_terminal_text_escapes_each_control_a_terminal_acts_on() -> None:
    clipboard = "\x1b]52;c;aGk=\x07"

    assert writers.terminal_text(clipboard) == "\\x1b]52;c;aGk=\\x07"
    assert (
        writers.terminal_text("\x00\x1f\x7f\x80\x9b\x9f") == "\\x00\\x1f\\x7f\\u0080\\u009b\\u009f"
    )
    assert writers.terminal_text("\u202a\u202e\u2066\u2069") == "\\u202a\\u202e\\u2066\\u2069"
    assert BIDI == {*map(chr, range(0x202A, 0x202F)), *map(chr, range(0x2066, 0x206A))}
    assert ACTED_ON == (
        {*map(chr, range(0x20)), *map(chr, range(0x7F, 0xA0)), *BIDI} - {"\t", "\n", "\r"}
    )
    for character in ACTED_ON:
        assert not held_controls(writers.terminal_text(character))


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("a\rb", "a\\x0db"),
        ("a\r", "a\\x0d"),
        ("\r\r\n", "\\x0d\r\n"),
        ("a\r\nb\r\n", "a\r\nb\r\n"),
        ("a\n\rb", "a\n\\x0db"),
    ],
)
def test_terminal_text_escapes_a_carriage_return_only_without_a_line_feed(
    text: str, shown: str
) -> None:
    assert writers.terminal_text(text) == shown


def test_terminal_text_keeps_tabs_line_breaks_and_printable_text() -> None:
    kept = "".join(map(chr, range(0x20, 0x7F))) + "\t\n\r\n\xa0\u00e9\u200f\u2028\U0001f511"

    assert writers.terminal_text(kept) == kept


@pytest.mark.parametrize(
    ("format_name", "escaped"),
    [
        ("dotenv", ["M_ESC", "N_BEL", "Q_RTL", "T_DEL_C1"]),
        # dotenv writes a carriage return as \r itself; dotenv-export writes it as it is.
        ("dotenv-export", ["H_CR", "M_ESC", "N_BEL", "Q_RTL", "T_DEL_C1"]),
    ],
)
def test_a_terminal_is_shown_dotenv_controls_as_escapes(
    format_name: str, escaped: list[str]
) -> None:
    exact = formats.encode(format_name, CANARIES, skip_invalid_names=True)
    shown = formats.encode(format_name, CANARIES, skip_invalid_names=True, terminal=True)

    text = shown.data.decode("utf-8")
    assert shown.escaped == escaped
    assert held_controls(text) == set()
    assert "\\x1b[31mred\\x1b[0m" in text
    assert "\\x07" in text
    assert "\\x7f\\u0085" in text
    assert "\\u202eabc\u200f" in text
    assert ("export G_CRLF='a\r\nb'" in text) is (format_name == "dotenv-export")
    assert text == writers.terminal_text(exact.data.decode("utf-8"))
    assert (shown.count, shown.skipped, shown.warnings) == (
        exact.count,
        exact.skipped,
        exact.warnings,
    )
    assert exact.escaped == []
    assert exact.data == GOLDEN[format_name].encode("utf-8")


def test_dotenv_export_on_a_terminal_escapes_only_a_lone_carriage_return() -> None:
    shown = formats.encode(
        "dotenv-export",
        [("A", "a\tb"), ("B", "1\n2\n"), ("C", "a\r\nb"), ("D", "a\rb"), ("E", "a\r")],
        skip_invalid_names=False,
        terminal=True,
    )

    assert shown.data == (
        b"export A='a\tb'\nexport B='1\n2\n'\nexport C='a\r\nb'\n"
        b"export D='a\\x0db'\nexport E='a\\x0d'\n"
    )
    assert shown.escaped == ["D", "E"]


def test_dotenv_on_a_terminal_counts_no_carriage_return_it_escapes_itself() -> None:
    shown = formats.encode("dotenv", [("D", "a\rb")], skip_invalid_names=False, terminal=True)

    assert shown.data == b'D="a\\rb"\n'
    assert shown.escaped == []


def test_the_escaped_values_are_only_those_written() -> None:
    shown = formats.encode(
        "dotenv-export",
        [("a.dotted", "\x1b"), ("B", "\x9b"), ("a", "\x00"), ("C", "\u2067")],
        skip_invalid_names=True,
        terminal=True,
    )

    assert shown.escaped == ["a", "B", "C"]
    assert shown.data == b"export a='\\x00'\nexport B='\\u009b'\nexport C='\\u2067'\n"


def test_a_terminal_is_shown_json_del_c1_and_bidi_controls_as_json_escapes() -> None:
    exact = formats.encode("json", CANARIES, skip_invalid_names=False)
    shown = formats.encode("json", CANARIES, skip_invalid_names=False, terminal=True)

    # json.dumps escapes the C0 controls, but writes DEL, C1 and bidi controls as they are.
    assert held_controls(exact.data.decode("utf-8")) == {"\x7f", "\x85", "\u202e"}
    assert held_controls(shown.data.decode("utf-8")) == set()
    assert '"T_DEL_C1": "\\u007f\\u0085"' in shown.data.decode("utf-8")
    assert '"Q_RTL": "\\u202eabc\u200f"' in shown.data.decode("utf-8")
    assert json.loads(shown.data) == json.loads(exact.data) == dict(CANARIES)
    assert shown.escaped == []


def test_a_terminal_is_shown_yaml_bidi_controls_as_yaml_escapes() -> None:
    exact = formats.encode("yaml", CANARIES, skip_invalid_names=False)
    shown = formats.encode("yaml", CANARIES, skip_invalid_names=False, terminal=True)

    # YAML escapes every C0 and C1 control and DEL, but not the bidi controls.
    assert held_controls(exact.data.decode("utf-8")) == {"\u202e"}
    assert held_controls(shown.data.decode("utf-8")) == set()
    assert '"Q_RTL": "\\u202Eabc\u200f"' in shown.data.decode("utf-8")
    assert yaml.safe_load(shown.data) == yaml.safe_load(exact.data) == dict(CANARIES)
    assert shown.escaped == []


def test_a_terminal_is_shown_kubernetes_bidi_controls_as_yaml_escapes() -> None:
    target = dataclasses.replace(KUBERNETES_TARGET, project_ref="sp_\u202eabc")
    exact = formats.encode_kubernetes(CANARIES, target)
    shown = formats.encode_kubernetes(CANARIES, target, terminal=True)

    assert held_controls(exact.data.decode("utf-8")) == {"\u202e"}
    assert held_controls(shown.data.decode("utf-8")) == set()
    assert yaml.safe_load(shown.data) == yaml.safe_load(exact.data)
    assert shown.escaped == []
    assert formats.encode_kubernetes(CANARIES, KUBERNETES_TARGET, terminal=True).data == (
        formats.encode_kubernetes(CANARIES, KUBERNETES_TARGET).data
    )


@pytest.mark.parametrize("seed", range(5))
@pytest.mark.parametrize("format_name", ["dotenv", "dotenv-export", "json", "yaml"])
def test_no_terminal_output_holds_a_control_a_terminal_acts_on(seed: int, format_name: str) -> None:
    pairs = random_values(seed)

    shown = formats.encode(format_name, pairs, skip_invalid_names=False, terminal=True)

    assert held_controls(shown.data.decode("utf-8")) == set()
    if format_name == "dotenv-export":
        held = sorted(key for key, value in pairs if held_controls(value))
    elif format_name == "dotenv":
        held = sorted(key for key, value in pairs if set(value) & ACTED_ON)
    else:
        held = []
    assert shown.escaped == held


# ── github-env ────────────────────────────────────────────────────────────────


GITHUB_PAIRS = [(key, value) for key, value in POSIX_CANARIES if "\r" not in value]


def test_github_env_blocks_read_back_as_the_runner_reads_them() -> None:
    encoded = formats.encode_github_env(GITHUB_PAIRS, allowed=(), skip_invalid_names=False)

    assert runner_environment(encoded.blocks.decode("utf-8")) == dict(GITHUB_PAIRS)
    assert encoded.count == len(GITHUB_PAIRS)


@pytest.mark.parametrize("seed", range(5))
def test_github_env_round_trips_random_values(seed: int) -> None:
    pairs = [(key, value.replace("\r", "")) for key, value in random_values(seed)]

    encoded = formats.encode_github_env(pairs, allowed=(), skip_invalid_names=False)

    assert runner_environment(encoded.blocks.decode("utf-8")) == dict(pairs)


def test_each_block_gets_a_fresh_random_delimiter() -> None:
    encoded = formats.encode_github_env(
        [("A", "1"), ("B", "2")], allowed=(), skip_invalid_names=False
    )

    delimiters = re.findall(r"^[AB]<<(RVS_EOF_[0-9a-f]{40})$", encoded.blocks.decode(), re.M)
    assert len(delimiters) == 2 and delimiters[0] != delimiters[1]


def test_a_delimiter_found_in_the_value_is_drawn_again(monkeypatch) -> None:
    draws = iter(["aa" * 20, "aa" * 20, "bb" * 20])
    monkeypatch.setattr(formats.token_source, "token_hex", lambda _size: next(draws))
    value = f"before\nRVS_EOF_{'aa' * 20}\nafter"

    encoded = formats.encode_github_env([("K", value)], allowed=(), skip_invalid_names=False)

    assert encoded.blocks.decode() == f"K<<RVS_EOF_{'bb' * 20}\n{value}\nRVS_EOF_{'bb' * 20}\n"
    assert runner_environment(encoded.blocks.decode()) == {"K": value}


def test_masks_cover_every_non_blank_line_with_percent_escaped() -> None:
    encoded = formats.encode_github_env(
        [("A", "first\n\n  \nsecond 100%\n"), ("B", "first"), ("C", "")],
        allowed=(),
        skip_invalid_names=False,
    )

    assert encoded.masks == b"::add-mask::first\n::add-mask::second 100%25\n"


def test_values_reach_stdout_only_inside_mask_commands() -> None:
    encoded = formats.encode_github_env(GITHUB_PAIRS, allowed=(), skip_invalid_names=False)

    for line in encoded.masks.decode("utf-8").split("\n")[:-1]:
        assert line.startswith("::add-mask::")


@pytest.mark.parametrize(
    ("pairs", "allowed", "code", "message"),
    [
        (
            [("A", "planted\r\nvalue-1"), ("B", "planted-2")],
            (),
            "FormatRefused",
            "github-env cannot carry values that contain a carriage return: A. Use rvs secrets "
            "run for these keys.",
        ),
        (
            [("GITHUB_TOKEN", "planted-3"), ("runner_temp", "planted-4")],
            ("GITHUB_TOKEN",),
            "ProtectedVariable",
            "Secrets named GITHUB_*, RUNNER_* or ACTIONS_* would change the GitHub Actions "
            "runner and are never written to $GITHUB_ENV: GITHUB_TOKEN, runner_temp. Rename them.",
        ),
        (
            [("ACTIONS_RUNTIME_TOKEN", "planted-8"), ("actions_id_token_request_url", "x")],
            ("ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL"),
            "ProtectedVariable",
            "Secrets named GITHUB_*, RUNNER_* or ACTIONS_* would change the GitHub Actions "
            "runner and are never written to $GITHUB_ENV: actions_id_token_request_url, "
            "ACTIONS_RUNTIME_TOKEN. Rename them.",
        ),
        (
            [("RVS_TOKEN", "planted-5")],
            ("RVS_TOKEN",),
            "ProtectedVariable",
            "Secrets named RVS_* are reserved for the Ravenstash CLI and are never injected: "
            "RVS_TOKEN. Rename them.",
        ),
        (
            [("NODE_OPTIONS", "planted-6")],
            (),
            "ProtectedVariable",
            "Secrets named NODE_OPTIONS can load code into the program or redirect its tools. "
            "Pass --allow-env NAME for each one you expect.",
        ),
        (
            [("a.b", "planted-7")],
            (),
            "FormatRefused",
            "github-env needs POSIX variable names, and these keys contain . or -: a.b. Pass "
            "--skip-invalid-names to leave them out.",
        ),
    ],
    ids=[
        "carriage-return",
        "runner-names",
        "actions-names",
        "rvs-names",
        "refused-name",
        "not-posix",
    ],
)
def test_github_env_refusals_come_before_anything_is_produced(
    pairs, allowed, code, message
) -> None:
    with pytest.raises(SecretsError) as raised:
        formats.encode_github_env(pairs, allowed=allowed, skip_invalid_names=False)

    assert (raised.value.code, raised.value.exit_code, str(raised.value)) == (code, 1, message)
    for _key, value in pairs:
        assert value not in str(raised.value)


def test_github_env_admits_allowed_names_and_skips_invalid_ones() -> None:
    encoded = formats.encode_github_env(
        [("node_options", "--max-old-space-size=64"), ("a.b", "x")],
        allowed=("NODE_OPTIONS",),
        skip_invalid_names=True,
    )

    assert runner_environment(encoded.blocks.decode()) == {
        "node_options": "--max-old-space-size=64"
    }
    assert (encoded.count, encoded.skipped) == (1, 1)


# ── kubernetes ────────────────────────────────────────────────────────────────


KUBERNETES_TARGET = formats.KubernetesTarget(**GOLDEN["kubernetes_target"])


def kubernetes_values(data: bytes) -> dict[str, str]:
    """The decoded ``data`` of a manifest, as the API server stores it."""
    manifest = yaml.safe_load(data)
    return {
        key: base64.b64decode(value, validate=True).decode("utf-8")
        for key, value in manifest["data"].items()
    }


def test_kubernetes_matches_its_golden_file() -> None:
    encoded = formats.encode_kubernetes(CANARIES, KUBERNETES_TARGET)

    assert encoded.data == GOLDEN["kubernetes"].encode("utf-8")
    assert (encoded.count, encoded.skipped, encoded.warnings) == (len(CANARIES), 0, [])


def test_kubernetes_describes_one_opaque_secret() -> None:
    manifest = yaml.safe_load(formats.encode_kubernetes(CANARIES, KUBERNETES_TARGET).data)

    assert {key: manifest[key] for key in ("apiVersion", "kind", "type")} == {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
    }
    assert manifest["metadata"] == {
        "name": "payments-api-env",
        "namespace": "payments",
        "labels": {"app.kubernetes.io/managed-by": "rvs"},
        "annotations": {
            "ravenstash.com/secrets-project": "sp_k7qf2m9d",
            "ravenstash.com/secrets-environment": "se_4nhx8r2w",
            # Every visited environment, in ref order.
            "ravenstash.com/secrets-revision": "se_4nhx8r2w=7,se_6pjt3v5c=3",
        },
    }
    assert list(manifest["data"]) == [key for key, _value in formats.sorted_pairs(CANARIES)]


@pytest.mark.parametrize("seed", range(5))
def test_kubernetes_reads_back_byte_for_byte(seed: int) -> None:
    pairs = CANARIES + random_values(seed)

    data = formats.encode_kubernetes(pairs, KUBERNETES_TARGET).data

    assert kubernetes_values(data) == dict(pairs)


def test_kubernetes_quotes_names_that_yaml_would_read_as_other_types() -> None:
    target = dataclasses.replace(KUBERNETES_TARGET, name="true", namespace="123")
    pairs = [("null", "1"), ("No", "2"), ("y", "3"), ("_1e3", "4")]

    manifest = yaml.safe_load(formats.encode_kubernetes(pairs, target).data)

    assert (manifest["metadata"]["name"], manifest["metadata"]["namespace"]) == ("true", "123")
    assert set(manifest["data"]) == {"null", "No", "y", "_1e3"}


def test_kubernetes_leaves_the_namespace_out_unless_given() -> None:
    target = dataclasses.replace(KUBERNETES_TARGET, namespace=None)

    data = formats.encode_kubernetes([("A", "1")], target).data

    assert b"namespace" not in data
    assert "namespace" not in yaml.safe_load(data)["metadata"]


def test_an_empty_kubernetes_secret_has_empty_data() -> None:
    data = formats.encode_kubernetes([], KUBERNETES_TARGET).data

    assert data.endswith(b"type: Opaque\ndata: {}\n")
    assert yaml.safe_load(data)["data"] == {}


def test_kubernetes_keeps_names_run_refuses_and_warns_once() -> None:
    pairs = [("NODE_OPTIONS", "--x"), ("LD_PRELOAD", "/x.so"), ("OK", "v")]

    encoded = formats.encode_kubernetes(pairs, KUBERNETES_TARGET)

    assert kubernetes_values(encoded.data) == dict(pairs)
    assert encoded.warnings == [
        "These keys are refused by rvs secrets run because they can load code or redirect "
        "tools: LD_PRELOAD, NODE_OPTIONS. Whatever loads this file into a process environment "
        "applies them."
    ]


def test_kubernetes_refuses_keys_over_253_characters_by_name_only() -> None:
    longest = "K" * 253
    too_long = "L" * 254
    assert set(
        kubernetes_values(formats.encode_kubernetes([(longest, "v")], KUBERNETES_TARGET).data)
    ) == {longest}

    with pytest.raises(SecretsError) as raised:
        formats.encode_kubernetes([(too_long, PLANTED), ("OK", "v")], KUBERNETES_TARGET)

    assert (raised.value.code, raised.value.exit_code) == ("FormatRefused", 1)
    assert raised.value.details == {"keys": [too_long]}
    assert too_long in str(raised.value)
    assert PLANTED not in str(raised.value)


def test_kubernetes_refuses_values_over_one_mebibyte() -> None:
    # The API server counts decoded bytes: 16 values of 65,536 bytes fill 1 MiB exactly,
    # though the base64 manifest is about 1.4 MB.
    pairs = [(f"BIG_{index:02d}", PLANTED[0] * 65_536) for index in range(16)]
    assert len(formats.encode_kubernetes(pairs, KUBERNETES_TARGET).data) > 1_048_576

    with pytest.raises(SecretsError) as raised:
        formats.encode_kubernetes([*pairs, ("ONE_MORE", "x")], KUBERNETES_TARGET)

    assert (raised.value.code, raised.value.exit_code) == ("FormatRefused", 1)
    assert "would take 1,048,577 bytes" in str(raised.value)
    assert "at most 1,048,576 bytes of values in one Secret" in str(raised.value)


@pytest.mark.parametrize(
    ("name", "subdomain", "label"),
    [
        ("payments-api-env", True, True),
        ("a", True, True),
        ("0", True, True),
        ("api.v2", True, False),
        ("a" * 63, True, True),
        ("a" * 64, True, False),
        ("a" * 253, True, False),
        ("a" * 254, False, False),
        ("Payments", False, False),
        ("-api", False, False),
        ("api-", False, False),
        ("api..v2", False, False),
        (".api", False, False),
        ("api_env", False, False),
        ("", False, False),
    ],
)
def test_kubernetes_object_names(name: str, subdomain: bool, label: bool) -> None:
    assert formats.is_dns1123_subdomain(name) is subdomain
    assert formats.is_dns1123_label(name) is label
