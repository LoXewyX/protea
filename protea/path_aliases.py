from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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


def _targets_from_value(value: Any, *, pattern: str, source: str) -> tuple[str, ...]:
    if isinstance(value, str):
        raw_targets: Sequence[Any] = (value,)
    elif isinstance(value, (list, tuple)) and value:
        raw_targets = value
    else:
        raise ProteaError(
            f"{source}: path alias {pattern!r} must map to a non-empty string "
            "or an array of non-empty strings"
        )
    targets: list[str] = []
    for target in raw_targets:
        if not isinstance(target, str) or not target:
            raise ProteaError(
                f"{source}: path alias {pattern!r} contains an invalid target; "
                "expected non-empty strings"
            )
        if target.count("*") > 1:
            raise ProteaError(
                f"{source}: path alias {pattern!r} target {target!r} contains "
                "more than one '*'"
            )
        if "*" in pattern and "*" not in target:
            raise ProteaError(
                f"{source}: path alias {pattern!r} target {target!r} must "
                "contain one '*'"
            )
        if "*" not in pattern and "*" in target:
            raise ProteaError(
                f"{source}: path alias {pattern!r} cannot target {target!r} "
                "because the pattern has no '*'"
            )
        if target not in targets:
            targets.append(target)
    return tuple(targets)


def parse_path_aliases(
    value: Any,
    *,
    source: str = "paths",
) -> tuple[PathAlias, ...]:
    """Validate a TOML ``paths`` table and preserve target fallback order."""

    if value is None:
        return ()
    if not isinstance(value, Mapping):
        raise ProteaError(f"{source} must be a TOML table")
    aliases: list[PathAlias] = []
    for pattern, raw_targets in value.items():
        if not isinstance(pattern, str) or not pattern:
            raise ProteaError(f"{source} contains an invalid path pattern")
        if pattern.count("*") > 1:
            raise ProteaError(
                f"{source}: path alias {pattern!r} contains more than one '*'"
            )
        targets = _targets_from_value(raw_targets, pattern=pattern, source=source)
        if "*" in pattern:
            prefix, suffix = pattern.split("*", 1)
        else:
            prefix = suffix = ""
        aliases.append(
            PathAlias(pattern=pattern, targets=targets, prefix=prefix, suffix=suffix)
        )
    return tuple(aliases)


def match_path_alias(
    specifier: str, aliases: Sequence[PathAlias]
) -> tuple[PathAlias, str] | None:
    """Return the most specific matching alias and its wildcard capture.

    Exact keys win. Wildcard keys are selected by the longest prefix before
    ``*``, then the longest suffix, matching TypeScript's ``paths`` behavior.
    """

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


__all__ = [
    "PathAlias",
    "alias_target_paths",
    "match_path_alias",
    "parse_path_aliases",
]
