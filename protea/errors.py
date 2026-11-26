"""User-facing Protea errors with source locations and actionable hints."""

from __future__ import annotations

import difflib
import json
import os
import re
import sys
from pathlib import Path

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
        "check the path in the `use`/`import` statement",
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


def suggest_name(name: str, candidates: object, *, limit: int = 3) -> str | None:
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
    ) -> None:
        self.message = str(message)
        self.path = os.fspath(path) if path is not None else None
        self.line = line
        self.col = col
        self.hint = hint
        self.source = source
        self.code = code
        self._normalize_location_prefix()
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
            "severity": "error",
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

        label = paint("1;31", "error")
        if self.code:
            label += paint("1;31", f"[{self.code}]")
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
