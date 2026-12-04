"""Unit tests for the restricted header subset validation."""
from __future__ import annotations

import pytest

from cc_cache.models import (
    CompileRequest,
    HeaderFile,
    HeaderValidationError,
    parse_header,
    validate_request,
)


def hdr(name: str, content: str) -> HeaderFile:
    return HeaderFile(name=name, content=content)


@pytest.mark.parametrize(
    "value",
    [
        "1",
        "-1",
        "+42",
        "0xFF",
        "0755",
        "0b1010",
        "100UL",
        "0x1000u",
        "(uint32_t)4096",
        "(int)-7",
        "(unsigned long)0xDEADBEEF",
    ],
)
def test_integer_macros_accepted(value):
    macros = parse_header(hdr("h.h", f"#define VAL {value}\n"))
    assert macros == {"VAL": value}


@pytest.mark.parametrize(
    "value",
    [
        "BASE",
        "(BASE)",
        "BASE + 1",
        "(uint32_t)BASE",
        "CLK_RATE / 2",
        "(BASE << 4) | 0x1",
    ],
)
def test_name_reference_macros_accepted(value):
    content = f"#define BASE 16\n#define VAL {value}\n"
    macros = parse_header(hdr("h.h", content))
    assert macros["VAL"] == value


@pytest.mark.parametrize(
    "line",
    [
        "#define PI 3.14",            # float
        '#define NAME "sdk"',         # string
        "#define F(x) ((x)+1)",       # function-like macro
        "#include <stdint.h>",        # include directive
        "int counter;",               # plain code
        "#define X ; rm -rf /",       # punctuation outside allowed subset
        "#define Y (float)1",         # non-integer cast
        "#if 1",                      # other preprocessor directive
    ],
)
def test_disallowed_content_rejected(line):
    with pytest.raises(HeaderValidationError):
        parse_header(hdr("h.h", line + "\n"))


def test_comments_and_blank_lines_allowed():
    text = (
        "/* block comment\n#define EVIL 1\n*/\n"
        "// line comment #include <x.h>\n"
        "\n"
        "#define OK 5\n"
    )
    assert parse_header(hdr("h.h", text)) == {"OK": "5"}


def test_duplicate_macro_in_one_file_rejected():
    with pytest.raises(HeaderValidationError):
        parse_header(hdr("h.h", "#define X 1\n#define X 2\n"))


def test_duplicate_filename_in_group_rejected():
    req = CompileRequest(common_headers=[hdr("a.h", "#define X 1"), hdr("a.h", "#define Y 2")])
    with pytest.raises(HeaderValidationError, match="duplicate file name"):
        validate_request(req)


@pytest.mark.parametrize("bad", ["../escape.h", "a/b.h", "a\\b.h", "..", "x y.h"])
def test_bad_filenames_rejected(bad):
    with pytest.raises(HeaderValidationError):
        parse_header(hdr(bad, "#define X 1\n"))


def test_empty_filename_rejected():
    # Pydantic rejects the empty name at model construction.
    with pytest.raises(Exception):
        HeaderFile(name="", content="#define X 1\n")


def test_undefined_reference_rejected():
    req = CompileRequest(common_headers=[hdr("h.h", "#define VAL MISSING\n")])
    with pytest.raises(HeaderValidationError, match="undefined name 'MISSING'"):
        validate_request(req)


def test_reference_across_board_and_common_resolves():
    req = CompileRequest(
        common_headers=[hdr("base.h", "#define BASE 100\n")],
        board_headers=[hdr("board.h", "#define DERIVED BASE + 1\n")],
    )
    validate_request(req)  # must not raise
