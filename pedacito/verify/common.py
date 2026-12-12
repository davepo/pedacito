from __future__ import annotations

import ast

import difflib

import re

from dataclasses import dataclass

from pathlib import Path

from .. import fileio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .requirements import Requirement  # noqa: F401

from ..edits import Result

@dataclass
class Finding:
    kind: str                  # placeholder | unread | stale | import | lost_wiring | gui_hazard | citation | coverage | model | lsp
    severity: str              # "error" (fed to repair) | "warn"
    file: str
    message: str
    line: int = 0
    # The 1-based inclusive (start, end) region the finding flags, when the
    # check knows one (unread regions, fuzzy-anchored blocks). The
    # repair auto-rehydration re-fetches exactly these lines.
    lines: tuple = ()

    def render(self) -> str:
        loc = f"{self.file}:{self.line}" if self.line else self.file
        return f"[{self.severity}] {self.kind}: {loc} -- {self.message}"


# ------------------------------------------------------- immediate syntax gate
# A candidate patch is parsed in memory BEFORE any linter or test subprocess is
# started. Python uses `ast.parse`; every other language chunker_ts knows uses
# its tree-sitter grammar. The check compares the dry-applied `after` text with
# the original `before` text, so a file that was already broken stays editable
# (the edit path's recovery case) while a NEW syntax error rejects the patch in
# microseconds. The repair prompt gets the parser diagnostic plus a single
# 10-line window, never the whole file or a subprocess transcript.
_SYNTAX_WINDOW_LINES = 10


def _file_suffix(rel: str) -> str:
    """Lowercase extension of a path without importing Path for every check."""
    name = str(rel or "").replace("\\", "/").rsplit("/", 1)[-1]
    return ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""


def _syntax_problem(rel: str, text: str) -> tuple[bool, int | None, str]:
    """(has_error, 1-based line, parser diagnostic) for `text` as `rel`'s
    language. Unsupported extensions and unavailable parsers are not errors."""
    suffix = _file_suffix(rel)
    body = text if isinstance(text, str) else ""
    if suffix == ".py":
        try:
            ast.parse(body)
        except SyntaxError as e:
            line = int(e.lineno or 0) or None
            col = int(e.offset or 0)
            return (True, line,
                    f"ast.parse: {e.msg} (line {line or '?'}"
                    + (f", column {col}" if col else "") + ")")
        except (ValueError, TypeError) as e:      # null bytes / bad source type
            return True, None, f"ast.parse: {type(e).__name__}: {e}"
        return False, None, ""

    try:
        from ..chunker_ts import LANG_BY_EXT, TS_AVAILABLE, has_syntax_error
    except Exception:                              # pragma: no cover - import guard
        return False, None, ""
    language = LANG_BY_EXT.get(suffix)
    if not language or not TS_AVAILABLE:
        return False, None, ""
    try:
        bad, line = has_syntax_error(body, language)
    except Exception:                              # unsupported/broken grammar
        return False, None, ""
    if not bad:
        return False, None, ""
    line = int(line or 0) or None
    return (True, line,
            f"tree-sitter {language}: ERROR node near line {line or '?'}")


def _syntax_window(text: str, line: int | None,
                   max_lines: int = _SYNTAX_WINDOW_LINES
                   ) -> tuple[str, int, int]:
    """(numbered window, first line, last line) around `line`; at most
    `max_lines` source lines, with the error line marked by `>>`."""
    lines = str(text or "").split("\n")
    if lines and lines[-1] == "" and len(lines) > 1:
        lines.pop()
    if not lines:
        return "", 0, 0
    err = max(1, min(int(line or 1), len(lines)))
    before = max(1, max_lines // 2)
    start = max(1, err - before)
    end = min(len(lines), start + max_lines - 1)
    start = max(1, end - max_lines + 1)
    shown = []
    for i in range(start, end + 1):
        mark = ">>" if i == err else "  "
        shown.append(f"{mark}{i:>4}| {lines[i - 1]}")
    return "\n".join(shown), start, end


def check_syntax(results) -> list[Finding]:
    """New syntax errors in dry-applied results, checked in-process.

    `Result.before`/`Result.after` are the in-memory buffers before and after a
    file's blocks. A parse failure that already existed in `before` is not a
    new failure (repairing a broken file must stay possible); only a transition
    from parseable to unparseable rejects the patch. Each finding carries the
    parser diagnostic and exactly the error's 10-line window, so callers can
    feed repair without running a linter or test subprocess first."""
    out: list[Finding] = []
    for r in results or ():
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        after = getattr(r, "after", None)
        if after is None:
            continue
        before = getattr(r, "before", None)
        if before is None:
            before = ""
        was_bad, _, _ = _syntax_problem(r.file, before)
        if was_bad:
            continue
        is_bad, line, diagnostic = _syntax_problem(r.file, after)
        if not is_bad:
            continue
        window, start, end = _syntax_window(after, line)
        message = (
            f"this edit introduces a syntax error at {r.file}:"
            f"{line or '?'}; {diagnostic}. No lint or test process was run. "
            f"Fix the syntax first; only the {_SYNTAX_WINDOW_LINES}-line "
            f"parser window is shown:\n"
            f"lines {start}-{end}:\n{window}")
        out.append(Finding("syntax", "error", r.file, message,
                           line=line or 0, lines=(start, end)))
    return out


# Readable alias for callers that describe the result rather than the check.
syntax_findings = check_syntax


def _new_static_errors(rel: str, after: str, before: str) -> list[str]:
    """Static errors in `after` that were not already present in `before`."""
    from .. import spec as spec_mod
    errs = [e for e in spec_mod.ast_static_errors(rel, after)
            if ": E999 " not in e]
    if not errs:
        return []
    base_keys = {spec_mod.static_error_key(e)
                 for e in spec_mod.ast_static_errors(rel, before)}
    return [e for e in errs if spec_mod.static_error_key(e) not in base_keys]


def auto_heal_static(results, root=None, cfg=None,
                     persist: bool = False) -> list[str]:
    """Deterministically insert unambiguous missing imports into dry-applied
    Python buffers (TECHNIQUES.md #19).

    Only NEW F821 names are candidates -- the same `before`-vs-`after`
    baseline `check_static` uses -- and `spec.auto_heal_source` re-parses and
    re-runs the static resolver before accepting an insertion. Each result's
    `after` buffer is updated in place, so the caller's checks see the healed
    source. With `persist=True`, a buffer that is byte-identical to the file
    on disk is written back (this is how `agent.apply` makes the fix real
    after the edit has landed); otherwise nothing is written.

    Returns the exact one-line receipts, or [] when nothing was healed."""
    from .. import spec as spec_mod
    if not bool(getattr(cfg, "static_gate", True)) \
            or not bool(getattr(cfg, "auto_heal_imports", True)):
        return []
    receipts: list[str] = []
    for r in results or ():
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        if not str(r.file).lower().endswith(".py"):
            continue
        after = getattr(r, "after", None)
        if after is None:
            continue
        before = getattr(r, "before", None) or ""
        new = _new_static_errors(r.file, after, before)
        names = spec_mod.f821_names(new)
        if not names:
            continue
        healed, adds = spec_mod.auto_heal_source(
            r.file, after, Path(root) if root is not None else None, cfg,
            names=names)
        if not adds:
            continue
        # Belt and braces: the healed buffer must resolve every name it
        # touched and introduce no error the original buffer did not have.
        remaining = _new_static_errors(r.file, healed, before)
        if any(n in spec_mod.f821_names(remaining) for n in names):
            continue
        if persist:
            # A persisted heal must describe bytes that are actually on disk.
            # If the file moved under us, leave the buffer and the receipt
            # untouched so the normal repair path still sees the real error.
            if root is None:
                continue
            path = Path(root) / fileio.normalise_rel(r.file)
            try:
                current = fileio.read_text(path)
            except OSError:
                continue
            if current != after:          # disk is not the buffer we healed
                continue
            try:
                _text, style = fileio.read(path)
                fileio.write(path, healed, style)
            except OSError:
                continue
        r.after = healed
        if getattr(r, "diff", ""):
            r.diff = "".join(difflib.unified_diff(
                before.splitlines(keepends=True),
                healed.splitlines(keepends=True),
                fromfile=f"a/{r.file}", tofile=f"b/{r.file}"))
        receipts.extend(adds)
    return receipts


def check_static(results, root=None, cfg=None) -> list[Finding]:
    """New undefined-name / `__all__` / use-before-binding errors in the
    dry-applied buffers, checked in-process with the pure-AST static gate
    (TECHNIQUES.md #19) -- no model tokens, no linter subprocess.

    Like the syntax gate this compares the `after` buffer against the file's
    `before` buffer, so errors the file already had stay quiet and a repair
    round is never spent on pre-existing problems. Before an F821 error is
    returned, unambiguous missing imports are auto-healed in memory (see
    `auto_heal_static`); only what remains reaches the model repair round.
    Only Python files are considered; syntax errors belong to `check_syntax`
    (whose verdict also makes any static verdict on the same buffer
    unreliable)."""
    out: list[Finding] = []
    for r in results or ():
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        if not str(r.file).lower().endswith(".py"):
            continue
        after = getattr(r, "after", None)
        if after is None:
            continue
        before = getattr(r, "before", None) or ""
        new = _new_static_errors(r.file, after, before)
        if not new:
            continue
        receipts = auto_heal_static([r], root=root, cfg=cfg)
        if receipts:
            out.append(Finding("auto_heal", "warn", r.file,
                               "\n".join(receipts)))
            new = _new_static_errors(r.file, r.after, before)
        if not new:
            continue
        m = re.match(r"^.+?:(\d+):\d+: ", new[0])
        line = int(m.group(1)) if m else 0
        out.append(Finding(
            "static", "error", r.file,
            "this edit introduces names that do not exist at the point they "
            "are used (a missing import, a typo, or a bad `__all__` entry); "
            "no linter or test process was run. Fix these before anything "
            "else:\n" + "\n".join(f"- {e}" for e in new[:15]),
            line=line))
    return out


_BLOCK_STRIP_RE = re.compile(r"<{5,}\s*SEARCH.*?>{5,}\s*REPLACE", re.DOTALL)


def _prose(reply: str) -> str:
    return _BLOCK_STRIP_RE.sub("", reply or "")

def _same_file(a: str, b: str) -> bool:
    a, b = fileio.path_key(a or ""), fileio.path_key(b or "")
    return bool(a and b and (a == b or a.endswith("/" + b)
                             or b.endswith("/" + a)))


def _spans_overlap(a1: int, b1: int, a2: int, b2: int) -> bool:
    """Overlap for 1-based inclusive spans; an end of 0 means whole file."""
    if not a1 or not a2:
        return True
    b1 = b1 or 10 ** 9
    b2 = b2 or 10 ** 9
    return not (b1 < a2 or b2 < a1)


def _edit_evidence_text(e) -> str:
    """One edit's file name plus its new and old text, for term matching."""
    return (f"{getattr(e, 'file', '')}\n"
            f"{getattr(e, 'replace', '') or getattr(e, 'after', '')}\n"
            f"{getattr(e, 'search', '') or getattr(e, 'before', '')}")


def gather_edit_evidence(root, files) -> list:
    """Result-shaped edit evidence for gather-phase `write`/`append` mutations.

    A gather action lands before the answer phase and produces no `Result`, so
    its file used to be invisible to coverage: a quoted literal the model had
    already appended was judged missing, and the follow-up inserted a second
    copy (R2-BUG-01). Read each mutated file's CURRENT text (the same state the
    answer phase sees) and present it as one successful edit. Deleted or
    missing files carry no insertion evidence and are skipped."""
    root = Path(root)
    out: list = []
    seen: set[str] = set()
    for raw in files or ():
        rel = fileio.normalise_rel(str(raw or ""))
        if not rel or rel in seen:
            continue
        seen.add(rel)
        path = root / rel
        try:
            if not path.is_file():
                continue
            text, _style = fileio.read(path, errors="replace")
        except (OSError, ValueError):
            continue
        out.append(Result(True, rel, "gather-phase mutation", after=text))
    return out


# A test DECLARATION, not merely the word "test" in a file name or an import
# line: the test-clause exemption below must not fire for an import-only edit
# to a test file (BUG-205).
def merge_unmet(base: list[Requirement],
                on_disk: list[Requirement]) -> list[Requirement]:
    """Merge disk-verified unmet removal/replace clauses into the coverage
    seeds. A clause already in `base` gains the disk location (its text is
    annotated with the exact file:line still carrying the copy); a clause the
    edit evidence alone considered addressed is appended. Both lists hold
    deep-copied requirements, so annotating them never touches the run's
    authoritative tracker."""
    out = list(base)
    by_text = {r.text: r for r in out}
    for req in on_disk:
        have = by_text.get(req.text)
        if have is None:
            out.append(req)
            by_text[req.text] = req
            have = req
        hits = getattr(req, "literal_hits", [])
        if hits:
            have.literal_hits = hits
            loc = "; ".join(f"{rel}:{ln}: {txt}" for rel, ln, txt in hits[:2])
            suffix = f" -- still on disk at {loc}"
            if suffix not in have.text:
                have.text += suffix
        for lit in req.missing_literals:
            if lit not in have.missing_literals:
                have.missing_literals.append(lit)
    return out[:16]


def _fuzzy_regions(before: str, after: str) -> list[tuple[int, int]]:
    """1-based inclusive line ranges of `before` that `after` changes: where
    the approximately-anchored blocks landed, computed free with difflib so a
    fuzzy finding carries the region rehydration should re-fetch."""
    if not before or not after or before == after:
        return []
    sm = difflib.SequenceMatcher(
        None, before.splitlines(), after.splitlines(), autojunk=False)
    out: list[tuple[int, int]] = []
    for tag, i1, i2, _j1, _j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        a = i1 + 1
        out.append((a, max(i2, a)))
        if len(out) >= 4:
            break
    return out


def check_fuzzy(results) -> list[Finding]:
    """A block anchored approximately (fuzzy_match) is a warning, not an
    error: it landed somewhere the SEARCH text did not exactly match, so the
    diff needs a human's eye before it is trusted. The finding carries the
    region it anchored on (near recorded evidence, the repair
    re-fetches exactly those lines)."""
    out: list[Finding] = []
    for r in (results or []):
        if not getattr(r, "fuzzy", False):
            continue
        a = b = 0
        try:
            regions = _fuzzy_regions(getattr(r, "before", ""),
                                     getattr(r, "after", ""))
            if regions:
                a, b = regions[0]
        except Exception:
            a = b = 0
        out.append(Finding(
            "fuzzy", "warn", r.file,
            "one or more blocks matched approximately (not exactly); "
            "review the diff carefully", line=a,
            lines=(a, b) if a else ()))
    return out


# ------------------------------------------------------ exact-span rehydration
# `NEED shop/pricing.py:120-168` -- the model asks the harness for exactly
# the lines it needs, and the harness APPENDS them at the conversation tail
# so the prompt-prefix cache survives the round (TECHNIQUES.md #2). A plain
# `file:line` citation is not a request: the path needs an extension and a
# `:` or space before the line numbers.
# BUG-012b: models also emit `NEED path L120-168` / `NEED path:L120-L168`
# (an `L` line-number prefix on either or both ends); accept every spelling.
_NEED_RE = re.compile(
    r"(?im)^[ \t]*(?:[-*]|\d+[.)])?[ \t]*NEED[ \t]+[`'\"]?[ \t]*"
    r"((?:[A-Za-z]:)?[\w./\\-]+\.[A-Za-z][A-Za-z0-9]{0,7})"
    r"[`'\"]?(?:[ \t]*:[ \t]*|[ \t]+)"
    r"[Ll]?(\d+)(?:[ \t]*(?:-|\u2013|[ \t]to)[ \t]*[Ll]?(\d+))?"
    r"[ \t]*[`'\"]?[ \t]*$")


def find_needs(reply: str) -> list[tuple[str, int, int]]:
    """`(file, start, end)` for each `NEED path:120-168` directive line in a
    reply (deduplicated, order preserved, capped). A single line number asks
    for one line; a reversed range is swapped. Anything without an extension
    and a number is prose about needing something, not a directive."""
    out: list[tuple[str, int, int]] = []
    seen: set[tuple[str, int, int]] = set()
    for m in _NEED_RE.finditer(reply or ""):
        name = fileio.normalise_rel(m.group(1).strip())
        a = int(m.group(2))
        b = int(m.group(3)) if m.group(3) else a
        if a > b:
            a, b = b, a
        key = (name, a, b)
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
        if len(out) >= 8:
            break
    return out


_MAX_REHYDRATE_SPANS = 4


def _finding_region(f) -> tuple[int, int]:
    """The line region a finding flags: its `lines` pair, else its single
    `line`, else (0, 0) when the check knows no position."""
    if len(getattr(f, "lines", ()) or ()) == 2:
        return int(f.lines[0]), int(f.lines[1])
    if getattr(f, "line", 0):
        a = int(f.line)
        return a, a
    return 0, 0


def evidence_rehydrations(agent, findings) -> list[tuple[str, int, int]]:
    """`(rel, start, end)` spans the repair prompt should re-fetch from disk.

    Only `unread` and `fuzzy` findings qualify, and only when the flagged
    region is covered by, or within the evidence window (±30 lines) of, a
    span the EvidenceStore recorded as DISPLAYED to the model: the model
    misquoted source it saw, so handing back its fresh exact bytes fixes the
    patch for free. An unread region far from any recorded span is source it
    never saw at all -- rehydrating there would dump an unseen file on the
    model (against token economy #1) instead of grounding a correction."""
    store = getattr(agent, "evidence", None)
    if store is None or not findings:
        return []
    out: list[tuple[str, int, int]] = []
    seen: set[tuple[str, int, int]] = set()
    for f in findings:
        if getattr(f, "kind", "") not in ("unread", "fuzzy") or not f.file:
            continue
        a, b = _finding_region(f)
        if a <= 0:
            continue
        try:
            rel = agent.index.resolve_file(f.file) or fileio.normalise_rel(f.file)
        except Exception:
            rel = fileio.normalise_rel(f.file)
        if not rel or not store.nearby(rel, a, b):
            continue
        key = (rel, a, b)
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
        if len(out) >= _MAX_REHYDRATE_SPANS:
            break
    return out


# --------------------------------------------------------------- entry points
def dedupe_findings(findings) -> list:
    """Stable de-duplication by (kind, file, message): the same coverage
    clause used to surface once per hunk and again at the final gate,
    doubling the ledger's apparent damage (BUG-207). First occurrence wins;
    order is preserved."""
    seen: set[tuple] = set()
    out = []
    for f in findings or ():
        key = (getattr(f, "kind", ""), getattr(f, "file", ""),
               getattr(f, "message", ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def _resolve(name, default):
    """Resolve `name` through the ``pedacito.verify`` package namespace at call
    time, falling back to `default`.

    Tests monkeypatch collaborators on ``pedacito.verify`` (for example
    ``monkeypatch.setattr(verify, "check_coverage", ...)``). Internal cross-
    submodule callers route through this helper so those patches still apply
    identically to how they did when every symbol lived in one module."""
    import sys as _sys
    mod = _sys.modules.get("pedacito.verify")
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return default


