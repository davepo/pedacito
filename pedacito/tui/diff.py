"""Unified diff rendering for the transcript pane."""
from __future__ import annotations

import os
from .common import _untrusted_text

def style_unified_diff_line(line: str, *, color: bool = True) -> str:
    """Syntax-highlight one unified diff line using clean ANSI codes.

    + added lines -> green (\\x1b[32m)
    - removed lines -> red (\\x1b[31m)
    @@ ... @@ hunk headers -> cyan (\\x1b[36m)
    --- / +++ / diff --git / index file headers -> bold (\\x1b[1m)
    When `color=False` or `NO_COLOR` is set, returns plain text with zero ANSI bytes.
    """
    raw = _untrusted_text(line)
    if not color or os.environ.get("NO_COLOR"):
        return raw
    stripped = raw.lstrip()
    if (stripped.startswith("diff --git")
            or stripped.startswith("index ")
            or stripped.startswith("--- ")
            or stripped.startswith("+++ ")
            or stripped in ("---", "+++")):
        return f"\x1b[1m{raw}\x1b[0m"
    if stripped.startswith("@@"):
        return f"\x1b[36m{raw}\x1b[0m"
    if stripped.startswith("+"):
        return f"\x1b[32m{raw}\x1b[0m"
    if stripped.startswith("-"):
        return f"\x1b[31m{raw}\x1b[0m"
    return raw

def format_unified_diff(diff_text: str, *, color: bool = True) -> list[str]:
    """Format a multi-line unified diff block into syntax-highlighted lines."""
    lines = _untrusted_text(diff_text).splitlines()
    return [style_unified_diff_line(ln, color=color) for ln in lines]
