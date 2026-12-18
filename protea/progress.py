"""Cooperative progress reporting for long compiler phases.

The compiler reports what it is doing through this module. A reporting
callback is optional: direct ``proteac.py`` invocations leave it unset and
pay only a single function call per phase.
"""

from __future__ import annotations

from collections.abc import Callable

Reporter = Callable[[str, str], None]

_reporter: Reporter | None = None


def set_reporter(reporter: Reporter | None) -> None:
    """Install (or clear) the callback that receives ``(stage, detail)``."""
    global _reporter
    _reporter = reporter


def report(stage: str, detail: str = "") -> None:
    """Tell the active reporter about the current compiler stage."""
    reporter = _reporter
    if reporter is not None:
        reporter(stage, detail)
