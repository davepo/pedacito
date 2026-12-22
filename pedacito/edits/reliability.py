"""WP-9623: reliable local-model edit resolution, staging and selective Undo.

This module extends the existing edit pipeline (``pedacito.edits``) with:

* revision-bound exact anchors and symbol edits (``ExactAnchor``,
  ``SymbolEdit``) with minimal character-span replacements;
* deterministic mechanical operations for Python source
  (``mechanical_rename_identifier``, ``mechanical_replace_exact``);
* unambiguous formatting recovery for model replies (``parse_reply_with_recovery``);
  replies whose formatting is ambiguous are refused, never guessed at;
* capability-based edit-method selection (``select_edit_method``), which only
  promotes a method when measured evidence is repeatable and does not increase
  wrong edits or regress other measured tiers;
* staged multi-file changes (``stage_edits`` -> ``StagedBatch.commit``) that
  validate permission, revision, expected scope, diff and supported syntax
  before writing, recheck drift at application, roll back an interrupted
  commit, and record a durable selective-Undo ledger.

The method-selection and test evidence in this work package is offline
fixture evidence only. No live 4B through 35B+ model comparison was run here;
that comparison remains deferred to a live benchmark with matched tasks.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import keyword
import re
import tomllib
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

from .. import fileio, instance_paths, journal, safety, security
from ..chunker import file_symbol_spans, locate_symbol_span
from ..chunker_ts import LANG_BY_EXT, TreeSitterUnavailableError
from ._common import (
    Edit,
    Result,
    _ANCHOR_RE,
    _clamp_line_range,
    _is_anchored,
    _leading_decorators,
    _line_span,
    _strip_bad_anchor_suffix,
    _strip_wrapping_fences,
    _unified_diff,
    malformed_blocks,
    normalise_symbol_indent,
    parse_edits,
)
from .commit_batch import apply_edits, apply_edits_atomic
from .resolve_anchor import locate
from .validate_targets import malformed_write_path_refusal, resolve_inside

LIVE_MODEL_COMPARISON_STATUS = (
    "deferred: no live 4B through 35B+ model comparison was run in this "
    "work package; all method-selection evidence is offline fixture data")

EDIT_METHODS = ("mechanical", "symbol", "exact_anchor", "search_replace")

__all__ = [
    "ReliabilityError", "file_revision", "ParsedReply",
    "parse_reply_with_recovery", "ExactAnchor", "SymbolEdit",
    "mechanical_rename_identifier", "mechanical_replace_exact",
    "syntax_support", "StagedFile", "StagedBatch", "StageOutcome",
    "stage_edits", "UndoReport", "selective_undo",
    "EditMethodStats", "MethodDecision", "select_edit_method",
]


class ReliabilityError(ValueError):
    """A malformed reply, stale anchor, ambiguous symbol or unsafe operation."""


# ---------------------------------------------------------------------------
# Revision helpers
# ---------------------------------------------------------------------------
def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalised_text_from_bytes(data: bytes) -> str:
    enc, _bom, payload = fileio._detect_bom_encoding(data)
    text = payload.decode(enc, "replace")
    if text.startswith(fileio.BOM):
        text = text[1:]
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def _normalised_sha_from_bytes(data: bytes) -> str:
    return _sha256_text(_normalised_text_from_bytes(data))


def _sha_matches(data: bytes, wanted: str) -> bool:
    wanted = str(wanted or "")
    return (hashlib.sha256(data).hexdigest() == wanted
            or _normalised_sha_from_bytes(data) == wanted)


def file_revision(path: Path | str) -> str:
    """The source revision of a file: sha256 of its LF-normalised text.

    This matches ``Result.sha`` carried by previews, so a revision captured
    before an edit can be pinned on later anchors and staged commits.
    """
    p = Path(path)
    try:
        text, _style = fileio.read(p, errors="strict")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReliabilityError(f"could not read {p.name}: {exc}") from exc
    return _sha256_text(text)


# ---------------------------------------------------------------------------
# Unambiguous formatting recovery for model replies
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ParsedReply:
    """Result of strict-fence formatting recovery around ``parse_edits``."""

    edits: tuple[Edit, ...]
    recoveries: tuple[str, ...] = ()

    def __iter__(self):
        # Backwards-friendly tuple unpacking: ``edits, recoveries = ...`` is
        # not provided; iterate the edits themselves like parse_edits().
        return iter(self.edits)


_MARKER_LINE_RE = re.compile(
    r"^([ \t]*)(<{5,}|>{5,})([ \t]*)"
    r"(search|replace|delete|end_symbol|after_symbol|insert_after_symbol|symbol)"
    r"(\b.*)$", re.IGNORECASE)
_HEADER_LINE_RE = re.compile(
    r"^([ \t]*---[ \t]*)(file)([ \t]*:)", re.IGNORECASE)
_DELETE_FILE_LINE_RE = re.compile(
    r"^([ \t]*)(delete_file)([ \t]*:)", re.IGNORECASE)
_FILE_HEADER_FULL_RE = re.compile(
    r"^[ \t]*---[ \t]*file[ \t]*:[ \t]*(?P<file>.*)$", re.IGNORECASE)
_SEPARATOR_LINE_RE = re.compile(r"^[ \t]*={5,}[ \t]*$")


def _normalise_reply_formatting(text: str
                                ) -> tuple[str, list[str], list[str], str]:
    """Normalise structural markers only; never touch SEARCH/REPLACE bodies.

    Returns ``(normalised_text, repairs, file_header_targets, outer_text)``.
    Stray separators/closers, unexpected openers and unclosed blocks raise
    :class:`ReliabilityError` instead of being silently dropped.
    """
    repairs: list[str] = []
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        repairs.append("normalized line endings to LF")
    out_lines: list[str] = []
    outer_lines: list[str] = []
    header_targets: list[str] = []
    marker_repairs = 0
    header_repairs = 0
    stray: list[str] = []
    state = "outer"
    for lineno, line in enumerate(text.split("\n"), 1):
        m = _MARKER_LINE_RE.match(line)
        marker_chars = m.group(2) if m else ""
        marker_word = m.group(4).lower() if m else ""

        def _uppercased_marker() -> str:
            assert m is not None
            upper = m.group(4).upper()
            if m.group(4) == upper:
                return line
            return (f"{m.group(1)}{marker_chars}{m.group(3)}{upper}"
                    f"{m.group(5)}")

        if state == "outer":
            hm = _FILE_HEADER_FULL_RE.match(line)
            if hm:
                header_targets.append(hm.group("file").strip())
            mh = _HEADER_LINE_RE.match(line)
            if mh:
                if mh.group(2) != "FILE":
                    header_repairs += 1
                    line = (f"{mh.group(1)}FILE{mh.group(3)}"
                            + line[mh.end():])
                out_lines.append(line)
                outer_lines.append(line)
                continue
            md = _DELETE_FILE_LINE_RE.match(line)
            if md:
                if md.group(2) != "DELETE_FILE":
                    header_repairs += 1
                    line = (f"{md.group(1)}DELETE_FILE{md.group(3)}"
                            + line[md.end():])
                out_lines.append(line)
                outer_lines.append(line)
                continue
            if m and marker_chars.startswith("<"):
                if marker_word == "search":
                    state = "search"
                elif marker_word == "delete":
                    state = "delete"
                elif marker_word in ("symbol", "after_symbol",
                                     "insert_after_symbol"):
                    state = "symbol"
                else:
                    stray.append(
                        f"line {lineno}: unexpected opening marker "
                        f"{marker_word!r}")
                    out_lines.append(line)
                    continue
                new_line = _uppercased_marker()
                if new_line != line:
                    marker_repairs += 1
                out_lines.append(new_line)
                outer_lines.append(new_line)
                continue
            if m and marker_chars.startswith(">"):
                stray.append(
                    f"line {lineno}: closing marker {marker_word!r} without "
                    "an opening block")
                out_lines.append(line)
                continue
            if _SEPARATOR_LINE_RE.match(line):
                stray.append(
                    f"line {lineno}: separator without a SEARCH header")
                out_lines.append(line)
                continue
            out_lines.append(line)
            outer_lines.append(line)
            continue

        if state == "search":
            if _SEPARATOR_LINE_RE.match(line):
                state = "replace"
                out_lines.append(line)
                continue
            if m and marker_chars.startswith(">") and marker_word == "replace":
                stray.append(
                    f"line {lineno}: closing marker before separator")
                state = "outer"
            out_lines.append(line)
            continue

        if state == "replace":
            if m and marker_chars.startswith(">") and marker_word == "replace":
                new_line = _uppercased_marker()
                if new_line != line:
                    marker_repairs += 1
                line = new_line
                state = "outer"
            out_lines.append(line)
            continue

        if state == "delete":
            if m and marker_chars.startswith(">") and marker_word == "delete":
                new_line = _uppercased_marker()
                if new_line != line:
                    marker_repairs += 1
                line = new_line
                state = "outer"
            out_lines.append(line)
            continue

        if state == "symbol":
            if m and marker_chars.startswith(">") and marker_word in (
                    "end_symbol", "insert_after_symbol", "after_symbol",
                    "symbol"):
                new_line = _uppercased_marker()
                if new_line != line:
                    marker_repairs += 1
                line = new_line
                state = "outer"
            out_lines.append(line)
            continue

    if state != "outer":
        stray.append(f"unclosed {state} edit block")
    if stray:
        raise ReliabilityError(
            "cannot safely recover malformed edit reply (ambiguous "
            "formatting): " + "; ".join(stray))
    if marker_repairs:
        repairs.append("normalized lowercase edit-marker keywords")
    if header_repairs:
        repairs.append("normalized lowercase edit-header keywords")
    return "\n".join(out_lines), repairs, header_targets, "\n".join(outer_lines)


def _validate_json_action_payloads(text: str) -> None:
    """Refuse truncated/incomplete embedded ``edit_action`` JSON payloads."""
    if '"edit_action"' not in text:
        return
    decoder = json.JSONDecoder()
    for match in re.finditer(r'"edit_action"\s*:', text):
        probe = text.rfind("{", 0, match.start())
        obj = None
        tries = 0
        while probe >= 0 and tries < 64:
            try:
                cand, _end = decoder.raw_decode(text[probe:])
            except ValueError:
                cand = None
            if isinstance(cand, dict) and "edit_action" in cand:
                obj = cand
                break
            probe = text.rfind("{", 0, probe)
            tries += 1
        if obj is None:
            raise ReliabilityError(
                "cannot safely recover truncated or malformed JSON "
                "edit_action payload (ambiguous formatting): no complete "
                "JSON object with required fields")
        action = obj.get("edit_action")
        if not isinstance(action, str) or not action:
            raise ReliabilityError(
                "cannot safely recover malformed JSON edit_action payload: "
                "missing edit_action")
        if action in ("replace_symbol", "insert_after_symbol"):
            repl = (obj.get("replacement") if "replacement" in obj
                    else obj.get("content"))
            if not (isinstance(obj.get("file"), str)
                    and isinstance(obj.get("symbol"), str)
                    and isinstance(repl, str)):
                raise ReliabilityError(
                    "cannot safely recover incomplete JSON edit_action "
                    "payload: missing required fields (file, symbol, "
                    "replacement/content)")
        else:
            raise ReliabilityError(
                "cannot safely recover unsupported JSON edit_action "
                f"{action!r} (ambiguous formatting)")


def parse_reply_with_recovery(text: str) -> ParsedReply:
    """Parse a model edit reply, recovering only unambiguous formatting slips.

    Recoverable (formatting only, intent preserved): CRLF/CR line endings,
    lowercase structural ``--- file:`` / ``<<<<<<< search`` markers in block
    delimiters (never inside SEARCH/REPLACE bodies), and a markdown code fence
    wrapping the whole reply. Refused as ambiguous: stray separators/closers,
    malformed header anchors such as ``LINES foo-bar``, truncated JSON
    ``edit_action`` payloads, missing ``=======`` or closing markers, wrong
    marker order, incomplete symbol/delete blocks, or any partially malformed
    block -- even when another block parsed cleanly (no partial application).
    """
    if not isinstance(text, str):
        raise ReliabilityError("edit reply must be a string")
    normalised, repairs, header_targets, outer_text = (
        _normalise_reply_formatting(text))
    for raw_file in header_targets:
        if _ANCHOR_RE.match(raw_file):
            continue
        _path_part, dropped = _strip_bad_anchor_suffix(raw_file)
        if dropped:
            raise ReliabilityError(
                "cannot safely recover malformed FILE-header anchor "
                f"'{dropped}': anchored edits need `LINES <start>-<end>`, "
                "`LINES <start>-EOF` or `SYMBOL <name>`")
    stripped = _strip_wrapping_fences(normalised)
    if stripped != normalised:
        repairs.append("stripped wrapping markdown code fence")
    _validate_json_action_payloads(outer_text)
    discards: list[str] = []
    edits = parse_edits(normalised, discards=discards)
    malformed = malformed_blocks(normalised, len(edits) + len(discards))
    if malformed:
        detail = "; ".join(f"{f}: {h}" for f, h in malformed)
        raise ReliabilityError(
            "cannot safely recover malformed edit reply (ambiguous "
            f"formatting): {detail}")
    return ParsedReply(tuple(edits), tuple(repairs))


# ---------------------------------------------------------------------------
# Revision-bound anchors and symbol edits
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ExactAnchor:
    """A minimal character-span replacement tied to a source revision.

    ``start``/``end`` are half-open character offsets into the LF-normalised
    file text and ``expected`` must equal ``text[start:end]``. ``revision`` is
    the sha256 from :func:`file_revision`.
    """

    file: str
    revision: str
    start: int
    end: int
    expected: str
    replacement: str = ""


@dataclass(frozen=True)
class SymbolEdit:
    """A symbol-addressed edit tied to a source revision.

    ``action`` is one of ``replace_symbol``, ``insert_after_symbol`` or
    ``delete_symbol``. Duplicate/ambiguous symbol names are refused.
    """

    file: str
    symbol: str
    replacement: str
    revision: str
    action: str = "replace_symbol"


_SYMBOL_ACTIONS = ("replace_symbol", "insert_after_symbol", "delete_symbol")


def _resolve_symbol_on_text(path: Path, symbol: str, text: str
                            ) -> tuple[tuple[int, int, str] | None, str]:
    """Resolve one symbol on LF text: ((start,end,base_indent), error)."""
    clean = (symbol or "").strip().replace("::", ".").strip(".")
    if not clean:
        return None, "symbol name is empty"
    spans = file_symbol_spans(path, text=text)
    if spans is None:
        return None, (f"cannot parse this file to resolve symbol {symbol!r} "
                      "(unknown syntax or no parser)")
    exact = [sp for sp in spans if sp[0] == clean]
    if len(exact) > 1:
        names = ", ".join(sorted({sp[0] for sp in exact}))
        return None, (f"symbol {symbol!r} is ambiguous: {len(exact)} "
                      f"definitions match ({names}); refusing to guess")
    if len(exact) == 0:
        suffix = [sp for sp in spans if sp[0].endswith("." + clean)]
        if not suffix:
            return None, (f"no definition named {symbol!r} (unknown "
                          "symbol); check the spelling against an outline")
        distinct = sorted({sp[0] for sp in suffix})
        if len(distinct) > 1 or len(suffix) > 1:
            return None, (f"symbol {symbol!r} is ambiguous: "
                          f"{max(len(suffix), len(distinct))} definitions "
                          f"match ({', '.join(distinct[:5])}); refusing to "
                          "guess")
    hit = locate_symbol_span(path, symbol, text=text)
    if hit is None:
        return None, (f"symbol {symbol!r} could not be resolved uniquely; "
                      "refusing to guess")
    return hit, ""


def _symbol_edit_span(path: Path, edit: SymbolEdit, text: str
                      ) -> tuple[tuple[int, int, str] | None, str]:
    """(char_start, char_end, replacement), error for one SymbolEdit."""
    if edit.action not in _SYMBOL_ACTIONS:
        return None, (f"unsupported symbol action {edit.action!r}; expected "
                      f"one of {', '.join(_SYMBOL_ACTIONS)}")
    hit, why = _resolve_symbol_on_text(path, edit.symbol, text)
    if hit is None:
        return None, why
    s0, e0, base_ind = hit
    lspan = _line_span(text, s0, e0)
    if lspan is None:
        return None, (f"symbol {edit.symbol!r} resolved to lines {s0}-{e0}, "
                      "which are out of bounds")
    cs, ce = lspan
    needle = text[cs:ce]
    if edit.action == "delete_symbol":
        if edit.replacement:
            return None, ("delete_symbol requires an empty replacement")
        if not needle.strip():
            return None, (f"delete_symbol {edit.symbol!r} spans only blank "
                          "lines; nothing to delete")
        return (cs, ce, ""), ""
    body = normalise_symbol_indent(edit.replacement, base_ind)
    if edit.action == "insert_after_symbol":
        if not body.strip():
            return None, (f"insert_after_symbol {edit.symbol!r} has an empty "
                          "replacement")
        repl = needle
        if not repl.endswith("\n"):
            repl += "\n"
        repl += body + "\n"
        return (cs, ce, repl), ""
    decs = _leading_decorators(text, s0, e0)
    if decs and body.strip() and not body.lstrip().startswith("@"):
        body = "\n".join(decs) + "\n" + body
    if body and needle.endswith("\n") and not body.endswith("\n"):
        body += "\n"
    if body == needle:
        return None, (f"replace_symbol {edit.symbol!r} is a no-op (the "
                      "replacement equals the current definition)")
    return (cs, ce, body), ""


def _ast_char_offset(lines: list[str], line_starts: list[int],
                     lineno: int, col_bytes: int) -> int | None:
    if lineno < 1 or lineno > len(lines):
        return None
    raw = lines[lineno - 1].encode("utf-8")
    if col_bytes < 0 or col_bytes > len(raw):
        return None
    try:
        char_col = len(raw[:col_bytes].decode("utf-8"))
    except UnicodeDecodeError:
        char_col = len(raw[:col_bytes].decode("utf-8", "ignore"))
    return line_starts[lineno - 1] + char_col


def mechanical_rename_identifier(root: Path | str, file: str, old: str, new: str,
                                 *, within_symbol: str | None = None,
                                 revision: str | None = None
                                 ) -> tuple[ExactAnchor, ...]:
    """Deterministic Python identifier rename as revision-bound anchors.

    Only Python files are accepted. AST-resolved ``ast.Name`` bindings/
    references, ``ast.arg`` parameter names and ``def``/``class`` names are
    renamed; attribute accesses (``obj.total``), keyword argument names
    (``helper(total=...)``), strings and comments are never renamed. An
    unknown/ambiguous symbol, unparsable file, non-Python file, or zero
    renameable identifiers is refused.
    """
    if not old.isidentifier() or not new.isidentifier():
        raise ReliabilityError("identifier rename requires valid identifiers")
    if keyword.iskeyword(old) or keyword.iskeyword(new):
        raise ReliabilityError("identifier rename refuses Python keywords")
    if old == new:
        raise ReliabilityError("identifier rename old and new names are equal")
    root_resolved = Path(root).resolve()
    rel = fileio.normalise_rel(file)
    path = resolve_inside(root_resolved, rel)
    if path is None or not path.is_file():
        raise ReliabilityError(f"{rel}: file is missing or outside root")
    if path.suffix.lower() != ".py":
        raise ReliabilityError(
            f"{rel}: mechanical identifier rename only supports Python "
            ".py source; refusing unsupported syntax")
    try:
        text, _style = fileio.read(path, errors="strict")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReliabilityError(f"{rel}: could not read text: {exc}") from exc
    current_rev = _sha256_text(text)
    if revision is not None and revision != current_rev:
        raise ReliabilityError(
            f"{rel}: stale revision for mechanical rename (expected "
            f"{revision[:12]}..., found {current_rev[:12]}...)")
    pinned = revision or current_rev
    scope_start, scope_end = 0, len(text)
    if within_symbol:
        hit, why = _resolve_symbol_on_text(path, within_symbol, text)
        if hit is None:
            raise ReliabilityError(f"{rel}: {why}")
        lspan = _line_span(text, hit[0], hit[1])
        if lspan is None:
            raise ReliabilityError(f"{rel}: symbol {within_symbol!r} is out "
                                   "of bounds")
        scope_start, scope_end = lspan
    lines = text.splitlines(keepends=True)
    line_starts: list[int] = []
    off = 0
    for line in lines:
        line_starts.append(off)
        off += len(line)
    if not line_starts:
        line_starts.append(0)
        lines.append("")
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError) as exc:
        raise ReliabilityError(
            f"{rel}: cannot parse Python source for mechanical rename: "
            f"{exc}") from exc

    spans: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        start = end = None
        if isinstance(node, ast.Name) and node.id == old:
            lineno = getattr(node, "lineno", None)
            end_lineno = getattr(node, "end_lineno", None)
            if lineno is None or end_lineno is None:
                continue
            if end_lineno != lineno:
                continue
            start = _ast_char_offset(lines, line_starts, lineno,
                                     node.col_offset)
            end = _ast_char_offset(lines, line_starts, end_lineno,
                                   node.end_col_offset)
        elif isinstance(node, ast.arg) and node.arg == old:
            lineno = getattr(node, "lineno", None)
            if lineno is None:
                continue
            start = _ast_char_offset(lines, line_starts, lineno,
                                     node.col_offset)
            if start is not None and text.startswith(old, start):
                end = start + len(old)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                               ast.ClassDef)) and node.name == old:
            lineno = getattr(node, "lineno", None)
            if lineno is None or lineno < 1 or lineno > len(lines):
                continue
            line_text = lines[lineno - 1]
            m = re.match(r"[ \t]*(?:async[ \t]+)?(?:def|class)[ \t]+"
                         + re.escape(old) + r"\b", line_text)
            if not m:
                continue
            name_pos = m.end() - len(old)
            start = line_starts[lineno - 1] + name_pos
            end = start + len(old)
        if start is None or end is None or end <= start:
            continue
        if start < scope_start or end > scope_end:
            continue
        if text[start:end] != old:
            continue
        spans.add((start, end))
    if not spans:
        raise ReliabilityError(
            f"{rel}: identifier {old!r} has no renameable Python binding or "
            "reference"
            + (f" inside symbol {within_symbol!r}" if within_symbol else "")
            + " (attribute names, keyword argument names, strings and "
            "comments are not renamed)")
    return tuple(
        ExactAnchor(rel, pinned, start, end, old, new)
        for start, end in sorted(spans))


def mechanical_replace_exact(root: Path | str, file: str, old_text: str,
                             new_text: str, *, revision: str | None = None
                             ) -> ExactAnchor:
    """Exact whole-occurrence replacement (must occur exactly once)."""
    if not old_text:
        raise ReliabilityError("mechanical replace requires non-empty old_text")
    if old_text == new_text:
        raise ReliabilityError("mechanical replace is a no-op")
    root_resolved = Path(root).resolve()
    rel = fileio.normalise_rel(file)
    path = resolve_inside(root_resolved, rel)
    if path is None or not path.is_file():
        raise ReliabilityError(f"{rel}: file is missing or outside root")
    try:
        text, _style = fileio.read(path, errors="strict")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReliabilityError(f"{rel}: could not read text: {exc}") from exc
    current_rev = _sha256_text(text)
    if revision is not None and revision != current_rev:
        raise ReliabilityError(
            f"{rel}: stale revision for mechanical replace (expected "
            f"{revision[:12]}..., found {current_rev[:12]}...)")
    count = text.count(old_text)
    if count == 0:
        raise ReliabilityError(f"{rel}: exact text to replace was not found")
    if count > 1:
        raise ReliabilityError(
            f"{rel}: exact text to replace occurs {count} times; refusing "
            "ambiguous mechanical change")
    start = text.index(old_text)
    return ExactAnchor(rel, revision or current_rev, start,
                       start + len(old_text), old_text, new_text)


def _check_anchor_read_allowed(root_resolved: Path, rel: str, cfg) -> str:
    try:
        path = security.resolve_safe_path(root_resolved, rel)
    except security.SecurityError as exc:
        return f"refused: {exc}"
    if path.is_dir():
        return "this path is a directory, not a file"
    denial = security.permission_denial_for(
        cfg, action="edit", target=rel, root=root_resolved)
    if denial:
        return denial
    why = safety.is_protected(rel, cfg)
    if why:
        return f"refused: {why}"
    policy = getattr(cfg, "policy", None)
    allowed, sensitive_error = security.check_sensitive_write(
        root_resolved, rel, action="edit", policy=policy)
    if not allowed:
        return f"refused: {sensitive_error}"
    try:
        from .. import policy as policy_mod
        d = policy_mod.enforce(cfg, "write", rel, root=root_resolved)
        if d is not None and getattr(d, "decision", None) == "deny":
            return (f"denied by policy ({getattr(d, 'matched_rule', '?')}): "
                    f"{getattr(d, 'reason', '')}")
        refusal = security.resolve_quarantine_ask(d, "write", rel)
        if refusal:
            return f"refused: {refusal}"
    except Exception as exc:  # fail closed on policy errors
        return f"denied by policy: policy evaluation error: {exc}"
    return ""


def _overlap_error(rel: str, spans: list[tuple[int, int, str]]) -> str:
    ordered = sorted((s, e, label) for s, e, label in spans)
    prev_start = prev_end = -1
    prev_label = ""
    for start, end, label in ordered:
        if prev_end >= 0 and (
                start < prev_end
                or (start == prev_end
                    and (end == start or prev_end == prev_start))):
            return (f"{rel}: overlapping edits ({prev_label} and {label} "
                    "touch the same region); merge them or drop one")
        prev_start, prev_end, prev_label = start, end, label
    return ""


def _legacy_spans(rel: str, path: Path, group: list[Edit], cfg
                  ) -> list[tuple[int, int, str]]:
    """Character spans of legacy Edit blocks against the current file text."""
    try:
        original, _style = fileio.read(path, errors="strict")
    except (OSError, UnicodeDecodeError):
        return []
    spans: list[tuple[int, int, str]] = []
    for idx, e in enumerate(group, 1):
        label = f"block {idx}"
        if e.delete:
            spans.append((0, len(original), label))
            continue
        if not e.search.strip() and not _is_anchored(e):
            spans.append((0, len(original), label))
            continue
        if e.symbol or e.insert_after:
            hit = locate_symbol_span(path, e.symbol or e.insert_after,
                                     text=original)
            if hit is not None:
                ls = _line_span(original, hit[0], hit[1])
                if ls is not None:
                    spans.append((ls[0], ls[1], label))
            continue
        if e.lines:
            a, b = e.lines
            total = len(original.splitlines())
            if e.to_eof:
                b = max(total, a)
            clamped = _clamp_line_range(a, b, total)
            if clamped is not None:
                ls = _line_span(original, clamped[0], clamped[1])
                if ls is not None:
                    spans.append((ls[0], ls[1], label))
            continue
        if e.search.strip():
            span = locate(original, e.search, cfg, replacement=e.replace)
            if span is not None:
                spans.append((span.start, span.stop, label))
    return spans


# ---------------------------------------------------------------------------
# Supported-syntax gate
# ---------------------------------------------------------------------------
_PLAIN_TEXT_EXTS = frozenset({
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".log",
    ".ini", ".cfg", ".conf", ".env", ".gitignore",
})


def syntax_support(path: Path, text: str) -> tuple[bool, str | None]:
    """Return (supported, error) for a strict syntax check of ``text``.

    Python (stdlib ``ast``), JSON/TOML (stdlib), and tree-sitter languages when
    their grammar is available are supported. Plain documentation/text
    extensions are accepted without a code parser. Any other extension (or a
    tree-sitter language whose grammar cannot be loaded offline) is refused
    as an unsupported syntax check rather than applying unvalidated code.
    """
    suffix = Path(path).suffix.lower()
    if suffix == ".py":
        try:
            import ast
            ast.parse(text)
        except SyntaxError as exc:
            return True, f"a syntax error at line {exc.lineno}: {exc.msg}"
        except ValueError as exc:
            return True, f"a parse error: {exc}"
        return True, None
    if suffix == ".json":
        try:
            json.loads(text)
        except ValueError as exc:
            return True, f"a JSON syntax error: {exc}"
        return True, None
    if suffix == ".toml":
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            return True, f"a TOML syntax error: {exc}"
        return True, None
    if suffix in LANG_BY_EXT:
        from .. import chunker_ts
        if not chunker_ts.TS_AVAILABLE:
            return False, (
                f"unsupported syntax check for {Path(path).name}: "
                f"tree-sitter grammar for {suffix} is unavailable offline")
        try:
            bad, lineno = chunker_ts.has_syntax_error(
                text, LANG_BY_EXT[suffix])
        except TreeSitterUnavailableError:
            return False, (
                f"unsupported syntax check for {Path(path).name}: "
                f"tree-sitter grammar for {suffix} is unavailable offline")
        except RuntimeError as exc:
            if "tree-sitter" in str(exc).lower():
                return False, (
                    f"unsupported syntax check for {Path(path).name}: {exc}")
            return False, f"syntax check failed for {Path(path).name}: {exc}"
        except Exception as exc:
            return False, f"syntax check failed for {Path(path).name}: {exc}"
        if bad:
            return True, f"a syntax error near line {lineno}"
        return True, None
    if suffix in _PLAIN_TEXT_EXTS:
        return True, None
    label = suffix or "extensionless file"
    return False, (
        f"unsupported syntax check for {Path(path).name}: no syntax checker "
        f"is available for {label}")


# ---------------------------------------------------------------------------
# Staged edits, drift recheck, rollback and selective Undo
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class StagedFile:
    rel: str
    before_raw: bytes | None
    before_text: str
    after_text: str
    style: fileio.TextStyle
    diff: str
    deleted: bool = False


@dataclass
class StagedBatch:
    """A validated, not-yet-applied multi-file edit transaction."""

    root: Path
    entries: tuple[StagedFile, ...]
    results: tuple[Result, ...]
    compiled_edits: tuple[Edit, ...]
    cfg: object
    allowlist: set[str] | None
    backup: bool
    backup_dir: Path | None
    token: str = field(default_factory=lambda: uuid.uuid4().hex)
    state: str = "staged"

    def discard(self) -> None:
        if self.state == "staged":
            self.state = "discarded"

    def commit(self, *, cfg=None) -> list[Result]:
        """Apply the staged transaction with drift recheck and rollback.

        Rechecks every preimage byte-for-byte immediately before commit; if a
        file changed after staging, nothing is written and the newer user
        work is preserved. Applies through ``apply_edits_atomic`` (validating
        permission, scope, syntax, WAL snapshot and rollback again), catches
        cancellation or interruption to recover any prepared WAL record, and
        records a durable undo entry on success.
        """
        if self.state != "staged":
            return [Result(False, "*",
                           f"staged edit batch is {self.state}, not staged; "
                           "start a new stage_edits call")]
        root_resolved = self.root.resolve()
        use_cfg = self.cfg if cfg is None else cfg
        # Drift recheck: every staged preimage must match current bytes.
        drift: list[Result] = []
        for entry in self.entries:
            try:
                path = security.resolve_safe_path(root_resolved, entry.rel)
            except security.SecurityError as exc:
                drift.append(Result(False, entry.rel, f"refused: {exc}"))
                continue
            exists = path.is_file()
            current = path.read_bytes() if exists else None
            if current != entry.before_raw:
                drift.append(Result(
                    False, entry.rel,
                    "edit drift detected: this file changed after staging; "
                    "nothing was written and newer user work was preserved. "
                    "Re-read the file and stage the edit again."))
        if drift:
            self.state = "stale"
            return drift
        try:
            _undo_ledger_path(root_resolved)
        except ReliabilityError as exc:
            self.state = "failed"
            return [Result(False, "*", str(exc))]
        expected: dict[str, str] = {}
        for entry in self.entries:
            if entry.before_raw is not None:
                expected[entry.rel] = _sha256_text(entry.before_text)
        results: list[Result]
        try:
            results = apply_edits_atomic(
                self.root, list(self.compiled_edits),
                backup=self.backup, backup_dir=self.backup_dir, cfg=use_cfg,
                allowlist=self.allowlist,
                expected_sha256=expected or None,
                allow_whole_file=True)
        except BaseException as exc:  # cancellation/interruption
            try:
                from ..llm import CancelledError
            except Exception:  # pragma: no cover
                CancelledError = ()  # type: ignore[assignment]
            cancelled = isinstance(exc, CancelledError)
            restored = _recover_interrupted(root_resolved)
            self.state = "cancelled" if cancelled else "failed"
            if cancelled:
                msg = ("edit batch cancelled before application; no staged "
                       "changes were applied")
                if restored:
                    msg += (f" (recovered interrupted writes: "
                            f"{', '.join(sorted(restored))})")
                return [Result(False, "*", msg)]
            msg = (f"edit batch interrupted ({type(exc).__name__}: {exc}); "
                   "rolled back to the pre-staged state")
            if restored:
                msg += f" (recovered: {', '.join(sorted(restored))})"
            return [Result(False, "*", msg)]
        if not results or any(not r.ok for r in results):
            self.state = "failed"
            return results
        self.state = "committed"
        _record_undo_transaction(root_resolved, self.entries, results)
        return results


@dataclass(frozen=True)
class StageOutcome:
    ok: bool
    batch: StagedBatch | None
    errors: tuple[str, ...] = ()
    results: tuple[Result, ...] = ()


def _recover_interrupted(root_resolved: Path) -> list[str]:
    try:
        return list(journal.recover_atomic(root_resolved))
    except OSError:
        return []


def _entry_from_result(root_resolved: Path, r: Result) -> StagedFile | None:
    if not r.sha:
        return None
    path = resolve_inside(root_resolved, r.file)
    if path is None:
        return None
    before_raw = path.read_bytes() if path.is_file() else None
    style = fileio.detect(before_raw) if before_raw is not None \
        else fileio.TextStyle()
    return StagedFile(rel=r.file, before_raw=before_raw,
                      before_text=r.before, after_text=r.after, style=style,
                      diff=r.diff, deleted=r.deleted)


def _source_entry(root_resolved: Path, rel: str) -> StagedFile | None:
    path = resolve_inside(root_resolved, rel)
    if path is None or not path.is_file():
        return None
    raw = path.read_bytes()
    try:
        text, style = fileio.read(path, errors="strict")
    except (OSError, UnicodeDecodeError):
        return None
    return StagedFile(rel=rel, before_raw=raw, before_text=text, after_text="",
                      style=style,
                      diff=_unified_diff(text, "", f"a/{rel}", "/dev/null"),
                      deleted=True)


def stage_edits(root: Path | str, operations, *, cfg=None,
                allowlist: set[str] | None = None,
                expected_sha256: dict[str, str] | None = None,
                expected_scope: set[str] | list[str] | tuple[str, ...] | None = None,
                backup: bool = True, backup_dir: Path | str | None = None,
                require_supported_syntax: bool = True) -> StageOutcome:
    """Validate and stage operations without touching the filesystem.

    ``operations`` accepts legacy ``Edit`` blocks and/or revision-bound
    ``ExactAnchor`` / ``SymbolEdit`` operations (do not mix the two kinds on
    the same file). Staging checks path permissions, revisions, expected
    scope, overlapping edits, permissions/policy, syntax support and prepares
    the diff. Nothing is written until ``StagedBatch.commit()``.
    """
    root_path = Path(root)
    root_resolved = root_path.resolve()
    ops = list(operations or ())
    errors: list[str] = []
    if not ops:
        return StageOutcome(False, None,
                            ("no edit operations were provided",), ())
    for op in ops:
        if not isinstance(op, (Edit, ExactAnchor, SymbolEdit)):
            errors.append(
                f"unsupported edit operation type: {type(op).__name__}")
    if errors:
        return StageOutcome(False, None, tuple(errors), ())
    # Validate every target path consistently before reading or staging:
    # normalise `./` and reject `..` traversal/escapes via resolve_safe_path.
    for op in ops:
        rel = fileio.normalise_rel(op.file)
        if not rel:
            errors.append(f"{op.file!r}: empty edit target path")
            continue
        try:
            security.resolve_safe_path(root_resolved, rel)
        except security.SecurityError as exc:
            errors.append(f"{op.file}: refused: {exc}")
    if errors:
        return StageOutcome(False, None, tuple(errors), ())

    # Normalise and group: legacy Edit blocks vs revision-bound operations.
    legacy_by_file: dict[str, list[Edit]] = {}
    anchor_by_file: dict[str, list[object]] = {}
    for op in ops:
        rel = fileio.normalise_rel(op.file)
        if isinstance(op, Edit):
            legacy_by_file.setdefault(rel, []).append(
                replace(op, file=rel, span_verified=False))
        else:
            anchor_by_file.setdefault(rel, []).append(op)
    for rel in sorted(set(legacy_by_file) & set(anchor_by_file)):
        errors.append(
            f"{rel}: cannot mix legacy Edit blocks and revision-bound "
            "anchor/symbol operations in the same staged file")
    if errors:
        return StageOutcome(False, None, tuple(errors), ())

    # Explicit expected revisions: check before anything else.
    for raw_rel, wanted in (expected_sha256 or {}).items():
        rel = fileio.normalise_rel(raw_rel)
        try:
            path = security.resolve_safe_path(root_resolved, rel)
        except security.SecurityError as exc:
            errors.append(f"{rel}: refused: {exc}")
            continue
        if not path.is_file():
            errors.append(
                f"{rel}: stale revision: expected_sha256 file is missing")
            continue
        data = path.read_bytes()
        if not _sha_matches(data, wanted):
            found = _normalised_sha_from_bytes(data)
            errors.append(
                f"{rel}: stale revision: expected {str(wanted)[:12]}... but "
                f"found {found[:12]}...; re-read and refresh the edit")
    if errors:
        return StageOutcome(False, None, tuple(errors), ())

    compiled_by_anchor_rel: dict[str, Edit] = {}
    for rel, aops in anchor_by_file.items():
        refusal = malformed_write_path_refusal(rel, verb="edit")
        if refusal:
            errors.append(refusal)
            continue
        refusal = _check_anchor_read_allowed(root_resolved, rel, cfg)
        if refusal:
            errors.append(f"{rel}: {refusal}")
            continue
        path = resolve_inside(root_resolved, rel)
        if path is None or not path.is_file():
            errors.append(f"{rel}: anchor/symbol edit requires an existing "
                          "file inside the project root")
            continue
        try:
            text, _style = fileio.read(path, errors="strict")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{rel}: could not read file: {exc}")
            continue
        current_rev = _sha256_text(text)
        resolved_edits: list[tuple[int, int, str, str]] = []
        for idx, op in enumerate(aops, 1):
            kind_label = (f"ExactAnchor#{idx}" if isinstance(op, ExactAnchor)
                          else f"SymbolEdit#{idx}({getattr(op, 'symbol', '')})")
            label = f"operation {idx} [{kind_label}]"
            if op.revision != current_rev:
                errors.append(
                    f"{rel}: stale anchor: {label} was pinned to revision "
                    f"{str(op.revision)[:12]}... but the file is now at "
                    f"{current_rev[:12]}...; re-read and refresh evidence")
                break
            if isinstance(op, ExactAnchor):
                start, end = int(op.start), int(op.end)
                if start < 0 or end < start or end > len(text):
                    errors.append(
                        f"{rel}: {label} exact anchor span {start}-{end} is "
                        f"out of bounds for {len(text)} character(s)")
                    break
                if text[start:end] != op.expected:
                    errors.append(
                        f"{rel}: {label} exact anchor text does not match "
                        f"offset {start}-{end} (stale anchor); re-read the "
                        "file and refresh the anchor")
                    break
                if op.replacement == op.expected:
                    errors.append(f"{rel}: {label} is a no-op edit")
                    break
                resolved_edits.append(
                    (start, end, op.replacement, kind_label))
            else:
                span, why = _symbol_edit_span(path, op, text)
                if span is None:
                    errors.append(f"{rel}: {label}: {why}")
                    break
                cs, ce, repl = span
                resolved_edits.append((cs, ce, repl, kind_label))
        if errors:
            continue
        overlap = _overlap_error(
            rel, [(start, end, kind) for start, end, _repl, kind
                  in resolved_edits])
        if overlap:
            errors.append(overlap)
            continue
        final = text
        for start, end, repl, _kind in sorted(
                resolved_edits, key=lambda t: (-t[0], -t[1])):
            final = final[:start] + repl + final[end:]
        if final == text:
            errors.append(f"{rel}: edits change no bytes (net no-op)")
            continue
        compiled_by_anchor_rel[rel] = Edit(
            rel, "", final, exact=True, whole_file=True, span_verified=True)

    # Legacy blocks: detect overlapping target spans on the original file.
    for rel, group in legacy_by_file.items():
        path = resolve_inside(root_resolved, rel)
        if path is None or not path.is_file():
            continue
        overlap = _overlap_error(rel, _legacy_spans(rel, path, group, cfg))
        if overlap:
            errors.append(overlap)
    if errors:
        return StageOutcome(False, None, tuple(errors), ())

    # Preserve caller operation order when compiling the final edit list.
    compiled: list[Edit] = []
    seen_anchor: set[str] = set()
    for op in ops:
        rel = fileio.normalise_rel(op.file)
        if isinstance(op, Edit):
            compiled.append(replace(op, file=rel, span_verified=False))
        elif rel not in seen_anchor:
            seen_anchor.add(rel)
            compiled.append(compiled_by_anchor_rel[rel])

    dry = apply_edits(root_path, compiled, backup=False, dry_run=True,
                      cfg=cfg, allowlist=allowlist)
    failed = [r for r in dry if not r.ok]
    if failed:
        for r in failed:
            errors.append(f"{r.file}: {r.message}")
        return StageOutcome(False, None, tuple(errors), tuple(dry))
    for r in dry:
        if not r.sha:
            errors.append(
                f"{r.file}: no change staged ({r.message or 'no-op edit'})")

    # Expected scope covers every touched path, including renames and creates.
    touched_order: list[str] = []
    seen_touched: set[str] = set()
    for r in dry:
        if not r.sha:
            continue
        for rel in (r.file, *getattr(r, "renames_from", ())):
            if rel not in seen_touched:
                seen_touched.add(rel)
                touched_order.append(rel)
    if expected_scope is not None:
        case_sensitive = fileio.is_path_case_sensitive(root_resolved)
        scope = {fileio.path_key(p, case_sensitive=case_sensitive)
                 for p in expected_scope}
        for rel in touched_order:
            if fileio.path_key(rel, case_sensitive=case_sensitive) not in scope:
                errors.append(
                    f"{rel}: edit target is outside the expected scope")

    # Strict supported-syntax gate for every resulting file.
    if require_supported_syntax:
        for r in dry:
            if not r.sha or r.deleted:
                continue
            path = resolve_inside(root_resolved, r.file)
            if path is None:
                continue
            supported, syn_err = syntax_support(path, r.after)
            if not supported:
                errors.append(f"{r.file}: {syn_err}; refusing to apply")
            elif syn_err:
                errors.append(f"{r.file}: edit produced {syn_err}; not applied")

    if errors:
        return StageOutcome(False, None, tuple(errors), tuple(dry))

    entries: list[StagedFile] = []
    entry_by_rel: dict[str, StagedFile] = {}
    for r in dry:
        entry = _entry_from_result(root_resolved, r)
        if entry is None:
            errors.append(f"{r.file}: could not stage preimage")
            continue
        entries.append(entry)
        entry_by_rel[entry.rel] = entry
        for src in getattr(r, "renames_from", ()):
            if src in entry_by_rel:
                continue
            src_entry = _source_entry(root_resolved, src)
            if src_entry is None:
                errors.append(f"{src}: could not stage rename source preimage")
                continue
            entries.append(src_entry)
            entry_by_rel[src] = src_entry
    if errors:
        return StageOutcome(False, None, tuple(errors), tuple(dry))
    batch = StagedBatch(
        root=root_path, entries=tuple(entries), results=tuple(dry),
        compiled_edits=tuple(compiled), cfg=cfg, allowlist=allowlist,
        backup=backup,
        backup_dir=Path(backup_dir) if backup_dir is not None else None)
    return StageOutcome(True, batch, (), tuple(dry))


# ---------------------------------------------------------------------------
# Durable selective Undo ledger
# ---------------------------------------------------------------------------
def _refuse_symlink_components(root_resolved: Path, parts,
                               *, label: str) -> Path:
    current = Path(root_resolved)
    for part in parts:
        if part in ("", ".", ".."):
            raise ReliabilityError(
                f"refusing {label}: invalid path component {part!r}")
        current = current / part
        if current.is_symlink() or security.is_junction_or_reparse(current):
            raise ReliabilityError(
                f"refusing {label} through symlink/junction: {current}")
    return current


def _undo_ledger_path(root_resolved: Path) -> Path:
    root_res = Path(root_resolved).resolve()
    state = Path(instance_paths.project_state_dir(root_res))
    if not state.is_absolute():
        state = root_res / state
    try:
        rel_state = state.relative_to(root_res)
    except ValueError as exc:
        raise ReliabilityError(
            "refusing edit undo ledger outside project root: "
            f"{state}") from exc
    state_dir = _refuse_symlink_components(
        root_res, rel_state.parts, label="edit undo ledger")
    try:
        state_dir.resolve(strict=False).relative_to(root_res)
    except (OSError, ValueError) as exc:
        raise ReliabilityError(
            f"refusing edit undo ledger escape: {state}") from exc
    ledger = state_dir / "edit_undo.json"
    if ledger.is_symlink() or security.is_junction_or_reparse(ledger):
        raise ReliabilityError(
            f"refusing edit undo ledger through symlink/junction: {ledger}")
    return ledger


def _safe_undo_target(root_resolved: Path, rel: str
                      ) -> tuple[Path | None, str]:
    raw = fileio.normalise_rel(rel)
    if not raw:
        return None, "refusing edit undo target: empty path"
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or (len(posix) >= 2 and posix[1] == ":"):
        return None, "refusing edit undo target outside project root"
    parts = posix.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None, "refusing edit undo target with traversal component"
    try:
        path = _refuse_symlink_components(
            root_resolved, tuple(parts), label="edit undo target")
        path.resolve(strict=False).relative_to(Path(root_resolved).resolve())
    except (ReliabilityError, OSError, ValueError) as exc:
        return None, str(exc)
    return path, ""


def _load_undo_ledger(root_resolved: Path) -> dict:
    path = _undo_ledger_path(root_resolved)
    if not path.is_file():
        return {"version": 1, "transactions": []}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {"version": 1, "transactions": []}
    if not isinstance(obj, dict) or not isinstance(obj.get("transactions"),
                                                   list):
        return {"version": 1, "transactions": []}
    return obj


def _write_undo_ledger(root_resolved: Path, ledger: dict) -> None:
    path = _undo_ledger_path(root_resolved)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Re-check after mkdir so a symlink swapped in cannot redirect the write.
    path = _undo_ledger_path(root_resolved)
    data = (json.dumps(ledger, ensure_ascii=True, separators=(",", ":"))
            + "\n").encode("utf-8")
    journal._durable_write_bytes(path, data)


def _record_undo_transaction(root_resolved: Path, entries,
                             results) -> str:
    root_safe = root_resolved.resolve()
    # Guard the ledger path before touching the atomic lock (creating
    # .pedacito/atomic through a symlinked .pedacito must not happen).
    _undo_ledger_path(root_safe)
    records: list[dict] = []
    for entry in entries:
        path, _why = _safe_undo_target(root_safe, entry.rel)
        if path is None:
            continue
        post_raw = path.read_bytes() if path.is_file() else None
        records.append({
            "rel": entry.rel,
            "preimage_b64": (base64.b64encode(entry.before_raw).decode("ascii")
                             if entry.before_raw is not None else None),
            "post_exists": post_raw is not None,
            "post_sha256": (hashlib.sha256(post_raw).hexdigest()
                            if post_raw is not None else ""),
        })
    tx_id = uuid.uuid4().hex
    with journal._atomic_lock(root_safe):
        _undo_ledger_path(root_safe)
        ledger = _load_undo_ledger(root_safe)
        ledger.setdefault("transactions", []).append({
            "id": tx_id,
            "files": records,
            "undone": [],
        })
        # Keep a bounded recent history.
        ledger["transactions"] = ledger["transactions"][-30:]
        _write_undo_ledger(root_safe, ledger)
    return tx_id


@dataclass(frozen=True)
class UndoReport:
    transaction_id: str = ""
    restored: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and not self.skipped


def selective_undo(root: Path | str, *, tx_id: str | None = None,
                   files: list[str] | tuple[str, ...] | set[str] | None = None
                   ) -> UndoReport:
    """Undo selected files from one recorded edit transaction.

    A file is restored only when its current raw bytes still match the
    transaction's postimage hash. A file with newer user edits, or a target
    reached through any symlink/junction component, is skipped and left
    untouched; other selected files still undo cleanly. The undo ledger is
    guarded against symlinked ``.pedacito`` / ``edit_undo.json`` escapes and
    updated under the per-root atomic lock with a durable fsync write.
    """
    root_resolved = Path(root).resolve()
    try:
        _undo_ledger_path(root_resolved)
    except ReliabilityError as exc:
        return UndoReport(error=str(exc))
    with journal._atomic_lock(root_resolved):
        try:
            _undo_ledger_path(root_resolved)
        except ReliabilityError as exc:
            return UndoReport(error=str(exc))
        ledger = _load_undo_ledger(root_resolved)
        transactions = ledger.get("transactions") or []
        tx = None
        if tx_id:
            tx = next((t for t in transactions
                       if isinstance(t, dict) and t.get("id") == tx_id), None)
        elif transactions:
            tx = (transactions[-1]
                  if isinstance(transactions[-1], dict) else None)
        if tx is None or not isinstance(tx.get("files"), list):
            return UndoReport(transaction_id=tx_id or "",
                              error="no recorded edit transaction found")
        tx_key = str(tx.get("id") or "")
        records = [r for r in tx["files"] if isinstance(r, dict)
                   and isinstance(r.get("rel"), str)]
        by_rel = {r["rel"]: r for r in records}
        if files is None:
            selected = [r["rel"] for r in records]
        else:
            selected = [fileio.normalise_rel(f) for f in files]
        restored: list[str] = []
        removed: list[str] = []
        skipped: list[tuple[str, str]] = []
        undone = set(tx.get("undone") or [])
        for rel in selected:
            record = by_rel.get(rel)
            if record is None:
                skipped.append((rel, "not part of this edit transaction"))
                continue
            if rel in undone:
                skipped.append((rel, "already undone"))
                continue
            path, why = _safe_undo_target(root_resolved, rel)
            if path is None:
                skipped.append((rel, why))
                continue
            current = path.read_bytes() if path.is_file() else None
            current_sha = (hashlib.sha256(current).hexdigest()
                           if current is not None else "")
            expected_exists = bool(record.get("post_exists"))
            expected_sha = str(record.get("post_sha256") or "")
            if ((current is not None) != expected_exists
                    or current_sha != expected_sha):
                skipped.append((
                    rel,
                    "file has newer user edits (or changed since the edit); "
                    "skipped to avoid overwriting newer work"))
                continue
            pre_b64 = record.get("preimage_b64")
            try:
                if pre_b64 is None:
                    if path.is_file() or path.is_symlink():
                        path.unlink()
                    removed.append(rel)
                else:
                    # Re-check right before writing/unlinking.
                    path, why = _safe_undo_target(root_resolved, rel)
                    if path is None:
                        skipped.append((rel, why))
                        continue
                    data = base64.b64decode(str(pre_b64).encode("ascii"))
                    fileio.write_bytes(path, data)
                    restored.append(rel)
            except (OSError, ValueError) as exc:
                skipped.append((rel, f"undo failed: {exc}"))
                continue
            undone.add(rel)
        tx["undone"] = sorted(undone)
        if all(str(r.get("rel")) in undone for r in records):
            ledger["transactions"] = [t for t in transactions
                                      if t is not tx]
        _write_undo_ledger(root_resolved, ledger)
        return UndoReport(transaction_id=tx_key, restored=tuple(restored),
                          removed=tuple(removed), skipped=tuple(skipped))


# ---------------------------------------------------------------------------
# Measured edit-method selection
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class EditMethodStats:
    """Measured outcomes for one edit method on matched tasks."""

    attempts: int = 0
    verified_solves: int = 0
    format_failures: int = 0
    anchor_failures: int = 0
    wrong_edits: int = 0
    interventions: int = 0
    elapsed_seconds: float = 0.0
    repeat_rates: tuple[float, ...] = ()

    @property
    def verified_rate(self) -> float:
        if self.attempts <= 0:
            return 0.0
        return self.verified_solves / self.attempts

    def to_dict(self) -> dict:
        return {
            "attempts": self.attempts,
            "verified_solves": self.verified_solves,
            "verified_rate": self.verified_rate,
            "format_failures": self.format_failures,
            "anchor_failures": self.anchor_failures,
            "wrong_edits": self.wrong_edits,
            "interventions": self.interventions,
            "elapsed_seconds": self.elapsed_seconds,
            "repeat_rates": list(self.repeat_rates),
        }


@dataclass(frozen=True)
class MethodDecision:
    method: str
    baseline: str
    promoted: bool
    reason: str
    measured: bool = False


def select_edit_method(capability: dict[str, EditMethodStats] | None, *,
                       task_kind: str = "general",
                       baseline: str = "search_replace",
                       min_attempts: int = 3, repeatable: bool = True,
                       other_tiers: dict[str, dict[str, EditMethodStats]]
                       | None = None,
                       require_other_tier_clear: bool = False
                       ) -> MethodDecision:
    """Pick an edit method from measured capability, defaulting safely.

    A deterministic mechanical task uses ``mechanical`` when requested. For
    measured promotion, a candidate must have at least ``min_attempts``
    attempts, a strictly higher verified solve rate than the baseline, no
    more wrong edits than the baseline, and (when ``repeatable``) at least two
    paired repeat rates whose minimum exceeds every baseline repeat rate.
    Any supplied other-tier evidence showing a lower verified rate or more
    wrong edits blocks promotion, so a 4B gain cannot hide a larger-tier
    regression. Absent or inconclusive evidence keeps the baseline.
    """
    if task_kind in ("mechanical", "mechanical_rename", "mechanical_exact"):
        return MethodDecision("mechanical", baseline, False,
                              "deterministic mechanical operation", True)
    if not capability:
        return MethodDecision(baseline, baseline, False,
                              "no measured capability; keeping baseline",
                              False)
    base = capability.get(baseline)
    if base is None or base.attempts <= 0:
        return MethodDecision(baseline, baseline, False,
                              "baseline method has no measured attempts; "
                              "keeping baseline", False)
    base_rate = base.verified_rate
    base_repeats = base.repeat_rates or (base_rate,)
    eligible: list[tuple[float, int, str]] = []
    reasons: list[str] = []
    for method in EDIT_METHODS:
        if method == baseline:
            continue
        stats = capability.get(method)
        if stats is None or stats.attempts < min_attempts:
            if stats is not None:
                reasons.append(f"{method}: insufficient measured attempts")
            continue
        if stats.wrong_edits > base.wrong_edits:
            reasons.append(f"{method}: increases wrong edits")
            continue
        if stats.verified_rate <= base_rate:
            reasons.append(f"{method}: no verified-solve improvement")
            continue
        if repeatable:
            if len(stats.repeat_rates) < 2:
                reasons.append(f"{method}: improvement not repeatable "
                               "(needs >= 2 paired repeats)")
                continue
            if min(stats.repeat_rates) <= max(base_repeats):
                reasons.append(f"{method}: repeat rates do not beat the "
                               "baseline repeatably")
                continue
        tier_bad = False
        for tier_name, tier_stats in (other_tiers or {}).items():
            cand_tier = tier_stats.get(method)
            base_tier = tier_stats.get(baseline)
            if cand_tier is None:
                if require_other_tier_clear:
                    reasons.append(f"{method}: missing {tier_name} evidence")
                    tier_bad = True
                    break
                continue
            if base_tier is None or base_tier.attempts <= 0:
                if require_other_tier_clear:
                    reasons.append(f"{method}: missing {tier_name} baseline "
                                   "evidence")
                    tier_bad = True
                    break
                continue
            if (cand_tier.wrong_edits > base_tier.wrong_edits
                    or cand_tier.verified_rate < base_tier.verified_rate):
                reasons.append(f"{method}: regresses measured tier "
                               f"{tier_name}")
                tier_bad = True
                break
        if tier_bad:
            continue
        order = EDIT_METHODS.index(method)
        eligible.append((stats.verified_rate, -order, method))
    if not eligible:
        detail = "; ".join(reasons) if reasons else "no candidate measured"
        return MethodDecision(baseline, baseline, False,
                              f"keeping baseline {baseline}: {detail}", True)
    eligible.sort(reverse=True)
    rate, _neg_order, best = eligible[0]
    return MethodDecision(
        best, baseline, True,
        f"promoted {best} over {baseline}: verified solve rate "
        f"{rate:.3f} vs {base_rate:.3f}, no increased wrong edits, "
        "repeatable, no measured larger-tier regression", True)
