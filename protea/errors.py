"""User-facing Protea errors with source locations and actionable hints."""

from __future__ import annotations

import difflib
import json
import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_LOCATION_PREFIX = re.compile(r"^(\d+):(\d+):\s*(.*)$", re.DOTALL)

# Ordered from most specific to most general. A hint is shown only when every
# needle occurs in the lower-cased message, so unrelated errors stay quiet.
_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("unexpected character",),
        "remove or escape the character; check that strings and comments are closed",
    ),
    (
        ("expected an identifier",),
        "use a name that starts with a letter or underscore",
    ),
    (
        ("expected", "found"),
        "check for a missing, misplaced, or extra token near this position",
    ),
    (
        ("unknown variable",),
        "declare the variable before this point or fix its spelling",
    ),
    (
        ("unknown function",),
        "define the function, import its module, or check its spelling and arity",
    ),
    (
        ("unknown type",),
        "declare the type or import the module that defines it",
    ),
    (
        ("not public or does not exist",),
        "mark the item `pub` or fix the module path and name",
    ),
    (("duplicate",), "rename or remove the duplicate declaration"),
    (("reserved",), "choose a different name"),
    (
        ("cannot find protea module",),
        "check the path in the `use` statement",
    ),
    (
        ("cannot find standard module",),
        "check the module name or pass --std-path",
    ),
    (
        ("cannot find imported assembly",),
        "check the path; expected a .asm, .s, or .S file",
    ),
    (
        ("cannot modify", "borrow"),
        "end the borrow before mutating the value",
    ),
    (
        ("borrow", "immutable"),
        "use a mutable binding or take an immutable reference instead",
    ),
    (("expects", "got"), "convert the value or change the expected type"),
    (
        ("read before it is initialized",),
        "initialize the variable before it is read",
    ),
    (
        ("division or remainder by zero",),
        "guard the divisor with a non-zero check",
    ),
    (
        ("imported assembly module",),
        "remove the mapping syscall",
    ),
    (("must use the .p extension",), "rename the source file so it ends in .p"),
    (
        ("escapes the standard-library root",),
        "use a module path inside the configured standard-library root",
    ),
)


# Stable diagnostic codes. Each family is a lower-cased regular expression and
# the first match wins, so the most specific family must come first. A message
# that matches nothing keeps no code, which leaves the JSON record shape
# unchanged for diagnostics that have not been classified yet. Codes are part
# of the public contract: never renumber one, add a new code instead, and keep
# the table in docs/diagnostics.md in sync.
_CODE_RULES: tuple[tuple[str, str], ...] = (
    ("E0001", r"internal compiler error"),
    ("E0002", r"internal ir error"),
    ("E0003", r"internal codegen error"),
    ("E0101", r"unexpected character"),
    ("E0102", r"unterminated"),
    ("E0103", r"invalid escape"),
    ("E0104", r"invalid literal"),
    ("E0201", r"unexpected token"),
    ("E0202", r"(?<!un)expected\b"),
    ("E0203", r"thread fn.*not supported"),
    ("E0204", r"async fn.*not supported"),
    ("E0301", r"unknown variable"),
    ("E0302", r"unknown function"),
    ("E0303", r"unknown type"),
    ("E0304", r"unknown method"),
    ("E0305", r"duplicate"),
    ("E0306", r"reserved"),
    ("E0401", r"\bexpects\b.*\bgot\b"),
    ("E0402", r"cannot convert"),
    ("E0403", r"type mismatch"),
    ("E0501", r"borrow"),
    ("E0502", r"read before it is initialized"),
    ("E0503", r" has been moved"),
    ("E0601", r"@unsafe"),
    ("E0602", r"is priv"),
    ("E0701", r"cannot find protea module"),
    ("E0702", r"cannot find standard module"),
    ("E0703", r"cannot find imported assembly"),
    ("E0704", r"not public or does not exist"),
    ("E0801", r"division or remainder by zero"),
)


def diagnostic_code(message: str) -> str | None:
    """Return the stable code for a diagnostic message, or ``None``."""
    lowered = message.lower()
    for code, pattern in _CODE_RULES:
        if re.search(pattern, lowered):
            return code
    return None


def suggest_name(name: str, candidates: Iterable[object], *, limit: int = 3) -> str | None:
    """Return a ``did you mean`` hint for a misspelled identifier."""
    try:
        pool = [str(candidate) for candidate in candidates if candidate]
    except TypeError:
        return None
    matches = difflib.get_close_matches(name, pool, n=limit, cutoff=0.6)
    if not matches:
        return None
    if len(matches) == 1:
        return f"did you mean `{matches[0]}`?"
    return (
        "did you mean "
        + ", ".join(f"`{match}`" for match in matches[:-1])
        + f" or `{matches[-1]}`?"
    )


def default_hint(message: str) -> str | None:
    """Return a concrete next step for common compiler diagnostics."""
    lowered = message.lower()
    for needles, hint in _HINTS:
        if all(needle in lowered for needle in needles):
            return hint
    return None


_WARNINGS: list[ProteaWarning] = []


def emit_warning(
    message: str,
    *,
    path: str | os.PathLike[str] | None = None,
    line: int | None = None,
    col: int | None = None,
    hint: str | None = None,
    code: str | None = None,
) -> ProteaWarning:
    """Record a non-fatal diagnostic for the current compilation."""
    warning = ProteaWarning(
        message, path=path, line=line, col=col, hint=hint, code=code
    )
    _WARNINGS.append(warning)
    return warning


def pending_warnings() -> list[ProteaWarning]:
    """Return the warnings accumulated since the last compile started."""
    return list(_WARNINGS)


def clear_warnings() -> None:
    """Drop accumulated warnings, normally at the start of a compilation."""
    _WARNINGS.clear()


class ProteaError(Exception):
    """A user-facing Protea compilation error.

    ``path``, ``line``, and ``col`` are optional so the same exception type can
    represent both source diagnostics and toolchain/configuration failures.
    Callers attach location information as it becomes available; ``__str__``
    renders ``file:line:col: error: message`` followed by a ``help:`` hint.
    """

    def __init__(
        self,
        message: str,
        *,
        path: str | os.PathLike[str] | None = None,
        line: int | None = None,
        col: int | None = None,
        hint: str | None = None,
        source: str | None = None,
        code: str | None = None,
        severity: str = "error",
    ) -> None:
        self.severity = severity
        self.message = str(message)
        self.path = os.fspath(path) if path is not None else None
        self.line = line
        self.col = col
        self.hint = hint
        self.source = source
        self.code = code
        self._normalize_location_prefix()
        if self.code is None and self.severity == "error":
            self.code = diagnostic_code(self.message)
        super().__init__(self.message)

    def _normalize_location_prefix(self) -> None:
        """Turn a legacy ``line:col: message`` prefix into structured fields."""
        match = _LOCATION_PREFIX.match(self.message)
        if match is None:
            return
        self.message = match.group(3)
        if self.line is None:
            self.line = int(match.group(1))
        if self.col is None:
            self.col = int(match.group(2))

    def add_location(
        self,
        *,
        path: str | os.PathLike[str] | None = None,
        line: int | None = None,
        col: int | None = None,
        hint: str | None = None,
        source: str | None = None,
        code: str | None = None,
    ) -> ProteaError:
        """Fill in missing location/hint details without overwriting known ones."""
        self._normalize_location_prefix()
        if self.path is None and path is not None:
            self.path = os.fspath(path)
        if self.line is None and line is not None:
            self.line = line
        if self.col is None and col is not None:
            self.col = col
        if self.hint is None and hint is not None:
            self.hint = hint
        if self.source is None and source is not None:
            self.source = source
        if self.code is None and code is not None:
            self.code = code
        return self

    def __str__(self) -> str:
        return self.render(color=False)

    def to_dict(self) -> dict[str, object | None]:
        """Return a stable machine-readable diagnostic record.

        ``code`` is omitted when no stable diagnostic code was assigned, so
        consumers see the same shape documented in ``docs/diagnostics.md``.
        """
        record: dict[str, object | None] = {
            "severity": self.severity,
            "message": self.message,
            "path": self.path,
            "line": self.line,
            "column": self.col,
            "hint": self.hint or default_hint(self.message),
        }
        if self.code is not None:
            record["code"] = self.code
        return record

    def render(self, *, color: bool = False) -> str:
        """Render the diagnostic as plain text or with ANSI colors."""
        hint = self.hint or default_hint(self.message)

        def paint(code: str, text: str) -> str:
            return f"\x1b[{code}m{text}\x1b[0m" if color else text

        label_color = "1;33" if self.severity == "warning" else "1;31"
        label = paint(label_color, self.severity)
        if self.code:
            label += paint(label_color, f"[{self.code}]")
        help_label = paint("1;32", "help")

        if self.line is None:
            location = self.path or ""
            text = f"{label}: {self.message}"
            if location:
                text += f"\n  --> {paint('34', location)}"
            if hint:
                text += f"\n{help_label}: {hint}"
            return text

        location = (
            f"{self.path}:{self.line}"
            if self.path is not None
            else f"line {self.line}"
        )
        if self.col is not None:
            location += f":{self.col}"

        source_line = self.source
        if source_line is None and self.path is not None:
            source_line = _read_source_line(self.path, self.line)
        if source_line is not None:
            source_line = source_line.rstrip("\n")
        number = str(self.line)
        gutter = " " * len(number)
        text = f"{label}: {self.message}\n  --> {paint('34', location)}"
        if source_line is not None:
            display = source_line.expandtabs(4)
            column = max(1, self.col or 1)
            caret = min(
                len(source_line[: column - 1].expandtabs(4)),
                len(display),
            )
            text += (
                f"\n{gutter} |\n{paint('34', number)} | {display}\n"
                f"{gutter} | {paint('1;31', ' ' * caret + '^')}"
            )
        if hint:
            text += f"\n{gutter} |\n{help_label}: {hint}"
        return text


class ProteaWarning(ProteaError):
    """A non-fatal diagnostic that still carries a code and a location."""

    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("severity", "warning")
        super().__init__(message, **kwargs)


def render_json(error: BaseException) -> str:
    """Render a diagnostic as one JSON object for editors and CI tools."""
    if not isinstance(error, ProteaError):
        return json.dumps(
            {"severity": "error", "message": str(error)}, ensure_ascii=False
        )
    return json.dumps(error.to_dict(), ensure_ascii=False)


def render_error(error: BaseException, *, color: bool | None = None) -> str:
    """Render a diagnostic, enabling color only for an interactive stderr."""
    if not isinstance(error, ProteaError):
        return str(error)
    if color is None:
        color = (
            sys.stderr.isatty()
            and "NO_COLOR" not in os.environ
            and os.environ.get("TERM") != "dumb"
        )
    return error.render(color=color)


def _read_source_line(path: str, line: int) -> str | None:
    """Read one source line for a code frame without failing the diagnostic."""
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as handle:
            for number, text in enumerate(handle, 1):
                if number == line:
                    return text.rstrip("\n")
                if number > line:
                    break
    except OSError:
        return None
    return None
