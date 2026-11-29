"""Command line interface with lazy command implementation imports.

Usage
-----
    pedacito index src/
    pedacito ask src/ -t "add retries"

Run as `pedacito <command>` or `python -m pedacito <command>`.
"""

from __future__ import annotations

from .parser import build_parser
from .dispatch import main


def __getattr__(name: str):
    from importlib import import_module
    _compat = import_module("pedacito.cli._compat")
    return _compat.resolve(name)


def __dir__():
    from importlib import import_module
    _compat = import_module("pedacito.cli._compat")
    return sorted(set(globals()) | _compat.names())


__all__ = ["main", "build_parser", "_red_verdict_note"]
