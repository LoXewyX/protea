from __future__ import annotations

import re
from dataclasses import dataclass

from .accel import lex_tokens as _native_lex
from .errors import ProteaError


@dataclass(frozen=True)
class Token:
    kind: str
    value: str
    line: int
    col: int


_INT_SUFFIX = r"(?:_(?:u8|u16|u32|u64|i8|i16|i32|i64))?"
_NUMERIC_SUFFIX = r"(?:_(?:u8|u16|u32|u64|i8|i16|i32|i64|f16|f32|f64))?"
_FLOAT_SUFFIX = r"(?:_(?:f16|f32|f64))?"

_TOKEN_RE = re.compile(
    r"(?P<SPACE>[ \t\r]+)|"
    r"(?P<NEWLINE>\n)|"
    r"(?P<ATTRIBUTE_AT>@(?=[A-Za-z_]))|"
    r"(?P<COMMENT>//[^\n]*|\@^\n*)|"
    r"(?P<FLOAT>(?:[0-9](?:_?[0-9])*\.[0-9](?:_?[0-9])*(?:[eE][+-]?[0-9](?:_?[0-9])*)?|[0-9](?:_?[0-9])*[eE][+-]?[0-9](?:_?[0-9])*)"
    + _FLOAT_SUFFIX
    + r")|"
    r"(?P<NUMBER>0[xX][0-9a-fA-F](?:_?[0-9a-fA-F])*"
    + _INT_SUFFIX
    + r"|0[bB][01](?:_?[01])*"
    + _INT_SUFFIX
    + r"|0[oO][0-7](?:_?[0-7])*"
    + _INT_SUFFIX
    + r"|[0-9](?:_?[0-9])*"
    + _NUMERIC_SUFFIX
    + r")|"
    r'(?P<BYTES>b"(?:\\.|[^"\\])*")|'
    r'(?P<STRING>"(?:\\.|[^"\\])*")|'
    r"(?P<LIFETIME>'[A-Za-z_][A-Za-z0-9_]*(?!'))|"
    r"(?P<CHAR>'(?:\\(?:[\\'\"abfnrtv0]|x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})|[^'\\])')|"
    r"(?P<ID>[A-Za-z_][A-Za-z0-9_]*)|"
    r"(?P<OP><<=|>>>=|>>=|\.\.=|::|->|=>|\|>|<\||\+\+|--|\+=|-=|\*=|\*\*|/=|%=|&=|\|=|\^=|<<|>>>|>>|\.\.|==|!=|<=|>=|&&|\|\||[{}()\[\],;:.+\-*/%&|^~<>=!?])"
)


def tokenize(source: str) -> list[Token]:
    """Tokenize Protea source, using the Rust lexer when it is available."""
    native = _native_lex(source)
    if native is not None:
        parts, error = native
        if error is not None:
            error_kind, snippet, line, col = error
            message = (
                "unterminated raw string"
                if error_kind == 1
                else "unterminated regex literal"
                if error_kind == 2
                else f"unexpected character near {snippet!r}"
            )
            raise ProteaError(message, line=line, col=col)
        return [Token(kind, value, line, col) for kind, value, line, col in parts]
    return _tokenize_python(source)


# A `/` starts a regex literal unless the previous token can end an expression;
# after `x`, `)`, a number or a string it is division. Keywords that introduce
# an expression keep the literal reading, so `ret /x/;` and `let r = /x/;` work.
_REGEX_START_KEYWORDS = frozenset(
    {
        "ret",
        "return",
        "let",
        "var",
        "if",
        "else",
        "while",
        "for",
        "in",
        "match",
        "case",
        "skip",
        "break",
        "and",
        "or",
        "not",
        "await",
    }
)


def _regex_can_start(tokens: list[Token], source: str, pos: int) -> bool:
    if pos + 1 < len(source) and source[pos + 1] in "/=":
        return False
    if not tokens:
        return True
    last = tokens[-1]
    if last.kind in ("NUMBER", "FLOAT", "STRING", "BYTES", "CHAR", "REGEX"):
        return False
    if last.kind == "ID":
        return last.value in _REGEX_START_KEYWORDS
    return last.value not in (")", "]", "}")


def _scan_regex(source: str, pos: int, line: int, col: int) -> int:
    """Return the index just past the closing `/`, or raise for an open literal."""
    i = pos + 1
    in_class = False
    while i < len(source):
        ch = source[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "\n":
            break
        if in_class:
            if ch == "]":
                in_class = False
        elif ch == "[":
            in_class = True
        elif ch == "/":
            return i + 1
        i += 1
    raise ProteaError("unterminated regex literal", line=line, col=col)


def _tokenize_python(source: str) -> list[Token]:
    """Pure-Python tokenizer; the reference behaviour for the native lexer."""
    out: list[Token] = []
    pos, line, col = 0, 1, 1
    while pos < len(source):
        # Raw string literals: r"...", r#"..."#, r##"..."##, etc. (Rust-style).
        if source[pos] == "r" and pos + 1 < len(source) and (source[pos + 1] == '"' or source[pos + 1] == "#"):
            start_line, start_col = line, col
            i = pos + 1
            hashes = 0
            while i < len(source) and source[i] == "#":
                hashes += 1
                i += 1
            if i < len(source) and source[i] == '"':
                i += 1
                # find closing quote + matching hashes
                close = None
                j = i
                while j < len(source):
                    if source[j] == '"':
                        # check hashes
                        k = j + 1
                        ok = True
                        for h in range(hashes):
                            if k + h >= len(source) or source[k + h] != "#":
                                ok = False
                                break
                        if ok:
                            close = (j, k + hashes)
                            break
                    j += 1
                if close is None:
                    raise ProteaError("unterminated raw string", line=start_line, col=start_col)
                j, end = close
                value = source[pos:end]
                out.append(Token("STRING", value, start_line, start_col))
                # update line/col
                for ch in source[pos:end]:
                    if ch == "\n":
                        line += 1
                        col = 1
                    else:
                        col += 1
                pos = end
                continue
        if source[pos] == "/" and _regex_can_start(out, source, pos):
            end = _scan_regex(source, pos, line, col)
            out.append(Token("REGEX", source[pos:end], line, col))
            col += end - pos
            pos = end
            continue
        match = _TOKEN_RE.match(source, pos)
        if not match:
            snippet = source[pos : pos + 20].split("\n", 1)[0]
            raise ProteaError(
                f"unexpected character near {snippet!r}",
                line=line,
                col=col,
            )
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
