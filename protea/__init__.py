"""Protea compiler package."""

from pathlib import Path


def _read_version() -> str:
    """Return the version recorded in the repository's VERSION file."""
    try:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0+unknown"


__version__ = _read_version()
