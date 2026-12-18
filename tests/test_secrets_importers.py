"""Files `rvs secrets import` reads: dotenv vectors, JSON and YAML shapes, and refusals."""

import json
import random
from pathlib import Path

import pytest
from rvs.secrets import formats, importers
from rvs.secrets.errors import IMPORT_INVALID, SecretsError
from test_secrets_formats import CANARIES, POSIX_CANARIES, random_values


FIXTURES = Path(__file__).parent / "fixtures"
VECTORS = json.loads((FIXTURES / "dotenv-vectors.json").read_text(encoding="ascii"))["vectors"]


def parse(text: str | bytes, format_name: str) -> importers.Parsed:
    data = text.encode("utf-8") if isinstance(text, str) else text
    return importers.parse(data, format_name)


def pairs(parsed: importers.Parsed) -> list[tuple[str, str]]:
    return [(entry.key, entry.value) for entry in parsed.entries]


def refusal(text: str | bytes, format_name: str) -> SecretsError:
    with pytest.raises(SecretsError) as caught:
        parse(text, format_name)
    assert caught.value.code == IMPORT_INVALID
    assert caught.value.exit_code == 1
    return caught.value


# ── dotenv ────────────────────────────────────────────────────────────────────


def test_the_vector_file_is_large_enough_and_names_are_unique() -> None:
    assert len(VECTORS) >= 60
    assert len({vector["name"] for vector in VECTORS}) == len(VECTORS)


@pytest.mark.parametrize("vector", VECTORS, ids=[vector["name"] for vector in VECTORS])
def test_dotenv_vectors(vector: dict) -> None:
    if "error" in vector:
        error = refusal(vector["input"], importers.DOTENV)
        assert error.details == vector["error"]
        return
    parsed = parse(vector["input"], importers.DOTENV)
    assert [list(pair) for pair in pairs(parsed)] == vector["entries"]
    assert parsed.shape == importers.DOTENV_SHAPE
    expected = [importers.LITERAL_NEWLINE_WARNING] if vector.get("warning") else []
    assert parsed.warnings == expected


def test_a_file_with_cr_line_ends_is_refused_without_a_value() -> None:
    error = refusal("# exported\nDB_PASSWORD=planted-cr-value\rAPI_KEY=planted-2\r", "dotenv")

    assert str(error) == (
        "Line 2 has a carriage return outside quotes, as a file with CR line ends does. "
        "Save it with LF or CRLF line ends."
    )
    assert error.details == {"reason": "carriage_return", "line": 2, "key": "DB_PASSWORD"}


def test_dotenv_entries_carry_their_line_and_no_comment() -> None:
    parsed = parse("# head\nA=1\n\nB='x\ny'\nC=3\n", importers.DOTENV)

    assert [(entry.key, entry.line, entry.comment) for entry in parsed.entries] == [
        ("A", 2, None),
        ("B", 4, None),
        ("C", 6, None),
    ]


@pytest.mark.parametrize("seed", range(5))
def test_the_dotenv_encoder_reads_back_through_the_importer(seed: int) -> None:
    written = CANARIES + random_values(seed)

    data = formats.encode("dotenv", written, skip_invalid_names=False).data

    assert dict(pairs(importers.parse(data, importers.DOTENV))) == dict(written)


@pytest.mark.parametrize("seed", range(3))
def test_dotenv_export_reads_back_through_the_importer(seed: int) -> None:
    # The importer reads CRLF as LF, also inside quotes; sh would keep it.
    written = [
        (key, value) for key, value in POSIX_CANARIES + random_values(seed) if "\r\n" not in value
    ]

    data = formats.encode("dotenv-export", written, skip_invalid_names=False).data

    assert dict(pairs(importers.parse(data, importers.DOTENV))) == dict(written)


@pytest.mark.parametrize("seed", range(5))
def test_the_yaml_encoder_reads_back_through_the_importer(seed: int) -> None:
    written = CANARIES + random_values(seed)

    data = formats.encode("yaml", written, skip_invalid_names=False).data

    assert dict(pairs(importers.parse(data, importers.YAML))) == dict(written)


@pytest.mark.parametrize("seed", range(3))
def test_the_json_encoder_reads_back_through_the_importer(seed: int) -> None:
    written = CANARIES + random_values(seed)

    data = formats.encode("json", written, skip_invalid_names=False).data

    assert dict(pairs(importers.parse(data, importers.JSON))) == dict(written)


def test_empty_bundles_read_back_as_no_entries() -> None:
    for format_name in ("dotenv", "json", "yaml"):
        data = formats.encode(format_name, [], skip_invalid_names=False).data
        assert importers.parse(data, format_name).entries == []


# ── checks every format shares ────────────────────────────────────────────────


def test_a_file_above_one_mebibyte_is_refused_before_parsing() -> None:
    data = b"A=" + b"x" * importers.MAX_IMPORT_BYTES

    error = refusal(data, importers.DOTENV)

    assert error.details == {"reason": "file_too_large"}


def test_a_file_of_exactly_one_mebibyte_is_read() -> None:
    # 16 values just under the value cap, padded with comment lines to 1 MiB.
    lines = [f"K{index:02d}={'v' * 65_000}\n" for index in range(16)]
    body = "".join(lines)
    padding = importers.MAX_IMPORT_BYTES - len(body)
    data = body + "#" * (padding - 1) + "\n"
    assert len(data) == importers.MAX_IMPORT_BYTES

    assert len(parse(data, importers.DOTENV).entries) == 16


def test_invalid_utf8_names_the_line() -> None:
    error = refusal(b"A=1\nB=\xff\n", importers.DOTENV)

    assert error.details == {"reason": "not_utf8", "line": 2}
    assert "Line 2" in str(error)


def test_a_value_above_the_cap_is_refused() -> None:
    error = refusal("A=" + "x" * 65_537, importers.DOTENV)

    assert error.details == {"reason": "value_too_large", "line": 1, "key": "A"}


def test_a_value_at_the_cap_is_read() -> None:
    value = "\u00e9" * (65_536 // 2)

    assert pairs(parse(f"A={value}", importers.DOTENV)) == [("A", value)]


def test_more_than_a_thousand_keys_is_refused() -> None:
    text = "".join(f"K{index}=1\n" for index in range(1_001))

    assert refusal(text, importers.DOTENV).details == {"reason": "too_many_keys"}
    assert len(parse(text.rsplit("K1000", 1)[0], importers.DOTENV).entries) == 1_000


def test_a_comment_above_ten_thousand_characters_is_refused() -> None:
    document = [{"key": "A", "value": "x", "comment": "c" * 10_001}]

    error = refusal(json.dumps(document), importers.JSON)

    assert error.details == {"reason": "comment_too_long", "key": "A"}


@pytest.mark.parametrize(
    ("text", "format_name", "names"),
    [
        ("db_host=1\nDB_HOST=2\n", "dotenv", "db_host and DB_HOST"),
        ('{"db_host": "1", "DB_HOST": "2"}', "json", "db_host and DB_HOST"),
        (
            '[{"key": "db_host", "value": "1"}, {"key": "DB_HOST", "value": "2"}]',
            "json",
            "db_host and DB_HOST",
        ),
        ("db_host: '1'\nDB_HOST: '2'\n", "yaml", "db_host and DB_HOST"),
    ],
)
def test_case_conflicts_name_both_spellings(text: str, format_name: str, names: str) -> None:
    error = refusal(text, format_name)

    assert error.details["reason"] == "duplicate_key"
    assert names in str(error)


def test_dotenv_duplicates_name_both_lines() -> None:
    error = refusal("A=1\nB=2\na=3\n", importers.DOTENV)

    assert "(lines 1 and 3)" in str(error)


@pytest.mark.parametrize(
    ("name", "requested", "expected"),
    [
        ("app.json", None, "json"),
        ("APP.JSON", None, "json"),
        ("app.yaml", None, "yaml"),
        ("app.yml", None, "yaml"),
        (".env", None, "dotenv"),
        ("app.env.local", None, "dotenv"),
        ("settings", None, "dotenv"),
        ("app.json", "dotenv", "dotenv"),
        ("-", "yaml", "yaml"),
    ],
)
def test_the_format_comes_from_the_flag_else_the_extension(
    name: str, requested: str | None, expected: str
) -> None:
    assert importers.format_for(name, requested) == expected


# ── JSON ──────────────────────────────────────────────────────────────────────


def test_a_json_object_keeps_strings_and_writes_integers_as_text() -> None:
    parsed = parse(
        '{"A": "x", "B": 42, "C": -7, "D": "", "E": "line\\nbreak", "F": 123456789012345678901}',
        importers.JSON,
    )

    assert parsed.shape == importers.JSON_OBJECT_SHAPE
    assert pairs(parsed) == [
        ("A", "x"),
        ("B", "42"),
        ("C", "-7"),
        ("D", ""),
        ("E", "line\nbreak"),
        ("F", "123456789012345678901"),
    ]


def test_a_json_object_with_a_byte_order_mark_is_read() -> None:
    assert pairs(parse('\ufeff{"A": "1"}', importers.JSON)) == [("A", "1")]


@pytest.mark.parametrize(
    ("document", "kind"),
    [
        ('{"A": true}', "a boolean"),
        ('{"A": 1.5}', "a number with a fraction or exponent"),
        ('{"A": 1e3}', "a number with a fraction or exponent"),
        ('{"A": null}', "null"),
        ('{"A": [1]}', "an array"),
        ('{"A": {"B": "c"}}', "an object"),
    ],
)
def test_json_object_values_must_be_strings_or_integers(document: str, kind: str) -> None:
    error = refusal(document, importers.JSON)

    assert error.details == {"reason": "value_type", "key": "A"}
    assert f"is {kind};" in str(error)


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        ('"just a string"', "shape"),
        ("42", "shape"),
        ("null", "shape"),
        ('{"A": NaN}', "syntax"),
        ('{"A": Infinity}', "syntax"),
        ('{"A": "1",}', "syntax"),
        ("{\n  'A': '1'\n}", "syntax"),
        ("[" * 100_000, "syntax"),
        ('{"A": "1"} trailing', "syntax"),
        ('{"1A": "x"}', "key_invalid"),
        ('{"A B": "x"}', "key_invalid"),
        ('{"": "x"}', "key_invalid"),
    ],
)
def test_json_refusals(document: str, reason: str) -> None:
    assert refusal(document, importers.JSON).details["reason"] == reason


def test_a_json_syntax_error_names_its_line() -> None:
    error = refusal('{\n  "A": "1",\n  "B": \n}\n', importers.JSON)

    assert error.details == {"reason": "syntax", "line": 4}


def test_a_name_repeated_exactly_in_a_json_object_is_refused() -> None:
    error = refusal('{"A": "1", "A": "2"}', importers.JSON)

    assert error.details == {"reason": "duplicate_key", "key": "A"}
    assert str(error).startswith("A name the same secret")


def test_the_array_shape_is_recognized_and_keeps_comments() -> None:
    data = (FIXTURES / "import" / "array-shared.json").read_bytes()

    parsed = importers.parse(data, importers.JSON)

    assert parsed.shape == importers.JSON_ARRAY_SHAPE
    assert [(e.key, e.value, e.comment) for e in parsed.entries] == [
        ("DB_HOST", "db.example.test", "Primary database"),
        ("DB_PORT", "5432", ""),
        ("TLS_BUNDLE", "line-one\nline-two\n", "two\nlines"),
        ("EMPTY_VALUE", "", ""),
    ]


def test_an_array_without_optional_fields_is_read() -> None:
    parsed = parse('[{"key": "A", "value": "1"}, {"key": "B", "value": ""}]', importers.JSON)

    assert [(e.key, e.value, e.comment) for e in parsed.entries] == [
        ("A", "1", None),
        ("B", "", None),
    ]


def test_hidden_values_are_refused_and_listed() -> None:
    data = (FIXTURES / "import" / "array-hidden-values.json").read_bytes()

    with pytest.raises(SecretsError) as caught:
        importers.parse(data, importers.JSON)

    assert caught.value.details == {"reason": "values_hidden"}
    message = str(caught.value)
    assert message.startswith("2 entries were exported without their values")
    assert "DB_PASSWORD, API_TOKEN" in message
    assert "DB_HOST" not in message


def test_one_hidden_value_is_worded_in_the_singular() -> None:
    document = [{"key": "A", "value": "", "secretValueHidden": True}]

    message = str(refusal(json.dumps(document), importers.JSON))

    assert message.startswith("1 entry was exported without its value")


def test_hidden_values_list_twenty_names_then_a_count() -> None:
    document = [
        {"key": f"K{index:02d}", "value": "", "secretValueHidden": True} for index in range(25)
    ]

    message = str(refusal(json.dumps(document), importers.JSON))

    assert "K19, +5 more" in message
    assert "K20" not in message


def test_a_hidden_entry_with_a_bad_key_is_named_by_position() -> None:
    document = [{"key": "not a key", "value": "", "secretValueHidden": True}]

    message = str(refusal(json.dumps(document), importers.JSON))

    assert "entry 1" in message
    assert "not a key" not in message


def test_personal_overrides_are_refused() -> None:
    data = (FIXTURES / "import" / "array-personal-override.json").read_bytes()

    with pytest.raises(SecretsError) as caught:
        importers.parse(data, importers.JSON)

    assert caught.value.details == {"reason": "personal_override"}
    assert str(caught.value).startswith("1 entry is a personal override: DB_HOST.")


def test_entries_from_several_folders_are_refused() -> None:
    data = (FIXTURES / "import" / "array-several-folders.json").read_bytes()

    with pytest.raises(SecretsError) as caught:
        importers.parse(data, importers.JSON)

    assert caught.value.details == {"reason": "several_folders"}
    assert "--path" in str(caught.value)


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        ('["A=1"]', "shape"),
        ('[{"key": "A", "value": "1"}, 3]', "shape"),
        ('[{"key": "A", "value": "1", "Value": "2"}]', "duplicate_field"),
        ('[{"value": "1"}]', "key_invalid"),
        ('[{"key": "1A", "value": "1"}]', "key_invalid"),
        ('[{"key": "A"}]', "value_type"),
        ('[{"key": "A", "value": 1}]', "value_type"),
        ('[{"key": "A", "value": "1", "comment": 3}]', "comment_type"),
        ('[{"key": "A", "value": "1"}, {"key": "a", "value": "2"}]', "duplicate_key"),
    ],
)
def test_array_refusals(document: str, reason: str) -> None:
    assert refusal(document, importers.JSON).details["reason"] == reason


def test_an_empty_array_and_object_hold_no_entries() -> None:
    assert parse("[]", importers.JSON).entries == []
    assert parse("{}", importers.JSON).entries == []


# ── YAML ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "scalar",
    [
        "0123",
        "on",
        "off",
        "yes",
        "no",
        "true",
        "1_000",
        "12:30",
        "1e3",
        "0x1F",
        ".inf",
        "-.5",
        "2026-12-11",
    ],
)
def test_yaml_scalars_keep_their_source_text(scalar: str) -> None:
    assert pairs(parse(f"A: {scalar}\n", importers.YAML)) == [("A", scalar)]


def test_yaml_quoting_styles_and_block_scalars() -> None:
    text = (
        "A: 'it''s'\n"
        'B: "tab\\there"\n'
        "C: |\n  line one\n  line two\n"
        "D: >-\n  folded\n  text\n"
        "E: ''\n"
        "F: plain words here\n"
    )

    assert pairs(parse(text, importers.YAML)) == [
        ("A", "it's"),
        ("B", "tab\there"),
        ("C", "line one\nline two\n"),
        ("D", "folded text"),
        ("E", ""),
        ("F", "plain words here"),
    ]


def test_yaml_flow_mappings_and_a_document_marker_are_read() -> None:
    assert pairs(parse("---\n{A: '1', B: x}\n...\n", importers.YAML)) == [("A", "1"), ("B", "x")]


def test_yaml_entries_carry_their_line() -> None:
    parsed = parse("# c\nA: '1'\n\nB: '2'\n", importers.YAML)

    assert [(entry.key, entry.line) for entry in parsed.entries] == [("A", 2), ("B", 4)]


def test_an_empty_yaml_document_holds_no_entries() -> None:
    assert parse("", importers.YAML).entries == []
    assert parse("# only a comment\n", importers.YAML).entries == []


@pytest.mark.parametrize(
    ("text", "reason", "line"),
    [
        ("A: &x '1'\nB: *x\n", "anchor", 1),
        ("A: '1'\nB: *x\n", "alias", 2),
        ("base: &b\n  A: '1'\n", "nested", 1),
        ("A: !!str 1\n", "tag", 1),
        ("A: !custom 1\n", "tag", 1),
        ("!!map\nA: '1'\n", "tag", 1),
        ("<<: {A: '1'}\n", "merge_key", 1),
        ("A:\n  B: '1'\n", "nested", 2),
        ("A: [1, 2]\n", "nested", 1),
        ("A: '1'\n---\nB: '2'\n", "documents", 2),
        ("- A\n- B\n", "shape", 1),
        ("just text\n", "shape", 1),
        ("A:\n", "null", 1),
        ("A: ~\n", "null", 1),
        ("A: null\n", "null", 1),
        ("A: NULL\n", "null", 1),
        ("1A: x\n", "key_invalid", 1),
        ("? [A, B]\n: x\n", "nested", 1),
        ("A: '1'\na: '2'\n", "duplicate_key", 2),
        ("A: 'x\n", "syntax", 2),
    ],
)
def test_yaml_refusals(text: str, reason: str, line: int) -> None:
    error = refusal(text, importers.YAML)

    assert error.details["reason"] == reason
    assert error.details["line"] == line


@pytest.mark.parametrize("character", ["\x85", "\u2028", "\u2029"])
def test_raw_unicode_line_breaks_in_yaml_are_refused(character: str) -> None:
    # YAML 1.1 readers turn them into a space or a line feed; 1.2 readers keep them.
    error = refusal(f"A: '1'\nB: \"a{character}b\"\n", importers.YAML)

    assert error.details == {"reason": "line_break", "line": 2}
    assert f"\\u{ord(character):04x}" in str(error)


def test_deep_yaml_nesting_is_refused_at_once() -> None:
    import time

    started = time.monotonic()
    error = refusal("A: " + "[" * 500_000, importers.YAML)

    assert error.details["reason"] == "nested"
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    ("text", "format_name"),
    [
        ('{"A": "\\ud800"}', importers.JSON),
        ('[{"key": "A", "value": "\\udfff"}]', importers.JSON),
        ('[{"key": "A", "value": "x", "comment": "\\ud800"}]', importers.JSON),
        ('A: "\\ud800"\n', importers.YAML),
    ],
)
def test_an_unpaired_surrogate_escape_is_refused(text: str, format_name: str) -> None:
    error = refusal(text, format_name)

    assert error.details["reason"] == "not_utf8"
    assert error.details["key"] == "A"


def test_a_json_name_that_is_not_a_key_names_the_file_or_the_entry() -> None:
    assert str(refusal('{"1A": "x"}', importers.JSON)).startswith("The file has a key")
    error = refusal('[{"key": "A", "value": "x"}, {"key": "1A", "value": "x"}]', importers.JSON)
    assert str(error).startswith("Entry 2 has a key")
    assert error.details == {"reason": "key_invalid", "entry": 2}


def test_yaml_anchors_and_aliases_are_refused_where_they_appear() -> None:
    assert refusal("A: '1'\nB: &y '2'\n", importers.YAML).details == {
        "reason": "anchor",
        "line": 2,
    }
    assert refusal("A: '1'\nB: *y\n", importers.YAML).details == {"reason": "alias", "line": 2}


def test_yaml_quoted_null_words_are_values() -> None:
    assert pairs(parse("A: 'null'\nB: \"~\"\n", importers.YAML)) == [("A", "null"), ("B", "~")]


def test_a_yaml_syntax_error_never_shows_parser_text() -> None:
    error = refusal("A: 'planted-0193\nB: [\n", importers.YAML)

    assert str(error).startswith("Line ")
    assert "planted" not in str(error)


# ── nothing in a refusal repeats a value ──────────────────────────────────────


def _planted_files(marker: str) -> list[tuple[str, str]]:
    """Files that each refuse, with *marker* placed where a careless message would echo it."""
    return [
        ("dotenv", f"A='{marker}'{marker}\n"),
        ("dotenv", f'A="{marker}\\q"\n'),
        ("dotenv", f"A={marker}\nB='{marker}\n"),
        ("dotenv", f"{marker}$=1\n"),
        ("dotenv", f"A={marker}\x00\n"),
        ("dotenv", f"A={marker}\na={marker}\n"),
        ("dotenv", f"A={marker}" + "x" * 65_536 + "\n"),
        ("dotenv", f"{marker}\n"),
        ("dotenv", f"9{marker}={marker}\n"),
        ("json", f'{{"A": "{marker}", "B": true}}'),
        ("json", f'{{"A": "{marker}", "9{marker}": "x"}}'),
        ("json", f'{{"A": "{marker}" "B"}}'),
        ("json", f'{{"{marker} x": "{marker}"}}'),
        ("json", f'[{{"key": "{marker} x", "value": "{marker}", "secretValueHidden": true}}]'),
        ("json", f'[{{"key": "9{marker}", "value": "{marker}", "type": "personal"}}]'),
        ("json", f'[{{"key": "9{marker}", "value": "{marker}"}}]'),
        ("json", f'[{{"key": "A", "value": "{marker}", "comment": 3}}]'),
        ("json", f'"{marker}"'),
        ("yaml", f"A: &{marker} '{marker}'\n"),
        ("yaml", f"A: !{marker} x\n"),
        ("yaml", f"A: '{marker}\n"),
        ("yaml", f"A: {marker}\nB: [{marker}\n"),
        ("yaml", f"9{marker}: {marker}\n"),
        ("yaml", f"{marker}$: x\n"),
        ("yaml", f"- {marker}\n"),
        ("yaml", f"A: {{B: {marker}}}\n"),
        ("yaml", f"A: '{marker}'\n---\nB: x\n"),
    ]


@pytest.mark.parametrize("seed", range(20))
def test_planted_values_never_appear_in_a_refusal(seed: int) -> None:
    generator = random.Random(seed)
    alphabet = "abcdefghijkmnpqrstuvwxyz23456789"
    marker = "pv" + "".join(generator.choice(alphabet) for _ in range(14))

    for format_name, text in _planted_files(marker):
        with pytest.raises(SecretsError) as caught:
            importers.parse(text.encode("utf-8"), format_name)
        shown = str(caught.value) + json.dumps(caught.value.error_fields())
        assert marker not in shown, (format_name, text[:40])
