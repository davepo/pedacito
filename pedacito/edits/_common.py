"""Shared types, parsing, and pure text helpers for the edit pipeline.

This module is the leaf of the ``pedacito.edits`` package: it imports only the
standard library and ``pedacito.fileio``, so every other stage may import from
it without creating a cycle. It carries the dataclasses (``Edit``, ``Result``,
``Span``, and the structured-edit types), the block parser, and the
line/indent utilities the anchor and apply stages share.
"""

from __future__ import annotations

import difflib
import json
import re
import sys
from dataclasses import dataclass

from .. import fileio

# The `=======` separator must be a whole line, so a `/* ====` banner at the
# start of a SEARCH stays in the body. The REPLACE body may be empty, and the
# look-ahead keeps it from swallowing the next block's header.
BLOCK_RE = re.compile(
    r"---\s*FILE:\s*(?P<file>[^\n]+?)\s*\n"
    r"[^\n]*<{5,}\s*SEARCH[^\n]*\n"
    r"(?P<search>.*?)"
    r"^[ \t]*={5,}[ \t]*$\n"
    r"(?P<replace>(?:(?!-{3}\s*FILE:).)*?)"
    r"^[ \t]*>{5,}\s*REPLACE",
    re.DOTALL | re.MULTILINE,
)

# Optional anchor suffix on the FILE header: "path LINES 40-60" replaces that
# 1-based inclusive line range with the REPLACE body (SEARCH ignored); a bare
# "path LINES 40" is accepted as the single-line range LINES 40-40 (WP-8103);
# "path SYMBOL name" replaces that definition (resolved to lines by the agent);
# "path LINES 40-EOF" (or "-END") replaces from line 40 through the file's
# last line (F-02: models spell the open end this way). The parser has no file
# text to count lines, so that end is flagged on the Edit and resolved by the
# apply stage against the real file.
_ANCHOR_RE = re.compile(
    r"^(?P<path>.*?)[ \t]+(?:LINES[ \t]+(?P<start>\d+)"
    r"(?:[ \t]*-[ \t]*(?P<end>\d+|EOF|END))?"
    r"|SYMBOL[ \t]+(?P<symbol>\S+))[ \t]*$",
    re.IGNORECASE,
)

# A FILE header whose trailing anchor did NOT parse (`path LINES foo-bar`,
# `path LINES 1-`, `path SYMBOL`). Without this the whole header would be
# taken as a literal path and create a stray file whose name contains "LINES"
# (F-02 dogfooding: `src/entities.js LINES 1-EOF` was created as a new file).
# The malformed suffix is stripped so the block still targets the real path,
# and the caller reports the dropped anchor instead of silently keeping it.
_BAD_ANCHOR_RE = re.compile(
    r"^(?P<path>.+?)[ \t]+(?:LINES|SYMBOL)(?:[ \t]+(?P<rest>[^\n]*))?[ \t]*$",
    re.IGNORECASE,
)


def _strip_bad_anchor_suffix(raw: str) -> tuple[str, str]:
    """(path, dropped suffix) for a FILE header ending in a LINES/SYMBOL
    anchor that did not parse; (raw, "") when there is nothing to strip.

    The caller uses the dropped suffix only for its diagnostic: the block
    keeps the stripped path, so a malformed anchor can never become part of
    a literal filename (F-02)."""
    m = _BAD_ANCHOR_RE.match(raw)
    if not m:
        return raw, ""
    path = m.group("path").strip()
    if not path:
        return raw, ""
    return path, raw.strip()[len(path):].strip()

# Whole-file deletion: a FILE header plus `<<<<<<< DELETE` / `>>>>>>> DELETE`
# markers (the body between them, if any, is ignored), or a bare one-line
# `DELETE_FILE: path` directive. Deletion backs the file up before unlinking,
# so the run's undo restores it; an empty REPLACE never deletes a file.
DELETE_BLOCK_RE = re.compile(
    r"---\s*FILE:\s*(?P<file>[^\n]+?)\s*\n"
    r"[^\n]*<{5,}[ \t]*DELETE[^\n]*\n"
    r"(?P<body>.*?)"
    r"^[ \t]*>{5,}[ \t]*DELETE",
    re.DOTALL | re.MULTILINE,
)
DELETE_FILE_RE = re.compile(
    r"(?m)^[ \t]*DELETE_FILE:[ \t]*(?P<file>[^\n]+?)[ \t]*$")
# An opened-but-unclosed DELETE marker (for malformed_blocks reporting).
_DELETE_MARK_RE = re.compile(r"(?m)^[ \t]*<{5,}[ \t]*DELETE\b")
_DELETE_CLOSE_RE = re.compile(r">{5,}[ \t]*DELETE")

# Zero-anchor symbol splice blocks. The header names the file and
# the symbol; the body is the FULL new definition (replace) or the new text
# (insert after); no SEARCH section, no line numbers:
#
#     <<<<<<< SYMBOL src/parser.py :: TableParser.parse_row
#     def parse_row(self, line):
#         ...
#     >>>>>>> END_SYMBOL
#
# `AFTER_SYMBOL` / `INSERT_AFTER_SYMBOL` splice the body after the definition.
SYMBOL_BLOCK_RE = re.compile(
    r"^[ \t]*<{5,}[ \t]*(?P<kind>SYMBOL|AFTER_SYMBOL|INSERT_AFTER_SYMBOL)"
    r"[ \t]+(?P<file>[^\n:]+?)[ \t]*::[ \t]*(?P<symbol>[^\s<>/][^\s<>/]*?)"
    r"[ \t]*\n"
    r"(?P<replace>.*?)"
    r"^[ \t]*>{5,}[ \t]*(?:END_SYMBOL|INSERT_AFTER_SYMBOL|AFTER_SYMBOL"
    r"|SYMBOL)[ \t]*$",
    re.DOTALL | re.MULTILINE,
)
# A block that was started but never closed (for malformed_blocks reporting).
_SYMBOL_MARK_RE = re.compile(
    r"(?m)^[ \t]*<{5,}[ \t]*(?:AFTER_|INSERT_AFTER_)?SYMBOL[ \t]+(?P<file>[^\n]*)$")
# Strips the `<<<<<<< SYMBOL ` lead off a captured mark line, leaving the path.
_SYMBOL_MARK_LEAD_RE = re.compile(r"^\s*<{5,}\s*(?:AFTER_|INSERT_AFTER_)?SYMBOL\s+")


def _unified_diff(before: str, after: str, fromfile: str, tofile: str) -> str:
    """Join a unified diff, terminating any side that has no final newline.

    ``difflib`` yields a file's last line without its terminator when that file
    does not end in a newline, so joining the hunks directly glues a removed
    and an added line onto one row. Emit the standard ``\\ No newline at end of
    file`` marker after such a line instead, keeping every diff row separate.
    """
    out: list[str] = []
    for line in difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=fromfile, tofile=tofile):
        if line.endswith(("\n", "\r")):
            out.append(line)
        else:
            out.append(line + "\n\\ No newline at end of file\n")
    return "".join(out)


def _is_anchored(e: "Edit") -> bool:
    """True for a LINES/SYMBOL-anchored block: a line-range replacement, never
    a creation, a rename half, or a no-op."""
    return bool(e.lines or e.symbol or e.insert_after)

# Conventional folders for dead/archived code: a basename-only move into one
# of these counts as a rename without further proof.
_ARCHIVE_DIRS = frozenset({
    "graveyard", "graveyards", "archive", "archived", "archives",
    "trash", "deleted", "dead", "deadcode", "dead-code", "old",
    "old_code", "deprecated", "bak", "backup", "backups", "attic",
})


@dataclass
class Edit:
    """One parsed search/replace block, not yet applied."""

    file: str
    search: str
    replace: str
    # FILE-header anchors: `LINES a-b` (1-based inclusive) as parsed; a
    # `SYMBOL name` anchor keeps the name here until apply_edits resolves it
    # into `lines` (via the caller's index when given one, otherwise straight
    # from the file's AST with `locate_symbol_span`).
    lines: tuple[int, int] | None = None
    symbol: str = ""
    # Zero-anchor splice fields: `insert_after` names the definition the body
    # is spliced AFTER (from an AFTER_SYMBOL block or an
    # {"edit_action": "insert_after_symbol"} payload); a plain symbol splice
    # lands in `symbol`.
    insert_after: str = ""
    # A whole-file deletion (a `<<<<<<< DELETE` block or `DELETE_FILE: path`
    # line): the file is backed up, then unlinked. Never a rename half.
    delete: bool = False
    # An engine-computed exact whole-file replacement (codemods): SEARCH and
    # REPLACE are the complete preimage/postimage, so the already-applied
    # heuristic must not reinterpret a trailing-line deletion as "the REPLACE
    # content is already present". Model edits leave this False.
    exact: bool = False
    # A whole-file replacement the caller computed and validated itself (the
    # structured-edit materialization). Its empty SEARCH is deliberate, so the
    # empty-SEARCH-on-existing-file guard (BUG-008) lets it through; a model's
    # free-form empty-SEARCH block leaves this False and is refused.
    whole_file: bool = False
    # A `LINES <start>-EOF` / `LINES <start>-END` anchor (F-02). `lines`
    # carries (start, start) as a readable placeholder; the apply stage
    # extends the end to the target file's real last line (the parser has no
    # file text to count). Keeping a real (line, line) pair here means the
    # preflight coverage checks still see a sensible region, not a sentinel.
    to_eof: bool = False
    # A revision-bound exact/symbol span compiled by the WP-9623 staged
    # pipeline: the engine already verified the precise source span and its
    # revision, so the whole-file fragment heuristic must not reinterpret an
    # intentional large symbol deletion as a partial-read rewrite.
    span_verified: bool = False


@dataclass
class Result:
    """The outcome of attempting one file's edits."""

    ok: bool
    file: str
    message: str
    diff: str = ""
    # before/after feed the reviewer; `sha` pins the bytes the preview was
    # built from so a later apply can refuse if the file changed underneath.
    before: str = ""
    after: str = ""
    sha: str = ""
    # At least one block anchored approximately rather than exactly.
    fuzzy: bool = False
    # For a creation detected as a rename: the old paths whose real contents
    # were moved into this file (and removed by apply).
    renames_from: tuple[str, ...] = ()
    # The edit replaced the WHOLE existing file (empty-SEARCH overwrite or a
    # LINES range covering every line). The context-pressure gate reads this
    # to refuse oversized whole-file drafts on small-window profiles.
    whole_file: bool = False
    # The edit DELETED the file (a DELETE block / DELETE_FILE directive): it
    # was backed up, then unlinked. The index forgets it instead of reindexing.
    deleted: bool = False


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------
# A bare ``` line toggles fenced-code state while scanning a reply.
_FENCE_RE = re.compile(r"^\s{0,3}```.*$")
_HEADER_START_RE = re.compile(r"(?<!\n)(---\s*FILE:)")


def _strip_wrapping_fences(text: str) -> str:
    """Blank out only the markdown fences that *wrap* the edit blocks: an
    opening ``` before the first `--- FILE:` header and a closing ``` after the
    last `>>>>>>> REPLACE`. Fences between headers belong to the replacement
    code (e.g. a docstring with a fenced example) and are left alone."""
    lines = text.split("\n")
    first = text.find("--- FILE:")
    if first == -1:
        return text
    open_idx = -1
    fenced = False
    consumed = 0
    for i, ln in enumerate(lines):
        if _FENCE_RE.match(ln):
            open_idx = -1 if fenced else i
            fenced = not fenced
        if consumed <= first < consumed + len(ln) + 1:
            break                        # this line contains the header
        consumed += len(ln) + 1          # +1 for the newline we split on
    close_idx = -1
    tail_marks = [i for i, ln in enumerate(lines)
                  if "REPLACE" in ln or _DELETE_CLOSE_RE.search(ln)]
    if tail_marks:
        tail_from = max(tail_marks)
        for j in range(tail_from + 1, len(lines)):
            if _FENCE_RE.match(lines[j]):
                close_idx = j
                break
    for k in (open_idx, close_idx):
        if k != -1:
            lines[k] = ""
    return "\n".join(lines)


_HEADER_LINE_RE = re.compile(r"(?m)^[ \t]*-{3}\s*FILE:[ \t]*(?P<file>[^\n]*)$")
_SEARCH_MARK_RE = re.compile(r"(?m)^[ \t]*<{5,}\s*SEARCH")
_WRONG_HEADER_RE = re.compile(
    r"(?im)^[ \t]*(?:\*{2})?(?:file|path)\s*[:=]\s*(?P<file>[^\n]+?)(?:\*{2})?\s*$"
    r"|^[ \t]*#{2,4}\s+(?P<file2>[\w./\\-]+\.\w+)\s*$"
    # A dashed header missing the literal `FILE:` keyword (`--- shop/a.py`)
    # is still a named target: report it instead of `(unknown file)`.
    r"|^[ \t]*-{2,}[ \t]+(?!file\b)(?P<file3>[\w./\\-]+\.\w+)[ \t]*$")


def malformed_blocks(text: str, parsed: int) -> list[tuple[str, str]]:
    """[(file, hint)] for blocks the model STARTED but that did not parse:
    `<<<<<<< SEARCH` markers or `--- FILE:` headers with no complete block
    behind them (a missing `=======` or `>>>>>>> REPLACE`, a wrong header
    spelling), or `<<<<<<< SYMBOL file :: name` splice blocks without their
    `>>>>>>> END_SYMBOL` closer. Without this they are silently dropped and
    the model never learns its edit was ignored. `parsed` is the number of
    blocks that did parse, so a clean reply returns []."""
    text = text.replace("\r\n", "\n")
    headers = _HEADER_LINE_RE.findall(text)
    searches = len(_SEARCH_MARK_RE.findall(text))
    symbols = _SYMBOL_MARK_RE.findall(text)
    delete_marks = list(_DELETE_MARK_RE.finditer(text))
    delete_closers = [m.start() for m in _DELETE_CLOSE_RE.finditer(text)]
    # A symbol splice block normally sits under its own `--- FILE:` header, so
    # those headers are not search blocks that lost their markers. A DELETE
    # block owns its header the same way.
    plain_headers = max(len(headers) - len(symbols) - len(delete_marks), 0)
    started = max(plain_headers, searches) + len(symbols) + len(delete_marks)
    if started <= parsed:
        return []
    missing = started - parsed
    out: list[tuple[str, str]] = []
    if searches > plain_headers:
        hint = ("a `<<<<<<< SEARCH` block has no `--- FILE: path` header "
                "above it -- did you mean `--- FILE: relative/path.py`?")
        wrong = _WRONG_HEADER_RE.search(text)
        candidate = ""
        if wrong:
            candidate = (wrong.group("file") or wrong.group("file2")
                         or wrong.group("file3") or "").strip()
        out.append((candidate or "(unknown file)", hint))
        missing -= 1
    for dm in delete_marks:
        if missing <= 0:
            break
        # Only an UNCLOSED mark is a malformed block: pair each opener with
        # the next closer after it, in order.
        closer = next((p for p in delete_closers if p > dm.start()), None)
        if closer is not None:
            delete_closers.remove(closer)
            continue
        # The DELETE marker carries no path; the nearest header above it does.
        head = "(unknown file)"
        for hm in _HEADER_LINE_RE.finditer(text):
            if hm.start() < dm.start():
                head = hm.group("file").strip() or head
            else:
                break
        out.append((head,
                    "its DELETE block is incomplete: after `<<<<<<< DELETE` "
                    "it needs a `>>>>>>> DELETE` line on its own (or use the "
                    "one-line form `DELETE_FILE: path`)"))
        missing -= 1
    for line in symbols:
        if missing <= 0:
            break
        head = _SYMBOL_MARK_LEAD_RE.sub("", line.split("::")[0]).strip()
        out.append((head or "(unknown file)",
                    "its symbol splice block is incomplete: after the "
                    "`<<<<<<< SYMBOL path :: name` header it needs the full "
                    "new definition and a `>>>>>>> END_SYMBOL` line on its "
                    "own"))
        missing -= 1
    for f in headers:
        if missing <= 0:
            break
        out.append((f.strip() or "(unknown file)",
                    "its block is incomplete: it needs `<<<<<<< SEARCH`, "
                    "`=======`, and `>>>>>>> REPLACE` lines, each on its own "
                    "line, in that order"))
        missing -= 1
    return out


def parse_edit_actions(text: str) -> list[tuple[int, "Edit"]]:
    """(position, Edit) for structured `{"edit_action": ...}` JSON payloads
    embedded anywhere in a reply (with or around code fences). Supported
    actions: `replace_symbol` and `insert_after_symbol`; unknown actions are
    ignored so a future payload shape never corrupts an existing reply. A
    malformed or incomplete object is skipped, never guessed at."""
    if "edit_action" not in text:
        return []
    dec = json.JSONDecoder()
    out: list[tuple[int, Edit]] = []
    for m in re.finditer(r'"edit_action"\s*:\s*"(replace_symbol|insert_after_symbol)"',
                         text):
        obj = None
        start = -1
        # Walk every `{` before the key outward until one whole object
        # decodes: the innermost brace opens a string fragment, not the payload.
        probe = text.rfind("{", 0, m.start())
        tries = 0
        while probe >= 0 and tries < 64:
            try:
                cand, _end = dec.raw_decode(text[probe:])
            except ValueError:
                cand = None
            if isinstance(cand, dict) and cand.get("edit_action") in (
                    "replace_symbol", "insert_after_symbol"):
                obj, start = cand, probe
                break
            probe = text.rfind("{", 0, probe)
            tries += 1
        if obj is None:
            continue
        rel = str(obj.get("file") or "").strip()
        symbol = str(obj.get("symbol") or obj.get("name") or "").strip()
        repl = obj.get("replacement")
        if repl is None:
            repl = obj.get("content")
        if not isinstance(repl, str) or not rel or not symbol:
            continue
        repl = repl.replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n")
        e = Edit(fileio.normalise_rel(rel), "", repl,
                 symbol=symbol if obj["edit_action"] == "replace_symbol" else "",
                 insert_after=symbol
                 if obj["edit_action"] == "insert_after_symbol" else "")
        out.append((start, e))
    return out


def parse_edits(text: str, discards: list | None = None) -> list[Edit]:
    """Extract every search/replace and symbol-splice block from a model's
    reply text, in reply order.

    Normalises line endings and strips the fences wrapping the blocks. A block
    whose SEARCH and REPLACE are identical changes nothing and is dropped; its
    file is appended to `discards` when given, so callers never count a null
    edit as work. Zero-anchor `<<<<<<< SYMBOL file :: name` blocks and
    `{"edit_action": ...}` JSON payloads parse into anchored Edits (no SEARCH,
    a symbol to resolve at apply time). `<<<<<<< DELETE` blocks and
    `DELETE_FILE: path` lines parse into `delete=True` Edits."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _strip_wrapping_fences(text)
    # A blanked fence line can leave a header glued to the line above it.
    cleaned = _HEADER_START_RE.sub(r"\n\1", cleaned)
    found: list[tuple[int, Edit]] = []
    # Spans owned by real edit blocks: a DELETE marker quoted inside a
    # SEARCH/REPLACE or symbol-splice body (docs showing the syntax) is text,
    # not an edit, and must not parse.
    owned: list[tuple[int, int]] = []
    for m in BLOCK_RE.finditer(cleaned):
        owned.append((m.start(), m.end()))
        # Drop exactly one trailing newline: the separator/closer may sit on
        # the same line as the last body line, so an empty replacement must
        # stay "" instead of becoming "\n".
        search = m.group("search").removesuffix("\n")
        replace = m.group("replace").removesuffix("\n")
        raw_file = m.group("file").strip()
        lines_anchor: tuple[int, int] | None = None
        symbol_anchor = ""
        to_eof = False
        am = _ANCHOR_RE.match(raw_file)
        if am:
            raw_file = am.group("path").strip()
            if am.group("start"):
                # A bare `LINES N` (no `-M`) is a single-line range N-N; an
                # alphabetic end is the `-EOF` / `-END` sentinel, resolved to
                # the real last line by the apply stage (F-02).
                a = int(am.group("start"))
                end = am.group("end")
                to_eof = bool(end) and not end.isdigit()
                b = a if to_eof else int(end or am.group("start"))
                lines_anchor = (min(a, b), max(a, b))
            else:
                symbol_anchor = am.group("symbol").strip()
        else:
            raw_file, dropped = _strip_bad_anchor_suffix(raw_file)
            if dropped:
                print(f"  [ignoring malformed FILE-header anchor "
                      f"'{dropped}' for {raw_file}: anchored edits need "
                      "`LINES <start>-<end>`, `LINES <start>-EOF` or "
                      "`SYMBOL <name>`; using the plain path]",
                      file=sys.stderr)
        fname = fileio.normalise_rel(raw_file)
        anchored = bool(lines_anchor or symbol_anchor)
        if search == replace and not anchored and search != "":
            print(f"  [discarded a no-op edit block for {fname}: SEARCH and "
                  f"REPLACE are identical; it changes nothing]",
                  file=sys.stderr)
            if discards is not None:
                discards.append(fname)
            continue
        found.append((m.start(), Edit(fname, search, replace,
                                      lines=lines_anchor,
                                      symbol=symbol_anchor,
                                      to_eof=to_eof)))
    def _in_owned(pos: int) -> bool:
        return any(a <= pos < b for a, b in owned)

    # Zero-anchor splice blocks: `<<<<<<< SYMBOL file :: name` (replace) and
    # `<<<<<<< AFTER_SYMBOL file :: name` (insert after), closed by
    # `>>>>>>> END_SYMBOL`. No SEARCH section exists to quote or mis-indent.
    for m in SYMBOL_BLOCK_RE.finditer(cleaned):
        if _in_owned(m.start()):
            continue
        owned.append((m.start(), m.end()))
        kind = m.group("kind").upper()
        fname = fileio.normalise_rel(m.group("file").strip())
        body = m.group("replace").removesuffix("\n")
        anchor = Edit(fname, "", body,
                      symbol="" if kind != "SYMBOL" else m.group("symbol").strip(),
                      insert_after=m.group("symbol").strip()
                      if kind != "SYMBOL" else "")
        found.append((m.start(), anchor))
    # Whole-file deletions: `--- FILE: path` + `<<<<<<< DELETE` / `>>>>>>>
    # DELETE`, or a bare `DELETE_FILE: path` line. The body between the
    # markers is ignored; a DELETE quoted inside another block's body is
    # documentation, not an edit (the `owned` spans above).
    for m in DELETE_BLOCK_RE.finditer(cleaned):
        if _in_owned(m.start()):
            continue
        owned.append((m.start(), m.end()))
        raw_file = m.group("file").strip()
        am = _ANCHOR_RE.match(raw_file)      # a stray anchor suffix: path only
        if am:
            raw_file = am.group("path").strip()
        else:
            # A malformed suffix must never become part of the deleted path.
            raw_file, _dropped = _strip_bad_anchor_suffix(raw_file)
        fname = fileio.normalise_rel(raw_file)
        found.append((m.start(), Edit(fname, "", "", delete=True)))
    for m in DELETE_FILE_RE.finditer(cleaned):
        if _in_owned(m.start()):
            continue
        raw_file = m.group("file").strip()
        am = _ANCHOR_RE.match(raw_file)      # a stray anchor suffix: path only
        if am:
            raw_file = am.group("path").strip()
        else:
            raw_file, _dropped = _strip_bad_anchor_suffix(raw_file)
        fname = fileio.normalise_rel(raw_file)
        found.append((m.start(), Edit(fname, "", "", delete=True)))
    for pos, act in parse_edit_actions(cleaned):
        if not _in_owned(pos):
            found.append((pos, act))
    found.sort(key=lambda t: t[0])
    return [e for _pos, e in found]


# --------------------------------------------------------------------------
# Matching support / line and indent utilities
# --------------------------------------------------------------------------
@dataclass
class Span:
    """One located search block: the half-open [start, stop) character span in
    the file text, what to write in its place, and how it matched."""

    start: int
    stop: int
    replacement: str
    fuzzy: bool = False


def _rstripped_lines(s: str) -> list[str]:
    return [ln.rstrip() for ln in s.splitlines()]


def _line_span(text: str, start: int, end: int) -> tuple[int, int] | None:
    """Char span of 1-based inclusive lines [start, end], INCLUDING the last
    line's terminator, or None when the range is out of bounds."""
    lines = text.splitlines(keepends=True)
    if start < 1 or end < start or end > len(lines):
        return None
    off = sum(len(x) for x in lines[:start - 1])
    return off, off + sum(len(x) for x in lines[start - 1:end])


def _clamp_line_range(a: int, b: int, total: int) -> tuple[int, int] | None:
    """Clamp an anchored ``LINES a-b`` range to a file's real line count,
    fixing the two off-by-one shapes small models produce (WP-8103):

    * ``LINES N`` (parsed as N-N) already collapses to a single line;
    * ``LINES 1-(N+1)`` on an N-line file counts the trailing newline as an
      extra line and is clamped to ``1-N``.

    Returns ``(a, b)`` clamped into ``[1, total]``, or None when the range is
    still out of bounds (a real stale anchor, not a trailing-newline slip)."""
    a = int(a)
    b = int(b)
    if total <= 0:
        return None
    if a < 1:
        a = 1
    if b == total + 1:
        b = total
    if a < 1 or b < 1 or a > total or b > total or a > b:
        return None
    return a, b


# A SEARCH body that is nothing but a line number: the model quoted the
# read's `  4| text` prefix instead of the text. Auto-reanchored to LINES n-n
# when the number does not occur literally in the file (see apply_edits).
_NUMERIC_SEARCH_RE = re.compile(r"[0-9]{1,6}")

# Closest-window hint on a failed block: a lower similarity floor than fuzzy
# application (this only REPORTS a location, never edits) and a hard cap on the
# quoted lines so the repair feedback stays small.
_CLOSEST_FLOOR = 0.5
_CLOSEST_MAX_LINES = 18


def _common_indent(lines: list[str]) -> str:
    """Minimum leading whitespace (by 4-col tab width) across non-blank lines."""
    best: str | None = None
    best_w = -1
    for ln in lines:
        if not ln.strip():
            continue
        ind = ln[: len(ln) - len(ln.lstrip())]
        w = len(ind.expandtabs(4))
        if best is None or w < best_w:
            best, best_w = ind, w
    return best or ""


def _dedent_lines(lines: list[str]) -> list[str]:
    """Strip common leading indent (in 4-col tab columns) and trailing
    whitespace from every line, leaving blank lines empty."""
    widths = [len(ln[: len(ln) - len(ln.lstrip())].expandtabs(4))
              for ln in lines if ln.strip()]
    if not widths:
        return ["" for _ in lines]
    min_w = min(widths)
    out: list[str] = []
    for ln in lines:
        if not ln.strip():
            out.append("")
        else:
            out.append(ln.rstrip().expandtabs(4)[min_w:])
    return out


def _indent_of_line(text: str, lineno: int) -> str:
    """Leading whitespace of a 1-based line ("" when out of range)."""
    lines = text.split("\n")
    if not 1 <= lineno <= len(lines):
        return ""
    ln = lines[lineno - 1]
    return ln[: len(ln) - len(ln.lstrip())]


def _shift_indent(body: str, delta: int, base_indent: str) -> str:
    """Shift every non-blank line in `body` by `delta` 4-col tab columns,
    preserving relative indentation and handling tab-dedent overshoots."""
    if delta == 0:
        return body
    out: list[str] = []
    for ln in body.split("\n"):
        if not ln.strip():
            out.append(ln)
            continue
        if delta > 0:
            pad = ("\t" * (delta // 4) if "\t" in base_indent and delta % 4 == 0
                   else " " * delta)
            out.append(pad + ln)
        else:
            drop = -delta
            nlead = len(ln) - len(ln.lstrip())
            ind = ln[:nlead]
            if " \t" in ind:
                # A space before a tab makes the tab's column width depend on
                # its starting column; expand to exact columns before dedenting.
                ind = ind.expandtabs(4)
                out.append(ind[drop:] + ln[nlead:])
                continue
            j = 0
            while j < len(ind) and drop > 0:
                drop -= 4 if ind[j] == "\t" else 1
                j += 1
            if drop < 0:                     # overshot a tab stop: restore excess spaces
                j -= 1
                ind = ind[j + 1:] + (" " * -drop)
                out.append(ind + ln[nlead:])
                continue
            out.append(ind[j:] + ln[nlead:])
    return "\n".join(out)


def normalise_symbol_indent(body: str, base_indent: str) -> str:
    """Shift a symbol replacement so its top-level lines sit at `base_indent`
    (the target definition's real indent in the file).

    A small model asked to rewrite `TableParser.parse_row` habitually emits

        def parse_row(self, line):
            return line

    at column 0; the splice needs it at the method's 4 spaces. The body's own
    first non-blank line defines its base level; every line is shifted by the
    same amount, so relative structure inside the definition is preserved.
    Already-correct bodies come back untouched (no churn, byte-stable diffs).
    """
    lines = body.split("\n")
    cur = None
    for ln in lines:
        if ln.strip():
            cur = ln[: len(ln) - len(ln.lstrip())]
            break
    if cur is None or cur == base_indent:
        return body
    cur_w = len(cur.expandtabs(4))
    base_w = len(base_indent.expandtabs(4))
    return _shift_indent(body, base_w - cur_w, base_indent)


def _leading_decorators(original: str, a: int, b: int) -> list[str]:
    """The decorator lines at the head of the anchored span [a, b], exactly as
    they sit in the file (already at the target indent), or [] when the
    definition is bare. Small models rewrite a method and forget to re-echo
    `@staticmethod`; dropping a decorator silently changes behaviour, so the
    splice carries them over unless the new body starts with its own `@`."""
    lines = original.split("\n")
    out: list[str] = []
    for i in range(a - 1, min(b, len(lines))):
        s = lines[i].strip()
        if s.startswith("@"):
            out.append(lines[i].rstrip())
        elif not s:
            continue
        else:
            break
    return out


def _content_lines(text: str) -> list[str]:
    """The exact line sequence of `text`, preserving blank lines and only
    stripping trailing horizontal whitespace per line (never collapsing blank
    lines). A REPLACE body's leading/trailing blank lines are dropped only by
    the caller, so a blank-line-preserving comparison cannot mistake a
    removal of a blank line for "already applied" (BUG-006)."""
    return [l.rstrip() for l in text.splitlines()]


# --------------------------------------------------------------------------
# Structured edit types (parsed/validated by structured.py)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class StructuredIntent:
    """One structured edit intent: what the model plans to change and why."""

    file: str
    symbol: str
    why: str


@dataclass(frozen=True)
class StructuredEdit:
    """One structured edit action. Unused string fields are ``""`` (see the
    action table in the module docstring)."""

    edit_action: str
    file: str
    symbol: str
    search: str
    replacement: str


class StructuredReplyError(ValueError):
    """A reply failed strict structured-mode schema parsing."""


@dataclass(frozen=True)
class StructuredMaterialization:
    """The dry-run product of validated structured edits; nothing is written.

    ``buffers`` maps each touched file (normalised relative path) to its final
    LF-normalised text; ``styles`` records each file's original encoding so an
    apply can write the bytes back unchanged (CRLF/BOM preserved). ``results``
    carries the per-file before/after/diff/sha for the reviewer and the
    existing verifier gates. ``edits`` holds one legacy whole-file ``Edit``
    per file for compatibility and atomic apply. ``errors`` lists every
    refusal; empty means clean.
    """

    files: tuple[str, ...]
    buffers: dict[str, str]
    styles: dict[str, fileio.TextStyle]
    results: tuple[Result, ...]
    edits: tuple[Edit, ...]
    errors: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.errors
