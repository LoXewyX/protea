from __future__ import annotations

import re
from dataclasses import dataclass

from .errors import ProteaError


@dataclass(frozen=True)
class Token:
    kind: str
    value: str
    line: int
    col: int


_TOKEN_RE = re.compile(
    r"(?P<SPACE>[ \t\r]+)|"
    r"(?P<NEWLINE>\n)|"
    r"(?P<ATTRIBUTE_START>\#\[)|"
    r"(?P<COMMENT>//[^\n]*|\#[^\n]*)|"
    r"(?P<FLOAT>(?:[0-9]+\.[0-9]+(?:[eE][+-]?[0-9]+)?|[0-9]+[eE][+-]?[0-9]+))|"
    r"(?P<NUMBER>0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+|[0-9]+)|"
    r'(?P<STRING>"(?:\\.|[^"\\])*")|'
    r"(?P<LIFETIME>'[A-Za-z_][A-Za-z0-9_]*(?!'))|"
    r"(?P<CHAR>'(?:\\(?:[\\'\"abfnrtv0]|x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})|[^'\\])')|"
    r"(?P<ID>[A-Za-z_][A-Za-z0-9_]*)|"
    r"(?P<OP><<=|>>>=|>>=|\.\.=|::|->|=>|\+\+|--|\+=|-=|\*=|\*\*|/=|%=|&=|\|=|\^=|<<|>>>|>>|\.\.|==|!=|<=|>=|&&|\|\||[{}()\[\],;:.+\-*/%&|^~<>=!])"
)


def tokenize(source: str) -> list[Token]:
    out: list[Token] = []
    pos, line, col = 0, 1, 1
    while pos < len(source):
        match = _TOKEN_RE.match(source, pos)
        if not match:
            snippet = source[pos:pos + 20].split("\n", 1)[0]
            raise ProteaError(f"{line}:{col}: unexpected character near {snippet!r}")
        kind = match.lastgroup or ""
        value = match.group()
        if kind not in ("SPACE", "NEWLINE", "COMMENT"):
            out.append(Token(kind, value, line, col))
        if kind == "NEWLINE":
            line += 1
            col = 1
        else:
            col += len(value)
        pos = match.end()
    out.append(Token("EOF", "<eof>", line, col))
    return out
