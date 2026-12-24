from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .accel import match_path_alias as _native_match_path_alias
from .accel import path_alias_entry as _native_path_alias_entry
from .errors import ProteaError


@dataclass(frozen=True)
class PathAlias:
    """One ``paths`` entry: a pattern and its ordered fallback targets."""

    pattern: str
    targets: tuple[str, ...]
    prefix: str
    suffix: str

    def capture(self, specifier: str) -> str | None:
        if "*" not in self.pattern:
            return "" if specifier == self.pattern else None
        if not specifier.startswith(self.prefix) or not specifier.endswith(self.suffix):
            return None
        end = len(specifier) - len(self.suffix) if self.suffix else len(specifier)
        if end < len(self.prefix):
            return None
        return specifier[len(self.prefix) : end]


def parse_path_aliases(
    value: Any,
    *,
    source: str = "paths",
) -> tuple[PathAlias, ...]:
    """Validate a TOML ``paths`` table and preserve target fallback order.

    The validation rules live in the Rust accelerator (``path_alias_entry``);
    ``_parse_path_aliases_python`` is the reference fallback.
    """

    if value is None:
        return ()
    if not isinstance(value, Mapping):
        raise ProteaError(f"{source} must be a TOML table")
    aliases: list[PathAlias] = []
    for pattern, raw_targets in value.items():
        if not isinstance(pattern, str) or not pattern:
            raise ProteaError(f"{source} contains an invalid path pattern")
        if pattern.count("*") > 1:
            raise ProteaError(f"{source}: path alias {pattern!r} contains more than one '*'")
        try:
            native = _native_path_alias_entry(pattern, raw_targets, source)
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            name, targets, prefix, suffix = native
            aliases.append(PathAlias(pattern=name, targets=tuple(targets), prefix=prefix, suffix=suffix))
            continue
        aliases.append(_python_path_alias(pattern, raw_targets, source=source))
    return tuple(aliases)


def match_path_alias(specifier: str, aliases: Sequence[PathAlias]) -> tuple[PathAlias, str] | None:
    """Return the most specific matching alias and its wildcard capture.

    Exact keys win. Wildcard keys are selected by the longest prefix before
    ``*``, then the longest suffix. The choice is made in the Rust accelerator
    when it is available.
    """

    native = _native_match_path_alias(specifier, [alias.pattern for alias in aliases])
    if native is not None:
        if not native:
            return None
        index, capture = native[0]
        return aliases[index], capture
    exact: tuple[PathAlias, str] | None = None
    wildcard: tuple[int, int, int, PathAlias, str] | None = None
    for index, alias in enumerate(aliases):
        capture = alias.capture(specifier)
        if capture is None:
            continue
        if "*" not in alias.pattern:
            if exact is None:
                exact = (alias, capture)
            continue
        candidate = (len(alias.prefix), len(alias.suffix), -index, alias, capture)
        if wildcard is None or candidate[:3] > wildcard[:3]:
            wildcard = candidate
    if exact is not None:
        return exact
    if wildcard is not None:
        return wildcard[3], wildcard[4]
    return None


def alias_target_paths(
    alias: PathAlias,
    capture: str,
    project_root: Path,
) -> list[Path]:
    """Expand an alias's targets against the project root, in order."""

    candidates: list[Path] = []
    for target in alias.targets:
        expanded = target.replace("*", capture, 1)
        path = Path(expanded)
        candidates.append(path if path.is_absolute() else project_root / path)
    return candidates


def _python_path_alias(pattern: str, raw_targets: Any, *, source: str) -> PathAlias:
    """Pure-Python validation of one ``paths`` entry."""
    if isinstance(raw_targets, str):
        raw_values: Sequence[Any] = (raw_targets,)
    elif isinstance(raw_targets, (list, tuple)) and raw_targets:
        raw_values = raw_targets
    else:
        raise ProteaError(
            f"{source}: path alias {pattern!r} must map to a non-empty string or an array of non-empty strings"
        )
    targets: list[str] = []
    for target in raw_values:
        if not isinstance(target, str) or not target:
            raise ProteaError(
                f"{source}: path alias {pattern!r} contains an invalid target; expected non-empty strings"
            )
        if target.count("*") > 1:
            raise ProteaError(f"{source}: path alias {pattern!r} target {target!r} contains more than one '*'")
        if "*" in pattern and "*" not in target:
            raise ProteaError(f"{source}: path alias {pattern!r} target {target!r} must contain one '*'")
        if "*" not in pattern and "*" in target:
            raise ProteaError(
                f"{source}: path alias {pattern!r} cannot target {target!r} because the pattern has no '*'"
            )
        if target not in targets:
            targets.append(target)
    if "*" in pattern:
        prefix, suffix = pattern.split("*", 1)
    else:
        prefix = suffix = ""
    return PathAlias(pattern=pattern, targets=tuple(targets), prefix=prefix, suffix=suffix)


__all__ = [
    "PathAlias",
    "alias_target_paths",
    "match_path_alias",
    "parse_path_aliases",
]
