"""Dependency-free word/character counting tool starter for Pedacito."""

from __future__ import annotations


def word_count(text: str) -> dict[str, int]:
    """Count words, characters and non-empty lines in ``text``."""
    value = str(text or "")
    return {
        "words": len(value.split()),
        "characters": len(value),
        "lines": len([line for line in value.splitlines() if line.strip()]),
    }


def register(ctx) -> None:
    """Register the pure-Python tool through the scoped extension context."""
    ctx.register_tool(
        "word_count",
        word_count,
        description="Count words, characters and lines in text.",
    )
