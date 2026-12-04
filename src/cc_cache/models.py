"""Pydantic request/response models and header validation.

Header payloads are restricted to:
  * integer-valued ``#define`` macros, optionally with a C cast;
  * macro constants that *reference another macro by name* (bare identifier
    or a name inside an integer-cast expression).

Anything else (functions, floats, strings, includes, code, ...) is rejected
with HTTP 422 before a build is scheduled.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

from pydantic import BaseModel, Field

# A "name reference" is a bare C identifier (optionally wrapped in an integer
# cast such as (uint32_t)NAME). The referenced macro must itself be defined
# in the merged set of headers.
_NAME_TOKEN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INT_CAST = re.compile(r"^\(\s*[A-Za-z_][A-Za-z0-9_\s]*\)\s*")
_INT_LITERAL = re.compile(
    r"^[+-]?(?:0[xX][0-9A-Fa-f]+|0[bB][01]+|0[0-7]*|[0-9]+)[UuLl]*$"
)
# Unanchored variant used to pull a numeric token out of an expression.
_INT_TOKEN = re.compile(
    r"[+-]?(?:0[xX][0-9A-Fa-f]+|0[bB][01]+|0[0-7]*|[0-9]+)[UuLl]*"
)
_ALLOWED_CAST_TYPES = {
    "int", "unsigned", "unsigned int", "long", "unsigned long",
    "long long", "unsigned long long", "short", "unsigned short",
    "char", "unsigned char", "int8_t", "uint8_t", "int16_t", "uint16_t",
    "int32_t", "uint32_t", "int64_t", "uint64_t", "size_t", "ssize_t",
    "intptr_t", "uintptr_t",
}


class HeaderFile(BaseModel):
    """One uploaded header: file name plus textual content."""

    name: str = Field(..., min_length=1, examples=["board.h"])
    content: str = Field(
        "", description="Header text; integer #define macros and name refs only"
    )


class CompileRequest(BaseModel):
    """A pipeline submission: board headers take precedence over common ones."""

    request_id: Optional[str] = Field(
        None, description="Caller correlation id, echoed back when present"
    )
    board_headers: List[HeaderFile] = Field(default_factory=list)
    common_headers: List[HeaderFile] = Field(default_factory=list)


class JobSubmitRequest(BaseModel):
    """A background compilation job. The CI system owns the job id."""

    job_id: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="Caller-assigned job id; reused for idempotent resubmission",
        examples=["ci-run-2026-12-04-0007"],
    )
    board_headers: List[HeaderFile] = Field(default_factory=list)
    common_headers: List[HeaderFile] = Field(default_factory=list)


class CompileResponse(BaseModel):
    status: str = Field(..., description="ok | compile_error")
    cache_status: str = Field(..., description="hit | miss | concurrent_dedup")
    request_id: Optional[str] = None
    cache_key: str
    object_name: str
    object_size: int
    object_sha256: str
    reused: bool
    effective_headers: List[dict]
    diagnostics: Optional[str] = None
    gcc_command: List[str]


class HeaderValidationError(ValueError):
    """Raised when a header contains constructs outside the allowed subset."""


_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Job ids use the same safe charset so each record can be stored as a plain
# file named "<job_id>.json" without any path-traversal surface.
_JOB_ID_RE = _FILENAME_RE


def validate_job_id(job_id: str) -> None:
    if not _JOB_ID_RE.match(job_id) or job_id in {".", ".."}:
        raise HeaderValidationError(f"illegal job id: {job_id!r}")
_DEFINE_RE = re.compile(
    r"^[ \t]*#[ \t]*define[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]+(.+?)[ \t]*$"
)
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Tokens that may legally appear inside a name-reference expression.
_REF_ALLOWED_TOKENS = {
    "(", ")", "[", "]", "+", "-", "*", "/", "%", "&", "|", "^", "~",
    "<<", ">>", "&&", "||", "!", "?", ":", "<", ">", "<=", ">=",
    "==", "!=", ",",
}


def validate_filename(name: str) -> None:
    if not _FILENAME_RE.match(name) or name in {".", ".."} or "/" in name or "\\" in name:
        raise HeaderValidationError(f"illegal header file name: {name!r}")


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    text = re.sub(r"//[^\n]*", "", text)
    return text


def _classify_value(raw_value: str) -> str:
    """Return 'int' for an integer literal or 'ref' for a name reference."""
    value = raw_value.strip()
    # Peel off one integer cast. A parenthesized *identifier* such as
    # "(BASE)" is a name reference, not a cast: a cast type must be a
    # known integer type keyword.
    cast = _INT_CAST.match(value)
    if cast:
        cast_type = cast.group(0).strip().strip("()").strip()
        if cast_type in _ALLOWED_CAST_TYPES:
            value = value[cast.end():].strip()
        # Otherwise keep the whole expression (e.g. "(BASE)") and let the
        # reference tokenizer validate it below; unknown type keywords like
        # "float" are rejected there as ordinary identifiers whose names are
        # not defined macros.

    if _INT_LITERAL.match(value):
        return "int"

    # Name-reference expression: every identifier in it must be a macro name
    # and every other token must be an integer literal or an allowed C
    # operator/separator.
    tokens: List[str] = []
    pos = 0
    while pos < len(value):
        ch = value[pos]
        if ch.isspace():
            pos += 1
            continue
        m = _IDENT_RE.match(value, pos)
        if m:
            tokens.append(m.group(0))
            pos = m.end()
            continue
        if ch.isdigit():
            lm = _INT_TOKEN.match(value[pos:])
            if not lm or not lm.group(0):
                raise HeaderValidationError(
                    f"invalid numeric token in macro value {raw_value!r}"
                )
            tokens.append(lm.group(0))
            pos += lm.end()
            continue
        # two-char operators first
        two = value[pos:pos + 2]
        if two in _REF_ALLOWED_TOKENS:
            tokens.append(two)
            pos += 2
            continue
        if ch in _REF_ALLOWED_TOKENS:
            tokens.append(ch)
            pos += 1
            continue
        raise HeaderValidationError(
            f"token {ch!r} not allowed in macro value {raw_value!r}"
        )

    idents = [t for t in tokens if _NAME_TOKEN.match(t)]
    if not idents:
        raise HeaderValidationError(f"macro value {raw_value!r} is neither an integer nor a name reference")
    for ident in idents:
        if ident in _FLOAT_KEYWORDS:
            raise HeaderValidationError(
                f"floating-point type {ident!r} is not allowed in integer macro {raw_value!r}"
            )
    return "ref"


# Identifiers that name an integer type keyword and may appear inside a
# reference expression without being defined as macros.
_TYPE_KEYWORDS = _ALLOWED_CAST_TYPES | {"void", "signed"}
# Floating-point spellings are always rejected: only integer macros exist.
_FLOAT_KEYWORDS = {"float", "double", "_Float16", "_Float32", "_Float64", "_Decimal32"}

def parse_header(header: HeaderFile) -> Dict[str, str]:
    """Parse & validate one header; return ``{macro_name: raw_value}``."""
    validate_filename(header.name)
    macros: Dict[str, str] = {}
    for lineno, line in enumerate(_strip_comments(header.content).splitlines(), 1):
        if not line.strip():
            continue
        m = _DEFINE_RE.match(line)
        if not m:
            raise HeaderValidationError(
                f"{header.name}:{lineno}: only integer #define macros and name "
                f"references are allowed, got: {line.strip()!r}"
            )
        name, raw_value = m.group(1), m.group(2)
        if name in macros:
            raise HeaderValidationError(f"{header.name}:{lineno}: duplicate macro {name!r}")
        _classify_value(raw_value)  # raises on disallowed content
        macros[name] = raw_value
    return macros


def validate_request(req: CompileRequest) -> None:
    """Full request validation, including reference resolution and dup files."""
    for group in ("board_headers", "common_headers"):
        names = [h.name for h in getattr(req, group)]
        dup = {n for n in names if names.count(n) > 1}
        if dup:
            raise HeaderValidationError(
                f"duplicate file name {sorted(dup)!r} within {group}"
            )
        for hdr in getattr(req, group):
            validate_filename(hdr.name)
            parse_header(hdr)

    # Every identifier referenced by a "ref" macro must resolve to a macro
    # defined in the merged header set.
    merged: Dict[str, str] = {}
    # common first, then board overrides (matches merge order)
    for hdr in req.common_headers:
        merged.update(parse_header(hdr))
    for hdr in req.board_headers:
        merged.update(parse_header(hdr))
    for name, raw in merged.items():
        if _classify_value(raw) == "ref":
            stripped = _INT_CAST.sub("", raw, count=1)
            for ident in _IDENT_RE.findall(stripped):
                if ident in _TYPE_KEYWORDS:
                    continue
                if ident not in merged:
                    raise HeaderValidationError(
                        f"macro {name!r} references undefined name {ident!r}"
                    )
