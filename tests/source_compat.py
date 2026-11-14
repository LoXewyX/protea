"""Temporary adapter for pre-0.11.14 main signatures in compiler unit tests.

Production Protea rejects integer-returning `main`. Many compiler tests use a
legacy main only as a convenient expression context, so normalize those test
fixtures to the new void entry-point spelling without changing tested helpers.
"""
from __future__ import annotations

import re

_MAIN = re.compile(r"\bfn\s+main\s*\(\s*\)\s*->\s*i64\s*\{")


def normalize_legacy_main(source: str) -> str:
    matches = list(_MAIN.finditer(source))
    for match in reversed(matches):
        open_brace = match.end() - 1
        depth = 1
        index = open_brace + 1
        quote: str | None = None
        escaped = False
        line_comment = False
        while index < len(source) and depth:
            char = source[index]
            next_char = source[index + 1] if index + 1 < len(source) else ""
            if line_comment:
                if char == "\n":
                    line_comment = False
            elif quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
            elif char in ('"', "'"):
                quote = char
            elif char == "/" and next_char == "/":
                line_comment = True
                index += 1
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
            index += 1
        if depth:
            continue
        body_end = index - 1
        body = source[open_brace + 1:body_end]
        body = re.sub(r"\bret\s+[^;]+;", "ret;", body)
        source = source[:match.start()] + "fn main() {" + body + source[body_end:]
    return source
