"""Per-file / per-group hunk application.

Applies one file's ordered blocks against its in-memory text (the sequential
search/replace, anchored LINES/SYMBOL resolution, numeric-search re-anchoring,
and already-applied detection), plus the duplicate-tail and content-hash
helpers. The filesystem write/backup/rollback stays in ``commit_batch``.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..chunker import locate_symbol_span
from ._common import (
    Edit,
    Result,
    _NUMERIC_SEARCH_RE,
    _clamp_line_range,
    _content_lines,
    _indent_of_line,
    _is_anchored,
    _leading_decorators,
    _line_span,
    normalise_symbol_indent,
)
from .resolve_anchor import locate, _closest_hint
from .validate_targets import (
    _wipe_refusal,
    fragment_refusal,
    symbol_shrink_refusal,
    unexpected_shrink_refusal,
)


def _replace_already_present(text: str, repl: str, start: int = -1,
                             allow_single: bool = False) -> bool:
    """True when `repl`'s lines already occur in `text` as one contiguous
    run -- at offset `start` when given (the span the block matched),
    anywhere otherwise.

    The comparison preserves blank lines and whitespace structure (only
    trailing horizontal spaces are ignored, never blank lines), so a block
    whose REPLACE removes a blank line can never read as "already applied"
    while the blank line is still present (BUG-006). The REPLACE body's own
    leading/trailing blank lines are trimmed first: they are an artifact of
    the edit-block framing, not content the block inserts.

    Replaces shorter than two lines never count by default: a single common
    line is too ambiguous to skip a real edit over. `allow_single` relaxes
    that only after an earlier block in the same file was already found on
    disk (gather-write drift), and then only when the line occurs exactly
    once. Catches two field failures: a block re-emitted after a gather
    write already landed it (the SEARCH no longer matches but the REPLACE
    content is on disk), and repair rounds that appended the same test pair
    again and again (the SEARCH still matches and the REPLACE sits verbatim
    at the span, so applying would duplicate it)."""
    want = _content_lines(repl)
    while want and not want[0].strip():
        want = want[1:]
    while want and not want[-1].strip():
        want = want[:-1]
    if len(want) < 2 and not allow_single:
        return False
    if not want:
        return False
    if start >= 0:
        hay = _content_lines(text)
        # Map the character offset `start` to a line index: the block's span
        # starts on the line whose text begins at (or just after) `start`.
        line_index = text.count("\n", 0, start)
        return hay[line_index:line_index + len(want)] == want
    hay = _content_lines(text)
    for i in range(len(hay) - len(want) + 1):
        if hay[i:i + len(want)] == want:
            if len(want) == 1 and hay.count(want[0]) != 1:
                return False
            return True
    return False


def _is_redundant_duplicate_replace(search: str, repl: str) -> bool:
    """True when `repl` only repeats lines already present in `search`.

    A small model that already appended a line during the gather phase can
    re-emit an edit block whose SEARCH quotes the new file tail and whose
    REPLACE copies that tail again (SEARCH = A + B, REPLACE = A + B + B).
    Applying that block duplicates the appended content. Treat it as a no-op
    duplicate rather than inserting the same lines a second time.
    """
    s_lines = _content_lines(search)
    r_lines = _content_lines(repl)
    while r_lines and not r_lines[-1].strip():
        r_lines = r_lines[:-1]
    if not s_lines or len(r_lines) <= len(s_lines):
        return False
    if r_lines[:len(s_lines)] != s_lines:
        return False
    extra = r_lines[len(s_lines):]
    return bool(extra) and all(line in s_lines for line in extra)


def _is_duplicate_tail_append(text: str, matched: str, repl: str) -> bool:
    """True when `repl` is `matched` plus trailing lines that already sit at
    the END of `text`.

    A gather-phase append can land a new line at the tail before the answer
    phase re-emits an append-style block anchored on earlier lines (SEARCH =
    old head, REPLACE = old head + the line gather already appended). The
    SEARCH still matches, and the already-appended line is not inside the
    matched span, so the span-local guards above miss it. Treat it as already
    applied instead of inserting the same tail content a second time.
    """
    s_lines = _content_lines(matched)
    r_lines = _content_lines(repl)
    while r_lines and not r_lines[-1].strip():
        r_lines = r_lines[:-1]
    while s_lines and not s_lines[-1].strip():
        s_lines = s_lines[:-1]
    if not s_lines or len(r_lines) <= len(s_lines):
        return False
    if r_lines[:len(s_lines)] != s_lines:
        return False
    extra = r_lines[len(s_lines):]
    while extra and not extra[-1].strip():
        extra = extra[:-1]
    if not extra or not any(line.strip() for line in extra):
        return False
    hay = _content_lines(text)
    return len(hay) >= len(extra) and hay[-len(extra):] == extra


def duplicate_tail_refusal(rel: str, text: str, content: str) -> str | None:
    """Whether `content` already sits verbatim at the END of `text` -- a
    gather-phase `write`/`append` already landed it this task, so applying it
    again would duplicate the tail (WP-8103). Returns a refusal message, or
    None when the content is not a duplicate tail.

    Leading/trailing blank lines are trimmed from `content` first (an artifact
    of the edit-block framing, not the text it inserts), and the comparison
    preserves blank lines and only ignores trailing horizontal whitespace, so
    a tail that differs by a blank line is never mistaken for a duplicate."""
    want = _content_lines(content)
    while want and not want[0].strip():
        want = want[1:]
    while want and not want[-1].strip():
        want = want[:-1]
    if not want:
        return None
    hay = _content_lines(text)
    if len(hay) >= len(want) and hay[-len(want):] == want:
        return (f"ERROR: refusing to append {rel}: this content already sits "
                "at the end of the file (a gather-phase write/append landed "
                "it this task); applying it again would duplicate the tail.")
    return None


@dataclass
class GroupOutcome:
    """The product of applying one file's blocks in memory.

    Exactly one of ``result`` (a terminal outcome the caller appends and
    stops on) or ``final`` (the final text to hand to ``_finish``) is set.
    """

    result: Result | None = None
    final: str | None = None
    note: str = ""
    fuzzy: bool = False
    whole_file: bool = False


def apply_group(rel: str, path, group: list[Edit], original: str, style,
                cfg, task_text: str) -> GroupOutcome:
    """Apply one existing file's blocks, in reply order, against `original`.

    Returns a terminal ``GroupOutcome(result=...)`` on a refusal, or a success
    outcome carrying the final text, note, and whole-file/fuzzy flags for the
    caller to validate-and-write via ``_finish``.
    """
    text = original
    fuzzy_blocks: list[int] = []
    already: list[int] = []       # blocks whose REPLACE is already on disk
    reanchored: list[tuple[int, int]] = []  # numeric SEARCH -> LINES n-n
    whole_file = False            # a block replaced the entire file
    # Anchored blocks resolve to (a, b) here for failure messages, and
    # are rewritten to exact-text needles taken from the ORIGINAL file,
    # so an earlier block in the same group cannot shift their lines and
    # an externally drifted file still matches via locate()/fuzzy.
    anchored: dict[int, tuple[int, int]] = {}
    for k, e in enumerate(group, 1):
        if _is_anchored(e):
            converted = False
            if not e.lines and (e.symbol or e.insert_after):
                # Zero-anchor splice (or a SYMBOL header no index
                # resolved): locate the definition's exact span from the
                # AST/tree-sitter on the evolving in-memory `text` so
                # sequential SYMBOL/AFTER_SYMBOL edits compose cleanly.
                sym = e.symbol or e.insert_after
                span = locate_symbol_span(path, sym, text=text)
                if span is None:
                    return GroupOutcome(result=Result(
                        False, rel,
                        f"block {k}: SYMBOL anchor '{sym}' could not be "
                        "located in this file (missing, ambiguous, or the "
                        "file does not parse); check the spelling against "
                        "an `outline`, or `read` the symbol and emit the "
                        "block with LINES <start>-<end> instead"))
                s0, e0, base_ind = span
                body = normalise_symbol_indent(e.replace, base_ind)
                lspan = _line_span(text, s0, e0)
                if lspan is None:
                    return GroupOutcome(result=Result(
                        False, rel,
                        f"block {k}: symbol '{sym}' resolved to lines "
                        f"{s0}-{e0}, which are out of bounds in this "
                        "file; `read` it again"))
                needle = text[lspan[0]:lspan[1]]
                if not needle.strip():
                    return GroupOutcome(result=Result(
                        False, rel,
                        f"block {k}: symbol '{sym}' spans only blank "
                        "lines; nothing to anchor an edit against"))
                if e.insert_after:
                    repl = needle
                    if body.strip():
                        if not repl.endswith("\n"):
                            repl += "\n"
                        repl += body + "\n"
                    anchored[k] = (s0, e0)
                    e = Edit(e.file, needle, repl)
                    converted = True
                else:
                    repl = body
                    decs = _leading_decorators(text, s0, e0)
                    if decs and repl.strip() \
                            and not repl.lstrip().startswith("@"):
                        repl = "\n".join(decs) + "\n" + repl
                    if repl and needle.endswith("\n") and not repl.endswith("\n"):
                        repl += "\n"
                    total_lines = len(text.splitlines())
                    if s0 <= 1 and e0 >= total_lines:
                        whole_file = True
                        whole = repl if not repl or repl.endswith("\n") \
                            else repl + "\n"
                        refusal = fragment_refusal(rel, text, whole, task=task_text)
                        if refusal:
                            return GroupOutcome(result=Result(
                                False, rel, f"block {k}: {refusal}"))
                    anchored[k] = (s0, e0)
                    e = Edit(e.file, needle, repl)
                    converted = True
            if not converted:
                if not e.lines:
                    return GroupOutcome(result=Result(
                        False, rel,
                        f"block {k}: SYMBOL anchor '{e.symbol}' could not "
                        "be resolved to a definition in this file; `read` "
                        "the symbol and emit the block with "
                        "LINES <start>-<end> instead"))
                a, b = e.lines
                total = len(original.splitlines())
                if e.to_eof:
                    # `LINES <start>-EOF` / `-END`: the model means through the
                    # last line. The parser kept (start, start) because it has
                    # no file text; extend to the real end here (F-02).
                    b = max(total, a)
                # WP-8103: clamp a stale/off-by-one range before
                # refusing it. `LINES 1-(N+1)` on an N-line file (the
                # model counted the trailing newline) is clamped to
                # 1-N rather than failing the whole block.
                clamped = _clamp_line_range(a, b, total)
                if clamped is None:
                    return GroupOutcome(result=Result(
                        False, rel,
                        f"block {k}: line range {a}-{b} is out of bounds "
                        f"-- this file has {total} "
                        "line(s); `read` it again and emit current line "
                        "numbers"))
                a, b = clamped
                lspan = _line_span(original, a, b)
                if lspan is None:
                    return GroupOutcome(result=Result(
                        False, rel,
                        f"block {k}: line range {a}-{b} is out of bounds "
                        f"-- this file has {len(original.splitlines())} "
                        "line(s); `read` it again and emit current line "
                        "numbers"))
                anchored[k] = (a, b)
                needle = original[lspan[0]:lspan[1]]
                if not needle.strip():
                    # A blank-lines-only needle would fall into the
                    # empty-SEARCH whole-text branch below; refuse instead.
                    return GroupOutcome(result=Result(
                        False, rel,
                        f"block {k}: line range {a}-{b} is only blank "
                        "lines -- widen the anchored range to include "
                        "real code so it can be located"))
                # BUG-315: a LINES block that also quotes a SEARCH body
                # carries the model's real anchor text. When the line
                # numbers have drifted (an earlier hunk grew the file),
                # the range-extracted needle points at the wrong lines
                # and an append lands mid-file, unbalancing braces --
                # the run rejects a reply the quoted text alone applies
                # cleanly. Prefer the quoted SEARCH when it locates
                # uniquely (exactly or whitespace-tolerantly) and
                # relocate the anchor to it; the line range stays the
                # fallback when the SEARCH is empty or unfindable.
                if e.search.strip() and e.search != needle:
                    s_span = locate(original, e.search, cfg,
                                    replacement=e.replace)
                    if s_span is not None and not s_span.fuzzy:
                        needle = original[s_span.start:s_span.stop]
                        a = original[:s_span.start].count("\n") + 1
                        b = a + len(needle.splitlines()) - 1
                        anchored[k] = (a, b)
                repl = e.replace
                if e.symbol:
                    # A SYMBOL-anchored body written at the wrong base
                    # indent (the habitual column-0 `def` for a class
                    # method) is re-aligned to the definition's real
                    # indent; the range's first line is the target level.
                    # Idempotent for a body already written at the right
                    # depth.
                    repl = normalise_symbol_indent(repl, _indent_of_line(
                        original, a))
                    # Decorators are part of the definition's identity:
                    # carry them over when the new body does not re-echo
                    # them, so forgetting `@staticmethod` cannot silently
                    # change behaviour. An empty REPLACE deletes the whole
                    # definition, decorators included.
                    decs = _leading_decorators(original, a, b)
                    if decs and repl.strip() \
                            and not repl.lstrip().startswith("@"):
                        repl = "\n".join(decs) + "\n" + repl
                if repl and needle.endswith("\n") and not repl.endswith("\n"):
                    repl += "\n"
                # A LINES range that covers the whole file is a whole-file
                # replacement, even though its SEARCH text is non-empty.
                # The fragment guard must cover this shape too: the model
                # can otherwise dodge it by sending `LINES 1-N` with an
                # empty replacement instead of an empty SEARCH (test_1a
                # O7: a 214-line src/main.js was reduced to 52 lines this
                # way after the `write` action had already refused the
                # same fragment).
                total_lines = len(original.splitlines())
                if a <= 1 and b >= total_lines:
                    whole_file = True
                    whole = repl if not repl or repl.endswith("\n") \
                        else repl + "\n"
                    refusal = fragment_refusal(rel, text, whole, task=task_text)
                    if refusal:
                        return GroupOutcome(result=Result(
                            False, rel, f"block {k}: {refusal}"))
                e = Edit(e.file, needle, repl)
        if not e.search.strip():
            # An empty SEARCH mixed in with real edits replaces the WHOLE
            # text that later blocks anchor against. That replacement is
            # model-composed whole-file content, so it gets the same
            # fragment guard the `write` action applies.
            whole_file = True
            whole = e.replace if not e.replace or e.replace.endswith("\n") \
                else e.replace + "\n"
            refusal = fragment_refusal(rel, text, whole, task=task_text)
            if refusal:
                return GroupOutcome(result=Result(
                    False, rel, f"block {k}: {refusal}"))
            text = whole
            continue
        span = locate(text, e.search, cfg, replacement=e.replace)
        if span is None:
            n = text.count(e.search)
            if n == 0 and _replace_already_present(
                    text, e.replace, allow_single=bool(already)) \
                    and not e.exact:
                # The block was already applied -- typically a gather
                # write landed it before the answer phase, so the SEARCH
                # no longer matches but the REPLACE content is on disk.
                # Score it clean instead of failing the whole file.
                already.append(k)
                continue
            if n == 0 and k not in anchored:
                # Numeric-SEARCH auto-reanchor: a SEARCH body that is
                # just a line number ("4") is the tiny-profile slip of
                # quoting the read's line-number prefix instead of the
                # line's text. Interpret it as LINES n-n and apply the
                # replacement to that exact line -- deterministic, and
                # one whole retry round saved. A number that DOES occur
                # literally in the file keeps the normal match semantics.
                num = _NUMERIC_SEARCH_RE.fullmatch(e.search.strip())
                if num:
                    lineno = int(num.group(0))
                    total = len(text.splitlines())
                    lspan = _line_span(text, lineno, lineno)
                    if lspan is not None:
                        seg = text[lspan[0]:lspan[1]]
                        repl = e.replace
                        if repl and seg.endswith("\n") \
                                and not repl.endswith("\n"):
                            repl += "\n"
                        text = (text[:lspan[0]] + repl
                                + text[lspan[1]:])
                        reanchored.append((k, lineno))
                        continue
                    return GroupOutcome(result=Result(
                        False, rel,
                        f"block {k}: the SEARCH body is just the "
                        f"number {lineno}, read as a line number, but "
                        f"this file has {total} line(s). `read` it "
                        "again and anchor the block with "
                        f"`--- FILE: {rel} LINES <start>-<end>` using "
                        "the real line numbers, or quote the line's "
                        "exact text in SEARCH."))
            if k in anchored:
                a, b = anchored[k]
                why = (f"anchored range LINES {a}-{b} cannot be applied: "
                       + ("an earlier block in this reply already changed "
                          "those lines" if n == 0 else
                          f"its text appears {n} times in the file -- "
                          "widen the range until it is unique, or emit a "
                          "SEARCH block with more context"))
            else:
                why = ("search block not found -- it must match the file "
                       "exactly. If this block was meant to replace the "
                       "WHOLE file, do not quote the old text at all: emit "
                       "one block for the file with an EMPTY SEARCH section "
                       "(nothing between <<<<<<< SEARCH and =======)"
                       if n == 0 else
                       f"search block appears {n} times -- include more "
                       "surrounding lines")
                if n == 0:
                    # Show where the text most nearly matches, with real
                    # line numbers, so the re-anchor is copyable.
                    why += _closest_hint(text, e.search, cfg)
            return GroupOutcome(result=Result(
                False, rel, f"block {k}: {why}"))
        if not e.exact and (
                _is_redundant_duplicate_replace(
                    text[span.start:span.stop], e.replace)
                or _is_duplicate_tail_append(
                    text, text[span.start:span.stop], e.replace)):
            # The block only repeats content already present in its own
            # matched span, or appends tail content that is already at the
            # end of the file (e.g. a gather append landed the line and the
            # answer phase echoes it one more time). Skip the duplicate
            # instead of appending the same content twice.
            already.append(k)
            continue
        if _replace_already_present(text, e.replace, span.start) \
                and not e.exact:
            # The replacement already sits verbatim at the matched span:
            # a repair round re-emitted an append-style block whose
            # content landed in an earlier round. Applying again would
            # duplicate it (the triple-appended test pair), so score the
            # block as already applied.
            already.append(k)
            continue
        if span.start == 0 and span.stop == len(text):
            # A SEARCH quoting the ENTIRE file is a whole-file rewrite
            # just like an empty SEARCH: mark it so the lost-export and
            # context-pressure gates see this shape too.
            whole_file = True
        # CLI-15: a symbol/LINES-anchored hunk that replaces a large block
        # (a function, a method) with a much smaller body is a silent
        # deletion -- the whole-file shrink guard cannot see it because the
        # file only shrank by one definition. Compare the replaced span to
        # its replacement and refuse a >60% drop with no rewrite/delete
        # intent in the task. A whole-file replacement (empty-SEARCH or a
        # LINES range covering every line) is already judged by
        # `fragment_refusal` above and must not be re-refused here.
        if k in anchored and not whole_file:
            refusal = symbol_shrink_refusal(
                rel, text[span.start:span.stop], span.replacement, task_text)
            if refusal:
                return GroupOutcome(result=Result(
                    False, rel, f"block {k}: {refusal}"))
        text = text[:span.start] + span.replacement + text[span.stop:]
        if span.fuzzy:
            fuzzy_blocks.append(k)

    if original.strip() and not text.strip() \
            and not any(getattr(e, "exact", False) for e in group):
        # The blocks deleted every line (a SEARCH quoting the whole
        # file with an empty REPLACE): the same wipe the empty-SEARCH
        # guard refuses, reached through the anchored path. An exact
        # engine-computed codemod (remove the last import, say) may
        # deliberately produce an empty module.
        return GroupOutcome(result=Result(False, rel, _wipe_refusal(rel)))

    if text == original and already:
        # Every block was already applied: nothing to write. Rewriting
        # the identical bytes would still count the file as changed
        # (backup, reindex, post-edit hooks) for nothing.
        return GroupOutcome(result=Result(
            True, rel,
            "no change: block(s) "
            + ", ".join(str(b) for b in already)
            + " already applied -- their REPLACE content is present in "
              "the file"))

    # WP-8103 shrink guard: a non-anchored SEARCH edit that drops more
    # than a safe fraction of the file is a whole-file rewrite in
    # disguise (its SEARCH matched most of the file). Whole-file
    # rewrites and LINES/SYMBOL anchors are guarded elsewhere, and an
    # engine-computed `exact` edit is deliberate.
    if (not whole_file and not anchored and original.strip()
            and text.strip()
            and not any(getattr(e, "exact", False) for e in group)):
        shrink = unexpected_shrink_refusal(rel, original, text)
        if shrink:
            return GroupOutcome(result=Result(False, rel, shrink))

    note = f"applied {len(group)} block(s)"
    if already:
        note += (" [block(s) " + ", ".join(str(b) for b in already)
                 + " already applied -- content present, left as-is]")
    if reanchored:
        note += (" [numeric SEARCH auto-reanchored to LINES "
                 + ", ".join(f"{ln}-{ln} on block {b}"
                             for b, ln in reanchored)
                 + "; the number was read as a line number, not text]")
    if fuzzy_blocks:
        note += (" [matched approximately on block"
                 + ("s " if len(fuzzy_blocks) > 1 else " ")
                 + ", ".join(str(b) for b in fuzzy_blocks)
                 + "; review the diff carefully]")
    return GroupOutcome(final=text, note=note, fuzzy=bool(fuzzy_blocks),
                        whole_file=whole_file)
