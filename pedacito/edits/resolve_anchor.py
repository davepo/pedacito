"""Anchor resolution: locating search blocks and anchors in a file's text.

Contains the matching engine shared by every apply path: exact, whitespace-
tolerant and dedent-normalized unique matching, the optional similarity
(fuzzy) match, and the ``closest window`` reporting used in failure messages.
"""

from __future__ import annotations

import difflib

from ._common import (
    Span,
    _CLOSEST_FLOOR,
    _CLOSEST_MAX_LINES,
    _common_indent,
    _dedent_lines,
    _rstripped_lines,
    _shift_indent,
)


def locate(haystack: str, needle: str, cfg=None,
           replacement: str | None = None) -> Span | None:
    """Locate one search block in a file's text and return a Span, or None if
    it cannot be applied.

    `replacement` is the text to splice in (the block's REPLACE body); it
    defaults to the needle, a no-op, for callers that only want the span.

    Tries, in order: an exact unique match; a whitespace-tolerant unique match
    (trailing whitespace ignored); a deterministic dedent-normalized unique
    match (stripping common leading indent and re-indenting `replacement` to
    the matched window's base indentation); and, when `cfg.fuzzy_match`
    allows, a similarity match against every same-length window, accepted only
    if the best window clears `cfg.fuzzy_min_ratio` and clearly beats the
    runner-up. An ambiguous match is always a failure: editing the wrong
    occurrence silently is worse than asking the model for more context.
    """
    repl = needle if replacement is None else replacement
    hit = _locate_with_indent(haystack, needle)
    if hit is not None:
        start, stop, win_base, need_base = hit
        if win_base != need_base and repl.strip():
            win_w = len(win_base.expandtabs(4))
            need_w = len(need_base.expandtabs(4))
            delta = win_w - need_w
            rep_w = len(_common_indent(repl.split("\n")).expandtabs(4))
            if delta < 0 and rep_w < -delta:
                delta = win_w - rep_w
            repl = _shift_indent(repl, delta, win_base)
        return Span(start, stop, repl)
    if haystack.count(needle) > 1:
        return None
    if not (cfg is not None and getattr(cfg, "fuzzy_match", False)):
        return None
    min_ratio = float(getattr(cfg, "fuzzy_min_ratio", 0.85))
    max_len = int(getattr(cfg, "max_read_lines", 200)) * 200
    return _locate_fuzzy(haystack, needle, min_ratio, max_len, repl)


def _locate_fuzzy(haystack: str, needle: str, min_ratio: float,
                  max_needle: int, replacement: str) -> Span | None:
    """Best-effort anchor for a search block that does not match exactly.

    Compares the needle against every window of the haystack with the same
    number of lines (difflib.SequenceMatcher). Accepted only if the best
    window clears `min_ratio` and beats the second best by a clear margin.
    Refuses very large needles: the scan is O(lines x length)."""
    if not needle.strip() or "\x00" in haystack or len(needle) > max_needle:
        return None
    hlines = haystack.split("\n")
    nlines = needle.split("\n")
    if len(nlines) > len(hlines):
        return None
    k = len(nlines)
    sm = difflib.SequenceMatcher(None)
    sm.set_seq2(nlines)              # the fixed side is cached by difflib
    best_ratio, second_ratio, best_i = 0.0, 0.0, -1
    for i in range(len(hlines) - k + 1):
        window = hlines[i:i + k]
        if window == nlines:
            continue                     # an exact match would have been found
        sm.set_seq1(window)
        if sm.real_quick_ratio() <= second_ratio or sm.quick_ratio() <= second_ratio:
            continue                     # cannot change best or second best
        r = sm.ratio()
        if r > best_ratio:
            second_ratio = best_ratio
            best_ratio, best_i = r, i
        elif r > second_ratio:
            second_ratio = r
    if best_i < 0 or best_ratio < min_ratio:
        return None
    if second_ratio >= best_ratio - 0.03:
        return None                      # two plausible anchors: too risky
    start = sum(len(x) + 1 for x in hlines[:best_i])
    seg = hlines[best_i:best_i + k]
    stop = start + sum(len(x) for x in seg) + (len(seg) - 1)
    return Span(start, stop, replacement, fuzzy=True)


def _locate_with_indent(haystack: str, needle: str
                        ) -> tuple[int, int, str, str] | None:
    """Find the unique span of `needle` in `haystack` as
    `(start, end, win_base_indent, needle_base_indent)`:
    1. exact unique match;
    2. trailing-whitespace-tolerant unique match;
    3. dedent-normalized unique match (stripping common leading indent).
    Ambiguous matches fail at every tier."""
    if not needle.strip():
        return None
    n = haystack.count(needle)
    if n == 1:
        i = haystack.index(needle)
        return i, i + len(needle), "", ""
    if n > 1:
        return None

    hay, need = _rstripped_lines(haystack), _rstripped_lines(needle)
    if not need:
        return None

    def _window_char_span(s: int) -> tuple[int, int]:
        lines = haystack.splitlines(keepends=True)
        seg = lines[s : s + len(need)]
        start = sum(len(x) for x in lines[:s])
        # Exclude the final line terminator: exact-match needles carry none.
        tail = len(seg[-1]) - len(seg[-1].rstrip("\r\n"))
        end = start + sum(len(x) for x in seg) - tail
        return start, end

    starts = [i for i in range(len(hay) - len(need) + 1)
              if hay[i : i + len(need)] == need]
    if len(starts) == 1:
        start, end = _window_char_span(starts[0])
        return start, end, "", ""
    if len(starts) > 1:
        return None

    # Tier 3: deterministic dedent-normalized unique match.
    need_ded = _dedent_lines(need)
    if not any(need_ded):
        return None
    first_stripped = need[0].lstrip()
    ded_starts: list[int] = []
    k = len(need)
    for i in range(len(hay) - k + 1):
        if hay[i].lstrip() != first_stripped:
            continue
        if _dedent_lines(hay[i : i + k]) == need_ded:
            ded_starts.append(i)
            if len(ded_starts) > 1:
                return None
    if len(ded_starts) != 1:
        return None
    s = ded_starts[0]
    start, end = _window_char_span(s)
    return start, end, _common_indent(hay[s : s + k]), _common_indent(need)


def _closest_window(haystack: str, needle: str,
                    max_needle: int) -> tuple[int, int, float] | None:
    """The window of `haystack` most similar to `needle`, as (first_line,
    last_line, ratio) with 1-based inclusive lines, or None when nothing
    reaches _CLOSEST_FLOOR. Same scan as _locate_fuzzy, without the
    ambiguity/quality gates: used only in failure messages."""
    if not needle.strip() or "\x00" in haystack or len(needle) > max_needle:
        return None
    hlines = haystack.split("\n")
    nlines = needle.split("\n")
    if len(nlines) > len(hlines):
        return None
    k = len(nlines)
    sm = difflib.SequenceMatcher(None)
    sm.set_seq2(nlines)
    best_ratio, best_i, best_char = 0.0, -1, -1.0
    for i in range(len(hlines) - k + 1):
        window = hlines[i:i + k]
        if window == nlines:
            continue                     # an exact match would have been found
        sm.set_seq1(window)
        # `<`, not `<=`: a window tied on the line-level bound can still win
        # the char-level tie-break below.
        if sm.real_quick_ratio() < best_ratio or sm.quick_ratio() < best_ratio:
            continue
        r = sm.ratio()
        if r > best_ratio:
            best_ratio, best_i, best_char = r, i, -1.0
        elif r == best_ratio and r >= _CLOSEST_FLOOR:
            # Line-level tie: prefer the window closer character-for-character
            # (a one-char change beats a shifted-by-one window).
            c = difflib.SequenceMatcher(None, "\n".join(window), needle).ratio()
            if best_char < 0.0:
                best_char = difflib.SequenceMatcher(
                    None, "\n".join(hlines[best_i:best_i + k]), needle).ratio()
            if c > best_char:
                best_i, best_char = i, c
    if best_i < 0 or best_ratio < _CLOSEST_FLOOR:
        return None
    return best_i + 1, best_i + k, best_ratio


def _closest_hint(text: str, needle: str, cfg=None) -> str:
    """Failure-message suffix showing where the SEARCH text most nearly
    matches, with real line numbers, so the model can re-anchor on facts
    instead of re-guessing."""
    max_needle = int(getattr(cfg, "max_read_lines", 200) or 200) * 200
    win = _closest_window(text, needle, max_needle)
    if win is None:
        return ""
    a, b, ratio = win
    seg = text.split("\n")[a - 1:b]
    shown = seg[:_CLOSEST_MAX_LINES]
    more = (f"\n  (... {len(seg) - len(shown)} more line(s) in the range)"
            if len(seg) > len(shown) else "")
    body = "\n".join(f"  {a + i} | {ln}" for i, ln in enumerate(shown))
    return (f" The closest text in the file right now is at lines {a}-{b} "
            f"({ratio:.0%} similar):\n{body}{more}\n"
            "Copy it exactly into SEARCH, or anchor the block with "
            f"`--- FILE: <path> LINES {a}-{b}` and put the full replacement "
            "text in REPLACE (SEARCH empty).")
