from __future__ import annotations

import copy
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import fileio
from .. import i18n
from .common import (Finding, _edit_evidence_text, _prose, _same_file, _spans_overlap)
def _localized(key: str, fallback: str, **kwargs) -> str:
    """`i18n.t(key)` with an English fallback when a catalog lacks the key."""
    try:
        text = i18n.t(key, **kwargs)
    except Exception:
        text = key
    if text == key:
        try:
            return fallback.format(**kwargs) if kwargs else fallback
        except (KeyError, ValueError):
            return fallback
    return text


# ----------------------------------------------------- requirement ledger
_REQ_SPLIT_RE = re.compile(
    r"(?:\n\s*(?:[-*]|\d+[.)])\s+|;\s+|\.\s+(?=[A-Z])|,?\s+and then\s+|"
    r",?\s+and\s+(?=(?:also\s+)?(?:add|make|fix|update|change|remove|rename|"
    r"create|write|ensure|check|handle|support|use|return|move|delete|"
    r"implement|show|print|log|replace|restyle|redesign|style|insert|"
    r"position|reorder|align|center|swap|convert|keep|preserve)\b)|"
    r",?\s+then\s+)", re.IGNORECASE)

# A comma-separated list of visual edits ("remove X, move Y, add Z") is
# several requirements even without "and" before each verb. This split only
# applies to a brief that already looks like page/layout work or quotes the
# exact copy; without that signal a compound code sentence ("..., pass
# onPlay to buildTransport, add presets, and drop...") is ONE requirement.
_REQ_COMMA_SPLIT_RE = re.compile(
    r",\s+(?=(?:also\s+)?(?:add|move|remove|replace|restyle|redesign|style|"
    r"insert|position|reorder|align|center|swap|convert|keep|preserve|"
    r"make|update|change|edit|modify|create)\b)", re.IGNORECASE)
_WEB_LAYOUT_TEXT_RE = re.compile(
    r"\b(?:html|css|stylesheet|website|webpage|web page|landing page|"
    r"personal site|bio|portfolio|layout|hero|card|theme|styling|restyle|"
    r"redesign|sub\s*heading|subheading|heading|links?|navbar|footer)\b",
    re.IGNORECASE)

# A lead-in preamble introduces the list of requirements; it is not R1. The
# colon-terminated forms were already dropped, but "please implement the
# following" / "you need to update the app so that" without a colon still ate
# the first slot and shifted every R-number (consolidated follow-up, item 2).
# Both a lead-in head AND an introduction tail are required so a real clause
# ("Fix the button below") is never mistaken for a preamble.
_PREAMBLE_HEAD_RE = re.compile(
    r"^(?:in this (?:repository|repo|project|codebase)\b[,:-]?\s*"
    r"|(?:please|kindly)\b\s*"
    r"|you (?:need|have|must|should|want) to\b\s*"
    r"|your task is to\b\s*"
    r"|(?:we|i) (?:need|want) you to\b\s*)", re.IGNORECASE)
_PREAMBLE_TAIL_RE = re.compile(
    r"\b(?:the following|as follows|so that|"
    r"these (?:changes|requirements|items|steps|tasks))\s*:?\s*$",
    re.IGNORECASE)
_PREAMBLE_BARE_RE = re.compile(
    r"^(?:please\s+|kindly\s+)?(?:implement|do|perform|complete|carry out|"
    r"make|apply)\s+(?:the following|all of the following|these)\b",
    re.IGNORECASE)


def _strip_lead_preamble(clauses: list[str]) -> list[str]:
    """Drop leading list-introduction clauses before R-numbering. Only when
    concrete clauses follow: a lone introduction IS the task."""
    out = list(clauses)
    while len(out) > 1:
        head = out[0].strip()
        intro = (_PREAMBLE_HEAD_RE.match(head)
                 and _PREAMBLE_TAIL_RE.search(head)) \
            or _PREAMBLE_BARE_RE.match(head)
        if not intro:
            break
        out.pop(0)
    return out
# A sentence-boundary dot that actually belongs to an abbreviation ("e.g.",
# "i.e.", "etc.") is not a clause boundary: "handle errors, i.e. Check the
# inputs" used to split into "...i.e" + "Check the inputs" (consolidated
# sweep, BUG-204/212). The trailing dot is part of the match, so the prefix
# up to and including it must end in one of these.
_REQ_ABBREV_RE = re.compile(
    r"\b(?:e\.g|i\.e|etc|vs|cf|viz|ibid|Mr|Mrs|Ms|Dr|Prof|approx|No)\.$",
    re.IGNORECASE)


def _split_clauses(text: str) -> list[tuple[str, bool]]:
    """Split task text at clause boundaries that sit at bracket depth zero,
    returning ``(clause, hard)`` pairs.

    The old `_REQ_SPLIT_RE.split` cut at every `;` -- including one inside a
    parenthetical ("(sharps allowed; return null for bad input)"), which
    became two plan tasks and a phantom coverage clause (BUG-202). Track
    ()/[]/{} depth and double/back quotes so a boundary inside them is text,
    not a split point. Single quotes are left alone: apostrophes in prose
    ("the model's output") are far commoner than single-quoted strings.

    `hard` marks a clause that begins at an explicit bullet/numbered marker
    (or the very first clause). A bulleted list is the author saying "these
    are separate requirements", so a hard clause is never merged into the one
    before it even when its verb is not in our list ("document it in the
    README"). Only soft-boundary fragments (a `;`, a `.`, an `and then`) are
    candidates for the verbless-continuation merge."""
    parts: list[tuple[str, bool]] = []
    depth = 0
    quote = ""
    start = i = 0
    n = len(text)
    hard = True                       # the first clause stands on its own
    # Only a visual/page brief (or one that quotes the exact copy) gets the
    # comma-separated-imperative split. A code sentence that happens to list
    # arguments with commas must stay one requirement.
    allow_comma = bool(_quoted_literals(text)
                       or _WEB_LAYOUT_TEXT_RE.search(text))
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0:
            m = _REQ_SPLIT_RE.match(text, i)
            if m is None and allow_comma:
                m = _REQ_COMMA_SPLIT_RE.match(text, i)
            if m is not None and m.end() > i:
                if m.group(0).startswith(".") and \
                        _REQ_ABBREV_RE.search(text[:m.start() + 1]):
                    i += 1          # "e.g." / "i.e." -- text, not a boundary
                    continue
                parts.append((text[start:m.start()], hard))
                hard = bool(re.match(r"\n\s*(?:[-*]|\d+[.)])\s+", m.group(0)))
                i = start = m.end()
                continue
        i += 1
    parts.append((text[start:], hard))
    return parts
_VERBS = {"add", "make", "fix", "update", "change", "remove", "rename", "create",
          "write", "ensure", "check", "handle", "support", "use", "return",
          "move", "delete", "implement", "show", "print", "log", "should",
          "must", "also", "please", "when", "with", "that", "this", "into",
          "from", "have", "make", "need", "the", "and", "for", "all", "any",
          "each", "every", "not", "does", "will", "would", "then", "than",
          "your", "our", "its", "are", "can", "get", "set", "new", "old"}
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")
# An identifier-like term (snake_case, dotted/path, a digit, or camelCase) is
# the distinctive evidence a clause is about; plain prose words are not. Used
# to keep the tail of a long compound clause in the ledger (BUG-328) and to
# attribute a hunk to the clause it actually serves (BUG-305/330).
_IDENT_TERM_RE = re.compile(r"[_./]|\d|[a-z][A-Z]")
# Generic words that match almost any edit and must not, on their own, tie a
# hunk to a clause (the all-to-all provenance of BUG-305/330).
_GENERIC_TERMS = frozenset({
    "test", "tests", "testing", "public", "private", "code", "file", "files",
    "function", "functions", "method", "methods", "class", "classes", "module",
    "modules", "import", "imports", "export", "exports", "return", "returns",
    "value", "values", "data", "node", "nodes", "name", "names", "type",
    "types", "line", "lines", "page", "app", "application", "project",
    "signature", "signatures", "unit", "units", "npm", "pass", "fail",
    # Common edit verbs and failure nouns match almost any hunk; on their own
    # they are not provenance evidence (consolidated sweep, BUG-203/223).
    "update", "updates", "error", "errors", "fix", "fixes", "change",
    "changes", "ensure", "ensures", "handle", "handles", "support",
    "supports", "using", "work", "works", "working",
})

# Requirement evidence state machine. An edit requirement has to
# travel UNLOCATED -> LOCATED -> READ -> EDITED -> VERIFIED; an investigation /
# explain requirement travels UNLOCATED -> (LOCATED) -> READ -> REPORTED. A
# search/find/outline result supplies LOCATED evidence, a displayed read span
# supplies READ, a clean patch supplies EDITED/VERIFIED, and prose supplies
# REPORTED. The tracker is cheap (no model calls) and monotonic.
REQ_UNLOCATED = "UNLOCATED"
REQ_LOCATED = "LOCATED"
REQ_READ = "READ"
REQ_EDITED = "EDITED"
REQ_VERIFIED = "VERIFIED"
REQ_REPORTED = "REPORTED"

# Short aliases so callers can spell a state the way the plan does.
UNLOCATED = REQ_UNLOCATED
LOCATED = REQ_LOCATED
READ = REQ_READ
EDITED = REQ_EDITED
VERIFIED = REQ_VERIFIED
REPORTED = REQ_REPORTED

_REQ_ORDER = {
    REQ_UNLOCATED: 0, REQ_LOCATED: 1, REQ_READ: 2,
    REQ_EDITED: 3, REQ_REPORTED: 3, REQ_VERIFIED: 4,
}
_REQ_EDIT_RE = re.compile(
    r"\b(?:add|make|fix|update|change|remove|rename|create|write|ensure|"
    r"handle|support|use|return|move|delete|implement|refactor|replace|"
    r"edit|modify|adjust|correct|bump|upgrade|migrate|introduce|apply|"
    r"keep|allow|accept|raise|lower|increase|decrease|reduce|extend|"
    r"prevent|avoid|guard|validate|normalize|normalise|convert|switch|"
    r"wire|hook|register|append|insert|set)\b", re.IGNORECASE)
_REQ_REPORT_RE = re.compile(
    r"\b(?:explain|describe|summari[sz]e|investigate|trace|find|locate|"
    r"identify|report|why|how|what|where|which|who|tell|show|list|answer|"
    r"determine|clarify|review|audit)\b|\?", re.IGNORECASE)
_REQ_LOCATION_RE = re.compile(
    r"(?<![\w/.-])([A-Za-z0-9_./\\-]+\.[A-Za-z0-9_]{1,8}):(\d+)"
    r"(?:-(\d+))?")

# Literal text the task asks to insert, remove or replace. Double quotes and
# backticks are unambiguous; single quotes are only a literal when they wrap
# a phrase (so an apostrophe in "Here's" is never mistaken for a delimiter).
_QUOTED_LITERAL_RES = (
    re.compile(r'"([^"\n]{2,300})"'),
    re.compile(r"`([^`\n]{2,300})`"),
    re.compile(r"(?<![\w])'([^'\n]{3,300})'(?![\w])"),
)
_REMOVE_LITERAL_RE = re.compile(
    # "replace X with \"Y\"" INSERTS Y; only a genuine removal verb makes the
    # quoted copy something that must be GONE from the final page.
    r"\b(?:remove|delete|drop|erase|omit|take out|get rid of)\b",
    re.IGNORECASE)


def _quoted_literals(text: str) -> list[str]:
    """Every literal quoted in `text`, in order, without duplicates.

    A multi-clause layout brief carries its exact copy in quotes ("Here's a
    bit about me...", "Our Mission"). Those are the only parts of the request
    that can be checked verbatim against the edited file, so they are kept
    whole instead of being lost in the generic word bag.
    """
    out: list[str] = []
    for rx in _QUOTED_LITERAL_RES:
        for m in rx.finditer(text or ""):
            lit = m.group(1).strip()
            if len(lit) >= 2 and lit not in out:
                out.append(lit)
    return out


_REPLACE_VERB_RE = re.compile(r"\breplace\b", re.IGNORECASE)
_REPLACE_GAP_RE = re.compile(r"^[\s,]*(?:with|by)\b", re.IGNORECASE)


def _replace_pairs(text: str) -> tuple[list[str], list[str]]:
    """The (from, to) quoted copy of every `replace "X" with "Y"` pair.

    Only the explicit "replace" verb qualifies: "change"/"rename" do not
    say which side is the old copy. The verb must sit OUTSIDE quoted copy,
    the from-side is the first quote after it and the to-side the next,
    joined by a short "with"/"by" gap -- so `replace the bio text with
    "new"` (an unquoted from-side) stays a plain insertion (BUG-009)."""
    spans: list[tuple[int, int, str]] = []
    for rx in _QUOTED_LITERAL_RES:
        for m in rx.finditer(text or ""):
            lit = m.group(1).strip()
            if len(lit) >= 2:
                spans.append((m.start(), m.end(), lit))
    spans.sort(key=lambda s: (s[0], s[0] - s[1]))
    ordered: list[tuple[int, int, str]] = []
    end = -1
    for s, e, lit in spans:
        if s >= end:            # a quote inside a wider quoted run is copy
            ordered.append((s, e, lit))
            end = e
    froms: list[str] = []
    tos: list[str] = []
    for vm in _REPLACE_VERB_RE.finditer(text or ""):
        if any(s <= vm.start() < e for s, e, _lit in ordered):
            continue
        after = [sp for sp in ordered if sp[0] >= vm.end()]
        if len(after) < 2:
            continue
        (_s1, e1, lit1), (s2, _e2, lit2) = after[0], after[1]
        gap = text[e1:s2]
        if lit1 != lit2 and len(gap) <= 40 and _REPLACE_GAP_RE.match(gap):
            if lit1 not in froms:
                froms.append(lit1)
            if lit2 not in tos:
                tos.append(lit2)
    return froms, tos


def _norm_copy(text: str) -> str:
    """Quote/whitespace-normalised copy for literal comparison (BUG-002): curly
    quotes/dashes fold to their ASCII forms and runs of whitespace collapse, so
    a page carrying ``Here’s`` or a double space still satisfies a clause that
    quotes ``Here's``. Content words are untouched -- an insertion stays exact
    (fuzzy stem tolerance remains removal-only)."""
    folded = (text or "")
    for a, b in (("\u2018", "'"), ("\u2019", "'"), ("\u201c", '"'),
                 ("\u201d", '"'), ("\u2013", "-"), ("\u2014", "-"),
                 ("\u00a0", " ")):
        folded = folded.replace(a, b)
    return " ".join(folded.split())


def _literal_in(text: str, literal: str) -> bool:
    """True when `literal` appears in `text` (HTML entities normalised, and
    quote/whitespace variants folded -- BUG-002)."""
    if not literal:
        return False
    if literal in (text or ""):
        return True
    try:
        import html
        if literal in html.unescape(text or ""):
            return True
    except Exception:
        pass
    norm = _norm_copy(literal)
    return bool(norm) and norm in _norm_copy(text)


# A removal clause quotes the copy from memory ("remove the 'lifelong tinker'
# tagline") while the page carries an inflected, punctuation-shifted form
# ("Consultant, builder, and lifelong tinkerer."). Exact substring matching
# declared that removal done with the text still on the page. Token matching
# tolerates inserted stopwords and a bounded stem difference -- for REMOVAL
# checks only: an insertion stays exact, so a missing quote is never excused
# by a near neighbour.
_COPY_STOPWORDS = frozenset({
    "a", "an", "and", "the", "of", "or", "to", "in", "on", "at", "by",
    "for", "with", "as", "is", "it", "its", "be", "been", "am", "are",
})


def _copy_tokens(text: str) -> list[str]:
    """Lowercased word tokens of `text`, punctuation dropped."""
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _copy_token_match(a: str, b: str) -> bool:
    """One literal token against one file token: exact, or a bounded prefix
    (stem tolerance: "tinker" ~ "tinkerer"). Both must be at least 4 chars
    and differ by at most 3, so "and" never matches "android"."""
    if a == b:
        return True
    if len(a) < 4 or len(b) < 4 or abs(len(a) - len(b)) > 3:
        return False
    return a.startswith(b) or b.startswith(a)


def _literal_fuzzy_in(text: str, literal: str) -> bool:
    """True when `literal`'s content tokens occur in `text` as one contiguous
    run, tolerating stopwords between them and bounded stem differences.
    Needs at least two non-stopword literal tokens: a single common word is
    too weak to call a removal unfinished."""
    content = [t for t in _copy_tokens(literal) if t not in _COPY_STOPWORDS]
    if len(content) < 2:
        return False
    hay = _copy_tokens(text)
    width = len(content) + 4
    for i in range(len(hay)):
        if not _copy_token_match(content[0], hay[i]):
            continue
        j, k = i + 1, 1
        end = min(i + width, len(hay))
        while k < len(content) and j < end:
            if hay[j] in _COPY_STOPWORDS:
                j += 1
                continue
            if _copy_token_match(content[k], hay[j]):
                k += 1
                j += 1
            else:
                break
        if k == len(content):
            return True
    return False


@dataclass
class Requirement:
    """One task clause plus the evidence the harness has gathered for it."""
    text: str
    terms: list[str]
    kind: str = "edit"                 # edit | report | constraint
    state: str = REQ_UNLOCATED
    anchors: list[tuple] = field(default_factory=list)    # (file, start, end)
    read_spans: list[tuple] = field(default_factory=list)
    edit_spans: list[tuple] = field(default_factory=list)
    # Stable clause id ("R1", "R2", ...) assigned by the task splitter; the
    # review page uses it to show which clause each file serves (R8).
    req_id: str = ""
    # Transient verdict of the last coverage pass: the reply's PROSE addresses
    # this edit clause but no edit implements it (description is not
    # implementation). The repair prompt names the gap explicitly.
    prose_only: bool = False
    # Exact quoted copy the clause inserts (or asks to remove). Coverage
    # checks these against the FINAL edited text: ordinary key terms can match
    # an unrelated neighbor, while the user's literal copy cannot.
    literals: list[str] = field(default_factory=list)
    literal_remove: bool = False
    # The quoted copy a `replace "X" with "Y"` clause swaps OUT (X) and IN
    # (Y). X must be absent from the final text like a removal; Y must be
    # present like an insertion. Without this split the coverage pass
    # demanded the replaced-away copy back and seeded a follow-up that
    # undid a successful edit (BUG-009).
    replace_from: list[str] = field(default_factory=list)
    replace_to: list[str] = field(default_factory=list)
    # Literals the last coverage pass found missing/present when they should
    # be the opposite; rendered by check_coverage and the repair prompt.
    missing_literals: list[str] = field(default_factory=list)
    # Disk evidence for an unfinished REMOVAL: (rel, line, line_text) for
    # every line still carrying the quoted copy, so the follow-up names the
    # exact line to delete instead of re-guessing where it lives.
    literal_hits: list[tuple] = field(default_factory=list)
    # WP-9312 (12B): explicit verification-status projection linking
    # requirement_id -> workspace_revision -> check_cmd -> evidence_sha.
    workspace_revision: dict[str, Any] | str | None = None
    check_cmd: str = ""
    evidence_sha: str = ""
    tested: bool = False
    blocked_reason: str = ""
    verified_files: list[str] = field(default_factory=list)

    def __post_init__(self):
        if self.kind not in ("edit", "report", "constraint"):
            self.kind = "edit"
        if self.kind == "constraint":
            # A prohibition has nothing to locate, read or implement; it is
            # satisfied by not violating it. Park it in a final state so the
            # gather gate and next_action never chase it (BUG-306).
            self.state = REQ_REPORTED
        elif self.state not in _REQ_ORDER:
            self.state = REQ_UNLOCATED
        self.terms = list(dict.fromkeys(self.terms))

    @property
    def is_edit(self) -> bool:
        return self.kind == "edit"

    @property
    def final(self) -> bool:
        if self.kind == "constraint":
            return True
        return self.state == (REQ_VERIFIED if self.is_edit else REQ_REPORTED)

    @property
    def open(self) -> bool:
        return not self.final

    @property
    def implemented(self) -> bool:
        if self.kind == "constraint":
            return False
        return self.state in (REQ_EDITED, REQ_VERIFIED, REQ_REPORTED)

    @property
    def verified(self) -> bool:
        if self.kind == "constraint":
            return True
        if self.blocked_reason:
            return False
        return self.state == (REQ_VERIFIED if self.is_edit else REQ_REPORTED)

    @property
    def blocked(self) -> bool:
        return bool(self.blocked_reason)

    @property
    def verification_status(self) -> str:
        if self.blocked_reason:
            return "blocked"
        if self.state == REQ_VERIFIED or (
                not self.is_edit and self.state == REQ_REPORTED):
            return "verified"
        if self.tested:
            return "tested"
        if self.state == REQ_EDITED:
            return "implemented"
        return "pending"

    def to_projection(self, fallback_id: str = "") -> dict[str, Any]:
        files = sorted({
            fileio.normalise_rel(f)
            for f, _a, _b in (self.edit_spans + self.read_spans + self.anchors)
            if f
        })
        return {
            "requirement_id": self.req_id or fallback_id,
            "text": self.text,
            "terms": list(self.terms),
            "kind": self.kind,
            "state": self.state,
            "verification_status": self.verification_status,
            "implemented": self.implemented,
            "tested": bool(self.tested),
            "verified": self.verified,
            "blocked": self.blocked,
            "blocked_reason": self.blocked_reason,
            "workspace_revision": copy.deepcopy(self.workspace_revision),
            "check_cmd": self.check_cmd,
            "evidence_sha": self.evidence_sha,
            "files": files,
            "verified_files": list(self.verified_files),
        }

    def to_dict(self) -> dict[str, Any]:
        """Full JSON-safe snapshot (old records remain loadable via from_dict)."""
        return {
            "text": self.text,
            "terms": list(self.terms),
            "kind": self.kind,
            "state": self.state,
            "anchors": [list(tuple(x)) for x in self.anchors],
            "read_spans": [list(tuple(x)) for x in self.read_spans],
            "edit_spans": [list(tuple(x)) for x in self.edit_spans],
            "req_id": self.req_id,
            "prose_only": bool(self.prose_only),
            "literals": list(self.literals),
            "literal_remove": bool(self.literal_remove),
            "replace_from": list(self.replace_from),
            "replace_to": list(self.replace_to),
            "missing_literals": list(self.missing_literals),
            "literal_hits": [list(tuple(x)) for x in self.literal_hits],
            "workspace_revision": copy.deepcopy(self.workspace_revision),
            "check_cmd": self.check_cmd,
            "evidence_sha": self.evidence_sha,
            "tested": bool(self.tested),
            "blocked_reason": self.blocked_reason,
            "verified_files": list(self.verified_files),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Requirement":
        if isinstance(data, cls):
            return copy.deepcopy(data)
        if not isinstance(data, dict):
            return cls("", [])
        def _spans(value: Any) -> list[tuple]:
            out: list[tuple] = []
            for item in value or ():
                if isinstance(item, (list, tuple)) and len(item) >= 3:
                    out.append((str(item[0]), int(item[1] or 0),
                                int(item[2] or 0)))
                elif isinstance(item, (list, tuple)) and len(item) == 2:
                    out.append((str(item[0]), int(item[1] or 0), 0))
            return out
        req = cls(
            str(data.get("text") or ""),
            list(data.get("terms") or ()),
            kind=str(data.get("kind") or "edit"),
            state=str(data.get("state") or REQ_UNLOCATED),
            req_id=str(data.get("req_id") or ""),
            prose_only=bool(data.get("prose_only", False)),
            literals=list(data.get("literals") or ()),
            literal_remove=bool(data.get("literal_remove", False)),
            replace_from=list(data.get("replace_from") or ()),
            replace_to=list(data.get("replace_to") or ()),
            missing_literals=list(data.get("missing_literals") or ()),
            workspace_revision=copy.deepcopy(data.get("workspace_revision")),
            check_cmd=str(data.get("check_cmd") or ""),
            evidence_sha=str(data.get("evidence_sha") or ""),
            tested=bool(data.get("tested", False)),
            blocked_reason=str(data.get("blocked_reason") or ""),
            verified_files=list(data.get("verified_files") or ()),
        )
        req.anchors = _spans(data.get("anchors"))
        req.read_spans = _spans(data.get("read_spans"))
        req.edit_spans = _spans(data.get("edit_spans"))
        req.literal_hits = _spans(data.get("literal_hits"))
        return req

    def add_anchor(self, rel: str, start: int, end: int) -> None:
        span = (fileio.normalise_rel(rel or ""), int(start or 1),
                int(end or 0))
        if span[0] and span not in self.anchors:
            self.anchors.append(span)

    def add_read(self, rel: str, start: int, end: int) -> None:
        span = (fileio.normalise_rel(rel or ""), int(start or 1),
                int(end or 0))
        if span[0] and span not in self.read_spans:
            self.read_spans.append(span)

    def add_edit(self, rel: str) -> None:
        rel = fileio.normalise_rel(rel or "")
        if rel:
            span = (rel, 0, 0)
            if span not in self.edit_spans:
                self.edit_spans.append(span)

    def literal_must_go(self, lit: str) -> bool:
        """True when this quoted copy must be ABSENT from the final text:
        a removal clause's copy, or the from-side of a replace pair. The
        to-side of a replace stays an insertion even when the same clause
        also carries a removal verb."""
        return lit in self.replace_from or (
            self.literal_remove and lit not in self.replace_to)

    def search_term(self) -> str:
        """The most specific term to grep/find when this requirement has no
        located anchor yet (identifiers and file names win over prose)."""
        generic = {
            "explain", "describe", "summarize", "summarise", "investigate",
            "trace", "find", "locate", "identify", "report", "works", "work",
            "logic", "thing", "things", "stuff", "code", "file", "files",
            "update", "change", "make", "fix", "add", "new", "old", "the",
            "and", "for", "with", "that", "this", "into", "from",
        }

        def rank(t: str):
            score = len(t)
            if "_" in t:
                score += 8
            if "." in t or "/" in t:
                score += 6
            if any(c.isdigit() for c in t):
                score += 3
            if t.isupper():
                score += 2
            if t.isdigit():
                score -= 4
            if t.lower() in generic:
                score -= 10
            return score
        terms = [t for t in self.terms if len(t) >= 3]
        return max(terms, key=rank) if terms else ""


def _term_in(term: str, text: str) -> bool:
    """Whether `term` appears as a word (or a simple plural stem) in `text`."""
    term = (term or "").strip().lower()
    if not term or not text:
        return False
    low = text.lower()
    if re.search(r"(?<![\w])" + re.escape(term) + r"(?![\w])", low):
        return True
    stem = term.rstrip("s")
    return stem != term and bool(
        re.search(r"(?<![\w])" + re.escape(stem) + r"(?![\w])", low))


def _match_score(terms, text: str) -> int:
    return sum(1 for t in terms or () if _term_in(t, text))


def _specific_terms(terms) -> list[str]:
    """The distinctive terms of a clause: identifier-like or long words, minus
    generic vocabulary that matches almost any edit. Provenance must rest on
    these, not on words like `tests`/`public`/`npm` (BUG-305/330).

    A bare number ("4", "16") is NOT distinctive even though `_IDENT_TERM_RE`
    matches its digit: almost every hunk body contains some number, so letting
    one tie a hunk to a clause re-created the all-to-all provenance of
    BUG-204/223 (a theory.js patch claimed the pattern clauses because both
    mentioned `16`). A term must carry at least one letter to be evidence."""
    out = []
    for t in terms or ():
        low = t.lower()
        if low in _GENERIC_TERMS:
            continue
        if not re.search(r"[A-Za-z]", t):
            continue
        if _IDENT_TERM_RE.search(t) or len(t) >= 6:
            out.append(t)
    return out


def _clause_names_file(text: str, rel: str) -> bool:
    """Whether the clause explicitly names this file (path or base name)."""
    if not rel:
        return False
    base = rel.rsplit("/", 1)[-1]
    for name in {rel, base}:
        if name and re.search(r"(?<![\w])" + re.escape(name) + r"(?![\w])",
                              text or ""):
            return True
    return False


# A file-like token ("src/ui.js", "package.json"): the clause scopes itself to
# named files. The extension must start with a letter so version numbers
# ("Qwen3.5") are not mistaken for paths.
_FILE_TOKEN_RE = re.compile(
    r"(?<![\w])(?:[\w.-]+/)*[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,7}(?![\w])")


# Prose/reference documents are indexed for grep, but a generic term matching
# one must not pull it into the gather context as an auto-read (BUG-329).
_REFERENCE_DOC_EXTS = frozenset({".md", ".rst", ".txt", ".adoc", ".org"})


def _is_reference_doc(rel: str) -> bool:
    return "." in (rel or "") and \
        rel[rel.rfind("."):].lower() in _REFERENCE_DOC_EXTS


def _resolve_rel(name: str, index=None) -> str:
    name = (name or "").strip().strip("`'\"")
    if not name:
        return ""
    if index is not None:
        try:
            rel = index.resolve_file(name)
            if rel:
                return rel
        except Exception:
            pass
    return fileio.normalise_rel(name)


def _anchors_from_text(text: str, index=None) -> list[tuple]:
    """Exact `file:line` / `file:start-end` anchors in a tool observation."""
    out: list[tuple] = []
    seen: set[tuple] = set()
    for m in _REQ_LOCATION_RE.finditer(text or ""):
        name = m.group(1)
        if name.lower().startswith("http"):
            continue
        start = int(m.group(2))
        end = int(m.group(3) or start)
        if start <= 0 or end < start:
            continue
        rel = _resolve_rel(name, index)
        if not rel:
            continue
        span = (rel, start, end)
        if span not in seen:
            seen.add(span)
            out.append(span)
        if len(out) >= 40:
            break
    return out


def _clause_kind(clause: str, default: str) -> str:
    if _REQ_EDIT_RE.search(clause or ""):
        return "edit"
    if _REQ_REPORT_RE.search(clause or ""):
        return "report"
    return default


# A prohibition / preservation clause ("Change nothing else", "do not weaken
# unrelated tests", "Keep every public signature ...") binds the model but can
# never produce positive edit evidence. Treating it as an edit requirement made
# coverage warn that it was "unaddressed" and let R4 seed a pointless follow-up
# from it (BUG-306). Such clauses are tracked as `constraint`: always final,
# never a plan step, never a coverage seed, never a provenance badge.
_CONSTRAINT_HEAD_RE = re.compile(
    r"^\s*(?:do not|don't|dont|never|avoid|change nothing|no other|"
    r"without\s+(?:changing|modifying|touching|altering|breaking))\b",
    re.IGNORECASE)
_CONSTRAINT_PHRASE_RE = re.compile(
    r"\b(?:change nothing else|nothing else|leave (?:everything|it|them|the "
    r"rest) (?:unchanged|alone|untouched|as-is|as is))\b", re.IGNORECASE)
_CONSTRAINT_KEEP_RE = re.compile(
    r"^\s*(?:keep|preserve|maintain|leave)\b", re.IGNORECASE)
_CONSTRAINT_KEEP_MARK_RE = re.compile(
    r"\b(?:do not|don't|unchanged|untouched|intact|as-is|as is|the same|"
    r"unmodified|not weaken|no weaker|without (?:changing|weakening))\b",
    re.IGNORECASE)


def _is_constraint_clause(clause: str) -> bool:
    t = clause or ""
    # A standalone scope reminder adds no second implementation obligation.
    # Keep concrete requests such as "change only that file to return 42".
    if re.fullmatch(r"(?:change|edit|modify|touch) only (?:this|that) file",
                    t.strip(" ."), re.IGNORECASE):
        return True
    if _CONSTRAINT_HEAD_RE.search(t) or _CONSTRAINT_PHRASE_RE.search(t):
        return True
    if _CONSTRAINT_KEEP_RE.search(t):
        rest = _CONSTRAINT_KEEP_RE.sub("", t, count=1)
        if _CONSTRAINT_KEEP_MARK_RE.search(rest):
            return True
    return False


# Imperative meta-instructions a model brief or harness prepends are
# instructions TO the model, not user requirements. They must never become
# coverage clauses (WP-8103): "use the write action" / "keep all other lines
# identical" / "ASCII only" used to surface as phantom edit requirements and
# seed follow-up edits that did nothing but churn the diff.
_META_INSTRUCTION_RE = re.compile(
    r"\b(?:"
    r"use the (?:write|append|move|delete|rename|edit) action"
    r"|keep all other lines identical"
    r"|keep (?:everything|all) else (?:unchanged|the same|as-?is)"
    r"|ascii[ -]?only"
    r"|plain[ -]?text[ -]?only"
    r"|no (?:unicode|emoji|emojis|smart[ -]?quotes|non[ -]?ascii)"
    r"|search/replace"
    r"|search\s+section|replace\s+section|empty[- ]?search"
    r"|lines?\s+\d+\s*[-–—]\s*\d+"
    r"|edit\s+block|emit\s+(?:an?\s+)?edit"
    r"|anchored\s+search"
    # B2: how-to-answer / formatting instructions are instructions TO the
    # model, never required code content. "Write the entire file in one
    # reply", "around 300 lines", "keep under N lines", "with brief section
    # comments" used to be mined as content clauses (and seed phantom edits).
    r"|write the (?:entire|whole|full|complete) file"
    r"|(?:reply|respond|answer|output|emit) (?:with )?(?:only )?(?:the )?(?:entire|whole|full|complete) file"
    r"|in (?:one|a single) (?:reply|response|message)"
    r"|(?:around|about|roughly|approximately)\s*\d+\s*lines?"
    r"|(?:keep\s+(?:it\s+)?|stay\s+)?(?:under|below|fewer than|less than|at most|no more than)\s*\d+\s*lines?"
    r"|\d+\s*lines? or (?:fewer|less)"
    r"|(?:with\s+)?brief (?:section )?comments"
    # "add comments explaining the algorithm" is CONTENT; only the bare
    # formatting guidance ("add brief comments", "add section comments") is meta.
    r"|(?:add|include|use)\s+(?:brief\s+(?:section\s+)?|section\s+)comments"
    # B2: consume the WHOLE prohibition including its object, so stripping it
    # leaves no verbless "any other file" fragment to merge into the previous
    # clause. These lead the shorter `do not modify` / `never modify` forms
    # below so the full phrase is removed, not just the verb.
    r"|do\s+not\s+(?:modify|change|touch|edit)\s+(?:any\s+other\s+files?|any\s+existing\s+files?|anything\s+else|everything\s+else|any\s+other\s+file)"
    r"|never\s+(?:modify|change|touch|edit)\s+(?:any\s+other\s+files?|any\s+existing\s+files?|anything\s+else|everything\s+else)"
    r"|(?:do\s+not|never)\s+(?:modify|change|touch|edit)\s+(?:the\s+)?tests(?=\s*(?:$|[;,!]|\.(?:\s|$)))"
    r"|do\s+not\s+(?:modify|change|touch|edit)"
    r"|never\s+(?:modify|change|touch|edit)"
    r")\b", re.IGNORECASE)


def strip_meta_instructions(text: str) -> str:
    """Remove imperative meta-instructions from a task/clause before coverage
    mining. Returns the text with the instruction phrases gone and any
    leftover connective punctuation collapsed. A real sentence-final period
    is PRESERVED, so a task whose clauses carry no meta-instruction comes
    back byte-identical (the requirement tracker's task identity must not
    drift from the raw task)."""
    src = text or ""
    t = _META_INSTRUCTION_RE.sub("", src)
    removed = t != src
    t = re.sub(r"\s{2,}", " ", t)
    t = re.sub(r"\s*([,;])\s*(?:[,;]\s*)+", r"\1 ", t)
    t = re.sub(r"\s+([,.;:!?])", r"\1", t)
    t = re.sub(r"\s*\(\s*\)", " ", t)
    # A trailing ",." / ";." left by removing a trailing meta-phrase
    # collapses to just the connector; a real sentence period (not preceded
    # by a comma/semicolon) is left untouched.
    t = re.sub(r"([,;])\s*\.\s*$", r"\1", t)
    if removed:
        # B2: a removed phrase can orphan its surrounding punctuation
        # ("Snake. , , . ." / ". Add a score counter."). Collapse the orphan
        # runs and strip leading/trailing connectors. Guarded by `removed` so
        # a task with no meta-instruction stays byte-identical.
        t = re.sub(r"[,;]\s*(?=\.)", "", t)     # ",." / ";." -> "."
        t = re.sub(r"\.{2,}", ".", t)           # ".." / "..." -> "."
        t = re.sub(r"^[\s.,;:]+", "", t)        # leading orphan connectors
        t = re.sub(r"[\s,;]+$", "", t)          # trailing orphan connectors
    return t.strip(" \t,;")


def _is_meta_instruction_clause(clause: str) -> bool:
    """True when a clause carries ONLY how-to-answer / formatting guidance
    (B2): once the meta phrases are removed, no content word remains. A
    prohibition is never meta here -- it stays tracked as a constraint
    (BUG-306) -- and a clause with real content beside its meta phrases
    ("Implement the board, around 300 lines") is not pure meta either."""
    p = str(clause or "").strip()
    if not p or _is_constraint_clause(p):
        return False
    rest = strip_meta_instructions(p)
    return not re.search(r"[A-Za-z]", rest)


# "do not modify game.js" / "never touch styles.css" / "don't change x.md"
# name files the task forbids changing. These are HARD DENY rules, not
# allowlist entries: a write to any of them is refused outright (WP-8103).
# A single deny-path token: a leading alnum/underscore, path chars, an
# extension. The list form below repeats it across `,` / `and` / `or` so
# "do not modify src/game.js or package.json" denies BOTH files (CLI-07).
_DENY_PATH_TOKEN = r"[A-Za-z0-9_][A-Za-z0-9_./\\-]*\.\w{1,8}"
_DENY_PATH_RE = re.compile(
    r"\b(?:do not|don'?t|never|avoid)\s+"
    r"(?:modify|edit|change|touch|rewrite|alter|delete|remove|rename|move|"
    r"overwrite|update|write to)\s+"
    r"(?P<paths>" + _DENY_PATH_TOKEN +
    r"(?:\s*(?:,|and|or)\s*" + _DENY_PATH_TOKEN + r")*)",
    re.IGNORECASE)

# "do not modify any existing file" / "never touch an existing file": a
# stronger blanket rule. Under it, ONLY new files may be written, so every
# existing file is out of scope for a coverage follow-up, not just the named
# ones (CLI-07).
_NO_EXISTING_FILES_RE = re.compile(
    r"\b(?:do not|don'?t|never|avoid)\s+"
    r"(?:modify|edit|change|touch|rewrite|alter|delete|remove|rename|move|"
    r"overwrite|update|write to)\s+"
    r"(?:any|all|every|each|no)\s+"
    r"(?:existing|current|other|present|pre[- ]existing)\s+files?\b",
    re.IGNORECASE)

# B10 / R-206: the relative tail can also hang off an explicit deny list --
# "do not touch src/b.js OR ANY OTHER FILE". The quantifier+adjective shape
# above cannot see past the named paths, so match the list form separately:
# the named files stay hard-deny targets, every OTHER existing file is still
# forbidden, and the task's positive targets are exempt (blanket_exempt_paths).
_NO_EXISTING_FILES_LIST_TAIL_RE = re.compile(
    r"\b(?:do not|don'?t|never|avoid)\s+"
    r"(?:modify|edit|change|touch|rewrite|alter|delete|remove|rename|move|"
    r"overwrite|update|write to)\s+"
    + _DENY_PATH_TOKEN +
    r"(?:\s*(?:,|and|or)\s*" + _DENY_PATH_TOKEN + r")*"
    r"\s*(?:,|or|and)\s+"
    r"(?:(?:any|no|the)?\s*other\s+files?\b|"
    r"(?:anything|nothing|everything)\s+else\b)",
    re.IGNORECASE)


def deny_paths_from_task(task: str) -> list[str]:
    """Hard-deny file paths a task forbids modifying. Returns normalised
    project-relative paths, in first-mention order, deduplicated. A comma/
    `and`/`or` list ("do not modify src/game.js or package.json") denies every
    listed file, not just the first (CLI-07)."""
    out: list[str] = []
    seen: set[str] = set()
    for m in _DENY_PATH_RE.finditer(task or ""):
        for fm in _FILE_TOKEN_RE.finditer(m.group("paths")):
            rel = fileio.normalise_rel(fm.group(0))
            key = fileio.path_key(rel)
            if rel and key not in seen:
                seen.add(key)
                out.append(rel)
    return out


def _forbids_any_existing_file(task: str) -> bool:
    """True when the task forbids modifying ANY existing file (a blanket rule),
    so only fresh creations are in scope for a follow-up (CLI-07). A relative
    tail on a deny list ("do not touch src/b.js or any other file") counts too
    (B10 / R-206): the named files are hard-deny targets and every other
    existing file is forbidden, minus the task's explicit exemptions."""
    t = task or ""
    return bool(_NO_EXISTING_FILES_RE.search(t)
                or _NO_EXISTING_FILES_LIST_TAIL_RE.search(t))


# R-102 / F-03a: a blanket "no existing files" rule is often SCOPED, not absolute.
# Two shapes name the files that stay in scope, and must not be refused:
#   1. an exception tail on the rule itself -- "do not modify any existing file
#      OTHER THAN / EXCEPT / APART FROM / BESIDES / EXCLUDING src/main.js";
#   2. a positive edit scope -- "MODIFY ONLY src/main.js" / "only edit src/x.js".
# The blanket regex also matches the relative phrase "do not touch any OTHER
# files" (the adjective list includes `other`), which is a preservation clause
# meaning "other than the file I am editing", NOT a ban on every existing file.
# The positive edit scope is what tells the two apart: when the task names the
# file it wants edited, that file is exempt from the blanket rule.
_BLANKET_EXCEPTION_RE = re.compile(
    r"\b(?:other than|except(?:\s+for)?|apart from|besides|excluding|"
    r"save(?:\s+for)?|with the exception of)\s+"
    r"(?P<paths>" + _DENY_PATH_TOKEN +
    r"(?:\s*(?:,|and|or)\s*" + _DENY_PATH_TOKEN + r")*)",
    re.IGNORECASE)
_POSITIVE_EDIT_SCOPE_RE = re.compile(
    r"\b(?:(?:modify|edit|change|update|rewrite|alter|touch|work on)\s+only|"
    r"only\s+(?:modify|edit|change|update|rewrite|alter|touch))\s+"
    r"(?P<paths>" + _DENY_PATH_TOKEN +
    r"(?:\s*(?:,|and|or)\s*" + _DENY_PATH_TOKEN + r")*)",
    re.IGNORECASE)

# B10 / R-206: "Do not modify any OTHER file" is a RELATIVE exclusion -- it
# forbids every existing file EXCEPT the ones the task names as its edit
# targets, even when those targets sit in an earlier positive sentence
# ("Update src/sonar.js and tests/sonar.test.js ... Do not modify any other
# file."). The exception-tail / positive-scope shapes above cannot see that,
# so under relative wording every explicitly named path outside a hard-deny
# or preservation clause is exempt. An ABSOLUTE ban ("do not modify any
# existing file", "only create new files") keeps forbidding ALL existing
# files and never gains these implicit exemptions.
_RELATIVE_EXCLUSION_RE = re.compile(
    r"\b(?:(?:any|no|the)\s+)?other\s+files?\b"
    r"|\b(?:anything|nothing|everything)\s+else\b",
    re.IGNORECASE)
_ABSOLUTE_BAN_RE = re.compile(
    r"\b(?:do not|don'?t|never|avoid)\s+"
    r"(?:modify|edit|change|touch|rewrite|alter|delete|remove|rename|move|"
    r"overwrite|update|write to)\s+"
    r"(?:any|all|every|each|no|an|the)?\s*"
    r"(?:existing|current|present|pre[- ]existing)\s+files?\b"
    r"|\b(?:only|just|merely|solely)\s+(?:create|add|write|make|produce)\s+"
    r"(?:new|fresh|additional)?\s*files?\b",
    re.IGNORECASE)
# "leave src/b.js untouched" / "keep src/b.js unchanged": preservation clauses
# name files that must NOT be edited, so their paths never become exemptions.
_LEAVE_UNTOUCHED_RE = re.compile(
    r"\b(?:leave|keep)\s+"
    r"(?P<paths>" + _DENY_PATH_TOKEN +
    r"(?:\s*(?:,|and|or)\s*" + _DENY_PATH_TOKEN + r")*)\s+"
    r"(?:untouched|unchanged|alone|as[- ]is|intact|unmodified)\b",
    re.IGNORECASE)


def blanket_exempt_paths(task: str) -> list[str]:
    """Normalised project-relative paths a blanket "no existing files" rule
    explicitly leaves in scope (R-102 / F-03a): exception tails ("... other than
    src/main.js") and positive edit scopes ("Modify only src/main.js"). Under
    RELATIVE exclusion wording ("any other file", "other files", "anything
    else") every explicitly named path outside a hard-deny / preservation
    clause is exempt too (B10 / R-206), so "Update src/a.js. Do not modify any
    other file." allows src/a.js while still refusing every other existing
    file. An absolute ban ("any existing file", "only create new files") never
    gains implicit exemptions. Only meaningful when a blanket rule is present;
    the caller applies the exemption to the blanket branch alone, so a
    hard-deny path ("do not modify <path>") is never overridden by it."""
    task = task or ""
    out: list[str] = []
    seen: set[str] = set()

    def add(token: str) -> None:
        rel = fileio.normalise_rel(token)
        key = fileio.path_key(rel)
        if rel and key not in seen:
            seen.add(key)
            out.append(rel)

    for rx in (_BLANKET_EXCEPTION_RE, _POSITIVE_EDIT_SCOPE_RE):
        for m in rx.finditer(task):
            for fm in _FILE_TOKEN_RE.finditer(m.group("paths")):
                add(fm.group(0))
    if _RELATIVE_EXCLUSION_RE.search(task) and not _ABSOLUTE_BAN_RE.search(task):
        protected = [m.span()
                     for rx in (_DENY_PATH_RE, _LEAVE_UNTOUCHED_RE)
                     for m in rx.finditer(task)]
        for fm in _FILE_TOKEN_RE.finditer(task):
            if any(fm.start() < b and a < fm.end() for a, b in protected):
                continue
            add(fm.group(0))
    return out


def _deny_seed_filter(task: str, root=None):
    """A `denied(rel)` predicate for coverage follow-up seeding (CLI-07): True
    for a file matched by "do not modify <path>" (by exact path or bare
    basename) or, under a blanket rule, any existing file -- so that file is
    hard-excluded from the follow-up targets. A file the blanket rule explicitly
    exempts (R-102 / F-03a) stays in scope."""
    deny_paths = deny_paths_from_task(task)
    forbid_existing = _forbids_any_existing_file(task)
    deny_keys = {fileio.path_key(p) for p in deny_paths}
    deny_bases = {p.rsplit("/", 1)[-1] for p in deny_paths}
    exempt_keys = {fileio.path_key(p) for p in blanket_exempt_paths(task)}
    exempt_bases = {p.rsplit("/", 1)[-1].lower()
                    for p in blanket_exempt_paths(task)}

    def denied(rel: str) -> bool:
        rel = fileio.normalise_rel(rel or "")
        if not rel:
            return False
        if fileio.path_key(rel) in deny_keys:
            return True
        if rel.rsplit("/", 1)[-1] in deny_bases:
            return True
        if forbid_existing and root is not None and (Path(root) / rel).is_file():
            base = rel.rsplit("/", 1)[-1].lower()
            if fileio.path_key(rel) in exempt_keys or base in exempt_bases:
                return False
            return True
        return False

    return denied


def exclude_denied_seeds(seeds, task: str, root=None) -> list:
    """CLI-07: strip every file reference in coverage seeds that points at a
    hard-deny path ("do not modify <path>") or, under a "do not modify any
    existing file" blanket rule, at any existing file. The requirement objects
    are deep copies (see `_unaddressed`), so mutating their anchor/span/term/
    hit lists never touches the run's authoritative tracker, and a follow-up
    target the task forbade editing is never handed to the model."""
    if not seeds:
        return list(seeds)
    deny_paths = deny_paths_from_task(task)
    if not deny_paths and not _forbids_any_existing_file(task):
        return list(seeds)
    denied = _deny_seed_filter(task, root=root)
    out: list = []
    for req in seeds:
        req.anchors = [s for s in req.anchors if not denied(s[0])]
        req.read_spans = [s for s in req.read_spans if not denied(s[0])]
        req.edit_spans = [s for s in req.edit_spans if not denied(s[0])]
        req.literal_hits = [h for h in req.literal_hits if not denied(h[0])]
        req.terms = [t for t in req.terms if not denied(t)]
        out.append(req)
    return out


def _clip_clause(p: str, limit: int = 140) -> str:
    """A requirement line a step can actually read: clipped on a word
    boundary, never mid-token.

    The old `p[:140]` cut wherever the count landed, so a plan step inherited
    a title ending "...the restart button must ma" and one 27B run concluded
    from it that the contract was already satisfied. A clause longer than the
    limit is a clause the splitter should have opened: keep whole words and
    mark the cut, so what remains is still a sentence."""
    if len(p) <= limit:
        return p
    head = p[:limit]
    if " " in head[40:]:                    # only clip when there is a word
        cut = head.rfind(" ", 40, limit)    # boundary to fall back on
    else:
        cut = len(head)
    clipped = head[:cut].rstrip(" ,;:.-\t")
    if not clipped:
        return p[:limit]
    return clipped + " ..."


# Inline-code fragments a task quotes are NOT copy that must appear verbatim
# in the edited file (CLI-05): a backticked file path (`src/input.js`), an
# ellipsis snippet (`window.addEventListener("keydown",...)`,
# `Math.atan2(..., ...)`), or a slash-abbreviated property expression
# (`event.clientX/clientY`) is code, not a required/forbidden literal
# substring. Treating it as one produced false coverage warnings and an extra
# follow-up pass.
_ELLIPSIS_CODE_RE = re.compile(r"[(),;{}\[\]]|=>")
_SLASH_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")

# Prompt edit-format meta-instructions a harness or model brief quotes are
# instructions TO the model, not copy that must appear in the file (CLI-14):
# "SEARCH/REPLACE", "LINES N-M", "emit edit block", "do not modify", and the
# edit-block fence markers. Treated like a code fragment so they never become
# coverage literals and fire a false "missing copy" warning after `[ok] applied`.
_EDIT_FORMAT_META_RE = re.compile(
    r"(?i)(?:search/replace|search\s+section|replace\s+section|"
    r"empty[- ]?search|lines?\s+\d+\s*[-–—]\s*\d+|edit\s+block|"
    r"emit\s+(?:an?\s+)?edit|anchored\s+search|"
    r"do\s+not\s+(?:modify|change|touch|edit)\b|"
    r"never\s+(?:modify|change|touch|edit)\b|<<<<<<<|=======|>>>>>>>)")


def _literal_is_code_fragment(lit: str) -> bool:
    """True when a quoted literal is inline CODE (or an edit-format meta-
    instruction) rather than copy to check verbatim. Never used for prose
    copy: an ellipsis only marks a snippet when code punctuation is present,
    and a slash only abbreviates a property pair when at least one side is
    dotted or camelCase (so "and/or" stays)."""
    lit = (lit or "").strip()
    if not lit:
        return True
    if _EDIT_FORMAT_META_RE.search(lit):
        return True
    if ("..." in lit or "\u2026" in lit) and _ELLIPSIS_CODE_RE.search(lit):
        return True
    if _FILE_TOKEN_RE.search(lit):
        return True
    if "/" in lit:
        left, _, right = lit.partition("/")
        left, right = left.strip(), right.strip()
        if (_SLASH_IDENT_RE.fullmatch(left)
                and _SLASH_IDENT_RE.fullmatch(right)
                and any("." in p or re.search(r"[A-Z]", p)
                        for p in (left, right))):
            return True
    return False


_CREATE_VERB_RE = re.compile(
    r"\b(?:create|write|scaffold|generate|add new|make new)\b", re.IGNORECASE)


def create_targets(task: str) -> list[str]:
    """File paths a task explicitly asks to CREATE, not merely edit (TUI-03).

    A plain ``"Create src/levels.js ..."`` brief must frame the new file as a
    creation (empty SEARCH / ``write`` tool); treating it as a SEARCH/REPLACE
    against a path that does not exist yet fails with "no edit matched". The
    helper mines a create-verb within a short window before a file token, so
    the loop can inject empty-SEARCH guidance and a targeted repair nudge.
    """
    out: list[str] = []
    text = task or ""
    for m in _FILE_TOKEN_RE.finditer(text):
        rel = fileio.normalise_rel(m.group(0))
        if not rel:
            continue
        before = text[max(0, m.start() - 48):m.start()]
        if _CREATE_VERB_RE.search(before):
            out.append(rel)
    return list(dict.fromkeys(out))


# BUG-002: WP-8511 wraps injected prior-WP handoff summaries in delimited
# blocks (and a `### Prior Work Package Context` heading). They are HISTORY,
# not requirements of the current task: mining them produced phantom coverage
# clauses ("WP-1 created src/old.js ...") and pointless [coverage follow-up]
# rounds. Strip them BEFORE any coverage clause extraction.
_HANDOFF_BLOCK_RE = re.compile(
    r"<!--\s*pedacito:handoff:start\s*-->.*?<!--\s*pedacito:handoff:end\s*-->",
    re.DOTALL | re.IGNORECASE)
_PRIOR_WP_HEADING_RE = re.compile(
    r"(?m)^(#{1,6})[ \t]+Prior Work Package Context[ \t]*$")
_TASK_MARKER_RE = re.compile(r"\n(?:NEW TASK|CURRENT TASK|TASK)\n")


def strip_handoff_context(text: str) -> str:
    """Remove campaign handoff history from a task before coverage mining
    (BUG-002): every delimited ``<!-- pedacito:handoff:start --> ...
    <!-- pedacito:handoff:end -->`` block, plus any bare
    ``### Prior Work Package Context`` heading section (cut up to the next
    heading of the same or higher level, the next NEW/CURRENT TASK marker, or
    the end of the text). The user's own clauses are never touched."""
    t = _HANDOFF_BLOCK_RE.sub("", text or "")
    while True:
        m = _PRIOR_WP_HEADING_RE.search(t)
        if not m:
            break
        level = len(m.group(1))
        rest = t[m.end():]
        nxt = re.search(r"(?m)^#{1,%d}[ \t]+\S" % level, rest)
        marker = _TASK_MARKER_RE.search(rest)
        cuts = [x.start() for x in (nxt, marker) if x is not None]
        end = m.end() + min(cuts) if cuts else len(t)
        t = t[:m.start()] + t[end:]
    return t


# WP06 (R10): the harness prepends HISTORICAL transcript text above the
# current task -- `checkpoint.render`'s "PRIOR CONVERSATION ..." block (ask
# --continue / chat --resume / TUI resume), the SessionStore handoff payload
# behind the same header, and `memory.handoff_prompt`'s "CONSOLIDATED
# SESSION HANDOFF" compact seed. Mining that text as current user
# instructions turned a stale prior task into phantom requirements, phantom
# coverage clauses and follow-ups that did not belong to this task.
# `checkpoint.render` wraps its block in the explicit markers below so the
# provenance is machine-readable; the bare-header forms are recognised too.
# Keep these marker strings in sync with `pedacito.checkpoint`.
PRIOR_CONTEXT_START = "<!-- pedacito:prior-context:start -->"
PRIOR_CONTEXT_END = "<!-- pedacito:prior-context:end -->"

_PRIOR_CONTEXT_START_RE = re.compile(
    r"<!--\s*pedacito:prior-context:start\s*-->", re.IGNORECASE)
_PRIOR_CONTEXT_END_RE = re.compile(
    r"<!--\s*pedacito:prior-context:end\s*-->", re.IGNORECASE)
# A bare prior-context header: the checkpoint/session-store "PRIOR
# CONVERSATION ..." line and the consolidated-handoff seeds (including the
# clean-slate "ARCHIVED" variant). Anchored to its own line so user prose
# that merely mentions the words stays untouched.
_PRIOR_CONTEXT_HEAD_RE = re.compile(
    r"(?m)^[ \t]*(?:PRIOR CONVERSATION\b|"
    r"CONSOLIDATED SESSION HANDOFF(?: ARCHIVED)?\b)[^\n]*",
    re.IGNORECASE)


def _split_prior_regions(text: str) -> tuple[str, list[str]]:
    """Split `text` into (current text, prior-context regions).

    A delimited block runs from its start marker to its end marker; an
    unterminated block (a truncation ate the end marker) is cut up to the
    next NEW/CURRENT/TASK marker or the end. A bare header region runs from
    the header line up to the next task marker (the current task that
    follows it) or the end of the text. Every removed region is returned in
    order so the caller can keep the prior-context source separate."""
    t = text or ""
    prior: list[str] = []
    while True:
        m = _PRIOR_CONTEXT_START_RE.search(t)
        if m is None:
            break
        em = _PRIOR_CONTEXT_END_RE.search(t, m.end())
        if em is not None:
            prior.append(t[m.start():em.end()])
            t = t[:m.start()] + t[em.end():]
            continue
        rest = t[m.end():]
        marker = _TASK_MARKER_RE.search(rest)
        cut = m.end() + marker.start() if marker is not None else len(t)
        prior.append(t[m.start():cut])
        t = t[:m.start()] + t[cut:]
    while True:
        m = _PRIOR_CONTEXT_HEAD_RE.search(t)
        if m is None:
            break
        rest = t[m.end():]
        marker = _TASK_MARKER_RE.search(rest)
        cut = m.end() + marker.start() if marker is not None else len(t)
        prior.append(t[m.start():cut])
        t = t[:m.start()] + t[cut:]
    return t, prior


def strip_prior_conversation_context(text: str) -> str:
    """Remove harness-injected prior-context blocks from a task before any
    requirement/coverage mining (WP06 / R10).

    Removes every delimited ``<!-- pedacito:prior-context:start --> ...
    <!-- pedacito:prior-context:end -->`` block and every bare
    ``PRIOR CONVERSATION ...`` / ``CONSOLIDATED SESSION HANDOFF ...`` header
    region (the header and everything up to the next NEW/CURRENT/TASK marker
    or the end of the text). The user's own clauses are never touched, and
    text carrying no prior-context marker comes back byte-identical."""
    return _split_prior_regions(text or "")[0]


def split_task_sources(task: str) -> tuple[str, str]:
    """The WP06 provenance split: ``(current_task, prior_context)``.

    `current_task` is the only text requirement mining and coverage may read
    as the user's CURRENT instruction: prior-context blocks/regions removed,
    and when a NEW/CURRENT/TASK marker separates them, only the segment
    after the LAST marker -- exactly what `_requirements_from_task` mines.
    `prior_context` is the historical transcript text the harness injected
    (delimited blocks and bare-header regions joined in order), or "" when
    the task carries none. A plain task comes back as ``(task.strip(), "")``."""
    raw = task or ""
    cleaned, prior = _split_prior_regions(raw)
    segments = re.split(r"\n(?:NEW TASK|CURRENT TASK|TASK)\n", cleaned)
    current = segments[-1].strip() if segments else ""
    return current, "\n\n".join(part for part in prior if part.strip())


# R-102 / F-03c / F-11: the campaign repair loop feeds gate / review-packet /
# autopsy prose back into the executor's task ("Repair instructions (fix these
# before anything else):" + the gate's reasons, or a full REVIEW PACKET
# rendering). That prose is verification FAILURE output, not the user's brief:
# its section headings (CHECKPOINT DIFF, AUTOPSY, VERIFY FINDINGS, ...) and JSON
# telemetry ("schema_rejection", "incomplete": true) can never appear in the
# edited source file, so mining them as coverage clauses produced impossible
# "required literal" warnings and a repair loop that could never go green.
# These markers start a gate-context region; everything from the earliest one
# to the next user-task marker (or the end) is harness prose, stripped before
# any coverage clause extraction. A standalone section heading must occupy its
# own line so a user clause that merely mentions the words ("add a TEST OUTPUT
# panel") is never cut.
_GATE_SECTION_HEADINGS = (
    "CHANGED FILES", "CHECKPOINT DIFF", "GIT DIFF", "VERIFY FINDINGS",
    "LANG GATES", "LSP DIAGNOSTICS", "TEST OUTPUT", "AUTOPSY", "TELEMETRY",
    "PERF BUDGET DELTA",
)
_GATE_CONTEXT_RES = (
    re.compile(r"(?m)^REVIEW PACKET\b"),
    re.compile(r"(?m)^TRACEBACK REPAIR PACKET\b"),
    re.compile(r"(?m)^Repair instructions \(fix these before anything else\):"),
    re.compile(r"(?m)^Gate reasons:[ \t]*$"),
    re.compile(r"(?m)^Required fixes:[ \t]*$"),
    re.compile(r"(?m)^(?:" + "|".join(_GATE_SECTION_HEADINGS) + r")[ \t]*$"),
    re.compile(r"(?m)^[ \t]*[-*][ \t]+(?:" + "|".join(_GATE_SECTION_HEADINGS)
               + r")\b"),
)


# R-406: a rejected review gate stashes its decision on the WP's micro-facts
# and the campaign renders it into the task as a "- gate_decision: {...}"
# bullet (str(dict) repr or JSON, sometimes pretty-printed across lines); the
# fail-closed reason ("Review gate returned unparseable verdict; ...") and
# bare "profile_used:" / "token_usage:" telemetry lines can ride along too.
# That telemetry sits MID-task, between user clauses: the section markers
# above never match it, and a region cut from it would swallow the user's
# trailing clauses. So it is removed line-by-line instead -- a gate_decision /
# profile_used / token_usage line takes its whole balanced {...} payload with
# it, a "Review gate returned ..." reason line goes whole. Keys are anchored
# to the start of their line (after an optional bullet / quote) so user prose
# that merely mentions the words stays byte-identical.
_GATE_TELEMETRY_LINE_RE = re.compile(
    r"(?m)^[ \t]*(?:[-*][ \t]+)?[\"']?"
    r"(?:gate_decision|profile_used|token_usage)[\"']?[ \t]*:")
_REVIEW_GATE_PROSE_RE = re.compile(
    r"(?m)^[ \t]*(?:[-*][ \t]+)?Review gate returned\b[^\n]*")
# The campaign's "Micro-facts:" header is scaffolding for the telemetry
# bullets. Once stripping empties the section the orphaned header must go
# too: it is a verb-less soft clause, so the fragment merger would glue it
# onto the user's last clause and the colon filter would then eat that whole
# clause. Only matched after a telemetry removal (never on a clean task).
_ORPHAN_MICRO_FACTS_RE = re.compile(
    r"(?m)^Micro-facts:[ \t]*(?:\n(?:[ \t]*\n)*(?![ \t]*[-*][ \t])|\Z)")


def _gate_payload_end(text: str, start: int) -> int:
    """The index just past the balanced ``{...}`` payload at ``text[start]``.

    Quote-aware (JSON double quotes / repr single quotes, backslash escapes)
    so a brace inside a string value never closes the block early. A payload
    truncated by the packet budget (no closing brace) is consumed up to the
    next NEW/CURRENT/TASK marker or the end of the text -- never into the
    user's next task."""
    depth = 0
    quote = ""
    esc = False
    i = start
    while i < len(text):
        c = text[i]
        if quote:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        elif c == "\n" and _TASK_MARKER_RE.match(text, i):
            return i
        i += 1
    return len(text)


def _gate_line_end(text: str, pos: int) -> int:
    """The end of the line at ``pos`` including its newline -- except a
    newline that opens a NEW/CURRENT/TASK marker, which stays intact."""
    nl = text.find("\n", pos)
    if nl == -1:
        return len(text)
    if _TASK_MARKER_RE.match(text, nl):
        return nl
    return nl + 1


def _strip_gate_telemetry(text: str) -> str:
    """R-406: remove gate-decision / telemetry lines (with their balanced
    JSON payloads) and bare "Review gate returned ..." reason prose, line by
    line. Text carrying no gate telemetry comes back byte-identical."""
    t = text or ""
    removed = False
    while True:
        m = _GATE_TELEMETRY_LINE_RE.search(t)
        if m is None:
            break
        removed = True
        after = t[m.end():]
        payload = after.lstrip(" \t")
        if payload.startswith("{"):
            off = m.end() + (len(after) - len(payload))
            end = _gate_line_end(t, _gate_payload_end(t, off))
        else:
            end = _gate_line_end(t, m.end())
        t = t[:m.start()] + t[end:]
    while True:
        m = _REVIEW_GATE_PROSE_RE.search(t)
        if m is None:
            break
        removed = True
        t = t[:m.start()] + t[_gate_line_end(t, m.end()):]
    if removed:
        # An emptied "Micro-facts:" header is scaffolding for the telemetry
        # we just removed -- drop it before it can eat the user's last clause.
        t = _ORPHAN_MICRO_FACTS_RE.sub("", t)
        # A removed line can orphan a blank run; collapse it and trim the
        # seam, guarded so a clean task never drifts.
        t = re.sub(r"\n{3,}", "\n\n", t).rstrip()
    return t


def strip_review_packet_context(text: str) -> str:
    """Remove gate / review-packet / autopsy prose from a task before coverage
    mining (R-102 / F-03c / F-11). Cuts from the earliest gate-context marker
    (a REVIEW PACKET / TRACEBACK REPAIR PACKET rendering, the campaign repair
    lead-in, a "Gate reasons:" / "Required fixes:" block, or a standalone gate
    section heading / telemetry bullet) to the next NEW/CURRENT/TASK marker or
    the end of the text. R-406: gate_decision JSON blocks and "Review gate
    returned ..." / profile_used / token_usage telemetry lines are removed
    line-by-line first -- they sit mid-task, so the surrounding user clauses
    survive. The user's own clauses above the gate context are never touched,
    and a clean task comes back byte-identical."""
    t = _strip_gate_telemetry(text or "")
    cut = len(t)
    for rx in _GATE_CONTEXT_RES:
        m = rx.search(t)
        if m is not None:
            cut = min(cut, m.start())
    if cut == len(t):
        return t
    rest = t[cut:]
    marker = _TASK_MARKER_RE.search(rest)
    end = cut + marker.start() if marker is not None else len(t)
    return (t[:cut] + t[end:]).rstrip()


# BUG-008: nested markdown briefs -- numbered section headers with leaf
# bullets under them ("- 1.1 ..." or an indented "- ..."). The generic clause
# splitter treated a section header as a clause and split a leaf's
# continuation sentences into extra clauses, so the colon filter, the
# planner's umbrella drop and the cap slice silently discarded real leaves.
_NESTED_NUM_RE = re.compile(r"^[ \t]*\d+[.)][ \t]+(.*)$")
_NESTED_BULLET_RE = re.compile(r"^[ \t]*[-*][ \t]+(.*)$")
_NESTED_CHECKBOX_RE = re.compile(
    r"^(\d+\.\d+[.)]?[ \t]+)?\[([ xX])\][ \t]*(.*)$")


def _nested_markdown_task(text: str) -> bool:
    """True for a brief that combines numbered section headers with
    hierarchical leaf bullets: a decimal-numbered sub-bullet ("- 1.1 ...")
    or an indented bullet under a numbered item. A flat numbered list or a
    flat bullet list is NOT nested -- those keep the generic mining."""
    if not re.search(r"(?m)^[ \t]*\d+[.)][ \t]+\S", text):
        return False
    return bool(re.search(r"(?m)^[ \t]*[-*][ \t]+\d+\.\d+", text)
                or re.search(r"(?m)^[ \t]+[-*][ \t]+\S", text))


def _nested_markdown_clauses(text: str) -> list[str]:
    """The leaf requirements of a nested-markdown brief, each kept WHOLE.

    Every leaf bullet becomes one clause: its continuation sentences merge
    back in, never split into extra clauses. Section headers are structure,
    not requirements -- except the FIRST one, which rides along as the
    leading umbrella so the planner's introduction-drop eats the header
    instead of a verb-less first leaf (BUG-008). A numbered item with no
    bullets under it is itself a leaf. Completed checklist leaves are
    history, exactly as in the generic path."""
    sections: list[dict] = []
    preamble: list[str] = []
    cur: dict | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        mnum = _NESTED_NUM_RE.match(raw)
        mbul = _NESTED_BULLET_RE.match(raw)
        if mnum:
            cur = {"header": line, "leaves": []}
            sections.append(cur)
        elif mbul:
            if cur is None:
                cur = {"header": "", "leaves": []}
                sections.append(cur)
            cur["leaves"].append(mbul.group(1).strip())
        elif cur is not None and cur["leaves"]:
            cur["leaves"][-1] += " " + line
        elif cur is not None:
            cur["header"] += " " + line
        else:
            preamble.append(line)

    def _unbox(leaf: str) -> str | None:
        box = _NESTED_CHECKBOX_RE.match(leaf)
        if box:
            if box.group(2) in "xX":
                return None             # completed history, not a requirement
            return (box.group(1) or "") + box.group(3)
        return leaf

    leaves: list[str] = []
    for sec in sections:
        if sec["leaves"]:
            for leaf in sec["leaves"]:
                leaf = _unbox(leaf)
                if leaf:
                    leaves.append(leaf)
        elif sec["header"]:
            # A numbered item with no sub-bullets is a requirement itself.
            leaf = _unbox(re.sub(r"^\d+[.)][ \t]+", "", sec["header"]))
            if leaf:
                leaves.append(leaf)
    umbrella = " ".join(preamble)
    if not umbrella:
        umbrella = next((s["header"] for s in sections
                         if s["header"] and s["leaves"]), "")
    if umbrella:
        # A colon marks it as the list introduction the planner drops; the
        # concrete leaves keep their slots.
        if not umbrella.rstrip().endswith(":"):
            umbrella += ":"
        leaves.insert(0, umbrella)
    return leaves


# R1-NEW-05: harness-injected scaffolding that is never a user requirement.
# 1) `CREATE-NEW-FILE GUIDANCE` appended by the Auto coordinator when a step
#    creates a new file; its "EMPTY SEARCH" / "write tool" prose was mined as
#    phantom clauses ("required literal text is missing: 'write'").
_CREATE_GUIDANCE_RE = re.compile(
    r"(?ms)^[ \t]*CREATE-NEW-FILE GUIDANCE[ \t]*\n"
    r"(?:"
    r".*?Never fabricate SEARCH text for a path that does not exist yet\."
    r"|.*?(?=\n[ \t]*\n|\n[ \t]*#{1,6}[ \t]|\Z)"
    r")")
# 2) The GUI/TUI "Fix This Crash" prompt pastes the whole pytest traceback
#    (`Command: ...`, `Exit code: ...`, `Output: ...`). Its failure body is a
#    tool transcript, not user-authored requirement prose.
_CRASH_COMMAND_RE = re.compile(r"^[ \t]*Command[ \t]*:", re.IGNORECASE)
_CRASH_HEADER_RE = re.compile(
    r"^[ \t]*(?:Exit code[ \t]*:|Output[ \t]*:|Note: Output (?:was )?truncated)",
    re.IGNORECASE)
_CRASH_TAIL_RE = re.compile(
    r"^[ \t]*(?:Reproduce\b|Please reproduce\b|Re-run\b)", re.IGNORECASE)


def _strip_crash_transcripts(text: str) -> str:
    """Remove pasted `Fix This Crash` command/exit/output blocks (R1-NEW-05).

    The block starts at a ``Command:`` line whose next few lines carry an
    ``Exit code:``/``Output:`` header and runs to the trailing ``Reproduce...``
    boilerplate (or next task marker/end). Everything the user wrote before
    the block and the repair instruction after it are preserved."""
    lines = (text or "").splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        if _CRASH_COMMAND_RE.match(lines[i]):
            header = any(_CRASH_HEADER_RE.match(lines[j])
                         for j in range(i + 1, min(len(lines), i + 8)))
            if header:
                k = i + 1
                while k < len(lines):
                    if _CRASH_TAIL_RE.match(lines[k]) or _TASK_MARKER_RE.match(
                            "\n" + lines[k]):
                        break
                    k += 1
                # Preserve a separating blank line around the removed block.
                if out and out[-1].strip() and k < len(lines) and lines[k].strip():
                    out.append("\n")
                i = k
                continue
        out.append(lines[i])
        i += 1
    return "".join(out)


def strip_injected_task_scaffolding(text: str) -> str:
    """Remove Pedacito's injected creation guidance and crash transcripts.

    Applied before coverage-clause extraction in both ``_requirements_from_task``
    and ``clean_task_for_coverage`` (R1-NEW-05). A clean user task comes back
    byte-identical (modulo no match)."""
    t = _CREATE_GUIDANCE_RE.sub("", text or "")
    t = _strip_crash_transcripts(t)
    return t


def _requirements_from_task(task: str, limit: int = 16) -> list[Requirement]:
    # Only the CURRENT task is mined. An injected handoff/checkpoint carries
    # earlier session notes above a `NEW TASK` / `CURRENT TASK` / `TASK`
    # marker; mining the whole blob turned stale, already-finished work into
    # mandatory requirements of a standalone Ask run (D3).
    # BUG-002: delimited campaign handoff blocks are stripped first, so a
    # prior-WP summary injected BELOW the task marker is never mined either.
    task = strip_handoff_context(task)
    # R-102 / F-03c / F-11: gate / review-packet / autopsy prose is verification
    # failure output, never a requirement of the current task.
    task = strip_review_packet_context(task)
    # R1-NEW-05: injected creation guidance and pasted crash tracebacks are
    # scaffolding/tool transcripts, not user-authored requirement clauses.
    task = strip_injected_task_scaffolding(task)
    # WP06 (R10): the harness-injected prior transcript ("PRIOR CONVERSATION"
    # resume context, consolidated session handoff) is HISTORY of earlier
    # sessions, never a current user instruction: strip it before the task
    # marker split so a stale prior task can never become R1 of this task.
    task = strip_prior_conversation_context(task)
    text = re.split(r"\n(?:NEW TASK|CURRENT TASK|TASK)\n", task or "")[-1].strip()
    if not text:
        return []
    # BUG-008: a nested-markdown brief (numbered sections + leaf bullets)
    # mines its leaves structurally -- each leaf stays whole, and the first
    # section header rides along as the umbrella the planner drops.
    nested = _nested_markdown_task(text)
    if nested:
        merged = _nested_markdown_clauses(text)
    else:
        parts = [(p.strip(" \t\n.,;"), hard)
                 for p, hard in _split_clauses(text) if p.strip(" \t\n.,;")]
        # A fragment with no verb of its own is a continuation of the clause
        # before it ("... with sharps allowed"), not a requirement of its own:
        # merge it back instead of letting it become a nonsense plan step. A
        # hard clause (an explicit bullet/numbered item) is never merged: the
        # author listed it as a separate requirement even if its verb ("document")
        # is not one we recognise.
        merged = []
        for p, hard in parts:
            p = re.sub(r"^(?:[-*]|\d+[.)])\s+", "", p)   # drop the bullet marker
            # A COMPLETED checklist item ("[x] ..." from a stale PLAN.md or
            # handoff) is history, not a requirement of the current task: it
            # must never seed plan steps, coverage seeds or follow-ups (D3).
            if re.match(r"^\[[xX]\]", p):
                continue
            p = re.sub(r"^\[ \]\s*", "", p)              # unchecked box: keep text
            if not p:
                continue
            if merged and not hard and not (
                    _REQ_EDIT_RE.search(p) or _REQ_REPORT_RE.search(p)):
                merged[-1] = merged[-1] + " " + p
            else:
                merged.append(p)
        # A clause that ends in ":" is a list introduction ("Required final public
        # API and behavior:"), not a requirement of its own: it became R1 and ate a
        # slot the concrete clauses needed (BUG-203/205). Drop it when concrete
        # clauses follow; the full goal still rides along as the task background.
        if len(merged) > 1:
            merged = [p for p in merged if not p.rstrip().endswith(":")]
            # The same introduction without its colon ("In this repository,
            # please implement the following", "You need to update the app so
            # that") is still a preamble, not R1 (consolidated sweep, item 2).
            merged = _strip_lead_preamble(merged)
    # B2: a clause that is ONLY how-to-answer / formatting guidance ("Write
    # the entire file in one reply", "around 300 lines", "with brief section
    # comments") is an instruction TO the model, never required code content:
    # drop it so it cannot become a phantom coverage clause, plan step or
    # follow-up seed. Prohibitions stay (they are tracked as constraints,
    # BUG-306) and a clause with real content beside its meta phrases keeps
    # its full text. Filtering AFTER mining preserves the clause structure
    # (indentation, prohibition tails, the >=2-clause coverage gate).
    merged = [p for p in merged if not _is_meta_instruction_clause(p)]
    task_kind = "edit" if _REQ_EDIT_RE.search(text) else (
        "report" if _REQ_REPORT_RE.search(text) else "edit")
    reqs: list[Requirement] = []
    for p in merged:
        if len(p) < 8 and not nested:
            continue
        words = [w for w in _WORD_RE.findall(p) if w.lower() not in _VERBS]
        words += re.findall(r"\b\d+\b", p)
        literals = [lit for lit in _quoted_literals(p)
                    if not _literal_is_code_fragment(lit)]
        # Quoted copy leads the terms: it is the exact thing the user asked to
        # see (or stop seeing) on the page.
        words = literals + words
        # BUG-328: the clause used to be clipped to 140 chars and its terms
        # capped at the first 8 in occurrence order, so the tail of a long
        # compound clause (handler names, the `presets:` argument, the
        # preset-change behaviour) vanished from the ledger and coverage could
        # never see it. Keep the FULL clause text and rank identifier-like
        # terms first so the distinctive tail survives the cap.
        ident = [w for w in words if _IDENT_TERM_RE.search(w) or w in literals]
        plain = [w for w in words if not _IDENT_TERM_RE.search(w)
                 and w not in literals]
        terms = list(dict.fromkeys(ident + plain))[:16]
        if terms:
            # BUG-809: a protective tail merged into its edit clause by the
            # fragment merger ("Change index.html. Touch nothing else." ->
            # one clause) still carries the edit verb and the file name: that
            # clause IS the task, and classifying it as a pure constraint
            # silently dropped the whole requirement — an edit task then had
            # zero tracked edit clauses, so the review provenance map, the
            # coverage seeds and the unaccepted-change guard all went blind.
            # A prohibition that LEADS its clause ("Do not modify game.js.",
            # "Keep index.html unchanged.") is still a pure constraint and
            # outranks the edit words it contains (BUG-306); only a trailing
            # phrase absorbed by the merger is overruled.
            edit_outranks = bool(
                _REQ_EDIT_RE.search(p) and _FILE_TOKEN_RE.search(p)
                and not _CONSTRAINT_HEAD_RE.search(p)
                and not _CONSTRAINT_KEEP_RE.search(p))
            constraint = _is_constraint_clause(p) and not edit_outranks
            kind = ("constraint" if constraint
                    else _clause_kind(p, task_kind))
            rep_from, rep_to = _replace_pairs(p)
            reqs.append(Requirement(
                p, terms, kind, req_id=f"R{len(reqs) + 1}",
                literals=literals,
                literal_remove=bool(_REMOVE_LITERAL_RE.search(p)),
                replace_from=rep_from, replace_to=rep_to))
    # BUG-203/212/223: the old default cap of five silently truncated a six-
    # bullet repair (and a three-clause task the splitter expanded to eleven
    # sentences), so the tail clauses never existed for coverage or provenance
    # to see and the run exited 0 after addressing only the head. Sixteen slots
    # hold a realistic multi-file brief (R6+ survived hunts #8-#12's twelve);
    # the cap still bounds a runaway split.
    # BUG-008: the cap used to SLICE the overflow away silently -- the tail
    # bullets of a long nested brief simply ceased to exist. Group the
    # overflow into ONE final requirement instead, so every clause still
    # rides along (the planner's limit+1 ledger and its own slice can then
    # never drop a grouped tail). Constraints stay separate: they bind the
    # model but are not steps, and must not be merged into an edit step.
    if limit >= 3 and len(reqs) >= limit:
        keep = reqs[:limit - 2]
        overflow = reqs[limit - 2:]
        edits = [r for r in overflow if r.kind != "constraint"]
        constraints = [r for r in overflow if r.kind == "constraint"]
        if edits:
            text = "; ".join(r.text for r in edits)
            terms = list(dict.fromkeys(
                t for r in edits for t in r.terms))[:16]
            literals = list(dict.fromkeys(
                lit for r in edits for lit in r.literals))
            kind = ("edit" if any(r.kind == "edit" for r in edits)
                    else edits[0].kind)
            keep.append(Requirement(
                text, terms, kind, req_id=f"R{len(keep) + 1}",
                literals=literals,
                literal_remove=any(r.literal_remove for r in edits),
                replace_from=next(
                    (r.replace_from for r in edits if r.replace_from), []),
                replace_to=next(
                    (r.replace_to for r in edits if r.replace_to), [])))
        reqs = keep + constraints
    return reqs[:limit]


def _norm_workspace_rev(rev: Any) -> dict[str, Any] | str | None:
    """Normalize a WorkspaceRevision object, dict, or string for ledger projection."""
    if rev is None:
        return None
    if isinstance(rev, dict):
        return dict(rev)
    to_dict = getattr(rev, "to_dict", None)
    if callable(to_dict):
        try:
            d = to_dict()
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    if any(hasattr(rev, attr) for attr in ("index_generation", "git_head", "mutation_seq")):
        return {
            "index_generation": int(getattr(rev, "index_generation", 0) or 0),
            "git_head": str(getattr(rev, "git_head", "") or ""),
            "mutation_seq": int(getattr(rev, "mutation_seq", 0) or 0),
        }
    text = str(rev).strip()
    return text or None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8", errors="replace")).hexdigest()


_LEDGER_PASS_COUNT_RE = re.compile(r"\b([1-9]\d*)\s+passed\b", re.IGNORECASE)
_LEDGER_FAIL_COUNT_RE = re.compile(r"\b([1-9]\d*)\s+(?:failed|errors?)\b", re.IGNORECASE)
_LEDGER_SKIP_RE = re.compile(
    r"(?:"
    r"collected\s+0\s+items"
    r"|no\s+tests?\s+ran"
    r"|no\s+test\s+command"
    r"|all\s+tests?\s+skipped"
    r"|\b0\s+passed\b"
    r")",
    re.IGNORECASE,
)


def _is_skipped_check_output(output: str, returncode: int | None = None) -> bool:
    if returncode == 5:
        return True
    text = str(output or "")
    if not text.strip():
        return False
    if _LEDGER_SKIP_RE.search(text):
        return True
    if re.search(r"\bskipped\b", text, re.IGNORECASE) and not _LEDGER_PASS_COUNT_RE.search(text):
        return True
    return False


def _detect_modified_tests(
    *,
    modified_tests: bool = False,
    verdict: Any = None,
    expected_test_hashes: dict[str, str] | None = None,
    current_test_hashes: dict[str, str] | None = None,
    root: Path | str | None = None,
) -> bool:
    if modified_tests:
        return True
    if verdict is not None:
        status = str(getattr(verdict, "status", "") or "").lower()
        if status in ("test_tampering", "modified_tests"):
            return True
    if expected_test_hashes:
        cur_map: dict[str, str] = {}
        if current_test_hashes is not None:
            cur_map = {fileio.path_key(k): str(v) for k, v in current_test_hashes.items()}
        elif root is not None:
            rpath = Path(root)
            for rel in expected_test_hashes:
                norm = fileio.normalise_rel(rel)
                p = rpath / norm
                if p.is_file():
                    try:
                        cur_map[fileio.path_key(norm)] = hashlib.sha256(p.read_bytes()).hexdigest()
                    except OSError:
                        pass
        for rel, exp_sha in expected_test_hashes.items():
            key = fileio.path_key(rel)
            if cur_map.get(key) != str(exp_sha):
                return True
        if current_test_hashes is not None:
            exp_keys = {fileio.path_key(k) for k in expected_test_hashes}
            if set(cur_map.keys()) != exp_keys:
                return True
    return False


def _detect_baseline_failure(
    *,
    baseline_failure: bool = False,
    tests_preexisting_only: bool = False,
    baseline_failures: Any = None,
    runner_output: str = "",
    verdict: Any = None,
) -> bool:
    if baseline_failure or tests_preexisting_only:
        return True
    if verdict is not None and (
        bool(getattr(verdict, "baseline_only", False))
        or str(getattr(verdict, "status", "") or "").lower() == "baseline_failure"
    ):
        return True
    if not baseline_failures:
        return False
    if isinstance(baseline_failures, bool):
        return baseline_failures
    out = str(runner_output or "")
    if _LEDGER_FAIL_COUNT_RE.search(out) or "FAILED" in out:
        return True
    return bool(baseline_failures)


def _compute_evidence_sha(
    req: Requirement,
    *,
    explicit_sha: str = "",
    runner_output: str = "",
    verified_files: list[str] | tuple[str, ...] = (),
    root: Path | str | None = None,
) -> str:
    if str(explicit_sha or "").strip():
        return str(explicit_sha).strip()
    if str(runner_output or "").strip():
        return _sha256_text(runner_output)
    if root is not None and verified_files:
        rpath = Path(root)
        parts: list[str] = []
        for rel in sorted(verified_files):
            p = rpath / fileio.normalise_rel(rel)
            if p.is_file():
                try:
                    fsha = hashlib.sha256(p.read_bytes()).hexdigest()
                except OSError:
                    fsha = "unreadable"
            else:
                fsha = "missing"
            parts.append(f"{rel}:{fsha}")
        if parts:
            return _sha256_text("|".join(parts))
    material = (
        f"{req.req_id}|{req.workspace_revision}|{req.check_cmd}|"
        + ",".join(sorted(verified_files))
    )
    return _sha256_text(material)


def requirement_ledger(
    task: str,
    limit: int = 16,
    *,
    tracker: "RequirementTracker | None" = None,
    include_status: bool = False,
) -> list[Any]:
    """[(requirement text, key terms)] for up to `limit` clauses of the task.
    Heuristic and free: split on sentence/bullet/`and add ...` boundaries, keep
    each clause's distinctive words (identifiers, file names, numbers,
    quoted text). Constraint clauses ("change nothing else") are excluded: they
    bind the model but are not steps to implement (BUG-306).

    When ``include_status=True``, returns the structured verification-status
    projection linking ``requirement_id -> workspace_revision -> check_cmd ->
    evidence_sha`` (using ``tracker`` when provided, else a fresh tracker).
    """
    if include_status:
        tr = (tracker if (tracker is not None
                          and (not task or tracker_matches_task(tracker, task)))
              else RequirementTracker(task, limit))
        return tr.requirement_ledger()
    return [(r.text, r.terms) for r in _requirements_from_task(task, limit)
            if r.kind != "constraint"]


class VersionedList(list):
    """A list that can also be called (``obj.versions()``) for ergonomics."""

    def __call__(self):
        return [copy.deepcopy(v) for v in self]


class RevisionResult(dict):
    """Dict result whose truthiness follows ``ok`` (rejections are falsy)."""

    @property
    def ok(self) -> bool:
        return bool(self.get("ok"))

    def __bool__(self) -> bool:
        return self.ok


def _norm_criteria_list(criteria: Any) -> list[Any]:
    if criteria is None:
        return []
    if isinstance(criteria, (str, Requirement)):
        criteria = [criteria]
    elif isinstance(criteria, dict):
        criteria = [criteria]
    out: list[Any] = []
    for idx, item in enumerate(criteria, 1):
        if isinstance(item, Requirement):
            out.append({
                "id": item.req_id or f"C{idx}",
                "text": item.text,
                "kind": item.kind,
            })
        elif isinstance(item, dict):
            copy_item = copy.deepcopy(item)
            text = (copy_item.get("text") or copy_item.get("criterion")
                    or copy_item.get("description") or copy_item.get("name")
                    or copy_item.get("requirement") or "")
            copy_item.setdefault("text", str(text or ""))
            copy_item.setdefault(
                "id", copy_item.get("req_id")
                or copy_item.get("requirement_id") or f"C{idx}")
            out.append(copy_item)
        else:
            text = str(item or "").strip()
            if text:
                out.append(text)
    return out


def _criterion_text(item: Any) -> str:
    if isinstance(item, Requirement):
        return item.text
    if isinstance(item, dict):
        return str(item.get("text") or item.get("criterion")
                   or item.get("description") or item.get("name")
                   or item.get("requirement") or "").strip()
    return str(item or "").strip()


def _criterion_key(item: Any, idx: int = 0) -> str:
    if isinstance(item, dict):
        for key in ("id", "req_id", "requirement_id", "key", "name"):
            val = item.get(key)
            if val not in (None, ""):
                return f"{key}:{val}"
    text = _criterion_text(item)
    return "text:" + text if text else f"idx:{idx}"


def _criteria_digest(criteria: list[Any]) -> str:
    import json
    blob = json.dumps(criteria, sort_keys=True, ensure_ascii=False,
                      default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def diff_criteria_lists(old: Any, new: Any) -> dict[str, Any]:
    """Structured + unified diff between two criteria lists (diffable versions)."""
    import difflib
    old_n = _norm_criteria_list(old)
    new_n = _norm_criteria_list(new)
    old_map = {_criterion_key(v, i): v
               for i, v in enumerate(old_n, 1)}
    new_map = {_criterion_key(v, i): v
               for i, v in enumerate(new_n, 1)}
    added = [new_map[k] for k in new_map if k not in old_map]
    removed = [old_map[k] for k in old_map if k not in new_map]
    changed: list[dict[str, Any]] = []
    unchanged: list[Any] = []
    for key, new_val in new_map.items():
        if key not in old_map:
            continue
        old_val = old_map[key]
        if old_val != new_val:
            changed.append({
                "id": key,
                "old": copy.deepcopy(old_val),
                "new": copy.deepcopy(new_val),
                "old_text": _criterion_text(old_val),
                "new_text": _criterion_text(new_val),
            })
        else:
            unchanged.append(copy.deepcopy(new_val))
    def _lines(vals: list[Any]) -> list[str]:
        return [f"- {_criterion_text(v)}\n" for v in vals]
    diff = "".join(difflib.unified_diff(
        _lines([old_map[k] for k in old_map]),
        _lines([new_map[k] for k in new_map]),
        fromfile="criteria-old", tofile="criteria-new"))
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged": unchanged,
        "diff": diff,
        "unified_diff": diff,
        "changed_any": bool(added or removed or changed),
        "old_digest": _criteria_digest(old_n),
        "new_digest": _criteria_digest(new_n),
    }


def _iso_now() -> str:
    from datetime import datetime, timezone
    return (datetime.now(timezone.utc).isoformat(timespec="seconds")
            .replace("+00:00", "Z"))


class RequirementTracker:
    """Run-scoped requirement evidence state machine.

    The tracker is deliberately deterministic: every transition comes from a
    tool result or a proposed patch the harness already has, never from another
    model call. It powers both the gather completion gate (oldest unmet
    requirement) and the answer-phase source packer (pinned located spans).
    """

    def __init__(self, task: str = "", limit: int = 16, *,
                 root_task_id: str = "", attempt_id: int = 1,
                 worktree_path: str = "", worktree_branch: str = "",
                 workspace_revision: Any = None, root_task: Any = None,
                 criteria: Any = None, criteria_version: int = 0,
                 criteria_versions: Any = None, prior_context: Any = None):
        self.task = task or ""
        # WP06 (R10): the provenance split keeps the harness-injected prior
        # transcript ("PRIOR CONVERSATION" resume context, consolidated
        # session handoff) OUT of the mined ledger: `current_task` is the
        # only source the requirements are read from, `prior_context` is
        # carried separately as background. An explicitly supplied
        # `prior_context` (e.g. carried over from a checkpoint record) wins
        # over the one embedded in the task text.
        self.current_task, self.prior_context = split_task_sources(self.task)
        if prior_context is not None:
            self.prior_context = str(prior_context)
        self.items = _requirements_from_task(self.task, limit)
        # WP06 (R05): explicit outstanding obligations -- obligations
        # recorded from prior context / checkpoints that the continuation
        # must still honour, kept separate from the current-task ledger.
        self._recorded_obligations: list[dict[str, Any]] = []
        # Normalised file tokens named by the task (used to satisfy generic
        # file-read requirements on a successful read, R1-NEW-02).
        self.task_files = {fileio.path_key(t)
                           for t in _FILE_TOKEN_RE.findall(self.task)}
        self.workspace_revision = _norm_workspace_rev(workspace_revision)
        self.root_task_id = str(root_task_id or "")
        try:
            self.attempt_id = max(1, int(attempt_id or 1))
        except (TypeError, ValueError):
            self.attempt_id = 1
        self.worktree_path = str(worktree_path or "")
        self.worktree_branch = str(worktree_branch or "")
        self.root_task: Any = None
        if root_task is not None:
            self.attach_root_task(root_task)
        elif self.root_task_id or self.attempt_id > 1 or self.worktree_path:
            from ..session_store import RootTaskRecord
            self.root_task = RootTaskRecord(
                root_task_id=self.root_task_id,
                objective=self.task,
                attempt_id=self.attempt_id,
                workspace_revision=copy.deepcopy(self.workspace_revision),
                worktree_path=self.worktree_path,
                worktree_branch=self.worktree_branch,
            )
        # WP-9316 (Slice 16B): versioned criteria (append-only, diffable)
        # behind the existing tracker/root-task state contract.
        if criteria is None and self.root_task is not None:
            attached = getattr(self.root_task, "criteria", None)
            if attached:
                criteria = attached
        if criteria_versions is None and self.root_task is not None:
            attached_versions = getattr(
                self.root_task, "criteria_versions", None)
            if attached_versions:
                criteria_versions = attached_versions
        self.criteria: list[Any] = _norm_criteria_list(criteria) \
            if criteria is not None else [
                r.text for r in self.items if r.kind != "constraint"]
        self.criteria_versions: VersionedList = VersionedList()
        self.criteria_version: int = 0
        self._hunks: dict[str, list[dict[str, Any]]] = {}
        if isinstance(criteria_versions, (list, tuple)) and criteria_versions:
            for item in criteria_versions:
                if isinstance(item, dict):
                    self.criteria_versions.append(copy.deepcopy(item))
            if self.criteria_versions:
                self.criteria_version = max(
                    int(v.get("version") or i + 1)
                    for i, v in enumerate(self.criteria_versions))
                last = self.criteria_versions[-1]
                loaded = last.get("criteria", last.get("content"))
                if loaded is not None:
                    self.criteria = _norm_criteria_list(loaded)
        else:
            self._record_criteria_version(
                self.criteria, note="initial", version=1)
        if criteria_version:
            try:
                self.criteria_version = max(self.criteria_version,
                                            int(criteria_version))
            except (TypeError, ValueError):
                pass
        self._sync_criteria_root_task()

    def _sync_criteria_root_task(self) -> None:
        if self.root_task is None:
            return
        self.root_task.criteria = copy.deepcopy(self.criteria)
        self.root_task.criteria_versions = [
            copy.deepcopy(v) for v in self.criteria_versions]
        self.root_task.criteria_version = int(self.criteria_version)

    def _record_criteria_version(
        self, criteria: Any, *, note: str = "", actor: str = "",
        version: int | None = None, task: str | None = None,
        items: list[Requirement] | None = None,
    ) -> dict[str, Any]:
        content = _norm_criteria_list(criteria)
        next_v = (int(version) if version is not None
                  else int(self.criteria_version or 0) + 1)
        parent = int(self.criteria_version or 0)
        entry = {
            "version": next_v,
            "parent_version": parent if version is None else max(0, next_v - 1),
            "criteria": copy.deepcopy(content),
            "content": copy.deepcopy(content),
            "items": [r.to_dict() for r in (items if items is not None
                                            else self.items)],
            "task": str(self.task if task is None else task),
            "digest": _criteria_digest(content),
            "note": str(note or ""),
            "actor": str(actor or ""),
            "created_at": _iso_now(),
        }
        # replace only if same version exists (reload/repair), else append
        for i, existing in enumerate(self.criteria_versions):
            if int(existing.get("version") or 0) == next_v:
                self.criteria_versions[i] = entry
                break
        else:
            self.criteria_versions.append(entry)
        self.criteria_version = max(int(self.criteria_version or 0), next_v)
        self.criteria = copy.deepcopy(content)
        return copy.deepcopy(entry)

    def update_criteria(self, criteria: Any, *, task: str | None = None,
                        note: str = "", actor: str = "",
                        version: int | None = None) -> dict[str, Any]:
        """Append a new criteria version and adopt it (old versions preserved)."""
        content = _norm_criteria_list(criteria)
        if task is not None:
            self.task = str(task or "")
        # Rebuild requirements preserving state for unchanged criteria.
        old_items = list(self.items)
        new_items: list[Requirement] = []
        for idx, item in enumerate(content, 1):
            if isinstance(item, Requirement):
                req = copy.deepcopy(item)
                new_items.append(req)
                continue
            text = _criterion_text(item)
            if not text:
                continue
            wanted_id = ""
            if isinstance(item, dict):
                wanted_id = str(item.get("req_id") or item.get("id") or "")
            match = next((r for r in old_items
                          if (wanted_id and r.req_id == wanted_id)
                          or r.text == text), None)
            if match is not None:
                req = copy.deepcopy(match)
                if wanted_id:
                    req.req_id = wanted_id
                if text:
                    req.text = text
                new_items.append(req)
                continue
            derived = _requirements_from_task(text, limit=1)
            if derived:
                req = derived[0]
                req.req_id = wanted_id or f"R{len(new_items) + 1}"
            else:
                words = [w for w in _WORD_RE.findall(text)
                         if w.lower() not in _VERBS]
                req = Requirement(text, list(dict.fromkeys(words))[:16],
                                  req_id=wanted_id or f"R{len(new_items) + 1}")
            new_items.append(req)
        self.items = new_items
        entry = self._record_criteria_version(
            content, note=note, actor=actor, version=version,
            task=self.task, items=self.items)
        self._sync_criteria_root_task()
        return entry

    set_criteria = update_criteria
    record_criteria = update_criteria
    update_task = update_criteria

    def list_criteria_versions(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(v) for v in self.criteria_versions]

    criteria_history = list_criteria_versions

    @property
    def current_criteria_version(self) -> int:
        return int(self.criteria_version or 0)

    latest_criteria_version = current_criteria_version

    def get_criteria_version_entry(self, version: Any = None
                                   ) -> dict[str, Any] | None:
        if version is None:
            version = self.criteria_version
        try:
            want = int(version)
        except (TypeError, ValueError):
            want = None
        for entry in self.criteria_versions:
            if want is not None and int(entry.get("version") or 0) == want:
                return copy.deepcopy(entry)
        return None

    def get_criteria_version(self, version: Any = None) -> list[Any]:
        entry = self.get_criteria_version_entry(version)
        if entry is None:
            return []
        content = entry.get("criteria", entry.get("content"))
        return copy.deepcopy(content if isinstance(content, list) else [])

    criteria_at_version = get_criteria_version

    def diff_criteria(self, from_version: Any = None, to_version: Any = None,
                      **kwargs: Any) -> dict[str, Any]:
        if "v1" in kwargs:
            from_version = kwargs["v1"]
        if "v2" in kwargs:
            to_version = kwargs["v2"]
        if "from_" in kwargs:
            from_version = kwargs["from_"]
        if from_version is None and to_version is None:
            versions = [v for v in self.criteria_versions]
            if len(versions) >= 2:
                from_version = versions[-2].get("version")
                to_version = versions[-1].get("version")
            else:
                from_version = to_version = self.criteria_version
        if to_version is None:
            to_version = self.criteria_version
        if isinstance(from_version, list):
            old = from_version
        else:
            old = self.get_criteria_version(from_version)
        if isinstance(to_version, list):
            new = to_version
        else:
            new = self.get_criteria_version(to_version)
        out = diff_criteria_lists(old, new)
        if not isinstance(from_version, list):
            out["from_version"] = from_version
        if not isinstance(to_version, list):
            out["to_version"] = to_version
        return out

    diff_criteria_versions = diff_criteria
    diff_versions = diff_criteria
    criteria_diff = diff_criteria

    def revert_criteria(self, version: Any, *, note: str = "",
                        actor: str = "") -> dict[str, Any]:
        content = self.get_criteria_version(version)
        return self.update_criteria(
            content, note=note or f"revert to version {version}",
            actor=actor)

    # ---- hunk revision (append-only; stale base revisions rejected) -------
    def record_hunk(self, hunk_id: str, *, file: str = "",
                    before: str = "", after: str = "",
                    requirement_id: str = "",
                    metadata: dict | None = None) -> dict[str, Any]:
        hid = str(hunk_id or "").strip()
        if not hid:
            return RevisionResult(ok=False, status="rejected",
                                  reason="missing_hunk_id")
        rows = self._hunks.setdefault(hid, [])
        if rows:
            return self.revise_hunk(
                hid, before=before, after=after, file=file,
                base_revision=len(rows), requirement_id=requirement_id,
                metadata=metadata)
        entry = {
            "hunk_id": hid,
            "revision": 1,
            "base_revision": 0,
            "file": str(file or ""),
            "before": str(before or ""),
            "after": str(after or ""),
            "original": str(before or ""),
            "revised": str(after or ""),
            "requirement_id": str(requirement_id or ""),
            "status": "recorded",
            "created_at": _iso_now(),
            "metadata": dict(metadata or {}),
        }
        rows.append(entry)
        out = RevisionResult(copy.deepcopy(entry))
        out.update(ok=True, status="recorded")
        return out

    def revise_hunk(self, hunk_id: str, *, before: str | None = None,
                    after: str | None = None, original: str | None = None,
                    revised: str | None = None, file: str = "",
                    base_revision: int | None = None,
                    reason: str = "", requirement_id: str = "",
                    metadata: dict | None = None) -> RevisionResult:
        hid = str(hunk_id or "").strip()
        rows = self._hunks.setdefault(hid, [])
        current = len(rows)
        if base_revision is None and current:
            # default to the current revision when omitted
            base_revision = current
        if base_revision is not None:
            try:
                base = int(base_revision)
            except (TypeError, ValueError):
                return RevisionResult(
                    ok=False, status="rejected",
                    reason="malformed_hunk_revision", hunk_id=hid,
                    current_revision=current)
            if base != current:
                stale = base < current
                return RevisionResult(
                    ok=False,
                    status="rejected",
                    reason=("stale_hunk_revision" if stale
                            else "unknown_hunk_revision"),
                    hunk_id=hid, base_revision=base, revision=current)
        new_before = (before if before is not None
                      else original if original is not None
                      else (rows[-1].get("after", "") if rows else ""))
        new_after = (after if after is not None
                     else revised if revised is not None
                     else (rows[-1].get("after", "") if rows else ""))
        entry = {
            "hunk_id": hid,
            "revision": current + 1,
            "base_revision": current,
            "file": str(file or (rows[-1].get("file", "") if rows else "")),
            "before": str(new_before or ""),
            "after": str(new_after or ""),
            "original": str(new_before or ""),
            "revised": str(new_after or ""),
            "requirement_id": str(
                requirement_id or (rows[-1].get("requirement_id", "")
                                    if rows else "")),
            "reason": str(reason or ""),
            "status": "revised",
            "created_at": _iso_now(),
            "metadata": dict(metadata or {}),
        }
        rows.append(entry)          # append-only: never rewrite old entries
        out = RevisionResult(copy.deepcopy(entry))
        out.update(ok=True, status="revised")
        return out

    def hunk_revisions(self, hunk_id: str = "") -> list[dict[str, Any]]:
        if hunk_id:
            return [copy.deepcopy(r) for r in self._hunks.get(str(hunk_id), [])]
        out: list[dict[str, Any]] = []
        for rows in self._hunks.values():
            out.extend(copy.deepcopy(r) for r in rows)
        return out

    def current_hunk_revision(self, hunk_id: str) -> int:
        return len(self._hunks.get(str(hunk_id), []))

    def get_hunk_revision(self, hunk_id: str, revision: Any = None
                          ) -> dict[str, Any] | None:
        rows = self._hunks.get(str(hunk_id), [])
        if not rows:
            return None
        if revision is None:
            return copy.deepcopy(rows[-1])
        try:
            want = int(revision)
        except (TypeError, ValueError):
            return None
        for row in rows:
            if int(row.get("revision") or 0) == want:
                return copy.deepcopy(row)
        return None

    def diff_hunk_revisions(self, hunk_id: str, rev_a: Any = None,
                            rev_b: Any = None) -> dict[str, Any]:
        import difflib
        rows = self._hunks.get(str(hunk_id), [])
        a = self.get_hunk_revision(hunk_id, rev_a) if rev_a is not None else (
            copy.deepcopy(rows[-2]) if len(rows) >= 2 else None)
        b = self.get_hunk_revision(hunk_id, rev_b) if rev_b is not None else (
            copy.deepcopy(rows[-1]) if rows else None)
        old_text = str((a or {}).get("after") or (a or {}).get("revised") or "")
        new_text = str((b or {}).get("after") or (b or {}).get("revised") or "")
        diff = "".join(difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"{hunk_id}@{(a or {}).get('revision', '?')}",
            tofile=f"{hunk_id}@{(b or {}).get('revision', '?')}"))
        return {
            "hunk_id": str(hunk_id),
            "a": a,
            "b": b,
            "revision_a": (a or {}).get("revision"),
            "revision_b": (b or {}).get("revision"),
            "diff": diff,
            "changed": old_text != new_text,
        }

    # ---- durable root-task continuity (WP-9314) --------------------------
    def attach_root_task(self, root_task: Any) -> Any:
        """Attach a RootTaskRecord (or mapping) to this tracker."""
        from ..session_store import RootTaskRecord
        if isinstance(root_task, RootTaskRecord):
            self.root_task = root_task
        else:
            self.root_task = RootTaskRecord.from_dict(root_task)
        if self.root_task.root_task_id:
            self.root_task_id = self.root_task.root_task_id
        if self.root_task.attempt_id:
            self.attempt_id = max(self.attempt_id, int(self.root_task.attempt_id))
        path, branch = self.root_task.current_worktree()
        if path and not self.worktree_path:
            self.worktree_path = path
        if branch and not self.worktree_branch:
            self.worktree_branch = branch
        if self.root_task.workspace_revision is not None and                 self.workspace_revision is None:
            self.workspace_revision = copy.deepcopy(
                self.root_task.workspace_revision)
        return self.root_task

    def to_dict(self) -> dict[str, Any]:
        """Serializable snapshot preserving requirement states across restart."""
        return {
            "version": 1,
            "task": self.task,
            "items": [r.to_dict() for r in self.items],
            "prior_context": self.prior_context,
            "outstanding_obligations":
                copy.deepcopy(self._recorded_obligations),
            "workspace_revision": copy.deepcopy(self.workspace_revision),
            "root_task_id": self.root_task_id,
            "attempt_id": int(self.attempt_id),
            "worktree_path": self.worktree_path,
            "worktree_branch": self.worktree_branch,
            "root_task": (
                self.root_task.to_dict() if self.root_task is not None else {}
            ),
            "criteria": copy.deepcopy(self.criteria),
            "criteria_version": int(self.criteria_version),
            "criteria_versions": copy.deepcopy(
                list(self.criteria_versions)),
            "hunks": {k: copy.deepcopy(v) for k, v in self._hunks.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "RequirementTracker":
        data = data if isinstance(data, dict) else {}
        task = str(data.get("task") or "")
        tracker = cls(
            task,
            root_task_id=str(data.get("root_task_id") or ""),
            attempt_id=int(data.get("attempt_id") or 1),
            worktree_path=str(data.get("worktree_path") or ""),
            worktree_branch=str(data.get("worktree_branch") or ""),
            workspace_revision=copy.deepcopy(data.get("workspace_revision")),
        )
        raw_items = data.get("items")
        if isinstance(raw_items, list):
            tracker.items = [
                Requirement.from_dict(item)
                for item in raw_items if isinstance(item, dict)
            ]
        # Backward-compatible legacy single-level record:
        if isinstance(data.get("requirements"), list):
            tracker.items = [
                Requirement.from_dict(item)
                for item in data.get("requirements") or ()
                if isinstance(item, dict)
            ]
        # WP06: restore the provenance split and the explicit outstanding
        # obligations recorded from prior context / checkpoints.
        prior = data.get("prior_context")
        if isinstance(prior, str) and prior:
            tracker.prior_context = prior
        raw_obligations = data.get("outstanding_obligations")
        if isinstance(raw_obligations, list) and raw_obligations:
            tracker._recorded_obligations = [
                copy.deepcopy(row) for row in raw_obligations
                if isinstance(row, dict)]
        if data.get("root_task") not in (None, {}, ""):
            tracker.attach_root_task(data.get("root_task"))
        if not tracker.task and tracker.root_task is not None:
            tracker.task = tracker.root_task.objective or ""
        if not isinstance(raw_items, list) and not isinstance(
                data.get("requirements"), list) and tracker.task:
            tracker.items = _requirements_from_task(tracker.task)
        # WP-9316 (Slice 16B): restore versioned criteria / hunk revisions;
        # legacy records without them seed version 1 from their items.
        raw_versions = data.get("criteria_versions")
        if isinstance(raw_versions, list) and raw_versions:
            tracker.criteria_versions = VersionedList(
                copy.deepcopy(v) for v in raw_versions if isinstance(v, dict))
            tracker.criteria_version = max(
                [int(v.get("version") or i + 1)
                 for i, v in enumerate(tracker.criteria_versions)] or [1])
            last = tracker.criteria_versions[-1] if tracker.criteria_versions else {}
            loaded = last.get("criteria", last.get("content"))
            tracker.criteria = _norm_criteria_list(
                loaded if loaded is not None else data.get("criteria"))
        else:
            if "criteria" in data and data.get("criteria") is not None:
                tracker.criteria = _norm_criteria_list(data.get("criteria"))
            else:
                tracker.criteria = [
                    r.text for r in tracker.items if r.kind != "constraint"]
            tracker.criteria_versions = VersionedList()
            tracker.criteria_version = 0
            tracker._record_criteria_version(
                tracker.criteria, note="restored", version=1,
                task=tracker.task, items=tracker.items)
        raw_cv = data.get("criteria_version")
        if raw_cv:
            try:
                tracker.criteria_version = max(
                    tracker.criteria_version, int(raw_cv))
            except (TypeError, ValueError):
                pass
        raw_hunks = data.get("hunks", data.get("hunk_revisions"))
        if isinstance(raw_hunks, dict):
            tracker._hunks = {
                str(k): [copy.deepcopy(r) for r in v if isinstance(r, dict)]
                for k, v in raw_hunks.items() if isinstance(v, list)}
        elif isinstance(raw_hunks, list):
            for row in raw_hunks:
                if not isinstance(row, dict):
                    continue
                hid = str(row.get("hunk_id") or row.get("id") or "")
                if hid:
                    tracker._hunks.setdefault(hid, []).append(copy.deepcopy(row))
        tracker._sync_criteria_root_task()
        return tracker

    def to_json(self) -> str:
        import json
        return json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False,
                          default=str)

    @classmethod
    def from_json(cls, raw: str) -> "RequirementTracker":
        import json
        data = json.loads(raw) if raw else {}
        return cls.from_dict(data if isinstance(data, dict) else {})

    def snapshot(self) -> dict[str, Any]:
        return self.to_dict()

    @classmethod
    def restore(cls, data: dict[str, Any] | None) -> "RequirementTracker":
        return cls.from_dict(data)

    def _identity_rejection(
        self,
        *,
        attempt_id: Any = None,
        worktree: Any = None,
        worktree_path: Any = None,
        worktree_branch: Any = None,
    ) -> str:
        """Reject evidence tagged for a stale attempt or a different worktree."""
        if attempt_id is not None:
            try:
                ev_attempt = int(attempt_id)
            except (TypeError, ValueError):
                return "stale_attempt"
            if ev_attempt != int(self.attempt_id or 1):
                return "stale_attempt"
        root_path, root_branch = ("", "")
        if self.root_task is not None:
            root_path, root_branch = self.root_task.current_worktree()
        cur_path = self.worktree_path or root_path or ""
        cur_branch = self.worktree_branch or root_branch or ""
        ev_path = ""
        ev_branch = ""
        if isinstance(worktree, dict):
            ev_path = str(worktree.get("path")
                          or worktree.get("worktree_path") or "")
            ev_branch = str(worktree.get("branch")
                            or worktree.get("worktree_branch") or "")
        elif isinstance(worktree, str):
            ev_path = worktree
        if worktree_path:
            ev_path = str(worktree_path)
        if worktree_branch:
            ev_branch = str(worktree_branch)
        def _norm(v: Any) -> str:
            text = str(v or "").strip().replace("\\", "/")
            if not text:
                return ""
            try:
                return str(Path(text).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                return text.rstrip("/")
        if ev_path and cur_path and _norm(ev_path) != _norm(cur_path):
            return "wrong_worktree"
        if ev_path and not cur_path:
            return "wrong_worktree"
        if ev_branch and cur_branch and ev_branch != cur_branch:
            return "wrong_worktree"
        return ""

    # ---- container conveniences
    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        return len(self.items)

    def __getitem__(self, i):
        return self.items[i]

    @property
    def requirements(self) -> list[Requirement]:
        return self.items

    def states(self) -> list[tuple[str, str]]:
        return [(r.text, r.state) for r in self.items]

    def requirement_ledger(self) -> list[dict[str, Any]]:
        """Explicit verification-status projection (`implemented`, `tested`,
        `verified`, `blocked`, `pending`) linking
        ``requirement_id -> workspace_revision -> check_cmd -> evidence_sha``.
        """
        return [
            req.to_projection(f"R{idx}")
            for idx, req in enumerate(self.items, 1)
            if req.kind != "constraint"
        ]

    verification_ledger = requirement_ledger
    status_projection = requirement_ledger

    # ---- WP06 (R05): explicit outstanding obligations ---------------------
    # The two-phase completion/repair status must be derived from obligations
    # that actually remain outstanding -- not from a reply that merely claims
    # the work is done. The tracker keeps them explicit: every current-task
    # requirement that has not reached its final verified state, plus every
    # obligation recorded from prior context / checkpoints that is not
    # resolved.

    def _obligation_rows(self, obligations: Any, *,
                         source: str) -> list[dict[str, Any]]:
        """Normalise recorded obligations (dicts or plain strings) into rows."""
        if isinstance(obligations, (str, dict, Requirement)):
            obligations = [obligations]
        rows: list[dict[str, Any]] = []
        for item in list(obligations or ()):
            if isinstance(item, Requirement):
                item = {"text": item.text, "requirement_id": item.req_id,
                        "state": item.state}
            if isinstance(item, str):
                item = {"text": item}
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or item.get("requirement")
                       or item.get("description") or "").strip()
            if not text:
                continue
            oid = str(item.get("obligation_id") or item.get("id")
                      or item.get("requirement_id") or "").strip()
            rows.append({
                "obligation_id": oid or (
                    "PO%d" % (len(self._recorded_obligations) + len(rows) + 1)),
                "source": str(item.get("source") or source),
                "requirement_id": str(item.get("requirement_id") or ""),
                "text": text,
                "state": str(item.get("state") or ""),
                "verification_status":
                    str(item.get("verification_status") or ""),
                "resolved": bool(item.get("resolved", False)),
                "resolution_note": str(item.get("resolution_note") or ""),
                "resolved_at": str(item.get("resolved_at") or ""),
            })
        return rows

    def record_outstanding_obligations(self, obligations: Any, *,
                                       source: str = "prior_context") \
            -> list[dict[str, Any]]:
        """Record explicit outstanding obligations (WP06 / R05): requirement
        rows carried over from a prior session / checkpoint that the current
        run must still honour. Accepts dicts, `Requirement` objects or plain
        strings; rows merge by ``obligation_id`` (a re-record updates the row
        in place). Returns a snapshot of every recorded row."""
        for row in self._obligation_rows(obligations, source=source):
            for existing in self._recorded_obligations:
                if existing.get("obligation_id") == row["obligation_id"]:
                    existing.update(copy.deepcopy(row))
                    break
            else:
                self._recorded_obligations.append(copy.deepcopy(row))
        return copy.deepcopy(self._recorded_obligations)

    record_obligations = record_outstanding_obligations

    def resolve_outstanding_obligation(self, obligation_id: Any, *,
                                       resolved: bool = True,
                                       note: str = "") -> bool:
        """Mark one recorded obligation resolved (accepted/verified by the
        continuation). Returns True when a row matched."""
        oid = str(obligation_id or "").strip()
        if not oid:
            return False
        for row in self._recorded_obligations:
            if str(row.get("obligation_id") or "") == oid:
                row["resolved"] = bool(resolved)
                row["resolution_note"] = str(note or "")
                row["resolved_at"] = _iso_now() if resolved else ""
                return True
        return False

    def outstanding_obligations(self) -> list[dict[str, Any]]:
        """The explicit outstanding obligations of this run (WP06 / R05).

        Every requirement of the CURRENT task that has not reached its final
        verified state (an obligation the success derivation must still see),
        followed by every recorded prior-context obligation that is not
        resolved. Constraint clauses never appear: they are satisfied by not
        violating them, and are always final. Each row carries its `source`
        so a caller can tell a current-task gap from a carried-over one."""
        rows: list[dict[str, Any]] = []
        for req in self.items:
            if req.kind == "constraint" or req.final:
                continue
            rows.append({
                "obligation_id": req.req_id or "O%d" % (len(rows) + 1),
                "source": "current_task",
                "requirement_id": req.req_id,
                "text": req.text,
                "kind": req.kind,
                "state": req.state,
                "verification_status": req.verification_status,
                "implemented": req.implemented,
                "tested": bool(req.tested),
                "verified": req.verified,
                "blocked": req.blocked,
                "blocked_reason": req.blocked_reason,
                "resolved": False,
            })
        for row in self._recorded_obligations:
            if row.get("resolved"):
                continue
            copied = copy.deepcopy(row)
            copied.setdefault("source", "prior_context")
            rows.append(copied)
        return rows

    def unmet(self, states=(REQ_UNLOCATED, REQ_LOCATED)) -> list[Requirement]:
        return [r for r in self.items if r.state in states]

    def next_unmet(self, states=(REQ_UNLOCATED, REQ_LOCATED)):
        found = self.unmet(states)
        return found[0] if found else None

    # Alias kept explicit: the gather gate asks for the OLDEST requirement.
    oldest_unmet = next_unmet

    def _advance(self, req: Requirement, target: str) -> bool:
        """Promote `req` monotonically to `target`, filling in the states a
        stronger piece of evidence implies (a verified patch also proves the
        span was read). Returns True when the state changed."""
        if _REQ_ORDER.get(req.state, 0) >= _REQ_ORDER.get(target, 0):
            return False
        req.state = target
        return True

    def _locate(self, req: Requirement, anchors=(), files=()) -> None:
        for rel, a, b in anchors:
            req.add_anchor(rel, a, b)
        for rel in files:
            req.add_anchor(rel, 1, 0)
        self._advance(req, REQ_LOCATED)

    # ---- evidence transitions
    def observe_search(self, action: str, step: dict | None = None,
                       observation: str = "", index=None) -> list[Requirement]:
        """A grep/find/outline/callers/context result that names a requirement
        term (or a file/line anchor) advances it to LOCATED."""
        step = step or {}
        obs = observation or ""
        if obs.startswith("ERROR"):
            return []
        query = " ".join(str(step.get(k) or "") for k in
                         ("pattern", "symbol", "file", "content", "command"))
        anchors = _anchors_from_text(obs, index)
        changed = []
        for req in self.items:
            if req.state not in (REQ_UNLOCATED, REQ_LOCATED):
                continue
            q_hit = _match_score(req.terms, query)
            o_hit = _match_score(req.terms, obs)
            # A grep only locates when its RESULT mentions the term; find /
            # outline / callers may locate from the query itself because their
            # output is a definition list for exactly that query. Anchors alone
            # are generic to the observation, so they do not locate every
            # requirement in the task.
            evidence = o_hit or (
                q_hit and action in ("find", "outline", "callers", "usages",
                                     "context"))
            if not evidence:
                continue
            files = []
            for key in ("file", "pattern", "symbol"):
                val = step.get(key)
                if not isinstance(val, str) or not _match_score(req.terms, val):
                    continue
                rel = _resolve_rel(val, index)
                if rel and "." in val:
                    files.append(rel)
            self._locate(req, anchors, files)
            changed.append(req)
        return changed

    def observe_read(self, file: str, start: int, end: int, text: str = "",
                     index=None) -> list[Requirement]:
        """A displayed read/context span that touches requirement terms or a
        previously located anchor advances the requirement to READ."""
        rel = _resolve_rel(file, index)
        if not rel or (text or "").startswith("ERROR"):
            return []
        changed = []
        for req in self.items:
            if req.final:
                continue
            hit = _match_score(req.terms, rel + "\n" + (text or ""))
            overlap = any(
                _same_file(rel, a_rel) and _spans_overlap(start, end, a, b)
                for a_rel, a, b in req.anchors)
            # R1-NEW-02: a successful read of the file the clause names (or of
            # a task-named target for a generic edit clause) is real read
            # evidence even when the mined terms missed the filename.
            names_file = _clause_names_file(req.text, rel)
            task_target = bool(
                req.is_edit and not _FILE_TOKEN_RE.search(req.text or "")
                and getattr(self, "task_files", None)
                and fileio.path_key(rel) in self.task_files)
            if not (hit or overlap or names_file or task_target):
                continue
            req.add_read(rel, start, end)
            if req.state != REQ_READ and self._advance(req, REQ_READ):
                changed.append(req)
        return changed

    def observe_edit(self, edits=None, *, file: str = "", search: str = "",
                     replace: str = "", ok: bool = True,
                     workspace_revision: Any = None,
                     attempt_id: Any = None, worktree: Any = None,
                     worktree_path: Any = None,
                     worktree_branch: Any = None) -> list[Requirement]:
        """A clean patch whose file/text touches a requirement advances it to
        EDITED (passing through the earlier states, which the patch proves)."""
        if self._identity_rejection(
                attempt_id=attempt_id, worktree=worktree,
                worktree_path=worktree_path,
                worktree_branch=worktree_branch):
            return []
        if edits is None:
            edits = [{"file": file, "search": search,
                      "replace": replace, "ok": ok}]
        elif isinstance(edits, (str, dict)) or hasattr(edits, "file"):
            edits = [edits]
        norm_rev = _norm_workspace_rev(workspace_revision)
        if norm_rev is not None:
            self.workspace_revision = norm_rev
        changed = []
        for e in edits or ():
            if isinstance(e, str):
                e = {"file": e, "search": "", "replace": "", "ok": True}
            if isinstance(e, dict):
                rel = e.get("file", "")
                before = e.get("search", "")
                after = e.get("replace", "")
                good = e.get("ok", True)
            else:
                rel = getattr(e, "file", "")
                before = getattr(e, "search", "") or getattr(e, "before", "")
                after = getattr(e, "replace", "") or getattr(e, "after", "")
                good = getattr(e, "ok", True)
            if not good or not rel:
                continue
            rel = _resolve_rel(rel)
            # BUG-305/330: a hunk used to be evidence for EVERY clause whose
            # generic terms matched the file path, or whose anchors/read spans
            # merely touched the file -- so each file was tagged with every
            # clause in the run. Attribute a hunk only to a clause that names
            # the file, or whose DISTINCTIVE terms appear in the hunk's own
            # search/replace text (not the path, not a read overlap).
            body = f"{before}\n{after}"
            for req in self.items:
                if not req.is_edit:
                    continue
                touches_existing = any(
                    _same_file(rel, f) for f in req.verified_files if f
                ) or any(
                    _same_file(rel, f) for f, _a, _b in req.edit_spans if f
                )
                matched_hunk = True
                if _is_test_author_clause(req.text) \
                        and not _TEST_DECL_RE.search(after or ""):
                    # "Add unit tests for X" is not evidenced by an
                    # import-only hunk to a test file (BUG-205): only a
                    # declaration-bearing edit promotes it.
                    matched_hunk = False
                else:
                    names_file = _clause_names_file(req.text, rel)
                    if not names_file:
                        specific = _specific_terms(req.terms)
                        if _FILE_TOKEN_RE.search(req.text):
                            # The clause scopes itself to named file(s): a hunk
                            # in ANOTHER file serves it only through an
                            # identifier the clause names. A shared prose word
                            # ("pattern", "preset") is not evidence -- that was
                            # the residual all-to-all of BUG-305/330.
                            specific = [t for t in specific
                                        if _IDENT_TERM_RE.search(t)]
                        if not _match_score(specific, body):
                            matched_hunk = False
                if not matched_hunk:
                    # Any subsequent successful edit on a file already in
                    # verified_files or edit_spans invalidates prior
                    # verification regardless of hunk term overlap.
                    if touches_existing and (
                        req.state == REQ_VERIFIED
                        or req.tested
                        or req.check_cmd
                        or req.evidence_sha
                        or req.verified_files
                        or req.blocked_reason
                    ):
                        was_verified = req.state == REQ_VERIFIED
                        if was_verified:
                            req.state = REQ_EDITED
                        req.blocked_reason = ""
                        req.tested = False
                        req.check_cmd = ""
                        req.evidence_sha = ""
                        req.verified_files = []
                        if norm_rev is not None:
                            req.workspace_revision = copy.deepcopy(norm_rev)
                        if req not in changed:
                            changed.append(req)
                    continue
                req.add_edit(rel)
                # A subsequent edit on an already-VERIFIED requirement
                # invalidates its prior verification until re-verified.
                was_verified = req.state == REQ_VERIFIED
                if was_verified:
                    req.state = REQ_EDITED
                req.blocked_reason = ""
                req.tested = False
                req.check_cmd = ""
                req.evidence_sha = ""
                req.verified_files = []
                if norm_rev is not None:
                    req.workspace_revision = copy.deepcopy(norm_rev)
                if self._advance(req, REQ_EDITED) or was_verified:
                    if req not in changed:
                        changed.append(req)
        return changed

    def observe_patch(self, file: str, text: str = "", ok: bool = True,
                      *, workspace_revision: Any = None) -> list[Requirement]:
        """A `write`/`append`/`move` tool result is an edit too."""
        return self.observe_edit(
            file=file, replace=text, ok=ok,
            workspace_revision=workspace_revision,
        )

    def _rejection_reason(
        self,
        *,
        runner_output: str = "",
        returncode: int | None = None,
        tests_ok: bool | None = None,
        tests_preexisting_only: bool = False,
        tests_infra: str = "",
        baseline_failures: Any = None,
        verdict: Any = None,
        skipped: bool = False,
        baseline_failure: bool = False,
        modified_tests: bool = False,
        subset: bool = False,
        cancelled: bool = False,
        expected_test_hashes: dict[str, str] | None = None,
        current_test_hashes: dict[str, str] | None = None,
        root: Path | str | None = None,
    ) -> str:
        if cancelled or (verdict is not None and str(getattr(verdict, "status", "") or "").lower() == "cancelled"):
            return "cancelled"
        if _detect_modified_tests(
            modified_tests=modified_tests,
            verdict=verdict,
            expected_test_hashes=expected_test_hashes,
            current_test_hashes=current_test_hashes,
            root=root,
        ):
            return "modified_tests"
        if (
            skipped
            or (verdict is not None and bool(getattr(verdict, "skipped", False)))
            or _is_skipped_check_output(runner_output, returncode)
        ):
            return "skipped_check"
        if _detect_baseline_failure(
            baseline_failure=baseline_failure,
            tests_preexisting_only=tests_preexisting_only,
            baseline_failures=baseline_failures,
            runner_output=runner_output,
            verdict=verdict,
        ):
            return "baseline_failure"
        if subset:
            return "false_green_subset"
        if tests_infra or (verdict is not None and bool(getattr(verdict, "runner_failed", False))):
            return "runner_error"
        if verdict is not None and bool(getattr(verdict, "self_certified", False)):
            return "self_certification_rejected"
        if verdict is not None and not bool(getattr(verdict, "verified", False)):
            return str(getattr(verdict, "status", "") or "check_failed")
        if tests_ok is False or (returncode is not None and returncode != 0):
            return "check_failed"
        return ""

    def _matching_edit_files(
        self,
        req: Requirement,
        wanted: set[str] | None,
        covered: set[str] | None,
    ) -> tuple[bool, bool, list[str]]:
        """Return ``(touches_req, is_subset, edit_rels)``."""
        edit_rels = [f for f, _a, _b in req.edit_spans if f]
        if wanted is None:
            if not edit_rels:
                return True, False, []
            if covered is not None:
                missing = [f for f in edit_rels if not any(_same_file(f, c) for c in covered)]
                if missing:
                    return True, True, edit_rels
            return True, False, edit_rels
        if not edit_rels:
            return False, False, []
        matched = [f for f in edit_rels if any(_same_file(f, w) for w in wanted)]
        if not matched:
            return False, False, edit_rels
        if len(matched) < len(edit_rels):
            return True, True, edit_rels
        if covered is not None:
            missing = [f for f in edit_rels if not any(_same_file(f, c) for c in covered)]
            if missing:
                return True, True, edit_rels
        return True, False, edit_rels

    def observe_tested(
        self,
        files=None,
        *,
        workspace_revision: Any = None,
        check_cmd: str = "",
        evidence_sha: str = "",
        runner_output: str = "",
        returncode: int | None = None,
        passed: bool = True,
        tests_ok: bool | None = None,
        tests_preexisting_only: bool = False,
        tests_infra: str = "",
        baseline_failures: Any = None,
        verdict: Any = None,
        skipped: bool = False,
        baseline_failure: bool = False,
        modified_tests: bool = False,
        cancelled: bool = False,
        expected_test_hashes: dict[str, str] | None = None,
        current_test_hashes: dict[str, str] | None = None,
        root: Path | str | None = None,
        attempt_id: Any = None, worktree: Any = None,
        worktree_path: Any = None, worktree_branch: Any = None,
    ) -> list[Requirement]:
        """Record check/test execution on EDITED requirements without marking
        them VERIFIED yet (projection status ``tested`` vs ``blocked``)."""
        norm_rev = _norm_workspace_rev(workspace_revision)
        if norm_rev is not None:
            self.workspace_revision = norm_rev
        eff_tests_ok = tests_ok if tests_ok is not None else (False if not passed else True)
        identity_rejection = self._identity_rejection(
            attempt_id=attempt_id, worktree=worktree,
            worktree_path=worktree_path, worktree_branch=worktree_branch)
        rejection = identity_rejection or self._rejection_reason(
            runner_output=runner_output,
            returncode=returncode,
            tests_ok=eff_tests_ok,
            tests_preexisting_only=tests_preexisting_only,
            tests_infra=tests_infra,
            baseline_failures=baseline_failures,
            verdict=verdict,
            skipped=skipped,
            baseline_failure=baseline_failure,
            modified_tests=modified_tests,
            subset=False,
            cancelled=cancelled,
            expected_test_hashes=expected_test_hashes,
            current_test_hashes=current_test_hashes,
            root=root,
        )
        wanted = {_resolve_rel(f) for f in files if f} if files else None
        changed: list[Requirement] = []
        for req in self.items:
            if not req.is_edit or req.state not in (REQ_EDITED, REQ_VERIFIED):
                continue
            edit_rels = [f for f, _a, _b in req.edit_spans if f]
            if wanted is not None and not any(
                    _same_file(f, rel) for rel in wanted for f in edit_rels):
                continue
            if norm_rev is not None:
                req.workspace_revision = copy.deepcopy(norm_rev)
            if check_cmd:
                req.check_cmd = str(check_cmd)
            if rejection:
                if req.state == REQ_VERIFIED:
                    req.state = REQ_EDITED
                req.tested = False
                req.evidence_sha = ""
                req.verified_files = []
                req.blocked_reason = rejection
            else:
                req.blocked_reason = ""
                req.tested = True
                target_files = sorted({f for f in (edit_rels or list(wanted or ())) if f})
                req.evidence_sha = _compute_evidence_sha(
                    req,
                    explicit_sha=evidence_sha,
                    runner_output=runner_output,
                    verified_files=target_files,
                    root=root,
                )
            changed.append(req)
        return changed

    def observe_verified(
        self,
        files=None,
        *,
        workspace_revision: Any = None,
        check_cmd: str = "",
        evidence_sha: str = "",
        runner_output: str = "",
        returncode: int | None = None,
        tests_ok: bool | None = None,
        tests_preexisting_only: bool = False,
        tests_infra: str = "",
        baseline_failures: Any = None,
        verdict: Any = None,
        skipped: bool = False,
        baseline_failure: bool = False,
        modified_tests: bool = False,
        subset: bool = False,
        is_subset: bool = False,
        false_green_subset: bool = False,
        cancelled: bool = False,
        covered_files=None,
        expected_test_hashes: dict[str, str] | None = None,
        current_test_hashes: dict[str, str] | None = None,
        root: Path | str | None = None,
        attempt_id: Any = None, worktree: Any = None,
        worktree_path: Any = None, worktree_branch: Any = None,
    ) -> list[Requirement]:
        """Promote EDITED edit requirements to VERIFIED after the checks and
        tests accept the patch. `files` narrows it to the touched files.

        Rejects false green subsets, skipped checks, baseline failures,
        modified tests, runner/self-cert failures, and cancelled runs.
        """
        norm_rev = _norm_workspace_rev(workspace_revision)
        if norm_rev is not None:
            self.workspace_revision = norm_rev
        wanted = {_resolve_rel(f) for f in files if f} if files is not None else None
        covered = (
            {_resolve_rel(f) for f in covered_files if f}
            if covered_files is not None else None
        )
        identity_rejection = self._identity_rejection(
            attempt_id=attempt_id, worktree=worktree,
            worktree_path=worktree_path, worktree_branch=worktree_branch)
        rejection = identity_rejection or self._rejection_reason(
            runner_output=runner_output,
            returncode=returncode,
            tests_ok=tests_ok,
            tests_preexisting_only=tests_preexisting_only,
            tests_infra=tests_infra,
            baseline_failures=baseline_failures,
            verdict=verdict,
            skipped=skipped,
            baseline_failure=baseline_failure,
            modified_tests=modified_tests,
            subset=bool(subset or is_subset or false_green_subset),
            cancelled=cancelled,
            expected_test_hashes=expected_test_hashes,
            current_test_hashes=current_test_hashes,
            root=root,
        )
        changed: list[Requirement] = []
        for req in self.items:
            if not req.is_edit or req.state not in (REQ_EDITED, REQ_VERIFIED):
                continue
            touches, partial_subset, edit_rels = self._matching_edit_files(
                req, wanted, covered
            )
            if not touches:
                continue
            req_rejection = rejection or ("false_green_subset" if partial_subset else "")
            if req_rejection:
                if req.state == REQ_VERIFIED:
                    req.state = REQ_EDITED
                req.blocked_reason = req_rejection
                req.tested = False
                req.evidence_sha = ""
                req.verified_files = []
                if check_cmd:
                    req.check_cmd = str(check_cmd)
                if norm_rev is not None:
                    req.workspace_revision = copy.deepcopy(norm_rev)
                continue
            if req.state != REQ_EDITED:
                continue
            req.blocked_reason = ""
            req.tested = True
            if check_cmd:
                req.check_cmd = str(check_cmd)
            if norm_rev is not None:
                req.workspace_revision = copy.deepcopy(norm_rev)
            vfiles = sorted({f for f in (edit_rels or list(wanted or ())) if f})
            req.verified_files = vfiles
            req.evidence_sha = _compute_evidence_sha(
                req,
                explicit_sha=evidence_sha,
                runner_output=runner_output,
                verified_files=vfiles,
                root=root,
            )
            if self._advance(req, REQ_VERIFIED):
                changed.append(req)
        return changed

    def invalidate_files(
        self,
        rels=(),
        *extra: str,
        deleted: bool = False,
        reason: str = "mutation",
        workspace_revision: Any = None,
    ) -> list[Requirement]:
        """Invalidate requirements touching ``rels`` (subsequent edits, renames,
        deletions) so affected requirements regress from VERIFIED/EDITED back
        to READ/LOCATED and never stay falsely verified (N0-C3)."""
        if isinstance(rels, (str, Path)):
            raw_paths = [str(rels), *extra]
        else:
            raw_paths = [str(p) for p in (rels or ())] + [str(p) for p in extra]
        target_keys = {
            fileio.path_key(fileio.normalise_rel(p))
            for p in raw_paths if str(p or "").strip()
        }
        if not target_keys:
            return []
        norm_rev = _norm_workspace_rev(workspace_revision)
        if norm_rev is not None:
            self.workspace_revision = norm_rev
        changed: list[Requirement] = []
        for req in self.items:
            if req.kind == "constraint":
                continue
            touches = any(
                fileio.path_key(f) in target_keys
                for f, _a, _b in (req.edit_spans + req.read_spans + req.anchors)
                if f
            ) or any(fileio.path_key(f) in target_keys for f in req.verified_files if f)
            if not touches:
                continue
            prev_state = req.state
            had_evidence = bool(
                req.tested or req.evidence_sha or req.check_cmd
                or req.verified_files or req.blocked_reason
            )
            # Keep located anchors on touched files so regression lands cleanly
            # in LOCATED (or READ when untouched read spans remain), never
            # losing the located file identity unless never located.
            for f, _a, _b in list(req.edit_spans) + list(req.read_spans):
                if f and fileio.path_key(f) in target_keys:
                    req.add_anchor(f, 1, 0)
            req.edit_spans = [
                sp for sp in req.edit_spans
                if fileio.path_key(sp[0]) not in target_keys
            ]
            req.read_spans = [
                sp for sp in req.read_spans
                if fileio.path_key(sp[0]) not in target_keys
            ]
            req.verified_files = [
                f for f in req.verified_files
                if fileio.path_key(f) not in target_keys
            ]
            req.tested = False
            req.check_cmd = ""
            req.evidence_sha = ""
            req.blocked_reason = ""
            req.workspace_revision = copy.deepcopy(norm_rev) if norm_rev is not None else None
            if req.read_spans:
                req.state = REQ_READ
            elif req.anchors or prev_state in (
                    REQ_VERIFIED, REQ_EDITED, REQ_REPORTED, REQ_READ):
                req.state = REQ_LOCATED
            else:
                req.state = REQ_UNLOCATED
            if req.state != prev_state or had_evidence:
                changed.append(req)
        return changed

    def on_rollback(
        self,
        restored=None,
        deleted=None,
        *,
        reason: str = "rollback",
        workspace_revision: Any = None,
    ) -> list[Requirement]:
        """Regress affected requirements on selective or full rollback (0B §3).

        When both ``restored`` and ``deleted`` are ``None``, performs a full
        rollback invalidation across all tracked requirements.
        """
        norm_rev = _norm_workspace_rev(workspace_revision)
        if norm_rev is not None:
            self.workspace_revision = norm_rev
        if restored is None and deleted is None:
            changed: list[Requirement] = []
            for req in self.items:
                if req.kind == "constraint":
                    continue
                prev_state = req.state
                had_evidence = bool(
                    req.tested or req.evidence_sha or req.check_cmd
                    or req.verified_files or req.blocked_reason
                    or req.edit_spans or req.read_spans
                )
                for f, _a, _b in list(req.edit_spans) + list(req.read_spans):
                    if f:
                        req.add_anchor(f, 1, 0)
                req.edit_spans.clear()
                req.read_spans.clear()
                req.verified_files.clear()
                req.tested = False
                req.check_cmd = ""
                req.evidence_sha = ""
                req.blocked_reason = ""
                req.workspace_revision = copy.deepcopy(norm_rev) if norm_rev is not None else None
                if req.anchors or prev_state in (
                        REQ_VERIFIED, REQ_EDITED, REQ_REPORTED, REQ_READ):
                    req.state = REQ_LOCATED
                else:
                    req.state = REQ_UNLOCATED
                if req.state != prev_state or had_evidence:
                    changed.append(req)
            return changed

        def _norm_list(val) -> list[str]:
            if val is None:
                return []
            if isinstance(val, (str, Path)):
                return [str(val)]
            return [str(p) for p in val if str(p or "").strip()]

        restored_list = _norm_list(restored)
        deleted_list = _norm_list(deleted)
        changed = []
        if restored_list:
            changed.extend(
                self.invalidate_files(
                    restored_list, deleted=False, reason=reason,
                    workspace_revision=workspace_revision,
                )
            )
        if deleted_list:
            for req in self.invalidate_files(
                deleted_list, deleted=True, reason=reason,
                workspace_revision=workspace_revision,
            ):
                if req not in changed:
                    changed.append(req)
        return changed

    def observe_report(self, reply: str) -> list[Requirement]:
        """Prose that answers a READ investigation requirement reports it."""
        changed = []
        for req in self.items:
            if req.kind != "report" or req.state != REQ_READ:
                continue
            if _match_score(req.terms, _prose(reply)):
                self._advance(req, REQ_REPORTED)
                changed.append(req)
        return changed

    def observe_answer(self, reply: str, edits=None, results=None
                       ) -> list[Requirement]:
        changed = []
        if results is not None:
            changed += self.observe_edit(results)
        elif edits is not None:
            changed += self.observe_edit(edits)
        changed += self.observe_report(reply)
        return changed

    # ---- review provenance (R8)
    def clause_map(self) -> dict[str, list[str]]:
        """file -> [clause ids] for the edit clauses whose patches touched it.
        The review page attaches these to each FileDiff so a partial accept
        can show which clause a file serves."""
        out: dict[str, list[str]] = {}
        for req in self.items:
            if not req.is_edit or not req.req_id:
                continue
            for rel, _a, _b in req.edit_spans:
                ids = out.setdefault(rel, [])
                if req.req_id not in ids:
                    ids.append(req.req_id)
        return out

    def clause_texts(self) -> dict[str, str]:
        """clause id -> the clause text, for the review page's legend."""
        return {req.req_id: req.text for req in self.items if req.req_id}

    # ---- root-task objective/evidence continuity (WP-9314) ---------------
    def all_requirements_met(self) -> bool:
        """True when every tracked non-constraint clause reached a final,
        unblocked verified/reported state."""
        items = [r for r in self.items if r.kind != "constraint"]
        if not items:
            return False
        return all(r.final and r.verified and not r.blocked for r in items)

    def sync_root_task(self, root_task: Any = None) -> Any:
        """Project remaining work, failing checks and constraints into the
        attached root-task record while preserving its other fields."""
        from ..session_store import RootTaskRecord
        if root_task is not None:
            self.attach_root_task(root_task)
        if self.root_task is None:
            self.root_task = RootTaskRecord(
                root_task_id=self.root_task_id,
                objective=self.task,
                attempt_id=self.attempt_id,
                workspace_revision=copy.deepcopy(self.workspace_revision),
                worktree_path=self.worktree_path,
                worktree_branch=self.worktree_branch,
            )
        rt = self.root_task
        if self.task and not rt.objective:
            rt.objective = self.task
        if self.root_task_id and not rt.root_task_id:
            rt.root_task_id = self.root_task_id
        remaining = []
        failing = []
        for req in self.items:
            ident = req.req_id or req.text
            if req.kind == "constraint":
                rt.record_constraint(req.text)
                continue
            if not req.final or not req.verified:
                remaining.append({
                    "requirement_id": ident,
                    "text": req.text,
                    "state": req.state,
                    "verification_status": req.verification_status,
                })
            if req.blocked:
                failing.append({
                    "requirement_id": ident,
                    "text": req.text,
                    "reason": req.blocked_reason,
                    "state": req.state,
                })
        rt.remaining_work = remaining
        rt.failing_checks = failing
        if self.workspace_revision is not None:
            rt.workspace_revision = copy.deepcopy(self.workspace_revision)
        if self.attempt_id and int(self.attempt_id) > int(rt.attempt_id or 1):
            rt.attempt_id = int(self.attempt_id)
        path, branch = rt.current_worktree()
        if not path and self.worktree_path:
            rt.worktree_path = self.worktree_path
        if not branch and self.worktree_branch:
            rt.worktree_branch = self.worktree_branch
        if self.criteria:
            rt.criteria = copy.deepcopy(self.criteria)
        elif not rt.criteria:
            rt.criteria = copy.deepcopy(self.criteria)
        if len(self.criteria_versions) > len(rt.criteria_versions):
            rt.criteria_versions = [
                copy.deepcopy(v) for v in self.criteria_versions]
        rt.criteria_version = max(int(rt.criteria_version or 0),
                                  int(self.criteria_version or 0))
        return rt

    def to_root_task(self, root_task_id: str = "", root_task: Any = None):
        """Build/populate a durable RootTaskRecord from this tracker."""
        if self.root_task is None:
            from ..session_store import RootTaskRecord
            self.root_task = RootTaskRecord(
                root_task_id=root_task_id or self.root_task_id,
                objective=self.task,
                attempt_id=self.attempt_id,
                workspace_revision=copy.deepcopy(self.workspace_revision),
                worktree_path=self.worktree_path,
                worktree_branch=self.worktree_branch,
            )
        if root_task is not None:
            self.attach_root_task(root_task)
            if root_task_id and not self.root_task.root_task_id:
                self.root_task.root_task_id = root_task_id
        return self.sync_root_task()

    def objective_met(self, objective_id: str = "",
                      evidence: dict[str, Any] | None = None) -> bool:
        """Whether the objective is genuinely met.

        With ``evidence`` the root-task identity gate rejects stale attempts,
        wrong worktrees and failing checks. Without evidence it derives
        verified identity evidence from the tracker's finalized requirements.
        """
        if evidence is not None:
            if self.root_task is None:
                return False
            return bool(self.root_task.mark_objective_met(objective_id, evidence))
        if not self.all_requirements_met():
            return False
        if self.root_task is not None:
            if self.root_task.failing_checks:
                return False
            if self.root_task.is_objective_met(objective_id):
                return True
            root_path, root_branch = self.root_task.current_worktree()
            ev: dict[str, Any] = {
                "verified": True,
                "attempt_id": int(max(
                    self.attempt_id, int(self.root_task.attempt_id or 1))),
            }
            path = self.worktree_path or root_path
            branch = self.worktree_branch or root_branch
            if path:
                ev["worktree_path"] = path
            if branch:
                ev["worktree_branch"] = branch
            if self.workspace_revision is not None:
                ev["workspace_revision"] = copy.deepcopy(
                    self.workspace_revision)
            return bool(self.root_task.mark_objective_met(objective_id, ev))
        return True

    is_objective_met = objective_met

    # ---- gather completion / packing helpers
    def next_action(self, index=None) -> tuple[dict | None, Requirement | None]:
        """The cheapest deterministic action for the oldest requirement that
        is still UNLOCATED or LOCATED, or (None, None). A located anchor is
        read directly; otherwise a specific term is searched."""
        for req in self.items:
            if req.state not in (REQ_UNLOCATED, REQ_LOCATED):
                continue
            if req.state == REQ_LOCATED:
                for rel, a, b in req.anchors:
                    if any(_same_file(rel, r) and _spans_overlap(a, b or a, x, y)
                           for r, x, y in req.read_spans):
                        continue
                    # BUG-329: a generic term can locate a clause in an
                    # unrelated prose/reference doc (a bug log, a README).
                    # Never auto-read such a file unless the task names it.
                    if _is_reference_doc(rel) \
                            and not _clause_names_file(self.task, rel):
                        continue
                    start, end = max(1, a), max(0, b)
                    # A grep hit names a line; when it lands inside an indexed
                    # definition, read that whole definition so the eventual
                    # SEARCH block can quote real body lines.
                    if index is not None:
                        try:
                            units = [c for c in index.in_file(rel)
                                     if c.kind not in ("module", "reference")
                                     and c.start <= start <= c.end]
                            if units:
                                unit = min(units, key=lambda c: c.nlines)
                                start = max(1, unit.start)
                                end = max(start, unit.scope_end or unit.end)
                        except Exception:
                            pass
                    return {"action": "read", "file": rel,
                            "start": start, "end": end}, req
            term = req.search_term()
            if term:
                return {"action": "grep", "pattern": term}, req
        return None, None

    # Explicit alias for callers that describe the choice, not the ordering.
    cheapest_action = next_action

    def prompt(self, req: Requirement | None = None) -> str:
        """A specific harness nudge naming the oldest unmet requirement."""
        req = req or self.next_unmet()
        if req is None:
            return ""
        if req.state == REQ_LOCATED and req.anchors:
            rel, a, b = req.anchors[0]
            span = f"{rel}:{a}-{b}" if b else f"{rel}:{a}"
            return (f"[Harness: requirement still {req.state}: '{req.text}'. "
                    f"You located it at {span} but have not read it; `read` "
                    f"that exact span before answering.]")
        term = req.search_term()
        how = f"`grep`/`find` for '{term}'" if term else "locate the code"
        return (f"[Harness: requirement still {req.state}: '{req.text}'. "
                f"Use {how} and then `read` the matching span before "
                f"answering.]")

    def pinned_spans(self) -> list[tuple]:
        """Exact spans the answer packer must never evict: located anchors and
        displayed reads for every requirement that got past UNLOCATED."""
        out: list[tuple] = []
        for req in self.items:
            if req.state == REQ_UNLOCATED:
                continue
            for span in req.anchors + req.read_spans:
                if span not in out:
                    out.append(span)
        return out

    def packing_terms(self) -> list[tuple[list[str], int]]:
        """(terms, weight) for the source packer; unread requirements weigh
        most because their evidence is what the answer still needs."""
        out = []
        for req in self.items:
            if req.final:
                continue
            weight = 3 if req.state in (REQ_UNLOCATED, REQ_LOCATED) else (
                2 if req.state == REQ_READ else 1)
            out.append((req.terms, weight))
        return out


_TEST_DECL_RE = re.compile(
    r"\b(?:test|it|describe)\s*\(\s*['\"`]|\bdef\s+test_|\bassert\b|"
    r"\b(?:pytest|unittest)\b|node:test|\b(?:expect|should)\s*\(",
    re.IGNORECASE)
# A clause that asks for tests to be WRITTEN ("Add unit tests for ..."), as
# opposed to made to pass ("make node --test ... pass"): only the former
# demands declaration-bearing test edits as evidence.
_TEST_AUTHOR_RE = re.compile(
    r"\b(?:add|write|create|append|implement|include|new)\b[^.\n]{0,60}?"
    r"\btests?\b", re.IGNORECASE)


def _is_test_author_clause(text: str) -> bool:
    low = (text or "").lower()
    return "test" in low and bool(_TEST_AUTHOR_RE.search(low))


# Markers that begin harness-injected prose appended to the raw task text by
# run_loop / run_task. Coverage extraction must stop at the FIRST of these, so
# backticked tool names in the evidence hint / retry notes and signatures in
# the contract map never become "required literal" clauses.
_HARNESS_MARKERS = (
    "\n\nEVIDENCE:",
    "\n\nCONTEXT FROM PRIOR INVESTIGATION",
    "\n\n[PROJECT INTERFACE CONTRACTS",
    "\n\n### RETRY --",
)

_CONTRACT_BLOCK_RE = re.compile(
    r"\[PROJECT INTERFACE CONTRACTS[^\]]*\].*?\[END INTERFACE CONTRACTS\]",
    re.DOTALL)


def clean_task_for_coverage(task: str) -> str:
    """The user's task text with harness-injected prose removed.

    `run_loop` appends an evidence hint (with backticked `run`/`screenshot`/
    `browser` tool names), prior-investigation context notes, an interface-
    contract map, and one-shot retry notes to the raw task before the worker
    sees it. Those are harness prose, not the user's brief, so they must not
    be mined for coverage requirements; strip everything from the first
    harness marker (and the goal block's ``ORIGINAL USER GOAL`` prefix).
    """
    text = strip_handoff_context(task or "")
    # R-102 / F-03c / F-11: gate / review-packet / autopsy prose the campaign
    # repair loop injected is never a coverage requirement. Strip it before the
    # meta-instruction pass collapses the blank line that anchors its lead-in.
    text = strip_review_packet_context(text)
    # WP06 (R10): the harness-injected prior transcript (PRIOR CONVERSATION /
    # consolidated session handoff) is prior context, never the current task.
    text = strip_prior_conversation_context(text)
    marker = "\nCURRENT TASK\n"
    new_task_marker = "\nNEW TASK\n"
    if marker in text:
        text = text.split(marker, 1)[1]
    elif new_task_marker in text:
        # The ask/chat/TUI resume path prepends the prior context above
        # "\nNEW TASK\n": the current task is the segment after the LAST
        # marker, exactly as _requirements_from_task mines it.
        text = text.rsplit(new_task_marker, 1)[1]
    text = strip_injected_task_scaffolding(text)
    cut = len(text)
    for m in _HARNESS_MARKERS:
        i = text.find(m)
        if i != -1:
            cut = min(cut, i)
    if cut != len(text):
        text = text[:cut]
    text = _CONTRACT_BLOCK_RE.sub("", text)
    text = strip_meta_instructions(text)
    return text.strip()


def tracker_matches_task(tracker, task: str) -> bool:
    """True when `tracker` belongs to `task` (raw or cleaned for coverage).

    `gather.py` builds `agent.requirements` from
    `clean_task_for_coverage(task)` so harness wrappers (`ORIGINAL USER GOAL` /
    `CURRENT TASK`, `CONTEXT FROM PRIOR INVESTIGATION`, `CREATE-NEW-FILE
    GUIDANCE`, etc.) stay out of the mined requirement ledger, while callers in
    `execute_step` / `answer` / `repair` still hold the wrapped task prompt. An
    empty `tracker.task` (e.g. a repair prompt) matches only an empty task.
    """
    if tracker is None:
        return False
    have = str(getattr(tracker, "task", "") or "")
    raw = str(task or "")
    if have == raw:
        return True
    if not have or not raw:
        return False
    cleaned = clean_task_for_coverage(raw)
    if not cleaned:
        return False
    if have == cleaned:
        return True
    return clean_task_for_coverage(have) == cleaned


def _clause_candidate_files(root: Path, req: Requirement) -> list[str]:
    """Existing on-disk files a clause names or anchors (BUG-002): its located
    anchors/read/edit spans plus any file token in its text that exists."""
    root = Path(root)
    cands: list[str] = []
    seen: set[str] = set()
    for rel, _a, _b in req.anchors + req.read_spans + req.edit_spans:
        rel = fileio.normalise_rel(rel or "")
        if rel and rel not in seen and (root / rel).is_file():
            seen.add(rel)
            cands.append(rel)
    for m in _FILE_TOKEN_RE.finditer(req.text):
        rel = fileio.normalise_rel(m.group(0))
        if rel and rel not in seen and (root / rel).is_file():
            seen.add(rel)
            cands.append(rel)
    return cands


def _insertion_literal_on_disk(root: Path, req: Requirement, lit: str) -> bool:
    """Whether an insertion literal already exists in a file the clause names
    (BUG-002). A clause whose quoted copy is already on disk needed no edit and
    must not seed a wasted repair round."""
    for rel in _clause_candidate_files(root, req):
        try:
            text, _sty = fileio.read(Path(root) / rel, errors="replace")
        except OSError:
            continue
        if _literal_in(text, lit):
            return True
    return False


def _test_clause_on_disk(root: Path, req: Requirement) -> bool:
    """Whether a test-author clause names an existing test file that already
    carries test declarations (BUG-002): the tests are implemented, so the
    clause is addressed even though no edit touched the file this batch."""
    for m in _FILE_TOKEN_RE.finditer(req.text):
        rel = fileio.normalise_rel(m.group(0))
        if not rel or "test" not in rel.lower():
            continue
        p = Path(root) / rel
        if not p.is_file():
            continue
        try:
            text, _sty = fileio.read(p, errors="replace")
        except OSError:
            continue
        if _TEST_DECL_RE.search(text):
            return True
    return False


def _unaddressed(task: str, reply: str, edits,
                 tracker: RequirementTracker | None = None,
                 root: Path | None = None) -> list[Requirement]:
    """The requirement clauses no edit or sentence addresses: their key terms
    appear nowhere in the edits, the edits' file names, or (for report
    clauses) the reply's prose, and the evidence state machine has not
    promoted them past READ. Shared by `check_coverage` (which renders them
    as findings) and `coverage_seeds` (which turns the edit ones into
    follow-up intents). Runs for prose-only replies too (P1a), not only when
    edit blocks are present."""
    if not tracker_matches_task(tracker, task):
        tracker = RequirementTracker(task)
    else:
        # A dry-run or candidate-scoring pass must not advance the run's
        # authoritative evidence: only an applied edit does that (the agent
        # calls observe_edit itself once the blocks land).
        tracker = copy.deepcopy(tracker)
    reqs = tracker.items
    if len(reqs) < 2:
        return []
    tracker.observe_edit(edits)
    tracker.observe_report(reply)
    # Only APPLIED edits are evidence. A rejected hunk (ok=False) still carries
    # the model's attempted `replace` text, which mentions every symbol the
    # clause names; counting it let a failed edit satisfy the clause and defeat
    # the R4 coverage follow-up in exactly the case it exists for (BUG-308).
    edit_hay = "\n".join(_edit_evidence_text(e) for e in edits
                         if getattr(e, "ok", True)).lower()
    # Only content-bearing test edits can address a test clause: an
    # import-only hunk to a test file mentions the symbol but adds no tests
    # (BUG-205), so its text is not evidence for one.
    test_hay = "\n".join(
        _edit_evidence_text(e) for e in edits
        if getattr(e, "ok", True) and _TEST_DECL_RE.search(
            getattr(e, "replace", "") or getattr(e, "after", "") or "")
    ).lower()
    prose_hay = _prose(reply).lower()
    out = []
    for req in reqs:
        if req.kind == "constraint":
            # A prohibition has no positive evidence to find; it is never
            # "unaddressed" and never seeds a follow-up (BUG-306).
            continue
        text, terms = req.text, req.terms
        is_test_clause = "test" in text.lower()
        # An EDIT clause is addressed by edit evidence only: prose that
        # merely describes the feature is not implementation (BUG-214).
        # Report clauses keep the prose haystack.
        if req.is_edit:
            hay = test_hay if _is_test_author_clause(text) else edit_hay
        else:
            hay = prose_hay + "\n" + edit_hay
        hit = sum(1 for t in terms if t.lower() in hay
                  or t.lower().rstrip("s") in hay)
        # Quoted copy is checked against the FINAL edited text, not just the
        # replacement hunk. A clause that inserts "Here's a bit about me..."
        # is satisfied only when that string exists on the page; a clause that
        # removes "Our Mission" -- or replaces it with "About Us" -- is
        # satisfied only when the old copy is gone AND the new copy landed.
        # Generic terms can match a neighbor, which is exactly how a
        # multi-clause layout brief ended after its first edit.
        req.missing_literals = []
        if req.literals:
            after_text = "\n".join(
                (getattr(r, "after", "") or "")
                for r in edits
                if getattr(r, "ok", True) and getattr(r, "file", ""))
            if not after_text:
                # Candidate scoring/dry runs may carry parsed Edit blocks, not
                # applied Result objects: judge the replacement text we have.
                after_text = "\n".join(
                    (getattr(e, "replace", "") or "") for e in edits)
            missing: list[str] = []
            for lit in req.literals:
                if req.literal_must_go(lit):
                    # The copy being removed/replaced must be GONE; judge it
                    # with the same stem tolerance as a removal ("lifelong
                    # tinker" ~ "lifelong tinkerer"). With no after-text the
                    # disk re-check (unmet_requirements) owns it: absence
                    # cannot be proven from an empty hunk (BUG-009).
                    if after_text and (_literal_in(after_text, lit)
                                       or _literal_fuzzy_in(after_text, lit)):
                        missing.append(lit)
                elif not after_text:
                    missing.append(lit)
                elif not _literal_in(after_text, lit):
                    missing.append(lit)
            # BUG-002: an insertion literal already present on disk in a file
            # the clause names needed no edit -- do not flag it missing (or seed
            # a repair round) just because no hunk carried it. Removal literals
            # stay owed here; `unmet_requirements` owns their disk re-check.
            insertion_on_disk = False
            if missing and root is not None:
                owed: list[str] = []
                for lit in missing:
                    if req.literal_must_go(lit):
                        owed.append(lit)
                    elif _insertion_literal_on_disk(root, req, lit):
                        insertion_on_disk = True
                    else:
                        owed.append(lit)
                missing = owed
            if missing:
                req.missing_literals = missing
                hit = 0
            elif insertion_on_disk:
                # Every insertion literal the clause owes is already on disk:
                # the clause is satisfied even though no edit touched it.
                continue
        if is_test_clause and any(
                getattr(e, "ok", True)
                and "test" in (getattr(e, "file", "") or "").lower()
                and _TEST_DECL_RE.search(
                    getattr(e, "replace", "") or getattr(e, "after", "")
                    or "")
                for e in edits):
            continue
        # BUG-002: the tests are already implemented on disk in a test file the
        # clause names -- an already-satisfied clause is not unaddressed.
        if is_test_clause and root is not None \
                and _test_clause_on_disk(root, req):
            continue
        if req.state in (REQ_EDITED, REQ_VERIFIED, REQ_REPORTED) \
                and not req.missing_literals:
            continue
        if hit == 0:
            # Name the prose-vs-edit gap: a clause whose terms appear in the
            # answer's prose but in no edit was DESCRIBED, not implemented.
            # The repair prompt and the follow-up intents say so explicitly
            # instead of a generic "unaddressed".
            req.prose_only = bool(req.is_edit) and any(
                t.lower() in prose_hay or t.lower().rstrip("s") in prose_hay
                for t in terms)
            out.append(req)
    # Do not stop at the first three: a four-part layout brief (remove a
    # heading, move two links, add a heading, replace the bio) left its last
    # clause unseen by both the warning and the R4 follow-up.
    return out[:16]


def check_coverage(task: str, reply: str, edits,
                   tracker: RequirementTracker | None = None, *,
                   gather_edits=(), root: Path | None = None) -> list[Finding]:
    """Requirements whose key terms appear nowhere in the edits, their file
    names, or the reply's prose. When a live RequirementTracker is supplied,
    its states are authoritative for what counts as addressed. `gather_edits`
    adds Result-shaped evidence for files a gather action already mutated
    (`gather_edit_evidence`), so those writes count like answer-phase edits.
    `root` (BUG-002) lets the matcher confirm required literals / test symbols
    already on disk, so an already-satisfied clause never raises a warning."""
    out: list[Finding] = []
    evidence = list(edits or ()) + list(gather_edits or ())
    for req in _unaddressed(task, reply, evidence, tracker, root=root):
        if getattr(req, "missing_literals", None):
            # One verb per literal: the from-side of a replace (or a removal)
            # is "still present", an insertion that never landed is "missing"
            # -- a mixed clause names both groups honestly (BUG-009).
            gone = [l for l in req.missing_literals if req.literal_must_go(l)]
            owed = [l for l in req.missing_literals
                    if not req.literal_must_go(l)]
            for verb, group in (("missing", owed), ("still present", gone)):
                if group:
                    out.append(Finding(
                        "coverage", "warn", "",
                        f"required literal text is {verb} in the edited file: "
                        + ", ".join(f'"{lit}"' for lit in group)
                        + f" -- the clause '{req.text}' is not finished"))
        elif getattr(req, "prose_only", False):
            out.append(Finding(
                "coverage", "warn", "",
                _localized(
                    "loop.coverage.prose_only",
                    "task clause described in prose only: '{clause}' -- no "
                    "edit implements it, and describing a change is not "
                    "implementing it. Make the code change.",
                    clause=req.text)))
        else:
            out.append(Finding(
                "coverage", "warn", "",
                _localized(
                    "loop.coverage.unaddressed",
                    "task clause not implemented: '{clause}' -- no edit or "
                    "sentence addresses it. Make the edit, or explain why "
                    "the clause is out of scope.",
                    clause=req.text)))
    return out


def coverage_seeds(task: str, reply: str, edits,
                   tracker: RequirementTracker | None = None, *,
                   gather_edits=(), root: Path | None = None) -> list[Requirement]:
    """The unaddressed EDIT clauses of `task` after a batch: the deterministic
    trigger for one coverage-seeded follow-up pass. Report clauses are left to
    the answer prose; only edit clauses can seed another edit intent.
    `gather_edits` carries gather-phase write evidence, exactly as in
    `check_coverage`. `root` (BUG-002) suppresses seeds for clauses whose
    literals / tests are already satisfied on disk."""
    evidence = list(edits or ()) + list(gather_edits or ())
    seeds = [req for req in _unaddressed(task, reply, evidence, tracker,
                                          root=root) if req.is_edit]
    return exclude_denied_seeds(seeds, task, root=root)


def unmet_requirements(root, task: str, edits,
                       tracker: RequirementTracker | None = None
                       ) -> list[Requirement]:
    """Removal and replace clauses whose quoted copy is still ON DISK after
    the batch.

    `_unaddressed` judges literals against the edits' after-text only: a
    removal whose file was never touched looks satisfied because no
    replacement text carries the copy. This re-checks the real files -- every
    file the batch touched plus every existing file the clause names -- and
    returns deep-copied requirements annotated with `literal_hits`
    ((rel, line, line_text)) naming each line still carrying the copy, so the
    follow-up can point at the exact line instead of re-guessing. For a
    replace clause only the from-side is re-checked: the to-side is an
    insertion the after-text check already owns (BUG-009)."""
    if not tracker_matches_task(tracker, task):
        tracker = RequirementTracker(task)
    else:
        tracker = copy.deepcopy(tracker)
    root = Path(root)
    touched = [fileio.normalise_rel(getattr(e, "file", "") or "")
               for e in edits if getattr(e, "ok", True)]
    # CLI-07: a removal whose copy still sits in a "do not modify" file (or,
    # under a blanket rule, any existing file) must not seed a follow-up that
    # targets it. Drop those candidates before re-checking the disk.
    denied = _deny_seed_filter(task, root=root)
    out: list[Requirement] = []
    for req in tracker.items:
        gone_lits = [l for l in req.literals if req.literal_must_go(l)]
        if not gone_lits:
            continue
        cands = [rel for rel in dict.fromkeys(touched) if not denied(rel)]
        for m in _FILE_TOKEN_RE.finditer(req.text):
            rel = fileio.normalise_rel(m.group(0))
            if rel and not denied(rel) and (root / rel).is_file() \
                    and rel not in cands:
                cands.append(rel)
        hits: list[tuple] = []
        missing: list[str] = []
        for lit in gone_lits:
            found = False
            for rel in cands:
                p = root / rel
                if not p.is_file():
                    continue
                try:
                    text, _sty = fileio.read(p, errors="replace")
                except OSError:
                    continue
                if not (_literal_in(text, lit)
                        or _literal_fuzzy_in(text, lit)):
                    continue
                found = True
                for ln, line in enumerate(text.splitlines(), 1):
                    if _literal_in(line, lit) or _literal_fuzzy_in(line, lit):
                        hit = (rel, ln, line.strip())
                        if hit not in hits:
                            hits.append(hit)
            if found:
                missing.append(lit)
        if missing:
            req.missing_literals = missing
            req.literal_hits = hits[:8]
            out.append(req)
    return out[:16]


def __getattr__(name):
    if name in (
        "RootTaskRecord", "RootTaskState", "RootTask",
        "root_task_from_dict", "root_task_to_dict", "objective_met",
        "evaluate_objective_evidence",
    ):
        from .. import session_store
        return getattr(session_store, name)
    raise AttributeError(name)
