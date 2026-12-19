"""Read ledger, span math, utility source packing, compaction, and oscillation detection."""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

from .. import fileio
from .. import fold as fold_mod
from ..llm import estimate_messages, estimate_tokens
from .types import (
    _MAX_HYPOTHESIS_LEDGER,
    _NUMBERED_LINE_RX,
    _PackItem,
    _READ_HEAD_RX,
    _norm_key,
    LoopServices,
    _agent_attr,
)


def _step_signature(step: dict) -> tuple:
    """Identity of a gather step for repetition detection. `reasoning` is
    excluded: the same action with a reworded note is still the same loop."""
    return tuple(sorted(
        (k, str(v)) for k, v in (step or {}).items()
        if k != "reasoning"))


_OSCILLATION_WINDOW = 8

_TAIL_PRIORITY_ACTIONS = frozenset({"run", "diagnose", "serve", "git_diff"})
_GREP_HIT_RE = re.compile(r"^([^:\n]+?):(\d+)([:-])")


def _oscillation_key(step: dict) -> tuple[str, str]:
    """Normalized `(action, target)` signature for ping-pong oscillation
    detection across a rolling window of gather steps."""
    s = step or {}
    action = str(s.get("action") or "").strip().lower()
    raw_file = str(s.get("file") or "").strip()
    norm_file = fileio.path_key(raw_file) if raw_file else ""
    if action == "read":
        if norm_file:
            target = f"{norm_file}:{s.get('start', 0)}-{s.get('end', 0)}"
        else:
            target = str(s.get("symbol") or "").strip().lower()
    elif action == "grep":
        pat = str(s.get("pattern") or "").strip().lower()
        target = f"{norm_file}:{pat}" if norm_file else pat
    elif action == "mcp_call":
        srv = str(s.get("server") or "").strip().lower()
        tl = str(s.get("tool") or "").strip().lower()
        target = f"{srv}.{tl}" if srv or tl else ""
    else:
        target = ""
        for k in ("file", "symbol", "pattern", "command", "target", "url",
                  "query", "code"):
            v = str(s.get(k) or "").strip()
            if v:
                target = fileio.path_key(v) if k == "file" else v.lower()
                break
    return action, target[:120]


def _detect_oscillation(window: list[tuple[str, str]]) -> int:
    """Return oscillation period (2 or 3) when the tail of `window` forms a
    period-2 (`[A, B, A, B]`, A != B) or period-3 (`[A, B, C, A, B, C]`,
    >= 2 distinct steps) ping-pong cycle, else 0."""
    if len(window) >= 4 and window[-4:-2] == window[-2:] \
            and window[-1] != window[-2]:
        return 2
    if len(window) >= 6 and window[-6:-3] == window[-3:] \
            and len(set(window[-3:])) >= 2:
        return 3
    return 0


def _group_cap_grep(obs: str, max_per_file: int = 5) -> str:
    """Group-cap `grep` hits at `max_per_file` hits per file so one noisy file
    never drowns out matches in other files before global truncation."""
    lines = obs.split("\n")
    counts: dict[str, int] = {}
    dropped: dict[str, int] = {}
    out: list[str] = []
    # Preserve order; record a compact overflow note right where each file's
    # block ends (or at the tail if interleaved).
    last_file: str | None = None

    def _flush_file(rel: str | None) -> None:
        if rel is not None and dropped.get(rel, 0) > 0:
            n = dropped.pop(rel)
            out.append(f"  ... (+{n} more hit(s) in {rel})")

    for ln in lines:
        m = _GREP_HIT_RE.match(ln)
        if not m:
            _flush_file(last_file)
            last_file = None
            out.append(ln)
            continue
        rel = m.group(1)
        if last_file is not None and rel != last_file:
            _flush_file(last_file)
        last_file = rel
        c = counts.get(rel, 0)
        if c < max_per_file:
            counts[rel] = c + 1
            out.append(ln)
        else:
            dropped[rel] = dropped.get(rel, 0) + 1
    _flush_file(last_file)
    for rel, n in list(dropped.items()):
        if n > 0:
            out.append(f"  ... (+{n} more hit(s) in {rel})")
    return "\n".join(out)

def _subtract_spans(uncovered: list[tuple[int, int]],
                    covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Remove every `covered` (start, end) span from the `uncovered` spans."""
    for a, b in covered:
        nxt = []
        for cs, ce in uncovered:
            if b < cs or a > ce:
                nxt.append((cs, ce))
                continue
            if cs < a:
                nxt.append((cs, a - 1))
            if ce > b:
                nxt.append((b + 1, ce))
        uncovered = nxt
    return uncovered


def _first_seen_spans(spans_by_file: dict[str, list[tuple[int, int]]]
                      ) -> dict[str, list[tuple[int, int]]]:
    """Replay each file's read spans in step order and return, per file, the
    (start, end) sub-spans that were NEW when they were first shown."""
    out: dict[str, list[tuple[int, int]]] = {}
    for key, seq in spans_by_file.items():
        seen: list[tuple[int, int]] = []
        deltas: list[tuple[int, int]] = []
        for s, e in seq:
            deltas.extend(_subtract_spans([(s, e)], seen))
            seen = _fold_spans(seen + [(s, e)])
        if deltas:
            out[key] = deltas
    return out


def _split_read_obs(obs: str) -> tuple[str, str]:
    """Split a read observation into (header line, body)."""
    head_end = obs.index("\n") if "\n" in obs else len(obs)
    return obs[:head_end], obs[head_end + 1:]


def _slice_numbered(obs: str, keep: list[tuple[int, int]]) -> str:
    """Narrow a tool_read observation ("rel lines a-b:\\nNNN | text...") to the
    numbered lines inside `keep` spans. Returns the original text if the format
    is unexpected."""
    m = _READ_HEAD_RX.match(obs)
    if not m:
        return obs
    head, body = _split_read_obs(obs)
    kept: list[str] = []
    for ln in body.split("\n"):
        pm = _NUMBERED_LINE_RX.match(ln)
        if not pm:
            kept.append(ln)     # trailing note lines ([truncated...] etc.)
            continue
        n = int(pm.group(1))
        if any(a <= n <= b for a, b in keep):
            kept.append(ln)
    if not kept:
        return f"{m.group(1).strip()} lines {m.group(2)}-{m.group(3)}: [all of these lines were duplicates of an earlier read]"
    return head + "\n" + "\n".join(kept)


def _delta_len(obs: str, prior_spans: list[tuple[int, int]]) -> int:
    """Length of the NEW part of a read observation: the lines not covered by
    `prior_spans`. Used to charge max_gathered_chars per new byte."""
    if not _READ_HEAD_RX.match(obs):
        return len(obs)
    _, body = _split_read_obs(obs)
    total = 0
    for ln in body.split("\n"):
        pm = _NUMBERED_LINE_RX.match(ln)
        if not pm or not any(a <= int(pm.group(1)) <= b for a, b in prior_spans):
            total += len(ln) + 1
    return total


def _read_has_new_lines(obs: str, prior_spans: list[tuple[int, int]]) -> bool:
    """True when a read observation contains source lines not in `prior_spans`.

    Separate from `_delta_len`: trailing notes ("[truncated ...]") are tokens
    but not new source, and counting them would let an identical truncated
    re-read evade the duplicate-read guard.
    """
    if not _READ_HEAD_RX.match(obs):
        return True
    _, body = _split_read_obs(obs)
    for ln in body.split("\n"):
        pm = _NUMBERED_LINE_RX.match(ln)
        if pm and not any(a <= int(pm.group(1)) <= b for a, b in prior_spans):
            return True
    return False


def _delivered_end(obs: str, start: int) -> int:
    """The last numbered source line a (possibly cut) read observation
    actually shows, or ``start - 1`` when none survived. The span ledger
    must credit only delivered lines: a range recorded for lines a budget
    cut removed turns every later read of them into a false "already read"
    note (BUG-309)."""
    if not _READ_HEAD_RX.match(obs):
        return start - 1
    _, body = _split_read_obs(obs)
    end = start - 1
    for ln in body.split("\n"):
        pm = _NUMBERED_LINE_RX.match(ln)
        if pm:
            end = max(end, int(pm.group(1)))
    # Only the trailing marker line means a mid-line char cut. Checking for
    # the phrase ANYWHERE in the body also matched a numbered source line
    # whose own text happens to contain it, dropping a delivered line the
    # evidence store kept (BUG-309 parity).
    lines = body.split("\n")
    if lines and lines[-1].startswith("[truncated: context budget") \
            and end >= start:
        # The char cut can land mid-line: the last numbered line may be only
        # a prefix. The evidence store drops it (a half line is not
        # addressable source); the ledger must agree, or the two credit
        # different ranges for the same read.
        end -= 1
    return end


def _evict_duplicate_reads(messages: list[dict], gathered: list[str],
                           spans: dict[str, list[tuple[int, int]]]) -> list[str]:
    """Rewrite duplicate source out of the conversation and the SOURCE block.

    Overlapping re-reads (L1-685 then L401-685) leave several copies of the
    same lines in the live conversation, which can overflow the server's
    window. Each read's RESULT turn is cut down to the lines it was the first
    to show, and the gathered SOURCE items are rebuilt from the same deltas so
    the answer prompt sees every line once. Returns the new item list.
    """
    if not spans or not any(len(seq) > 1 for seq in spans.values()):
        return gathered

    seen_g: dict[str, list[tuple[int, int]]] = {}
    new_items: list[str] = []
    for g in gathered:
        head, sep, body = g.partition("\n")
        if head.startswith("--- read ") and sep:
            m = _READ_HEAD_RX.match(body)
            if m:
                key = _norm_key(m.group(1))
                s_, e_ = int(m.group(2)), int(m.group(3))
                prior = seen_g.get(key, [])
                uncovered = _subtract_spans([(s_, e_)], prior)
                if uncovered == [(s_, e_)]:
                    new_items.append(g)
                elif uncovered:
                    new_items.append(head + "\n" + _slice_numbered(body, uncovered))
                else:
                    new_items.append(
                        head + "\n"
                        + f"{m.group(1).strip()} lines {s_}-{e_}: "
                          "[all of these lines were duplicates of an earlier read]"
                    )
                shown_end = _delivered_end(body, s_)
                if shown_end >= s_:
                    seen_g[key] = _fold_spans(prior + [(s_, shown_end)])
                continue
        new_items.append(g)

    # Oldest -> newest, so each turn keeps only lines no earlier turn showed.
    for i, msg in enumerate(messages):
        if msg["role"] != "user" or not msg["content"].startswith("RESULT:\n"):
            continue
        body = msg["content"][len("RESULT:\n"):]
        m = _READ_HEAD_RX.match(body)
        if not m:
            continue
        key = _norm_key(m.group(1))
        s_, e_ = int(m.group(2)), int(m.group(3))
        prior = _fold_spans(_turn_spans(messages[:i], key))
        uncovered = _subtract_spans([(s_, e_)], prior)
        if uncovered == [(s_, e_)]:
            continue          # this turn showed nothing that came before it
        trimmed = _slice_numbered(body, uncovered) if uncovered else \
            f"{m.group(1).strip()} lines {s_}-{e_}: [duplicate of an earlier read; nothing new]"
        messages[i] = {"role": "user", "content": "RESULT:\n" + trimmed}
    return new_items


def _turn_spans(messages: list[dict], key: str) -> list[tuple[int, int]]:
    """All (start, end) spans for `key` shown by RESULT turns so far."""
    out = []
    for msg in messages:
        if msg["role"] != "user" or not msg["content"].startswith("RESULT:\n"):
            continue
        m = _READ_HEAD_RX.match(msg["content"][len("RESULT:\n"):])
        if m and _norm_key(m.group(1)) == key:
            out.append((int(m.group(2)), int(m.group(3))))
    return out


def _fold_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge a list of possibly-overlapping (start, end) spans."""
    folded: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if folded and a <= folded[-1][1] + 1:
            folded[-1] = (folded[-1][0], max(folded[-1][1], b))
        else:
            folded.append((a, b))
    return folded

_ITEM_SPLIT = re.compile(r"\n\n(?=--- )")


# ---------------------------------------------------- utility source packing
# At the gather -> answer/edit boundary the source is packed by
# evidence utility instead of FIFO. Gather itself stays append-only; only this
# rendered copy is reordered/packed, so the live prompt prefix is untouched.
_PACK_HEAD_RE = re.compile(r"^---\s+(\w+)\s*(.*)$")
_PACK_TARGET_RE = re.compile(r"^(.*?)(?:\s+L(\d+)-(\d+))?$")
_PACK_BODY_HEAD_RE = re.compile(r"^(.+?) lines (\d+)-(\d+):", re.MULTILINE)
_PACK_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+")
_PACK_NUMBER_PREFIX_RE = re.compile(r"^\s*\d+\s*\|")

def _pack_item(text: str, order: int) -> _PackItem:
    head, _, body = text.partition("\n")
    m = _PACK_HEAD_RE.match(head)
    kind = m.group(1) if m else ""
    target = m.group(2).strip() if m else head.strip("- ")
    meta = _PackItem(text=text, order=order, kind=kind, lower=text.lower())
    tm = _PACK_TARGET_RE.match(target)
    if tm:
        first = (tm.group(1).strip().split() or [""])[0]
        if re.search(r"\.[A-Za-z0-9]{1,8}$", first):
            meta.file = fileio.normalise_rel(first)
        if tm.group(2):
            meta.start, meta.end = int(tm.group(2)), int(tm.group(3))
    bm = _PACK_BODY_HEAD_RE.search(body)
    if bm and kind in ("read", "context", ""):
        meta.file = fileio.normalise_rel(bm.group(1).strip())
        meta.start, meta.end = int(bm.group(2)), int(bm.group(3))
    clean = _PACK_NUMBER_PREFIX_RE.sub("", body).lower()
    meta.tokens = set(_PACK_TOKEN_RE.findall(clean))
    return meta


def _pack_same(a: str, b: str) -> bool:
    a, b = fileio.path_key(a or ""), fileio.path_key(b or "")
    return bool(a and b and (a == b or a.endswith("/" + b)
                             or b.endswith("/" + a)))


def _pack_overlap(a1: int, b1: int, a2: int, b2: int) -> bool:
    if not a1 or not a2:
        return True
    b1 = b1 or 10 ** 9
    b2 = b2 or 10 ** 9
    return not (b1 < a2 or b2 < a1)


def _pack_term_in(term: str, text: str) -> bool:
    term = (term or "").strip().lower()
    if not term or not text:
        return False
    if re.search(r"(?<![\w])" + re.escape(term) + r"(?![\w])", text):
        return True
    stem = term.rstrip("s")
    return stem != term and bool(
        re.search(r"(?<![\w])" + re.escape(stem) + r"(?![\w])", text))


def _pack_jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def _diagnostic_pins(diagnostics) -> list[tuple]:
    """(file, start, end) spans for active failing diagnostics. Accepts the
    dict quick_findings/new_findings return, or Finding-like objects."""
    pins: list[tuple] = []
    if not diagnostics:
        return pins
    if isinstance(diagnostics, dict):
        for rel, rows in diagnostics.items():
            if isinstance(rows, str):
                rows = [rows]
            for row in rows or ():
                text = row if isinstance(row, str) else str(row)
                m = (re.search(r":(\d+)(?::\d+)?[:\s]", text)
                     or re.search(r"\bline\s+(\d+)", text, re.IGNORECASE))
                line = int(m.group(1)) if m else 0
                pins.append((fileio.normalise_rel(rel), line or 1, line or 0))
        return pins
    if not isinstance(diagnostics, (list, tuple, set)):
        diagnostics = [diagnostics]
    for f in diagnostics:
        rel = fileio.normalise_rel(
            getattr(f, "file", "") or (f.get("file", "")
                                       if isinstance(f, dict) else ""))
        lines = getattr(f, "lines", ()) if not isinstance(f, dict) else \
            f.get("lines", ())
        line = getattr(f, "line", 0) if not isinstance(f, dict) else \
            f.get("line", 0)
        if lines:
            pins.append((rel, int(lines[0]), int(lines[-1])))
        else:
            pins.append((rel, int(line or 1), int(line or 0)))
    return pins


def _item_has_pin(meta: _PackItem, pins) -> bool:
    for rel, a, b in pins:
        if not rel:
            continue
        same = _pack_same(meta.file, rel) if meta.file else False
        if not same and rel.lower() not in meta.lower:
            continue
        if not meta.start or _pack_overlap(meta.start, meta.end, a, b):
            return True
    return False


def _clip_item_to_pins(meta: _PackItem, pins) -> str:
    """Keep only the numbered lines around this item's pinned spans -- used
    when even the pinned set alone exceeds the request budget."""
    if meta.kind not in ("read", "context", "") or not meta.start:
        return meta.text
    spans = []
    for rel, a, b in pins:
        if not _pack_same(meta.file, rel):
            continue
        lo = max(meta.start, (a or meta.start) - 3)
        hi = min(meta.end or (b or a), (b or a) + 3)
        if hi >= lo:
            spans.append((lo, hi))
    if not spans:
        return meta.text
    head, _, body = meta.text.partition("\n")
    return head + "\n" + _slice_numbered(body, _fold_spans(spans))


def _trim_gathered(src: str, too_big, requirements=None, diagnostics=None,
                   index=None) -> tuple[str, int]:
    """Deterministically pack gathered SOURCE items to fit `too_big`.

    Unlike the old FIFO drop, this is evidence-aware:

    * exact spans for requirements that are LOCATED/READ/EDITED and active
      failing diagnostics are PINNED and never evicted wholesale;
    * the rest is scored by requirement-keyword overlap, call-graph proximity,
      and new information per token (near-duplicates lose via token Jaccard);
    * definition + caller items earn a proximity bonus, so a coherent chain
      survives ahead of scattered unrelated reads.

    A single oversize item is still clipped from its front on a line boundary
    as a last resort. Returns (text, items_dropped).
    """
    items = _ITEM_SPLIT.split(src)
    dropped: list[str] = []
    keep_tail = [i for i in items if i.startswith("--- digest")]
    body = [i for i in items if not i.startswith("--- digest")]
    metas = [_pack_item(item, i) for i, item in enumerate(body)]

    def render(idxs: list[int]) -> str:
        parts = [metas[i].text for i in idxs] + keep_tail
        text = "\n\n".join(parts)
        if dropped:
            pointers = "; ".join(dropped[:8]) + ("; ..." if len(dropped) > 8
                                                 else "")
            text = ("[older gathered source trimmed to fit the request limit "
                    f"(re-`read` if you need it again: {pointers})]\n\n"
                    + text)
        return text

    pins = list(requirements.pinned_spans()) \
        if hasattr(requirements, "pinned_spans") else []
    pins += _diagnostic_pins(diagnostics)
    pinned = {i for i, m in enumerate(metas) if _item_has_pin(m, pins)}
    # Explicitly pinned context blocks are never eligible for eviction, no
    # matter how tight the request budget is.
    pinned |= {i for i, m in enumerate(metas) if m.kind == "pinned"}
    terms = requirements.packing_terms() \
        if hasattr(requirements, "packing_terms") else []
    anchor_files = {rel for rel, _a, _b in pins if rel}

    graph = getattr(index, "graph", None) if index is not None else None
    neighbor_cache: dict[str, set] = {}

    def neighbors(rel: str) -> set:
        if not rel or graph is None:
            return set()
        if rel not in neighbor_cache:
            try:
                neighbor_cache[rel] = set(graph.neighbors(rel))
            except Exception:
                neighbor_cache[rel] = set()
        return neighbor_cache[rel]

    def utility(i: int, keep: list[int]) -> float:
        m = metas[i]
        base = 0.0
        for req_terms, weight in terms:
            hits = sum(1 for t in req_terms if _pack_term_in(t, m.lower))
            base += weight * min(hits, 3)
        prox = 0.0
        if m.file:
            if any(_pack_same(m.file, f) for f in anchor_files):
                prox = 3.0
            elif any(_pack_same(m.file, n) for f in anchor_files
                     for n in neighbors(f)):
                prox = 2.0
        # A coherent definition + caller chain beats scattered reads.
        for j in keep:
            if j == i:
                continue
            other = metas[j]
            if not m.file or not other.file:
                continue
            if _pack_same(m.file, other.file):
                prox = max(prox, 1.5)
            elif other.file in neighbors(m.file):
                prox = max(prox, 1.0)
        base += 2.0 * prox
        base += {"read": 1.5, "context": 1.2, "grep": 0.4,
                 "find": 0.4}.get(m.kind, 0.1)
        sim = 0.0
        for j in keep:
            if j != i:
                sim = max(sim, _pack_jaccard(m.tokens, metas[j].tokens))
        base += 1.25 * (1.0 - sim)       # MMR: near-duplicates lose value
        return base / (1.0 + len(m.tokens) / 600.0)

    keep = list(range(len(metas)))
    while too_big(render(keep)) and len(keep) > 1:
        candidates = [i for i in keep if i not in pinned]
        if not candidates:
            break                       # pins are never evicted
        worst = min(candidates, key=lambda i: (utility(i, keep), i))
        keep.remove(worst)
        head = metas[worst].text.split("\n", 1)[0][4:].strip()
        dropped.append(head[:70])

    # If the pinned set alone is still too big, narrow each pinned read to the
    # exact anchor region instead of dropping it.
    if too_big(render(keep)) and pinned:
        for i in sorted(pinned):
            metas[i].text = _clip_item_to_pins(metas[i], pins)
    text = render(keep)

    if too_big(text) and keep:
        # one item is still too big: keep its tail, whole lines only. A pinned
        # item is never clipped away; if only pins remain, preserve them.
        candidates = [i for i in keep if i not in pinned]
        if not candidates:
            return text, len(dropped)
        idx = max(candidates, key=lambda i: len(metas[i].text))
        only = metas[idx].text
        n_dropped = 0
        while too_big(render(keep)) and len(only) > 4000:
            keep_chars = max(4000, len(only) * 3 // 4)
            cut = only[len(only) - keep_chars:]
            nl = cut.find("\n")
            only = cut[nl + 1:] if 0 <= nl < len(cut) - 1 else cut
            metas[idx].text = only
            n_dropped += 1
        if n_dropped and not dropped:
            dropped.append("the earliest part of one long read")
        text = render(keep)
    return text, len(dropped)


def _compact_result_marker(content: str) -> str:
    """A one-line extractive reminder of a RESULT turn about to be dropped:
    a read compacts to a `read rel:a-b` stub; anything else keeps its
    tool/header line without the source."""
    m = _READ_HEAD_RX.match((content or "")[len("RESULT:\n"):])
    if m:
        return ("RESULT:\n[compacted earlier lookup: read "
                f"{m.group(1).strip()}:{m.group(2)}-{m.group(3)}]")
    body = [ln.strip() for ln in (content or "").splitlines()[1:]
            if ln.strip()]
    if not body:
        return ""
    head = next((ln for ln in body if ln.startswith("--- ")), body[0])
    head = head[4:].strip() if head.startswith("--- ") else head
    if len(head) > 160:
        head = head[:157].rstrip() + "..."
    return f"RESULT:\n[compacted earlier lookup: {head}]"


def _evict_overflow_turns(messages: list[dict], client, cfg) -> bool:
    """Shrink the live conversation until it fits the server's window.

    Returns True if anything was dropped. Drops the OLDEST RESULT turns first
    (their source is already in `gathered`); a lone huge turn is clipped
    line-by-line, keeping its head so the file/line header survives. Never
    touches the map+task message or assistant turns.

    Trimming has hysteresis: it stops a headroom's worth of tokens BELOW the
    window, because each rewrite invalidates the server's prompt-prefix cache
    from that turn onward.
    """
    room = max(cfg.context_tokens - cfg.max_tokens_step
               - cfg.reserve_tokens // 2, 512)
    headroom = max(256, room // 10)
    # A client whose tokenizer was calibrated measures instead of guessing.
    est = getattr(client, "estimate_tokens", None) or estimate_tokens

    def over_by() -> int:
        return estimate_messages(messages, est) - room

    changed_any = False
    while over_by() > -headroom:
        idxs = [i for i, m in enumerate(messages)
                if m["role"] == "user" and m["content"].startswith("RESULT:\n")]
        if not idxs:
            break
        if over_by() <= 0:
            # Under the window: trimming is only cache amortisation, so never
            # cost the newest observation.
            if len(idxs) < 2:
                break
            idxs = idxs[:-1]
        i = idxs[0]
        content = messages[i]["content"]
        lines = content.split("\n")
        if len(lines) > 6:
            keep = max(4, len(lines) // 2)
            clipped = "\n".join(
                lines[:keep] + [("[older read dropped to fit the model's "
                                 "context window; re-`read` it if you need "
                                 "the rest]"), "", ""] + lines[-2:])
            # For 8-10 lines the clip can be as large as the original; only
            # rewrite when it saves tokens, else drop the turn so the loop
            # always makes progress.
            if est(clipped) < est(content):
                messages[i] = {"role": "user", "content": clipped}
            else:
                lines = []      # force the removal path below
        if not lines or len(lines) <= 6:
            content_now = messages[i]["content"]
            if not content_now.startswith(
                    "RESULT:\n[compacted earlier lookup:"):
                marker = _compact_result_marker(content_now)
                if marker and est(marker) < est(content_now):
                    # If this still leaves the prompt over budget, the next
                    # pass drops the marker.
                    messages[i] = {"role": "user", "content": marker}
                    changed_any = True
                    continue
            # Drop the RESULT and its paired assistant turn so the sequence
            # stays alternating.
            drop = {i}
            if i > 0 and messages[i - 1]["role"] == "assistant":
                drop.add(i - 1)
            elif i + 1 < len(messages) and messages[i + 1]["role"] == "assistant":
                drop.add(i + 1)
            messages[:] = [m for k, m in enumerate(messages) if k not in drop]
        changed_any = True
    if changed_any:
        print("[conversation trimmed to fit the model's context window]",
              file=sys.stderr)
    return changed_any

def _compact(step: dict) -> str:
    """Render a parsed step with empty fields dropped, to echo the model's
    action into the conversation history."""
    keep = {k: v for k, v in step.items() if v not in ("", 0, None)}
    return json.dumps(keep, ensure_ascii=False)

def record_failed_hypothesis(agent, target: str, error: str) -> None:
    """Record a compact `(target -> concise error)` failure in the
    harness hypothesis ledger (deduplicated, capped at 5 entries)."""
    tgt = " ".join(str(target or "").split())[:80] or "(general)"
    err_lines = [ln.strip() for ln in str(error or "").splitlines()
                 if ln.strip()]
    err = " ".join((err_lines[0] if err_lines else "").split())[:140]
    if not err:
        return
    pair = (tgt, err)
    if pair in agent._failed_hypotheses:
        agent._failed_hypotheses.remove(pair)
    agent._failed_hypotheses.append(pair)
    if len(agent._failed_hypotheses) > _MAX_HYPOTHESIS_LEDGER:
        agent._failed_hypotheses = (
            agent._failed_hypotheses[-_MAX_HYPOTHESIS_LEDGER:])

def format_hypothesis_ledger(agent) -> str:
    """Render the `TRIED & FAILED` hypothesis ledger, or '' when empty."""
    return fold_mod.format_hypotheses(
        agent._failed_hypotheses, max_items=_MAX_HYPOTHESIS_LEDGER)

def sac_step_update(agent, step: dict, obs: str) -> None:
    """Update the opt-in SAC semantic state after one gather step.

    A no-op unless ``compaction_regime == "sac"``; the state is later written
    into the conversation by ``maybe_eocc_compact`` on reset.
    """
    if str(getattr(agent.cfg, "compaction_regime", "eocc")
           or "eocc").strip().lower() != "sac":
        return
    try:
        from .. import context_manager as cm
        compactor = getattr(agent, "_sac_compactor", None)
        if compactor is None:
            compactor = cm.SingleActionCompactor(
                goal=str(getattr(agent, "_gather_task", "") or ""))
            agent._sac_compactor = compactor
        step = step or {}
        action = str(step.get("action") or "unknown")
        arg = (step.get("file") or step.get("pattern") or step.get("symbol")
               or step.get("command") or "")
        outcome = f"{action} {arg}".strip()
        if obs:
            outcome += f" -> {str(obs).strip().splitlines()[0][:120]}"
        compactor.update(last_action_outcome=outcome,
                         next_step="continue")
        agent._sac_state = compactor.state()
    except Exception:
        pass

def context_room(agent) -> int:
    cfg = agent.cfg
    return max(cfg.context_tokens - cfg.max_tokens_step
               - cfg.reserve_tokens // 2, 512)

def fit_messages(agent, messages: list[dict], client=None) -> bool:
    """Keep the live conversation inside the server's window. Only acts on
    REAL overflow: it folds the older band into one STATE digest (one
    cache break; see fold.py), and falls back to the legacy per-turn clip
    only if the recent tail alone is still too big. Returns True when it
    changed anything."""
    cfg = agent.cfg
    client = agent.client if client is None else client
    est = getattr(client, "estimate_tokens", None) or estimate_tokens
    # WP-9624: opt-in occupancy diagnostics (no-op unless adaptive_context=True;
    # never mutates messages or the byte-identical prefix).
    try:
        from .. import adaptive_context as _adaptive_ctx
        if _adaptive_ctx.is_adaptive_enabled(cfg):
            _adaptive_ctx.note_loop_context(
                agent, messages, phase="two_phase",
                task=str(getattr(agent, "_gather_task", "") or ""))
    except Exception:
        pass
    room = context_room(agent)
    if maybe_eocc_compact(agent, messages, client):
        # A proactive EoCC/SAC reset happened; re-check the window.
        if estimate_messages(messages, est) <= room:
            return True
    if estimate_messages(messages, est) <= room:
        return False
    changed = False
    regime = str(getattr(cfg, "compaction_regime", "eocc") or "eocc").strip().lower()
    if getattr(cfg, "compaction", "deterministic") != "off" and regime != "off":
        from .. import context_manager as context_manager_mod
        manager = context_manager_mod.ContextManager(
            cfg, provider_kind=str(getattr(cfg, "provider", "") or ""))
        keep = fold_mod.tail_pairs_for(cfg)
        max_chars = max(500, min(2500, int(room * 3.6 * 0.10)))
        while True:
            before = estimate_messages(messages, est)
            pre = agent._hook("pre_compact", mode="fold_middle") \
                if callable(getattr(agent, "_hook", None)) else None
            if getattr(pre, "denied", False):
                # A pre_compact hook may veto the fold; fall through to eviction.
                break
            compacted = manager.compact(
                messages, mode="fold_middle", keep_pairs=keep,
                max_chars=max_chars, hypotheses=agent._failed_hypotheses)
            if compacted.compacted:
                if not compacted.prefix_preserved:
                    raise RuntimeError("context compaction changed messages[0:2]")
                after_fold(agent, messages, est, before, client)
                changed = True
                break
            if keep <= 1:
                break
            keep -= 1
    if estimate_messages(messages, est) > room:
        if _evict_overflow_turns(messages, client, cfg):
            agent._lossy = True
            changed = True
    return changed

def maybe_eocc_compact(agent, messages: list[dict], client=None) -> bool:
    """Proactive End-of-Conversation / Single-Action compaction.

    Fires BEFORE the window overflows when the estimated prompt reaches the
    band's ``eocc_trigger_tokens``. The handoff brief is computed once, the
    pre-compaction ``messages[2:]`` are saved, compaction runs, and only then
    is the segment archived (with the real brief, token counts and prefix
    hash) so ``/rewind``/``/tree`` keep the lossless lineage. Returns True
    when it compacted.
    """
    cfg = agent.cfg
    if not getattr(cfg, "short_context_compaction", True):
        return False
    # Legacy `compaction = "off"` (the fold-summary off-switch) also disables
    # EoCC/SAC: a user who opted out of compaction wants legacy eviction only.
    if str(getattr(cfg, "compaction", "deterministic") or "deterministic") == "off":
        return False
    regime = str(getattr(cfg, "compaction_regime", "eocc") or "eocc").strip().lower()
    if regime not in ("eocc", "sac"):
        return False
    if len(messages) < 4:
        return False
    try:
        from .. import context_manager as cm
        _ceiling, trigger = cm.eocc_thresholds(cfg)
    except Exception:
        return False
    if trigger <= 0:
        return False
    est = getattr(client, "estimate_tokens", None) or estimate_tokens
    tokens_before = estimate_messages(messages, est)
    # Safety floor: EoCC never fires below the static prompt prefix plus 1024
    # tokens of headroom. On a 4K window with a ~3K-token system prompt the
    # band trigger alone would fire on step 1, compact, re-add one
    # observation, and fire again forever; this floor breaks that loop.
    prefix_tokens = estimate_messages(messages[:2], est)
    effective_trigger = max(trigger, prefix_tokens + 1024)
    if tokens_before < effective_trigger:
        return False
    prefix_before = cm_prefix_hash(agent, messages)
    archived_messages = [dict(m) for m in messages[2:]]
    anchors = _eocc_anchors(agent, messages)
    from .. import context_manager as cm
    if regime == "sac":
        brief = _sac_brief(agent)
    else:
        brief = cm.build_eocc_handoff_brief(cfg, **anchors)
    manager = cm.ContextManager(cfg, provider_kind=str(getattr(cfg, "provider", "") or ""))
    pre = agent._hook("pre_compact", mode=regime) \
        if callable(getattr(agent, "_hook", None)) else None
    if getattr(pre, "denied", False):
        return False
    if regime == "sac":
        state = getattr(agent, "_sac_state", None)
        result = manager.compact(messages, mode="sac", sac_state=state)
    else:
        result = manager.compact(messages, mode="eocc", anchors=anchors)
    if not result.compacted:
        return False
    if not result.prefix_preserved:
        raise RuntimeError("EoCC compaction changed messages[0:2]")
    tokens_after = estimate_messages(messages, est)
    try:
        _archive_pre_compaction(agent, archived_messages, regime=regime,
                                prefix_hash=prefix_before,
                                tokens_before=tokens_before,
                                tokens_after=tokens_after,
                                handoff_brief=brief)
    except Exception:
        pass
    agent.fold_count += 1
    agent._lossy = True
    try:
        agent._emit("compaction", regime=regime,
                    tokens_before=tokens_before,
                    tokens_after=tokens_after)
    except Exception:
        pass
    agent._hook("post_compact", mode=regime, folds=agent.fold_count)
    return True

def _eocc_anchors(agent, messages: list[dict]) -> dict:
    """Deterministic harness anchors for the handoff brief: verbatim goal,
    PLAN.md checklist progress, micro-facts, modified files + compact diff
    stat, and recent failures. No model calls, no network, and NEVER any
    security state (taint/approval/permission/sandbox)."""
    cfg = agent.cfg
    modified = getattr(agent, "_changed_files", None)
    if modified is None:
        try:
            modified = list(getattr(cfg, "_changed_files", None) or ())
        except Exception:
            modified = []
    modified = [str(m) for m in (modified or ()) if m]
    return {
        "user_goal": str(getattr(agent, "_gather_task", "") or ""),
        "plan_progress": _plan_progress(cfg),
        "micro_facts": _micro_facts(cfg),
        "modified_files": modified,
        "diff_stat": _diff_stat(modified),
        "recent_failures": _recent_failures(agent, messages),
    }

def _project_root(cfg) -> str:
    for attr in ("_root", "project_root", "root"):
        try:
            root = getattr(cfg, attr, None)
        except Exception:
            root = None
        if root:
            return str(root)
    return ""

def _plan_progress(cfg) -> str:
    root = _project_root(cfg)
    if not root:
        return ""
    path = Path(root) / "PLAN.md"
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = [ln.strip() for ln in text.splitlines()
             if re.match(r"^\s*[-*]\s*\[[ xX]\]", ln)]
    return "\n".join(lines[:20])

def _micro_facts(cfg) -> dict:
    root = _project_root(cfg)
    if not root:
        return {}
    path = Path(root) / ".pedacito" / "micro_facts.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: data[k] for k in sorted(data)[:20]}

def _diff_stat(modified: list[str]) -> str:
    if not modified:
        return ""
    preview = ", ".join(modified[:8])
    return f"{len(modified)} file(s) modified: {preview}"

def _recent_failures(agent, messages: list[dict]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for message in messages[2:]:
        content = str(message.get("content") or "")
        for line in content.splitlines():
            if re.search(r"FAILED|ERROR|Traceback|AssertionError", line):
                key = line.strip()[:80]
                if key and key not in seen:
                    seen.add(key)
                    out.append(line.strip()[:160])
    for target, error in (getattr(agent, "_failed_hypotheses", None) or ()):
        text = f"{target} -> {error}".strip()[:160]
        key = text[:80]
        if key and key not in seen:
            seen.add(key)
            out.append(text)
    return out[:5]

def _sac_brief(agent) -> str:
    state = getattr(agent, "_sac_state", None)
    if isinstance(state, dict) and state:
        return "SAC semantic state: " + json.dumps(state, ensure_ascii=False)
    return ""

def _archive_pre_compaction(agent, archived_messages: list[dict], *, regime: str,
                            prefix_hash: str = "", tokens_before: int = 0,
                            tokens_after: int = 0, handoff_brief: str = "") -> None:
    """Best-effort lossless archival of the pre-compaction ``messages[2:]``."""
    root = _project_root(agent.cfg)
    if not root:
        try:
            root = str(getattr(getattr(agent, "index", None), "root", None) or "")
        except Exception:
            root = ""
    if not root:
        return
    sid = ""
    branch_name = ""
    pre_turn_id = ""
    try:
        from .. import session_ctx
        sess = session_ctx.current_session()
        if sess is not None:
            sid = str(getattr(sess, "session_id", "") or "")
            branch_name = str(getattr(sess, "active_branch", "")
                              or getattr(sess, "branch_name", "") or "")
            pre_turn_id = str(getattr(sess, "head_turn_id", "")
                              or getattr(sess, "pre_turn_id", "") or "")
    except Exception:
        sid = ""
    if not sid:
        return
    try:
        from .. import session_store
        with session_store.SessionStore(root) as store:
            if not branch_name or not pre_turn_id:
                rec = store.get_session(sid)
                if rec is not None:
                    if not branch_name:
                        branch_name = str(rec.active_branch or "")
                    if not pre_turn_id:
                        pre_turn_id = str(rec.head_turn_id or "")
            store.archive_compaction_segment(
                sid,
                branch_name=branch_name,
                regime=regime,
                pre_turn_id=pre_turn_id,
                tokens_before=int(tokens_before),
                tokens_after=int(tokens_after),
                prefix_hash=str(prefix_hash or ""),
                archived_messages=list(archived_messages),
                handoff_brief=str(handoff_brief or ""),
            )
    except Exception:
        pass

def cm_prefix_hash(agent, messages: list[dict]) -> str:
    from .. import context_manager as cm
    return cm.ContextManager(agent.cfg).prefix_hash(messages)

def after_fold(agent, messages: list[dict], est, before: int,
                client=None) -> None:
    """Bookkeeping (and the optional model-written STATE) after a fold."""
    agent.fold_count += 1
    agent._lossy = True
    if getattr(agent.cfg, "compaction", "") == "model" and len(messages) > 3:
        state = messages[3]["content"] if messages[3]["role"] == "user" \
            else ""
        better = model_state(agent, state, client)
        if better:
            messages[3] = {"role": "user", "content": better}
    agent._emit("fold", n=agent.fold_count, tokens_before=before,
               tokens_after=estimate_messages(messages, est))
    agent._hook("post_compact", folds=agent.fold_count)
    print("[older lookups folded into a STATE digest to fit the model's "
          "context window]", file=sys.stderr)

# ------------------------------------------------------------------ idle
def mark_activity(agent, now=None) -> None:
    """Record a monotonic activity stamp for idle-compaction tracking in
    interactive sessions (chat/TUI/GUI). Call on any user input or model
    turn so a later `idle_compact_if_due` measures real idle time."""
    agent._idle_activity = (_agent_attr("time", time).monotonic() if now is None else float(now))

def idle_compact_if_due(agent, now=None) -> fold_mod.IdleCompactResult | None:
    """Compact the stored conversation once it has been idle for
    `idle_compact_seconds` (0 = disabled), using `time.monotonic()` so wall
    clock changes never matter. Emits a redacted `idle_compacted` event on
    a real compaction (counts only, never message content)."""
    cfg = agent.cfg
    secs = int(getattr(cfg, "idle_compact_seconds", 0) or 0)
    if secs <= 0:
        return None
    now = _agent_attr("time", time).monotonic() if now is None else float(now)
    last = getattr(agent, "_idle_activity", None)
    if last is None:
        mark_activity(agent, now)
        return None
    if now - last < secs:
        return None
    mark_activity(agent, now)
    msgs = getattr(agent, "_messages", None)
    if not msgs:
        return None
    from .. import context_manager as context_manager_mod
    manager = context_manager_mod.ContextManager(
        cfg, provider_kind=str(getattr(cfg, "provider", "") or ""))
    before_chars = fold_mod._total_chars(msgs)
    pre = agent._hook("pre_compact", mode="idle_compact") \
        if callable(getattr(agent, "_hook", None)) else None
    if getattr(pre, "denied", False):
        return None
    compacted = manager.compact(msgs, mode="idle_compact", keep_pairs=2)
    res = fold_mod.IdleCompactResult(
        compacted=compacted.compacted,
        messages_before=compacted.messages_before,
        messages_after=compacted.messages_after,
        chars_reclaimed=max(0, before_chars - fold_mod._total_chars(msgs)),
        prefix_hash_before=compacted.prefix_hash_before,
        prefix_hash_after=compacted.prefix_hash_after)
    if res.compacted:
        agent._emit("idle_compacted",
                   messages_before=res.messages_before,
                   messages_after=res.messages_after,
                   chars_reclaimed=res.chars_reclaimed)
        agent._lossy = True
        agent._hook("post_compact", mode="idle_compact")
    return res

def model_state(agent, state_msg: str, client=None) -> str:
    """One small call that rewrites the extractive STATE into goal /
    findings / next-step lines (cfg.compaction = "model"); '' on any
    failure so the deterministic digest stays."""
    from .. import fold as fold_mod_
    client = agent.client if client is None else client
    body = state_msg[len(fold_mod_.STATE_HEAD):].strip()
    if not body:
        return ""
    try:
        agent._set_site("compaction", client)
        text = client.chat(
            [{"role": "system", "content":
              "You compress a coding assistant's lookup log. Reply with at "
              "most 8 short lines: GOAL, FOUND (files and line ranges that "
              "matter), RULED OUT, NEXT. Keep file paths and numbers exact. "
              "No preamble."},
             {"role": "user", "content":
              f"TASK\n{agent._gather_task[:600]}\n\nLOOKUP LOG\n{body}"}],
            max_tokens=int(getattr(agent.cfg, "max_tokens_summary", 220)) + 120)
    except Exception:
        return ""
    finally:
        agent._set_site("gather", client)
    text = (text or "").strip()
    return (fold_mod_.STATE_HEAD + "\n" + text[:1600]) if text else ""


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()

