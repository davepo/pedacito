"""Read-only navigation tools: read, grep, find, callers, context, outline,
usages, sessions, diff, diagnose, api and lsp.
"""

from __future__ import annotations

import ast
import difflib
import fnmatch
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .. import (env_resolve, fileio, safety, security,
                sessions)

from ._common import (
    _as_int as _as_int,
    _as_text as _as_text,
    _pkg_call as _pkg_call,
    _rel_or_abs as _rel_or_abs,
    _root_rel as _root_rel,
)
from .schema import API_ACTION as API_ACTION, _api_offered as _api_offered


# ------------------------------------------------------- scratchpad offloading
# Oversized tool observations (run, run_test, grep, diff, fetch) are spilled to
# <root>/.pedacito/scratch/<obs_id>.log and the model is handed a compact
# head + tail + count stub naming the file, so it can `read`/`grep` exact lines
# on demand instead of carrying a wall of output in the context window.
SCRATCH_SPILL_ACTIONS = frozenset(
    {"run", "run_test", "grep", "diff", "git_diff", "fetch", "fetch_url",
     "web_search", "diagnose", "serve"})

SCRATCH_REL_PREFIX = ".pedacito/scratch/"

# Legacy/global observation ceiling. Hosted profiles lower this to
# `cfg.hosted_scratch_threshold_chars` (WP-8006) so verbose pytest/grep output
# spills to `.pedacito/scratch/` instead of inflating billed input tokens.
DEFAULT_OBSERVATION_CHARS = 12000


def hosted_observation_cap(cfg, default_cap: int) -> int:
    """The spill threshold for this config: the lower hosted floor applies
    only on a remote endpoint, leaving local profiles unchanged."""
    try:
        cap = int(default_cap or 0)
    except (TypeError, ValueError):
        cap = DEFAULT_OBSERVATION_CHARS
    if cap <= 0:
        return cap
    try:
        from ..config import is_hosted
        if not is_hosted(cfg):
            return cap
    except Exception:
        return cap
    try:
        threshold = int(getattr(cfg, "hosted_scratch_threshold_chars", 6000)
                        or 0)
    except (TypeError, ValueError):
        threshold = 6000
    return min(cap, threshold) if threshold > 0 else cap


def scratch_dir(root) -> Path:
    """`.pedacito/scratch/` under `root` (the only `.pedacito/` subtree the
    model may READ, never write)."""
    return Path(root) / ".pedacito" / "scratch"


def is_scratch_log(rel: str) -> bool:
    """True when `rel` names a scratch log the model may read back."""
    p = str(rel or "").replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")
    if not p.lower().startswith(SCRATCH_REL_PREFIX):
        return False
    tail = p[len(SCRATCH_REL_PREFIX):]
    return bool(tail) and "/" not in tail and tail.endswith(".log")


def spill_observation(cfg, obs: str, action: str, cap: int) -> str:
    """Spill an oversized observation to a scratch log and return the compact
    stub, or return `obs` unchanged when it fits / cannot be spilled."""
    cap = hosted_observation_cap(cfg, cap)
    if not obs or len(obs) <= cap:
        return obs
    root = getattr(cfg, "_root", None)
    if not root:
        return obs
    try:
        import hashlib
        d = scratch_dir(root)
        d.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(obs.encode("utf-8", "replace")).hexdigest()[:8]
        obs_id = f"{int(time.time())}_{digest}"
        path = d / f"{obs_id}.log"
        fileio.write_bytes(path, obs.encode("utf-8"))
    except OSError:
        return obs
    rel = SCRATCH_REL_PREFIX + f"{obs_id}.log"
    lines = obs.count("\n") + (0 if obs.endswith("\n") else 1)
    head_cap = max(1, cap // 3)
    tail_cap = max(1, cap - head_cap - 120)
    head = obs[:head_cap]
    h_nl = head.rfind("\n")
    if h_nl > head_cap // 2:
        head = head[:h_nl]
    tail = obs[-tail_cap:]
    t_nl = tail.find("\n")
    if 0 <= t_nl < tail_cap // 2:
        tail = tail[t_nl + 1:]
    return (f"{head}\n... [full {action} output ({len(obs)} chars, {lines} "
            f"lines) saved to {rel} -- `read {rel}` or `grep` it for exact "
            f"lines] ...\n{tail}")


def read_scratch_log(root, rel: str, start: int = 1, end: int = 0,
                     max_lines: int = 200) -> str:
    """Line-numbered content of a `.pedacito/scratch/*.log` file, read-only."""
    if not is_scratch_log(rel):
        return f"ERROR: not a scratch log: {rel}"
    try:
        path = security.resolve_safe_path(root, rel)
    except security.SecurityError as exc:
        return f"ERROR: refusing scratch log: {exc}"
    if not path.is_file():
        return f"ERROR: scratch log not found: {rel}"
    try:
        lines = fileio.read_lines(path)
    except OSError as e:
        return f"ERROR: could not read {rel}: {e}"
    if lines and lines[-1] == "" and len(lines) > 1:
        lines = lines[:-1]
    elif lines == [""]:
        lines = []
    if not lines:
        return f"{rel} is empty (0 lines)."
    start = max(1, start)
    end = end or len(lines)
    end = min(end, len(lines), start + max_lines - 1)
    body = _numbered(lines[start - 1:end], start)
    note = ""
    if end < len(lines):
        note = (f"\n[showing lines {start}-{end} of {len(lines)}; call read "
                f"with start={end + 1} for more]")
    return f"{rel} lines {start}-{end} of {len(lines)}:\n{body}{note}"


def grep_scratch(root, pattern: str) -> str:
    """Grep across every `.pedacito/scratch/*.log` file (read-only)."""
    try:
        rx = re.compile(pattern)
    except re.error:
        rx = re.compile(re.escape(pattern))
    d = scratch_dir(root)
    hits: list[str] = []
    for path in sorted(d.glob("*.log")) if d.is_dir() else []:
        try:
            for i, line in enumerate(fileio.read_lines(path), 1):
                if rx.search(line):
                    hits.append(f".pedacito/scratch/{path.name}:{i}: "
                                f"{line.strip()[:200]}")
                    if len(hits) >= GREP_MAX_HITS:
                        return _grep_result("", hits)
        except OSError:
            continue
    if not hits:
        return f"No matches for {pattern!r} in .pedacito/scratch/."
    return _grep_result("", hits)




def _numbered(lines: list[str], start: int) -> str:
    """Render lines as right-aligned "NNN | text", numbered from `start`."""
    width = len(str(start + len(lines) - 1))
    return "\n".join(f"{i:>{width}} | {ln}" for i, ln in enumerate(lines, start))


GREP_WARNING = ("[grep output is trimmed and may be truncated. It shows you WHERE "
                "things are.\n Never copy these lines into an edit -- `read` the "
                "region first.]")


def _grep_result(scope_note: str, hits: list[str]) -> str:
    """Assemble a grep reply: optional scope correction first, then the
    standing warning, then the hits."""
    head = (scope_note + "\n") if scope_note else ""
    return head + GREP_WARNING + "\n" + "\n".join(hits)


def _enclosing_chunk(index, rel: str, line: int):
    """Innermost indexed unit containing `line` in `rel`, or None.

    Used to prefix grep hits with the symbol they live in -- a small model
    navigating a 2,000-line file can act on `[Server.start]` immediately,
    where a bare line number leaves it guessing which function to outline.
    Picks the smallest matching span so a method wins over its class."""
    try:
        units = index.in_file(rel)
    except Exception:
        return None
    best = None
    for c in units:
        if c.kind == "module" or not (c.start <= line <= c.end):
            continue
        if best is None or c.nlines < best.nlines:
            best = c
    return best


def _symbol_matches(index, symbol: str, rel: str | None = None) -> list:
    """Definitions matching `symbol`, optionally restricted to one file."""
    try:
        matches = index.find_symbol(_as_text(symbol).strip())
    except Exception:
        return []
    if rel:
        matches = [c for c in matches if c.file == rel]
    return matches


def _file_hint(index, name: str) -> str:
    """Compact 'file not found' message: close matches plus a few real paths."""
    name = _as_text(name)
    files = index.files
    if not files:
        return f"ERROR: '{name}' is not in the index (the index is empty)."
    close = difflib.get_close_matches(
        fileio.normalise_rel(name), files, n=3, cutoff=0.55)
    if not close:
        base = Path(fileio.normalise_rel(name)).name
        close = [f for f in files if Path(f).name == base][:3]
    bits = [f"ERROR: '{name}' is not in the index."]
    if close:
        bits.append("Did you mean: " + ", ".join(close) + "?")
    shown = ", ".join(files[:12])
    more = f" ... (+{len(files) - 12} more)" if len(files) > 12 else ""
    bits.append(f"{len(files)} indexed files include: {shown}{more}.")
    bits.append("Use `grep` to locate a file you cannot name exactly.")
    return " ".join(bits)


def _symbol_hint(index, name: str) -> str:
    """Compact 'symbol not found' message with close-name suggestions."""
    name = _as_text(name)
    try:
        names = sorted({c.qualname for c in index.chunks
                        if c.qualname not in ("module", "__trailing__")})
    except Exception:
        names = []
    close = difflib.get_close_matches(name, names, n=5, cutoff=0.6)
    hint = f" Did you mean: {', '.join(close)}?" if close else ""
    return (f"ERROR: no definition of '{name}' was found.{hint} "
            f"Use `grep` with pattern '{name}' to find references.")


def _grep_scope(index, scope: str) -> tuple[list[str], str]:
    """Resolve a grep scope (a file, a directory like `src/pkg`, or a glob like
    `tests/*.py`) to (files, note). An unresolvable scope falls back to the
    whole index, with a note saying so."""
    files = index.files
    s = fileio.normalise_rel(_as_text(scope)).strip()
    if not s or s in (".", "./"):
        return files, ""
    one = index.resolve_file(s)
    if one:
        return [one], ""
    low = fileio.path_key(s).rstrip("/")
    if any(ch in low for ch in "*?["):
        matches = [f for f in files
                   if fnmatch.fnmatch(f.lower(), low)
                   or fnmatch.fnmatch(Path(f).name.lower(), low)]
    else:
        matches = [f for f in files
                   if fileio.path_key(f) == low
                   or fileio.path_key(f).startswith(low + "/")]
    if matches:
        return matches, ""
    return files, (f"[note: '{scope}' matched no indexed file or directory; "
                   f"searched all {len(files)} indexed files instead]")


def _hit_text(index, rel: str, i: int, line: str) -> str:
    """One formatted grep hit: `rel:lineno: [symbol] text`, line trimmed to 200
    chars. Indentation is preserved so the model does not treat a stripped
    line as quotable in a SEARCH block."""
    shown = line[:200].rstrip()
    cut = " ...[line truncated]" if len(line) > 200 else ""
    unit = _enclosing_chunk(index, rel, i)
    where = (f" [{unit.qualname}]" if unit is not None
             and unit.qualname != "module" else "")
    return f"{rel}:{i}:{where} {shown}{cut}"


# A grep with at most this many hits gets one line of context around each.
SPARSE_CONTEXT_MAX = 5
GREP_MAX_HITS = 40


def _context_line(index, rel: str, n: int) -> str | None:
    """Render line `n` of `rel` as a GNU-grep-style context line
    (`file-N- text`), or None when it does not exist or is blank (a blank
    neighbour carries no shape worth spending tokens on)."""
    try:
        lines = fileio.read_lines_cached(index.root / rel)
    except OSError:
        return None
    if n < 1 or n > len(lines):
        return None
    line = lines[n - 1]
    if not line.strip():
        return None
    shown = line[:200].rstrip()
    cut = " ...[line truncated]" if len(line) > 200 else ""
    return f"{rel}-{n}- {shown}{cut}"


def _with_context(index, entries) -> list[str]:
    """Flatten grep entries to lines, inserting one context line before and
    after each hit. Entries already shown (as another hit's context, or as a
    hit itself) are never repeated, so consecutive hits stay consecutive."""
    emitted = {(rel, n) for rel, n, _ in entries if n is not None}
    out: list[str] = []
    for rel, n, text in entries:
        if n is None:
            out.append(text)                    # a cap/stop note
            continue
        if n - 1 >= 1 and (rel, n - 1) not in emitted:
            cl = _context_line(index, rel, n - 1)
            if cl is not None:
                out.append(cl)
                emitted.add((rel, n - 1))
        out.append(text)
        emitted.add((rel, n))
        if (rel, n + 1) not in emitted:
            cl = _context_line(index, rel, n + 1)
            if cl is not None:
                out.append(cl)
                emitted.add((rel, n + 1))
    return out


_REGEX_META_RE = re.compile(r"[.^$*+?{}\[\]\\|()]")


def _literal_of(pattern: str, needle: str) -> str | None:
    """The plain text a grep pattern means when it has no regex syntax (or was
    escaped to literal text), else None. Literal patterns skip per-line regex
    matching."""
    if not _REGEX_META_RE.search(needle):
        return needle
    if needle == re.escape(pattern):
        return pattern
    return None


def _rg_candidates(index, cfg, files: list[str], needle: str) -> list[str] | None:
    """Narrow `files` to those ripgrep says contain a (case-insensitive)
    match, in `files` order; None when rg is unavailable or rejects the
    pattern (the Python scan then covers every file). rg only PRE-FILTERS: the
    hits themselves still come from `_scan_grep`, so the output format and
    symbol labels are identical with or without rg."""
    if cfg is None or not getattr(cfg, "use_ripgrep", True) or len(files) < 40:
        return None
    exe = shutil.which("rg")
    if not exe:
        return None
    keep: set[str] = set()
    batch: list[str] = []
    size = 0
    batches: list[list[str]] = []
    for f in files:
        if size + len(f) > 20000 and batch:
            batches.append(batch)
            batch, size = [], 0
        batch.append(f)
        size += len(f) + 1
    if batch:
        batches.append(batch)
    for b in batches:
        try:
            r = subprocess.run(
                [exe, "--files-with-matches", "--ignore-case", "--no-config",
                 "--no-messages", "--no-ignore", "--hidden", "-e", needle,
                 "--", *b],
                cwd=str(index.root), capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode == 2 and not r.stdout:
            return None                    # pattern rg cannot parse
        keep.update(ln.strip() for ln in r.stdout.decode(
            "utf-8", "replace").splitlines() if ln.strip())
    return [f for f in files if f in keep]


def _scan_grep(index, files: list[str], rx: re.Pattern, max_hits: int,
               rx_ci: re.Pattern | None = None,
               lit: str | None = None) -> tuple[list, list]:
    """Search `files` with `rx`, collecting case-insensitive hits for `rx_ci`
    in the same pass.

    Returns (entries, ci_entries): lists of (rel, lineno, text) tuples, with
    lineno None for cap/stop notes. ci_entries only matters when `entries`
    has no real hits."""
    entries: list[tuple] = []
    ci_entries: list[tuple] = []
    per_file_cap = max(5, max_hits // 4)
    if lit is not None:
        lit_low = lit.lower()
        cs_match = lambda line: lit in line           # noqa: E731
        ci_match = (lambda line: lit_low in line.lower()) \
            if rx_ci is not None else None            # noqa: E731
    else:
        cs_match = rx.search
        ci_match = rx_ci.search if rx_ci is not None else None
    ci_done = False                  # ci list hit its global cap
    for rel in files:
        path = index.root / rel
        if not path.is_file():
            continue
        try:
            lines = fileio.read_lines_cached(path)
        except OSError:
            continue                      # unreadable: not a fatal grep
        file_hits = 0
        ci_file_hits = 0
        ci_note_added = False
        for i, line in enumerate(lines, 1):
            if cs_match(line):
                if file_hits >= per_file_cap:
                    entries.append((rel, None,
                                    f"{rel}: [more matches in this file; "
                                    f"grep it directly with `file` set]"))
                    break    # real hits exist, so the ci list is discarded
                entries.append((rel, i, _hit_text(index, rel, i, line)))
                file_hits += 1
                if len(entries) >= max_hits:
                    entries.append((rel, None,
                                    f"[stopped at {max_hits} hits; narrow "
                                    f"the pattern]"))
                    return entries, ci_entries
            elif ci_match is not None and not ci_done and ci_match(line):
                if ci_file_hits >= per_file_cap:
                    if not ci_note_added:
                        ci_entries.append((rel, None,
                                           f"{rel}: [more matches in this "
                                           f"file; grep it directly with "
                                           f"`file` set]"))
                        ci_note_added = True
                    continue
                ci_entries.append((rel, i, _hit_text(index, rel, i, line)))
                ci_file_hits += 1
                if len(ci_entries) >= max_hits:
                    ci_entries.append((rel, None,
                                       f"[stopped at {max_hits} hits; narrow "
                                       f"the pattern]"))
                    ci_done = True
    return entries, ci_entries


def _symbol_suggestions(index, pattern: str) -> str:
    """'Did you mean this symbol?' text for a grep that found nothing:
    substring matches first, then difflib close matches; '' when none."""
    p = (pattern or "").strip()
    if len(p) < 3:
        return ""
    try:
        names = sorted({c.qualname for c in index.chunks
                        if c.qualname not in ("module", "__trailing__")})
    except Exception:
        return ""
    if not names:
        return ""
    low = p.lower()
    subs = [n for n in names if low in n.lower()][:5]
    close = difflib.get_close_matches(p, names, n=5, cutoff=0.6)
    picks = list(dict.fromkeys(subs + close))[:5]
    if not picks:
        return ""
    return ("[no text matches, but the index has similar symbol names: "
            + ", ".join(picks)
            + ". `read` one with `symbol` set, or see its uses with "
              "`callers`.]")


def _bm25_suggestions(index, pattern: str) -> str:
    """'Closest definitions by name/summary/body-sidecar' for a grep that
    found nothing: BM25 over the persisted index fields (zero model calls),
    before any embeddings round-trip."""
    p = (pattern or "").strip()
    if len(p) < 3 or len(p) > 120:
        return ""
    try:
        hits = index.bm25.query(p, limit=4, kinds=("function", "method",
                                                   "class", "classheader"))
    except Exception:
        return ""
    if not hits:
        return ""
    rows = "; ".join(f"{c.file}:{c.start}-{c.scope_end or c.end} {c.qualname}"
                     for _s, c in hits)
    return ("[no text matches, but these definitions match the words by "
            f"name/summary/indexed body text: {rows}. `read` one before "
            "relying on it.]")


_HYBRID_K = 50   # bounded candidate set for hybrid search (see semantic.CANDIDATE_LIMIT)


def _hybrid_candidates(index, pattern: str, limit: int = _HYBRID_K) -> list:
    """Bounded candidate short-list for candidate-first hybrid search, built
    from the FREE matchers only, in rank order: BM25 (names, signatures,
    summaries, and the persisted lexical sidecar), then similar symbol names,
    then chunks whose call graph touches a query word. Deterministic index
    order fills any remaining slots: a zero-lexical-signal query (pure
    natural language) still gets candidates embedded, but at most K of them
    instead of one pass over the whole project."""
    raw = (pattern or "").strip()
    if not raw:
        return []
    out: dict[str, object] = {}
    try:
        for _s, c in index.bm25.query(raw, limit=limit):
            out.setdefault(c.key, c)
    except Exception:
        pass
    names = sorted({c.qualname for c in index.chunks
                    if c.qualname not in ("module", "__trailing__")})
    close = set(difflib.get_close_matches(raw, names, n=10, cutoff=0.6))
    low = raw.lower()
    if len(raw) >= 3:
        close.update(n for n in names if low in n.lower())
    if close:
        for c in index.chunks:
            if c.qualname in close:
                out.setdefault(c.key, c)
            if len(out) >= limit:
                return list(out.values())
    # Graph signal: units that CALL a symbol named by a query word.
    for word in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", raw)[:6]:
        try:
            for c in index.callers_of(word):
                out.setdefault(c.key, c)
        except Exception:
            pass
    if len(out) < limit:
        for c in index.chunks:
            if len(out) >= limit:
                break
            if c.kind in ("module", "reference") or not getattr(c, "sha", ""):
                continue
            out.setdefault(c.key, c)
    return list(out.values())


def _fresh_index(index, cfg, rel: str):
    """Re-chunk a file that exists on disk but is not in the index yet; None
    if nothing could be indexed."""
    rel = _root_rel(index, rel)
    if not rel:
        return None
    try:
        from .. import index as index_mod
        return index_mod.reindex_file(index, rel, cfg, save=False)
    except Exception:
        return None


def adopt_if_on_disk(index, cfg, file: str) -> str | None:
    """If `file` exists on disk inside the project but is missing from the
    index, fold it in and return its indexed path; otherwise None. Sensitive
    files (secrets, keys) are never adopted -- they must not land in
    `.pedacito/index.db`."""
    cand = _root_rel(index, file)
    if not cand:
        return None
    if security.is_sensitive_path(Path(index.root) / cand):
        return None
    if not (Path(index.root) / cand).is_file():
        return None
    fresh = _fresh_index(index, cfg, cand)
    if fresh is None:
        return None
    index.__dict__.update(fresh.__dict__)
    return index.resolve_file(file) or cand


def _definition_list(symbol: str, matches: list) -> str:
    """Definition locations for a symbol defined more than once."""
    out = [f"'{symbol}' has {len(matches)} definitions; choose one with "
           f"`read` file+start+end:"]
    for c in matches[:20]:
        out.append(f"  {c.file}:{c.start}-{c.end}  {c.signature or c.qualname}")
    if len(matches) > 20:
        out.append(f"  (+{len(matches) - 20} more)")
    return "\n".join(out)


def _continuation_end(index, rel: str, chunk) -> int:
    """Fold a split unit's adjacent fragments into one span (parent/child
    auto-merge): when `chunk` is `big` or `big#2`, follow the persisted
    continuation lineage (`part_of`/`part`, or the `name#N` qualname scheme
    on older indexes) and return the end line of the last contiguous part.
    Overlapping fragments collapse via max(); a gap stops the walk so a
    same-named neighbor can never extend a read into unrelated code."""
    try:
        units = index.in_file(rel)
    except Exception:
        return chunk.end
    byq = {c.qualname: c for c in units}
    base = getattr(chunk, "part_of", "") or chunk.qualname
    end = chunk.end
    part = max(1, getattr(chunk, "part", 1)) + 1
    while True:
        nxt = byq.get(f"{base}#{part}")
        if nxt is None or nxt.start > end + 1:
            break
        end = max(end, nxt.end)
        part += 1
    return end


# Caps for the skeleton view: it must stay dramatically smaller than the
# source it replaces (the whole point is that a small model can inspect a
# 500-line class in ~40 lines).
_SKELETON_MAX_ROWS = 160
_SKELETON_MAX_CHARS = 6000


def _skeleton_view(index, rel: str, head, total_lines: int) -> str:
    """Deterministic AST skeleton for a class/module that overflows the read
    budget: signatures + first docstring lines + [lines X-Y] pointers, every
    body folded. Built from indexed chunk facts (or, for a module head, the
    file's top-level units), so it costs zero model calls and the breadcrumb
    -- file, unit kind, signature, full span -- is printed exactly once
    instead of duplicating parent source above each child. Returns '' when
    there is nothing to skeletonise (fewer than two named children); the
    caller then falls back to the ordinary truncated read."""
    if head is not None and head.kind in ("class", "classheader"):
        lo, hi = head.start, (head.scope_end or head.end)

        def show(c):
            return (getattr(c, "parent", "") == head.qualname
                    or c.kind in ("method", "class", "classheader")) \
                and not getattr(c, "part_of", "")
    else:
        # Module scope: the whole file with its top-level definitions only
        # (methods nest under their class row, whose pointer covers the
        # full class span; continuation parts fold into the base row).
        lo, hi = 1, total_lines

        def show(c):
            return (c.kind in ("function", "class", "classheader", "module")
                    and not getattr(c, "part_of", "")
                    and getattr(c, "parent", "") == "")
    hi = max(hi, lo)
    rows: list[str] = []
    dropped = 0
    first_child = ""
    for c in index.in_file(rel):
        if c is head or c.kind == "reference":
            continue
        if not (lo <= c.start <= hi) or not show(c):
            continue
        if len(rows) >= _SKELETON_MAX_ROWS:
            dropped += 1
            continue
        if not first_child:
            first_child = c.qualname
        end = _continuation_end(index, rel, c)
        if getattr(c, "scope_end", 0) > end:
            end = c.scope_end          # a classheader stands for its class
        if hi:
            end = min(end, hi)
        sig = (c.signature or c.qualname)[:100]
        doc = f"  # {c.docline[:80]}" if c.docline else ""
        indent = "  " if getattr(c, "parent", "") else ""
        rows.append(f"{indent}{sig}  [lines {c.start}-{end}]{doc}")
    if len(rows) < 2:
        return ""
    title = (f"{rel} [module]" if head is None or head.kind == "module"
             else f"{rel} [{head.kind}] {head.signature or head.qualname}")
    head_doc = f"  {head.docline[:120]}" if head is not None and head.docline \
        else ""
    out = [f"{title}  [lines {lo}-{hi}] -- SKELETON view ({hi - lo + 1} "
           f"lines, bodies folded):"]
    if head_doc:
        out.append(head_doc)
    out.extend(rows[:_SKELETON_MAX_ROWS])
    if dropped:
        out.append(f"  (+{dropped} more units; `outline` {rel} shows them all)")
    out.append("[Signatures, docstrings and line pointers only (from the AST "
               "index -- deterministic, no model). `read` a [lines X-Y] range, "
               f"or `read` symbol='{first_child}' for the exact source of a "
               "unit before editing it.]")
    text = "\n".join(out)
    if len(text) > _SKELETON_MAX_CHARS:
        text = text[:_SKELETON_MAX_CHARS] + "\n[... skeleton truncated; " \
            "outline the file, or read a smaller range]"
    return text


def _sensitive_read_gate(cfg, rel: str) -> str:
    """'' when reading `rel` may proceed, else the text to hand the model.

    Secret/credential files are never read into a prompt unasked: with the
    live permission broker up (GUI), the human is asked and can approve this
    read; otherwise the read is refused with an explanation."""
    if security.permission_broker_active():
        allowed, msg = security.request_permission(
            category=security.CAT_SENSITIVE_FILE,
            action_summary=f"Read sensitive file `{rel}`",
            detail=rel, risk_level="high", key=rel)
        return "" if allowed else msg
    return (f"ERROR: `{rel}` is a sensitive file (secret/credential material "
            "is never indexed or read into a prompt). In the GUI a run can "
            "ask the user for a one-time approval; from the CLI, run the "
            "read yourself and paste what matters as an attachment.")


# --- read-only external path access (CAT_EXTERNAL_READ) ----------------------

def _is_external_read_candidate(target: str) -> bool:
    """True when `target` is an explicit external path -- an absolute path or
    one carrying a `..` component -- which is the only spelling that routes to
    the external-read authorization path (a project-relative path that stays
    inside the root keeps the normal index flow)."""
    raw = str(target or "").strip().strip("`\"'")
    if not raw:
        return False
    try:
        cand = Path(raw)
    except (TypeError, ValueError):
        return False
    return cand.is_absolute() or any(
        part == ".." for part in raw.replace("\\", "/").split("/"))


def _collect_approved_external_roots(index, cfg) -> tuple[Path, ...]:
    """Approved external read roots: `cfg.allowed_read_roots` plus the
    persisted Always-Allow roots for this project root. Empty entries and
    overly broad roots (which should never pre-approve a whole-machine read)
    are dropped; a non-absolute entry is anchored to the project root later by
    `resolve_external_read_path`."""
    roots: list[Path] = []
    base = Path(index.root).resolve()
    for entry in (getattr(cfg, "allowed_read_roots", ()) or ()):
        text = str(entry or "").strip()
        if not text:
            continue
        try:
            p = Path(text).expanduser()
        except (TypeError, ValueError):
            continue
        probe = p if p.is_absolute() else base / p
        try:
            if security.is_overly_broad_root(probe):
                continue
        except (OSError, ValueError):
            pass
        roots.append(p)
    roots.extend(security.load_trusted_external_roots(index.root))
    return tuple(roots)


def _authorize_external_read(index, cfg, target: str) -> tuple[Path | None, str]:
    """Authorize a read-only external `target`. Returns `(resolved, "")` when
    the read may proceed, else `(None, message)`.

    Approval order: (1) already under an `allowed_read_roots` / persisted
    Always-Allow root (realpath containment enforced, so a symlink that
    escapes an approved root is never treated as inside it); (2) the live
    Permission Broker (GUI/TUI/RPC); (3) otherwise a hard refusal. The
    directory-scoped grant key lets one "Allow for This Run" on a folder cover
    every file under it. The resolved path is never added to the index."""
    approved = _collect_approved_external_roots(index, cfg)
    try:
        resolved, matched = security.resolve_external_read_path(
            index.root, target, approved_roots=approved)
    except security.SecurityError as exc:
        return None, f"ERROR: {exc}"
    try:
        from .. import isolation as _isolation
        refusal = _isolation.protected_read_refusal(resolved)
        if refusal:
            return None, refusal
    except Exception:
        pass
    if matched is not None:
        return resolved, ""
    if security.permission_broker_active():
        grant_dir = resolved if resolved.is_dir() else resolved.parent
        if security.is_overly_broad_root(grant_dir):
            # A file directly under `/` or a drive root: grant just that file
            # (an exact key), never a prefix that covers the whole filesystem.
            grant_dir = resolved
        allowed, msg = security.request_permission(
            category=security.CAT_EXTERNAL_READ,
            action_summary=f"Read external path `{target}`",
            detail=str(resolved),
            risk_level="medium",
            reason="reading outside the project root requires approval",
            key=str(grant_dir),
            project_root=str(index.root),
            target_path=str(resolved))
        return (resolved, "") if allowed else (None, msg)
    return None, security.EXTERNAL_READ_DENIED_MESSAGE


def _external_link_escapes(path: Path, root: Path) -> bool:
    """True when `path` is a symlink/junction whose target escapes `root`."""
    if not (path.is_symlink() or security.is_junction_or_reparse(path)):
        return False
    try:
        return not path.resolve().is_relative_to(root)
    except OSError:
        return True


def _external_list_dir(resolved: Path) -> str:
    """A read-only listing of one external directory, skipping links that
    escape it."""
    try:
        entries = sorted(os.scandir(resolved), key=lambda e: e.name.lower())
    except OSError as e:
        return f"ERROR: could not list directory {resolved}: {e}"
    root = resolved.resolve()
    out = [f"Directory listing of {resolved}:"]
    for e in entries:
        path = Path(e.path)
        if _external_link_escapes(path, root):
            continue
        # Never advertise `.env` or other credential filenames in an approved
        # external directory listing, matching `_external_walk_files`.
        if security.is_sensitive_path(path) \
                or security.is_sensitive_path(path.resolve()):
            continue
        if e.is_symlink():
            out.append(f"  link  {e.name}")
        elif e.is_dir():
            out.append(f"  dir   {e.name}")
        elif e.is_file():
            out.append(f"  file  {e.name}")
        else:
            out.append(f"  ?     {e.name}")
    if len(out) == 1:
        out.append("  (empty directory)")
    return "\n".join(out)


def _external_walk_files(resolved: Path, max_files: int = 200) -> list[Path]:
    """Every regular file under `resolved`, in a stable order, skipping
    symlinks/junctions (never followed, so a Windows junction cannot cycle)
    and sensitive files/directories, and verifying every file still resolves
    inside the root."""
    root = resolved.resolve()
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
        kept: list[str] = []
        for d in dirnames:
            d_path = Path(dirpath) / d
            # Never follow a symlink or Windows junction, and never descend
            # into a sensitive directory (`.ssh`, `.env` trees, ...).
            if d_path.is_symlink() or security.is_junction_or_reparse(d_path):
                continue
            if security.is_sensitive_path(d_path):
                continue
            kept.append(d)
        dirnames[:] = kept
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if p.is_symlink() or security.is_junction_or_reparse(p):
                continue
            if security.is_sensitive_path(p) \
                    or security.is_sensitive_path(p.resolve()):
                continue
            try:
                if not p.resolve().is_relative_to(root):
                    continue
            except OSError:
                continue
            if p.is_file():
                files.append(p)
                if len(files) >= max_files:
                    return files
    return files


def _external_grep(resolved: Path, pattern: str) -> str:
    """Grep every file under an approved external directory, read-only."""
    try:
        rx = re.compile(pattern)
    except re.error:
        rx = re.compile(re.escape(pattern))
    root = resolved.resolve()
    hits: list[str] = []
    for path in _external_walk_files(resolved):
        # Defensive re-check: the walk already prunes these, but a sensitive
        # or escaping path must never reach a grep observation.
        if security.is_sensitive_path(path) \
                or security.is_sensitive_path(path.resolve()):
            continue
        try:
            if not path.resolve().is_relative_to(root):
                continue
        except OSError:
            continue
        try:
            lines = fileio.read_lines(path)
        except OSError:
            continue
        rel = path.relative_to(root).as_posix()
        for i, line in enumerate(lines, 1):
            if rx.search(line):
                shown = security.scrub(line.strip()[:200])
                hits.append(f"{rel}:{i}: {shown}")
                if len(hits) >= GREP_MAX_HITS:
                    return _grep_result("", hits)
    if not hits:
        return f"No matches for /{pattern}/ under {resolved}."
    return _grep_result("", hits)


def _external_read(index, cfg, target: str, start: int, end: int,
                   max_lines: int) -> str:
    """Serve a read-only external file slice or directory listing, straight
    from disk and never added to the index. Sensitive files stay gated even
    inside an approved external root."""
    resolved, err = _authorize_external_read(index, cfg, target)
    if err:
        return err
    if security.is_sensitive_path(target) or security.is_sensitive_path(resolved):
        blocked = _sensitive_read_gate(cfg, str(resolved))
        if blocked:
            return blocked
    if resolved.is_dir():
        return _external_list_dir(resolved)
    if not resolved.is_file():
        return f"ERROR: {target} is not a readable file or directory."
    try:
        lines = fileio.read_lines(resolved)
    except OSError as e:
        return f"ERROR: could not read {target}: {e}"
    if lines and lines[-1] == "" and len(lines) > 1:
        lines = lines[:-1]
    elif lines == [""]:
        lines = []
    if not lines:
        return f"{target} is empty (0 lines)."
    start = max(1, start)
    end = end or len(lines)
    end = min(end, len(lines))
    if start > len(lines):
        return f"ERROR: {target} has only {len(lines)} lines."
    if end < start:
        return (f"ERROR: invalid line range L{start}-{end} "
                "(start must be <= end).")
    if end - start + 1 > max_lines:
        end = start + max_lines - 1
        note = f"\n[truncated to {max_lines} lines; read again from {end + 1} if needed]"
    else:
        note = ""
    body = _numbered(lines[start - 1:end], start)
    # Union secret scan: secrets in external content are redacted before they
    # reach a prompt, log or event payload.
    body = security.scrub(body)
    return f"{target} lines {start}-{end}:{note}\n{body}"


def _external_grep_read(index, cfg, pattern: str, scope: str) -> str:
    """Grep one external directory (or file) read-only, gated like a read."""
    resolved, err = _authorize_external_read(index, cfg, scope)
    if err:
        return err
    if security.is_sensitive_path(scope) or security.is_sensitive_path(resolved):
        blocked = _sensitive_read_gate(cfg, str(resolved))
        if blocked:
            return blocked
    if resolved.is_file():
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))
        try:
            lines = fileio.read_lines(resolved)
        except OSError as e:
            return f"ERROR: could not read {scope}: {e}"
        hits = [f"{scope}:{i}: {security.scrub(line.strip()[:200])}"
                for i, line in enumerate(lines, 1) if rx.search(line)]
        if not hits:
            return f"No matches for /{pattern}/ in {scope}."
        return _grep_result("", hits[:GREP_MAX_HITS])
    if not resolved.is_dir():
        return f"ERROR: {scope} is not a readable file or directory."
    return _external_grep(resolved, pattern)


def _external_find_read(index, cfg, target: str) -> str:
    """List files under an external directory (or report a single external
    file) read-only, gated like a read. External files are never indexed."""
    resolved, err = _authorize_external_read(index, cfg, target)
    if err:
        return err
    if security.is_sensitive_path(target) or security.is_sensitive_path(resolved):
        blocked = _sensitive_read_gate(cfg, str(resolved))
        if blocked:
            return blocked
    if resolved.is_file():
        try:
            lines = fileio.read_lines(resolved)
        except OSError as e:
            return f"ERROR: could not read {target}: {e}"
        return f"external file: {resolved} ({len(lines)} lines)"
    if not resolved.is_dir():
        return f"ERROR: {target} is not a readable file or directory."
    root = resolved.resolve()
    files = _external_walk_files(resolved)
    out = [f"{len(files)} file(s) under {resolved}:"]
    for p in files:
        out.append(f"  {p.relative_to(root).as_posix()}")
    return "\n".join(out)


def tool_read(index, cfg, file: str, start: int, end: int,
              symbol: str = "") -> str:
    """Return exact, line-numbered source for `file` between `start` and `end`
    (1-based, inclusive): the only tool output safe to quote in an edit.

    When `file` is empty and `symbol` is given, read that symbol's definition
    (an ambiguous name returns the definition list). A symbol whose
    definition was split into `name#2` continuation parts auto-merges them
    into one span (persisted parent/child lineage, so no extra read step is
    needed). When a class/module read exceeds the read budget, a
    deterministic AST skeleton view (signatures + docstrings + line
    pointers, bodies folded) is returned instead of the first page of a
    giant class -- `read_skeleton = false` restores plain truncation."""
    file = _as_text(file)
    symbol = _as_text(symbol).strip()
    if file.strip():
        try:
            from .. import isolation as _isolation
            raw_target = Path(file.strip().strip("`\"'"))
            if not raw_target.is_absolute():
                raw_target = Path(index.root) / raw_target
            refusal = _isolation.protected_read_refusal(raw_target)
            if refusal:
                return refusal
        except Exception:
            pass
    raw_start = _as_int(start, 1)
    raw_end = _as_int(end, 0)
    # BUG-012a: `read src/main.js` with start=226, end=223 used to be clamped
    # into an empty/reversed slice (or reported only as "has only N lines"),
    # so a small model re-picked it until the loop lease died. Reject it up
    # front with the corrected range, before any path resolution or line-cap
    # clamping can hide the inversion.
    if raw_start > 0 and raw_end > 0 and raw_start > raw_end:
        target = file.strip() or symbol or "(no file)"
        return (f"ERROR: inverted line range start={raw_start} > "
                f"end={raw_end} for {target}. This is an invalid line "
                f"range: start must be <= end (e.g. start={raw_end}, "
                f"end={raw_start}).")
    start, end = raw_start, raw_end
    max_lines = max(1, _as_int(getattr(cfg, "max_read_lines", 200), 200))
    if not file.strip() and not symbol:
        return ("ERROR: read needs a `file` (optionally with start/end), or a "
                "`symbol` with `file` empty. Use `grep` or `outline` to locate "
                "code first.")
    # A `.pedacito/scratch/*.log` file (the harness's spilled tool output) is
    # read-only and never indexed: read it straight from disk.
    if file.strip() and is_scratch_log(file):
        return read_scratch_log(index.root, file, start, end, max_lines)
    # An explicit external absolute/`..` path is served read-only (and gated)
    # from disk when it escapes the project root -- never indexed.
    if file.strip() and _is_external_read_candidate(file):
        try:
            security.resolve_safe_path(index.root, file)
        except security.SecurityError:
            return _external_read(index, cfg, file, start, end, max_lines)
    rel = None
    sensitive_approved = False
    if file.strip():
        cand = _root_rel(index, file)
        if cand and security.is_sensitive_path(Path(index.root) / cand):
            blocked = _sensitive_read_gate(cfg, cand)
            if blocked:
                return blocked
            # User-approved: read straight from disk (a sensitive file is
            # never in the index, so skip index/symbol resolution for it).
            rel = cand
            file = ""
            sensitive_approved = True
        else:
            rel = index.resolve_file(file)
        if file.strip() and rel is None:
            rel = adopt_if_on_disk(index, cfg, file)
        if rel is None and not symbol:
            # A symbol name in `file` is treated as a symbol read.
            if _symbol_matches(index, file):
                symbol = file.strip()
            else:
                return _file_hint(index, file)

    symbol_note = ""
    if symbol:
        matches = _symbol_matches(index, symbol, rel)
        if not matches:
            hint = _symbol_hint(index, symbol)
            if rel is None:
                return hint
            detail = hint.split(" was found.", 1)[-1].strip()
            return f"ERROR: no definition of '{symbol}' in {rel}. {detail}"
        if rel is None:
            if len(matches) > 1:
                return _definition_list(symbol, matches)
            rel = matches[0].file
        # Symbol-only reads ignore any default start/end; with a file too,
        # only a placeholder range is overridden.
        if not file.strip() or (start <= 1 and end <= 1):
            c = matches[0]
            start = c.start
            end = _continuation_end(index, rel, c)   # auto-merge #N parts
            merged = "" if end == c.end else \
                " (split definition: continuation parts merged)"
            symbol_note = (f"\n[symbol '{symbol}' resolved to {c.qualname} "
                           f"at {rel}:{start}-{end}{merged}]")
            if getattr(cfg, "read_skeleton", True) \
                    and c.kind in ("class", "classheader"):
                full = max(end, getattr(c, "scope_end", 0) or end)
                if full - c.start + 1 > max_lines:
                    skel = _skeleton_view(index, rel, c, full)
                    if skel:
                        return skel

    if rel is None:
        return _file_hint(index, file)
    # Re-validate the FINAL resolved path before reading from disk: a file
    # reached through the index or a symbol could have become a symlink to
    # outside the project (or to a sensitive path) since the index was built.
    try:
        path = security.resolve_safe_path(index.root, rel)
    except security.SecurityError:
        return f"ERROR: refusing to read outside the project root: {rel}"
    if security.is_sensitive_path(path) and not sensitive_approved:
        blocked = _sensitive_read_gate(cfg, rel)
        if blocked:
            return blocked
    if not path.is_file():
        return f"ERROR: {rel} is missing on disk (or is not a file)."
    try:
        lines = fileio.read_lines(path)
    except OSError as e:
        return f"ERROR: could not read {rel}: {e}"
    # Drop the phantom empty line a trailing newline leaves after split.
    if lines and lines[-1] == "" and len(lines) > 1:
        lines = lines[:-1]
    elif lines == [""]:
        lines = []                      # an empty file has no line 1
    if not lines:
        return f"{rel} is empty (0 lines)."

    start = max(1, start)
    end = end or len(lines)
    end = min(end, len(lines))
    if start > len(lines):
        return f"ERROR: {rel} has only {len(lines)} lines."
    if end < start:
        return (f"ERROR: invalid line range L{start}-{end} "
                "(start must be <= end).")
    # Whole-file read of a module that overflows the budget: return the
    # deterministic skeleton instead of the first 200 lines of a giant file.
    if (not symbol and getattr(cfg, "read_skeleton", True)
            and start == 1 and end >= len(lines) and len(lines) > max_lines):
        mod = next((c for c in index.in_file(rel)
                    if c.kind == "module" and c.qualname == "module"), None)
        skel = _skeleton_view(index, rel, mod, len(lines))
        if skel:
            return skel
    if end - start + 1 > max_lines:
        end = start + max_lines - 1
        note = f"\n[truncated to {max_lines} lines; read again from {end + 1} if needed]"
    else:
        note = ""
    # Mid-file reads: surface the enclosing signature and module imports. A
    # symbol read already names its definition, but a METHOD still gets its
    # owner's header: `read symbol=Class.method` must not lose the class.
    context = ""
    if start > 1 and getattr(cfg, "read_context_hint", True):
        chunks = index.in_file(rel)
        for c in chunks:
            if c.start <= start <= c.end:
                bits = []
                if not symbol_note and c.kind in (
                        "function", "method", "class", "classheader") \
                        and c.signature:
                    bits.append(c.signature)
                # A method's signature alone lacks its class context; show
                # the owner's header too (qualnames are "Class.method", so
                # the owner is the dotted prefix).
                if c.kind == "method" and "." in c.qualname:
                    # The owner is the persisted `parent` when present (and
                    # the dotted prefix on older indexes); methods of a
                    # split unit (`Class.m#2`) inherit it from part one.
                    owner = getattr(c, "parent", "") \
                        or c.qualname.rsplit(".", 1)[0]
                    for k in chunks:
                        if k.qualname == owner \
                                and k.kind in ("class", "classheader") \
                                and k.signature:
                            bits.append("in " + k.signature)
                            break
                if getattr(c, "part_of", ""):
                    bits.append(f"continues {c.part_of} "
                                f"(part {c.part} of a split definition)")
                if not symbol_note:
                    imports = sorted({i.split(".")[0].lstrip(".")
                                      for i in c.imports})
                    if imports:
                        bits.append("module imports: " + ", ".join(imports[:10]))
                if bits:
                    context = "\n[context: " + "; ".join(bits) + "]"
                break
    body = _numbered(lines[start - 1 : end], start)
    full = f"{rel} lines {start}-{end}:{context}\n{body}{note}{symbol_note}"
    # WP-9306 §3 read dedup: shared bounded cache with `_ToolRunner._t_read`,
    # keyed by authorized workspace identity/revision/normalized path/content
    # hash/range. A repeat of unchanged content while the earlier read is
    # still registered in context returns a compact reference; after
    # compaction/invalidation the actual text is served again from source.
    economy_key = ()
    state = economy_state(cfg)
    if state is not None:
        import hashlib as _hashlib
        cache = economy_read_cache(cfg)
        digest = _hashlib.sha1("\n".join(lines).encode(
            "utf-8", "replace")).hexdigest()[:16]
        economy_key = read_dedup_key(index.root,
                                     getattr(index, "generation", 0), rel,
                                     digest, start, end)
        prev = cache.get(economy_key) if cache is not None else None
        if prev is not None and read_in_context(state.state_id, economy_key):
            state.record_dedup_read(len(prev.encode("utf-8", "replace")))
            return (f"{rel} lines {start}-{end}: [economy read-dedup: "
                    f"identical unchanged content is already in this context "
                    f"({len(prev)} bytes not re-sent; content {digest[:8]}). "
                    f"If the earlier read was compacted away the actual text "
                    f"is restored on the next read.]")
        if cache is not None:
            cache.put(economy_key, full)
            register_read_in_context(state.state_id, economy_key)
    return full


_REF_IMPORT_RES = (
    re.compile(r"^\s*(?:from|import)\b"),                       # Python
    re.compile(r"^\s*(?:import|export)\b.*\bfrom\b"),           # JS/TS
    re.compile(r"\brequire\s*\("),                              # CommonJS
    re.compile(r"<(?:script|link|img|a|iframe)\b[^>]*\b"
               r"(?:src|href)\s*=", re.IGNORECASE),             # HTML
)


def _file_reference_target(index, pattern: str, scope: str) -> str | None:
    """If `pattern` names an indexed file and no scope was given, return its
    indexed path: `grep X.py` is how models ask for references to X.py."""
    if scope.strip():
        return None
    raw = (pattern or "").strip()
    if not raw or not re.fullmatch(r"[A-Za-z0-9_./\\-]+", raw):
        return None
    name = fileio.normalise_rel(raw).strip()
    name = name.removeprefix("./")
    if not name or ".." in Path(name).parts:
        return None
    rel = index.resolve_file(name)
    if rel:
        return rel
    # Accept a unique path suffix too (models drop or add a directory).
    matches = [f for f in index.files
               if f.lower() == name.lower()
               or f.lower().endswith("/" + name.lower())]
    return matches[0] if len(matches) == 1 else None


def _file_references(index, rel: str) -> str:
    """Report textual references to one file (imports and mentions): evidence,
    not proof of liveness, since dynamic imports never name the file."""
    base = Path(rel).name.lower()
    full = rel.lower()
    stem = Path(rel).stem.lower()
    stem_rx = re.compile(r"\b" + re.escape(stem) + r"\b") if stem else None
    hits: list[tuple[str, int, str, str]] = []
    code_files: set[str] = set()
    for frel in index.files:
        if frel == rel:
            continue
        try:
            lines = fileio.read_lines_cached(index.root / frel)
        except OSError:
            continue
        is_doc = Path(frel).suffix.lower() in {".md", ".rst", ".txt"}
        for lineno, line in enumerate(lines, 1):
            low = line.lower()
            matched = base in low or full in low
            import_like = None
            if not matched:
                import_like = any(rx.search(line) for rx in _REF_IMPORT_RES)
                if not (import_like and stem_rx and stem_rx.search(low)):
                    continue
            if import_like is None:
                import_like = any(rx.search(line) for rx in _REF_IMPORT_RES)
            kind = "doc" if is_doc else ("import" if import_like else "text")
            hits.append((frel, lineno, kind, line.strip()[:200]))
            if not is_doc:
                code_files.add(frel)
            if len(hits) >= 80:
                break
        if len(hits) >= 80:
            break

    code_count = sum(1 for _f, _n, kind, _t in hits if kind != "doc")
    doc_count = len(hits) - code_count
    header = f"References to {rel} (textual evidence, not proof):"
    if not hits:
        return (f"No references to {rel} found in {len(index.files)} indexed "
                "file(s).\n[It is a dead-code candidate -- check dynamic "
                "imports and string-built paths before removing it.]")
    if not code_count:
        return (f"No CODE references to {rel} found in {len(index.files)} "
                f"indexed file(s); only {doc_count} documentation "
                "mention(s):\n"
                + "\n".join(f"  {frel}:{lineno}  {text}"
                            for frel, lineno, _k, text in hits)
                + "\n[It is a dead-code candidate -- check dynamic imports "
                  "and string-built paths before removing it.]")
    out = [header]
    for frel, lineno, kind, text in hits:
        out.append(f"  {frel}:{lineno}  {kind:<6} {text}")
    if len(hits) >= 80:
        out.append("  (+more; narrow the search with a scope)")
    out.append(f"Found {code_count} code reference(s) in {len(code_files)} "
               f"file(s)" + (f" (+{doc_count} documentation mention(s))"
                             if doc_count else "") + ".")
    out.append(f"[To search INSIDE {rel}, call grep with pattern=<text> and "
               f"file=\"{rel}\".]")
    return "\n".join(out)


def tool_grep(index, pattern: str, scope: str = "", cfg=None,
              client=None) -> str:
    """Regex search across every indexed file, or a narrower `scope` (a file,
    directory or glob; an unindexed file on disk is adopted first).

    Returns `file:line: [symbol] text` hits (lines trimmed to 200 chars) under
    a warning not to quote them in edits. An invalid regex is searched as
    literal text; a case-sensitive miss falls back to case-insensitive hits;
    a sparse result gets one context line per hit; a total miss suggests
    similar symbols and BM25 candidates (names, summaries and the persisted
    lexical sidecar) for free, then -- if `semantic_search` is on -- runs
    candidate-first hybrid retrieval (embed the query plus at most K lexical
    candidates, merge by reciprocal-rank fusion). A `pattern` that
    is itself an indexed file path (no scope) returns that file's references.
    """
    pattern = _as_text(pattern)
    scope = _as_text(scope)
    max_hits = GREP_MAX_HITS
    if not pattern.strip():
        return ("ERROR: grep needs a `pattern` (a regex or plain text). To look "
                "inside one file, use `outline`, or `read` it.")
    if is_scratch_log(scope) \
            or scope.strip().rstrip("/").lower().startswith(".pedacito/scratch"):
        # The harness's spilled tool output is read-only and never indexed.
        return grep_scratch(index.root, pattern)
    if scope.strip():
        try:
            from .. import isolation as _isolation
            raw_scope = Path(scope.strip().strip("`\"'"))
            if not raw_scope.is_absolute():
                raw_scope = Path(index.root) / raw_scope
            refusal = _isolation.protected_read_refusal(raw_scope)
            if refusal:
                return refusal
        except Exception:
            pass
    # An explicit external absolute/`..` scope is served read-only (and gated)
    # from disk -- never adopted into the index.
    if scope and _is_external_read_candidate(scope):
        try:
            security.resolve_safe_path(index.root, scope)
        except security.SecurityError:
            return _external_grep_read(index, cfg, pattern, scope)
    ref_target = _file_reference_target(index, pattern, scope)
    if ref_target:
        return _file_references(index, ref_target)
    notes: list[str] = []
    needle = pattern
    try:
        re.compile(pattern)
    except re.error:
        # A small model's "regex" is usually a literal snippet with a stray
        # paren or dot. Searching it literally is what it meant.
        needle = re.escape(pattern)
        notes.append("[note: pattern was not valid regex; searched it as "
                     "literal text]")

    if scope and cfg is not None and index.resolve_file(scope) is None:
        adopt_if_on_disk(index, cfg, scope)
    if scope:
        # Normalise an absolute/`./`/`..` scope to the index's spelling.
        safe_scope = _root_rel(index, scope)
        if safe_scope is not None:
            scope = safe_scope

    files, scope_note = _grep_scope(index, scope)
    if scope_note:
        notes.append(scope_note)
    if not files:
        return f"No indexed files to search for /{pattern}/."

    rx = re.compile(needle)
    rx_ci = None
    if not rx.flags & re.IGNORECASE:
        try:
            rx_ci = re.compile(needle, re.IGNORECASE)
        except re.error:
            rx_ci = None
    lit = _literal_of(pattern, needle)
    scan_files = files
    narrowed = _rg_candidates(index, cfg, files, needle)
    if narrowed is not None:
        scan_files = narrowed
    entries, ci_entries = _pkg_call("_scan_grep", index, scan_files, rx, max_hits, rx_ci, lit)
    if not any(n is not None for _, n, _ in entries) \
            and any(n is not None for _, n, _ in ci_entries):
        entries = ci_entries
        notes.append("[note: no case-sensitive matches; retried "
                     "case-insensitively]")

    real = [e for e in entries if e[1] is not None]
    if real and len(real) <= SPARSE_CONTEXT_MAX:
        hits = _with_context(index, entries)
        notes.append("[note: few matches -- one line of context shown around "
                     "each; a context line uses '-' where a hit uses ':']")
    else:
        hits = [t for _, _, t in entries]

    suggestions: list[str] = []
    if not hits:
        # Cheapest first: similar symbol names and BM25 over names/summaries
        # and the persisted lexical sidecar (zero model calls). Embeddings
        # are the optional last resort -- and now candidate-first: only the
        # top-K lexical short-list is ever embedded.
        for text in (_symbol_suggestions(index, pattern),
                     _bm25_suggestions(index, pattern)):
            if text:
                suggestions.append(text)

    if not hits and client is not None \
            and cfg is not None and getattr(cfg, "semantic_search", False):
        # Last resort, bounded: embed ONLY the query and the candidate
        # short-list, and merge the lexical and embedding rankings with
        # reciprocal-rank fusion instead of embedding every chunk.
        candidates = _hybrid_candidates(index, pattern)
        if candidates:
            try:
                from .. import semantic
                matches = semantic.hybrid_search(index, cfg, client, pattern,
                                                 candidates, verbose=True)
            except Exception as e:
                notes.append(f"[semantic search unavailable: {str(e)[:200]}]")
            else:
                if matches:
                    notes.append("[no text matches; showing hybrid matches "
                                 "by meaning -- BM25 short-list fused with "
                                 "embedding ranks (RRF) over "
                                 f"{len(candidates)} candidate unit(s). `read` "
                                 "a region before editing.]")
                    hits = semantic.render(pattern, matches).splitlines()
                else:
                    notes.append("[semantic search found nothing above the "
                                 "similarity threshold]")

    if not hits:
        notes.extend(suggestions)

    note_text = ("\n".join(notes) + "\n") if notes else ""
    if not hits:
        return note_text + f"No matches for /{pattern}/."
    return _grep_result("\n".join(notes), hits)


def _qual_site(stripped: str, base: str, cls: str, chunk_qual: str) -> str:
    """Classify one `base(...)`-mentioning line for a class-qualified query
    "qualified" when the receiver IS the queried class (`Store.
    load()`, or `self.load()` inside a Store method), "other" when the
    receiver is a DIFFERENT capitalized class (`Other.load()` -- definitely
    not this symbol), "unqualified" when the receiver cannot resolve either
    way (bare `load()`, lowercase `d.load()` -- keep, but say so)."""
    m = re.search(r"([A-Za-z_$][\w$]*)\s*(?:\.|::|->)\s*"
                  + re.escape(base) + r"\s*\(", stripped)
    recv = m.group(1) if m else ""
    leaf = cls.rsplit(".", 1)[-1]
    if recv in ("self", "cls", "this", "$this"):
        owner = chunk_qual.rsplit(".", 1)[0] if "." in chunk_qual else ""
        if owner and (owner == cls or owner.endswith("." + leaf)
                      or owner == leaf):
            return "qualified"
        return "unqualified"      # another class: might inherit -- keep
    if not recv:
        return "unqualified"
    if recv == leaf or recv == cls:
        return "qualified"
    if recv[0:1].isupper():
        return "other"
    return "unqualified"


def _call_sites(index, chunk, base: str, limit: int = 2, cls: str = ""
                ) -> tuple[list[str], int]:
    """Up to `limit` source lines inside `chunk` that mention `base`, so the
    model can pick a caller without reading each. With `cls` (a qualified
    query) sites proven to call a DIFFERENT class are dropped, exact
    `cls.base` matches are listed first, and ambiguous sites get the
    `(unqualified match)` label; returns (lines, n_qualified)."""
    path = index.root / chunk.file
    try:
        lines = fileio.read_lines_cached(path)
    except OSError:
        return [], 0
    try:
        rx = re.compile(r"\b" + re.escape(base) + r"\b")
    except re.error:
        return [], 0
    hits: list[tuple[int, str]] = []
    for i in range(max(1, chunk.start), min(chunk.end, len(lines)) + 1):
        line = lines[i - 1]
        if not rx.search(line):
            continue
        stripped = line.strip()
        if stripped.startswith(("def ", "async def ", "class ")):
            continue        # the definition itself, not a call
        if cls:
            verdict = _qual_site(stripped, base, cls, chunk.qualname)
            if verdict == "other":
                continue
            hits.append((0 if verdict == "qualified" else 1,
                         f"      L{i}: {stripped[:160]}"
                         + ("   (unqualified match)" if verdict ==
                            "unqualified" else "")))
        else:
            hits.append((0, f"      L{i}: {stripped[:160]}"))
        if not cls and len(hits) >= limit:
            break
    hits.sort(key=lambda t: t[0])
    nq = sum(1 for r, _t in hits if r == 0)
    return [t for _r, t in hits[:limit]], nq


def _indexed_callees(index, chunk, limit: int = 8) -> list[str]:
    """Definitions the chunk calls that exist in the index, with locations."""
    out: list[str] = []
    seen: set[str] = set()
    for name in getattr(chunk, "calls", ()) or ():
        base = name.split(".")[-1]
        if not base or base in seen:
            continue
        seen.add(base)
        hits = _symbol_matches(index, base)
        if not hits:
            continue
        d = hits[0]
        out.append(f"  {base}: {d.file}:{d.start}-{d.end}")
        if len(out) >= limit:
            break
    return out


def tool_callers(index, symbol: str) -> str:
    """Report where a symbol is defined, what it calls, and which chunks appear
    to call it, with call sites. Names are resolved receiver-aware: exact
    `Class.method` matches first, sites qualified to a DIFFERENT class
    dropped, ambiguous bare-name sites labelled (unqualified match)."""
    symbol = _as_text(symbol).strip()
    if not symbol:
        return "ERROR: symbol is required."
    defs = index.find_symbol(symbol)
    base = symbol.split(".")[-1]
    cls = symbol.rsplit(".", 1)[0] if "." in symbol else ""
    if not cls and defs:
        d0 = defs[0]
        if "." in d0.qualname and d0.kind in ("method", "function"):
            cls = d0.qualname.split("#")[0].rsplit(".", 1)[0]
        elif d0.kind == "class" and base in (d0.members or ()):
            cls = d0.qualname                       # whole-class index
    if cls and defs:
        # a qualified query must not answer with the OTHER classes that
        # happen to define a same-named member: keep only chunks that are the
        # class itself or one of its members.
        tight = [d for d in defs
                 if d.qualname.split("#")[0] == cls
                 or d.qualname.split("#")[0].startswith(cls + ".")]
        defs = tight or defs
    sure, approx = index.callers_ranked(
        symbol if cls else base, defs[0].file if defs else None)
    callers = [c for c in sure if c not in defs]
    approx = [c for c in approx if c not in defs]
    out: list[str] = []
    if defs:
        out.append("Defined at:")
        out += [f"  {c.file}:{c.start}-{c.end}  {c.signature or c.qualname}"
                for c in defs]
        callees = _indexed_callees(index, defs[0])
        if callees:
            out.append("Calls (indexed definitions):")
            out += callees
    if cls:
        # exact-qualified call lines first; chunks whose every site proved to
        # belong to a different class drop out entirely
        scored: list[tuple[int, int, object]] = []
        for order, c in enumerate(callers):
            sites, nq = _call_sites(index, c, base, cls=cls)
            if not sites:
                continue
            scored.append((0 if nq else 1, order, (c, sites)))
        callers = [c for _r, _o, (c, _s) in scored]
        if callers:
            out.append("Called from:")
            for _r, _o, (c, sites) in sorted(scored, key=lambda t: t[:2]):
                out.append(f"  {c.file}:{c.start}-{c.end}  {c.qualname}")
                out += sites[:20]
    elif callers:
        out.append("Called from:")
        for c in callers[:20]:
            out.append(f"  {c.file}:{c.start}-{c.end}  {c.qualname}")
            out += _call_sites(index, c, base)[0]
    if len(callers) > 20 and not cls:
        out.append(f"  (+{len(callers) - 20} more callers)")
    if approx and defs:
        out.append("Same name, but the file neither is nor imports the "
                   "definition's file (likely a different function -- "
                   "name match only):")
        for c in approx[:6]:
            out.append(f"  {c.file}:{c.start}-{c.end}  {c.qualname}")
        if len(approx) > 6:
            out.append(f"  (+{len(approx) - 6} more)")
    if not callers and defs:
        out.append(f"No callers of '{symbol}' found in the indexed files.")
        importers = index.importers_of(defs[0].file)
        if importers:
            out.append("Imported by (no direct bare-name call found):")
            out += [f"  {f}" for f in importers[:12]]
            if len(importers) > 12:
                out.append(f"  (+{len(importers) - 12} more)")
    if not defs and not callers:
        return _symbol_hint(index, symbol)
    if defs:
        out += _impact_lines(index, defs[0].file)
    return "\n".join(out)


_USAGES_MAX_SITES = 40
_USAGES_MAX_IMPORTS = 20
_USAGES_MAX_CANDIDATES = 250


def _importish(line: str) -> bool:
    return bool(re.match(r"^\s*(from\s+\S+\s+)?import\s+", line))


def _definition_line(line: str, base: str) -> bool:
    return bool(re.match(
        r"^\s*(async\s+)?(def|class)\s+" + re.escape(base) + r"\b", line))


def tool_usages(index, cfg, symbol: str) -> str:
    """Every exact call site and import of `symbol`, deduplicated to
    `file:line`, from the call graph, resolved import graph, and the persisted
    lexical sidecar. One step replaces several blind grep calls."""
    raw = _as_text(symbol).strip()
    if not raw:
        return ("ERROR: `usages` needs a symbol: a function, method or class "
                "name (e.g. `Store.get`).")
    base = raw.split(".")[-1]
    defs = index.find_symbol(raw)
    cls = raw.rsplit(".", 1)[0] if "." in raw else ""
    if not cls and defs:
        d0 = defs[0]
        if "." in d0.qualname and d0.kind in ("method", "function"):
            cls = d0.qualname.split("#")[0].rsplit(".", 1)[0]
        elif d0.kind == "class" and base in (d0.members or ()):
            cls = d0.qualname
    def_keys = {(c.file, c.start) for c in defs}
    def_files = sorted({c.file for c in defs})
    try:
        from ..chunker import split_ident
        tokens = set(split_ident(base))
    except Exception:
        tokens = set()
    if not tokens:
        tokens = {base.lower()}

    # Call-graph candidates plus units whose persisted lexical sidecar names
    # the symbol (catches a call in a file the coarse call list missed).
    candidates: dict[tuple[str, int], object] = {}
    for c in index.callers_of(raw):
        candidates[(c.file, c.start)] = c
    scanned = 0
    for c in index.chunks:
        if scanned >= _USAGES_MAX_CANDIDATES:
            break
        scanned += 1
        if (c.file, c.start) in candidates or (c.file, c.start) in def_keys:
            continue
        if tokens & set(c.lex or ()):
            candidates[(c.file, c.start)] = c

    # Files that import a defining file, plus lexical candidates (an import
    # line may be in a module chunk that the call graph never links).
    import_files: set[str] = set()
    for rel in def_files:
        try:
            import_files.update(index.graph.importers_of(rel))
        except Exception:
            pass
    import_files.update(c.file for _key, c in candidates.items())
    stems = {Path(rel).stem for rel in def_files}
    modules = {Path(rel).with_suffix("").as_posix().replace("/", ".")
               for rel in def_files}
    stems.discard("__init__")

    call_rx = re.compile(r"(?<![\w])" + re.escape(base) + r"\s*\(")
    call_sites: list[tuple[int, str, int, str]] = []
    imports: list[tuple[str, int, str]] = []
    seen_calls: set[tuple[str, int]] = set()
    seen_imports: set[tuple[str, int]] = set()

    for (rel, _start), c in sorted(candidates.items(),
                                   key=lambda kv: (kv[0][0], kv[0][1])):
        if (rel, c.start) in def_keys:
            continue
        try:
            lines = fileio.read_lines_cached(Path(index.root) / rel)
        except OSError:
            continue
        for n in range(max(1, c.start), min(c.end, len(lines)) + 1):
            line = lines[n - 1]
            stripped = line.strip()
            if _importish(line):
                if ((rel, n) not in seen_imports
                        and (base in line or any(s and s in line
                                                 for s in stems))):
                    imports.append((rel, n, stripped[:180]))
                    seen_imports.add((rel, n))
                continue
            if _definition_line(line, base):
                continue
            if ((rel, n) not in seen_calls and call_rx.search(line)):
                rank = 0
                extra = ""
                if cls:
                    verdict = _qual_site(stripped, base, cls, c.qualname)
                    if verdict == "other":
                        continue    # provably a call on a different class
                    if verdict == "unqualified":
                        rank, extra = 1, "   (unqualified match)"
                call_sites.append((rank, rel, n, stripped[:180] + extra))
                seen_calls.add((rel, n))

    for rel in sorted(import_files):
        try:
            lines = fileio.read_lines_cached(Path(index.root) / rel)
        except OSError:
            continue
        for n, line in enumerate(lines, 1):
            if (rel, n) in seen_imports or not _importish(line):
                continue
            if not (base in line or any(s and s in line for s in stems)
                    or any(m and m in line for m in modules)):
                continue
            imports.append((rel, n, line.strip()[:180]))
            seen_imports.add((rel, n))

    call_sites.sort(key=lambda t: (t[0], t[1], t[2]))
    imports.sort(key=lambda t: (t[0], t[1]))
    if not defs and not call_sites and not imports:
        return (f"No definition, call site or import found for '{raw}' in the "
                f"indexed files. Try `grep` for the exact spelling or `find` "
                f"for a shorter name fragment.")
    out = [f"USAGES {raw}" + (" -- defined at "
                              + ", ".join(f"{c.file}:{c.start}-{c.end}"
                                          for c in defs[:5])
                              if defs else " -- no indexed definition")]
    if call_sites:
        out.append(f"Call sites ({len(call_sites)}"
                   + (f", showing {_USAGES_MAX_SITES}"
                      if len(call_sites) > _USAGES_MAX_SITES else "") + "):")
        for _rank, rel, n, text in call_sites[:_USAGES_MAX_SITES]:
            out.append(f"  {rel}:{n}  {text}")
    else:
        out.append("Call sites: none found.")
    if imports:
        out.append(f"Imports ({len(imports)}"
                   + (f", showing {_USAGES_MAX_IMPORTS}"
                      if len(imports) > _USAGES_MAX_IMPORTS else "") + "):")
        for rel, n, text in imports[:_USAGES_MAX_IMPORTS]:
            out.append(f"  {rel}:{n}  {text}")
    else:
        out.append("Imports: none found.")
    if call_sites or imports:
        out.append("[Name-based evidence from the call/import graph and lexical "
                   "sidecar; `read` a call site before editing.]")
    return "\n".join(out)


def _impact_lines(index, rel: str, depth: int = 2, limit: int = 8) -> list[str]:
    """`Likely affected` files (transitive importers/callers) and tests for a
    change to `rel`: blast radius in four lines, marked as evidence."""
    try:
        reach = index.graph.impact(rel, depth)
        if not reach:
            return []
        from .. import testsel
        out = ["Likely affected by a change to this file (imports/calls, "
               f"depth {depth}; evidence, not proof):"]
        ordered = sorted(reach.items(), key=lambda kv: (kv[1], kv[0]))
        out.append("  " + ", ".join(f"{f} (hop {h})" for f, h in ordered[:limit])
                   + (f", +{len(ordered) - limit} more" if len(ordered) > limit
                      else ""))
        picked = testsel.impacted_tests(index, [rel], limit=5)
        if picked:
            out.append("Likely affected tests: "
                       + ", ".join(t for t, _w in picked))
        return out
    except Exception:
        return []


def tool_context(index, cfg, symbol: str = "", file: str = "") -> str:
    """One bundled observation for a definition (or a file): the definition's
    numbered source -- a normal `read` result, so the lines are quotable --
    followed by its class header, the signatures it calls, its callers with
    call sites, importers, linked tests, and the likely blast radius. Replaces
    the usual read + outline + callers + tests-search exploration with one
    step, within a fixed character budget."""
    symbol = _as_text(symbol).strip()
    file = _as_text(file).strip()
    if not symbol and not file:
        return ("ERROR: context needs a `symbol` (a function/class/method "
                "name) or a `file`.")
    budget = max(1500, min(6000, int(getattr(cfg, "max_read_lines", 200) or 200) * 25))
    if not symbol:
        rel = index.resolve_file(file) or adopt_if_on_disk(index, cfg, file)
        if rel is None:
            return _file_hint(index, file)
        # Validate the final resolved file path before any disk/index read: a
        # file adopted or resolved here must stay inside the project and must
        # not be a sensitive/credential path.
        try:
            safe = security.resolve_safe_path(index.root, rel)
        except security.SecurityError:
            return f"ERROR: refusing to read outside the project root: {file}"
        if security.is_sensitive_path(safe):
            blocked = _sensitive_read_gate(cfg, rel)
            if blocked:
                return blocked
        parts = [f"FILE CONTEXT {rel}", index.render_cards([rel])]
        imp = index.importers_of(rel)
        if imp:
            parts.append("imported by: " + ", ".join(imp[:10])
                         + (f", +{len(imp) - 10} more" if len(imp) > 10 else ""))
        parts += _impact_lines(index, rel)
        return "\n".join(parts)[:budget]

    rel = index.resolve_file(file) if file else None
    matches = _symbol_matches(index, symbol, rel)
    if not matches:
        return _symbol_hint(index, symbol)
    if len(matches) > 1 and rel is None:
        return _definition_list(symbol, matches)
    c = matches[0]
    end = c.scope_end or c.end
    body = tool_read(index, cfg, c.file, c.start, end)
    if body.startswith("ERROR"):
        return body
    rel = c.file
    related: list[str] = []
    chunks = index.in_file(rel)
    if c.kind == "method" and "." in c.qualname:
        owner = c.qualname.rsplit(".", 1)[0]
        for k in chunks:
            if k.qualname == owner and k.kind in ("class", "classheader") \
                    and k.signature:
                related.append(f"owner: {k.signature}  ({rel}:{k.start}-"
                               f"{k.scope_end or k.end})")
                break
    callees = _indexed_callees(index, c, limit=8)
    if callees:
        related.append("calls (indexed definitions):")
        related += callees
    qual = c.qualname.split("#")[0]
    if "." in qual:
        base, ctx_cls = qual.split(".")[-1], qual.rsplit(".", 1)[0]
    else:
        base, ctx_cls = qual, ""
    sure, approx = index.callers_ranked(qual if ctx_cls else base, rel)
    callers = [k for k in sure if k is not c
               and not (k.file == rel and k.qualname.split("#")[0] == c.qualname.split("#")[0])]
    if callers:
        related.append(f"called from ({len(callers)}):")
        shown = 0
        for k in callers:
            if shown >= 6:
                break
            sites = _call_sites(index, k, base, limit=1, cls=ctx_cls)[0]
            if ctx_cls and not sites:
                continue    # every site qualified to a different class
            related.append(f"  {k.file}:{k.start}-{k.end}  {k.qualname}")
            related += sites
            shown += 1
        if len(callers) > shown:
            related.append(f"  (+{len(callers) - shown} more; `callers` lists all)")
    else:
        related.append("called from: nothing found in the indexed files")
    if approx:
        related.append(f"(+{len(approx)} same-name call(s) in files that do not "
                       "import this one -- likely other functions; see "
                       "`callers`)")
    imp = index.importers_of(rel)
    if imp:
        related.append("file imported by: " + ", ".join(imp[:6])
                       + (f", +{len(imp) - 6} more" if len(imp) > 6 else ""))
    related += _impact_lines(index, rel, limit=6)
    text = body + "\n--- related context (evidence; `read` before quoting) ---\n" \
        + "\n".join(related)
    return text if len(text) <= budget + 4000 else text[:budget + 4000] + "\n[context truncated]"


# One line per hit; a broad pattern must not eat the whole gather budget.
FIND_MAX_HITS = 40


def tool_find(index, pattern: str, cfg=None) -> str:
    """Search indexed definitions by name, signature, or summary: navigation
    by concept, where grep needs the exact source spelling. Case-insensitive
    substring hits come first (name above signature above summary); the
    remaining slots are filled by BM25 over the same fields, so a multi-word
    concept ('retry backoff') finds `retry_with_delay` too.

    An explicit external absolute/`..` `pattern` that escapes the project root
    is instead served read-only from disk (a file listing or a single-file
    report), gated by the external-read authorization path -- never indexed."""
    raw = _as_text(pattern).strip()
    q = raw.lower()
    if not q:
        return ("ERROR: `find` needs a pattern: a name fragment ('retry'), a "
                "qualified name ('Server.start'), or a concept word likely "
                "in a summary.")
    if _is_external_read_candidate(raw):
        try:
            security.resolve_safe_path(index.root, raw)
        except security.SecurityError:
            return _external_find_read(index, cfg, raw)
    scored: list[tuple[int, str, int, object]] = []
    for c in index.chunks:
        if c.kind in ("module", "reference") \
                or c.qualname in ("module", "__trailing__"):
            continue
        qual = c.qualname.lower()
        # Methods of a class indexed whole live in its `members` list.
        member_hit = any(q in f"{qual}.{m.lower()}" for m in c.members)
        if q in qual or member_hit:
            rank = 0 if qual == q or qual.endswith("." + q) else 1
        elif q in (c.signature or "").lower():
            rank = 2
        elif q in f"{c.summary} {c.docline}".lower():
            rank = 3
        else:
            continue
        scored.append((rank, c.file, c.start, c))
    scored.sort(key=lambda t: (t[0], t[1], t[2]))
    return _render_find(index, raw, scored)


def _bm25_extra(index, raw: str, have: set, limit: int) -> list:
    """BM25 hits (name > signature > summary, multi-word, stemmed) for units
    the substring tiers did not already return."""
    try:
        hits = index.bm25.query(raw, limit=limit * 2,
                                kinds=("function", "method", "class",
                                       "classheader"))
    except Exception:
        return []
    return [(4, c.file, c.start, c) for _sc, c in hits if id(c) not in have][:limit]


def _find_miss(index, raw: str) -> str:
    names = sorted({c.qualname for c in index.chunks
                    if c.qualname not in ("module", "__trailing__")})
    close = difflib.get_close_matches(raw, names, n=5, cutoff=0.5)
    hint = f" Did you mean: {', '.join(close)}?" if close else ""
    return (f"No definition matches '{raw}'.{hint} Try a shorter name "
            "fragment, or `grep` for the text itself.")


def _render_find(index, raw: str, scored: list) -> str:
    have = {id(t[3]) for t in scored}
    if len(scored) < FIND_MAX_HITS:
        scored = scored + _bm25_extra(index, raw, have, FIND_MAX_HITS - len(scored))
    if not scored:
        return _find_miss(index, raw)
    out = [f"{len(scored)} definition(s) matching '{raw}' -- line ranges are "
           "exact; `read` them directly:"]
    for rank, rel, _start, c in scored[:FIND_MAX_HITS]:
        sig = (c.signature or c.qualname)[:100]
        note = f" -- {c.summary}" if c.summary else ""
        end = c.scope_end or c.end    # a classheader stands for its class
        why = ""
        if rank == 4:
            terms = index.bm25.matched_terms(c, raw)
            why = f"  (matches: {', '.join(terms[:3])})" if terms else ""
        out.append(f"  {rel}:{c.start}-{end} [{c.kind}] {sig}{note}{why}")
    if len(scored) > FIND_MAX_HITS:
        out.append(f"  (+{len(scored) - FIND_MAX_HITS} more; narrow the pattern)")
    return "\n".join(out)


_OUTLINE_MAX_ROWS = 120


def _compact_member_rows(index, rel: str, chunk) -> list[str]:
    """Method rows for a whole-class chunk. Python gets exact AST ranges;
    other languages fall back to the chunker's member names (still a useful
    map, just without per-method lines)."""
    if not chunk.members:
        return []
    try:
        from ..chunker import _first_line, _signature
        src = (Path(index.root) / rel).read_text(encoding="utf-8",
                                                 errors="replace")
        tree = ast.parse(src)
        target = next(
            (n for n in tree.body
             if isinstance(n, ast.ClassDef) and _first_line(n) == chunk.start),
            None)
        if target is not None:
            rows = [f"  {_signature(n)} [{_first_line(n)}-{n.end_lineno}]"
                    for n in target.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            if rows:
                return rows
    except (OSError, SyntaxError, ValueError, TypeError):
        pass
    return [f"  {name}()" for name in chunk.members]


def _compact_outline(index, rel: str) -> str:
    """A table-of-contents view: class/function/method signatures with exact
    `[start-end]` line numbers and no bodies or docstrings."""
    if index.is_reference(rel):
        return index.render_outline(rel)
    rows = [f"### {rel}"]
    units = index.in_file(rel)
    for c in units:
        if len(rows) >= _OUTLINE_MAX_ROWS:
            rows.append(f"[+{len(units) - (len(rows) - 1)} more units; "
                        "read the file or narrow the request]")
            break
        if c.kind == "module":
            rows.append(f"  module [{c.start}-{c.end}]")
        elif c.kind == "classheader":
            rows.append(f"{c.signature} [{c.start}-{c.scope_end or c.end}]")
        elif c.kind == "class":
            rows.append(f"{c.signature} [{c.start}-{c.end}]")
            rows.extend(_compact_member_rows(index, rel, c))
        elif c.kind in ("function", "method"):
            indent = "  " if c.kind == "method" else ""
            rows.append(f"{indent}{c.signature} [{c.start}-{c.end}]")
        elif c.kind == "reference":
            rows.append(f"  {c.signature} [{c.start}-{c.end}]")
    return "\n".join(rows[: _OUTLINE_MAX_ROWS + 1])


def tool_outline(index, cfg, file: str) -> str:
    """Return a compact table of contents for one file (classes, methods and
    functions with exact start-end lines), or, when `file` names a directory
    or glob, the file cards under it.

    A sensitive file is refused outright (matching `read`): even a stale index
    that predates the sensitive-file exclusion must never reveal its
    doclines/content through an outline (BUG-03)."""
    file = _as_text(file)

    def sensitive(rel: str) -> bool:
        return security.is_sensitive_path(Path(index.root) / rel)

    # BUG-04: refuse a sensitive file BEFORE index lookup / adoption, so a
    # secret on disk that is not (yet) indexed returns the same explicit
    # refusal as `read` instead of the generic "not in the index ... use grep"
    # hint (which `adopt_if_on_disk` returning None would otherwise trigger).
    cand = _root_rel(index, file)
    if cand and security.is_sensitive_path(Path(index.root) / cand):
        return _sensitive_read_gate(cfg, cand)

    rel = index.resolve_file(file)
    if rel is None:
        rel = adopt_if_on_disk(index, cfg, file)
    if rel is None:
        # A symbol name outlines the file that defines it.
        hits = _symbol_matches(index, file)
        if hits:
            rel = hits[0].file
    if rel is None:
        # A directory or glob lists file cards; "." lists the whole project.
        name = fileio.normalise_rel(file or "").strip()
        if name in (".", "./"):
            return _outline_dir(index, ".", [f for f in index.files
                                             if not sensitive(f)])
        if name:
            matches, note = _grep_scope(index, name)
            if not note and matches:
                matches = [m for m in matches if not sensitive(m)]
                # No note means `name` resolved; a miss falls through to the
                # file-not-found hint instead of dumping every card.
                if len(matches) == 1:
                    rel = matches[0]
                else:
                    return _outline_dir(index, name, matches)
    if rel is None:
        return _file_hint(index, file)
    if sensitive(rel):
        return _sensitive_read_gate(cfg, rel)
    return _compact_outline(index, rel)


# Bounds for `outline <directory>`.
_OUTLINE_DIR_MAX_CARDS = 40
_OUTLINE_DIR_MAX_CHARS = 8000


def _outline_dir(index, name: str, matches: list[str]) -> str:
    """File cards for one directory/glob, bounded by the _OUTLINE_DIR_* caps."""
    shown = matches[:_OUTLINE_DIR_MAX_CARDS]
    text = index.render_cards(shown)
    if len(text) > _OUTLINE_DIR_MAX_CHARS:
        text = (text[:_OUTLINE_DIR_MAX_CHARS]
                + "\n... [truncated; outline a narrower directory, or grep]")
    extra = ""
    if len(matches) > len(shown):
        extra = (f"\n[+{len(matches) - len(shown)} more files not shown; "
                 f"outline a subdirectory or grep to narrow]")
    tail = ("\n[Directory listing: one card per file. `outline` a file for "
            "its units; `read` straight from the line ranges shown.]")
    return f"### {name} ({len(matches)} files)\n{text}{extra}{tail}"


def tool_sessions(index, cfg, pattern: str = "", file: str = "",
                  start: int = 1, end: int = 0) -> str:
    """List recent session logs (no args), search them (`pattern`, optionally
    one log via `file`), or read one log's numbered lines (`file` + range)."""
    pattern = _as_text(pattern)
    file = _as_text(file)
    start = _as_int(start, 1)
    end = _as_int(end, 0)
    if pattern.strip():
        return sessions.search(index.root, pattern, scope=file)
    if file.strip():
        max_lines = max(1, _as_int(getattr(cfg, "max_read_lines", 200), 200))
        return sessions.read(index.root, file, start, end, max_lines=max_lines)
    return sessions.recent(index.root)


DIFF_NOTE = ("[Diff against Pedacito's own pre-write snapshots, not git. "
             "Historical record -- `read` a region before editing it.]")


def _snapshot_copies(index) -> list:
    """(rel, stamp, snapshot_path) for every backed-up file, newest snapshot
    copy per file."""
    from .. import workspace
    out: list = []
    seen: set = set()
    try:
        snaps = workspace.list_backups(index.root)
    except OSError:
        snaps = []
    for s in snaps:
        try:
            paths = sorted(s.rglob("*"))
        except OSError:
            continue
        for p in paths:
            if not p.is_file():
                continue
            rel = p.relative_to(s).as_posix()
            if rel in seen:
                continue
            seen.add(rel)
            out.append((rel, s.name, p))
    out.sort()
    return out


def _diff_one(index, cfg, rel: str, stamp: str, snap: Path,
              max_lines: int = 0) -> str:
    """Unified diff of one file: its snapshot copy vs the working tree. Pure
    difflib, no `git` subprocess (attribute filters can execute code)."""
    try:
        old, _style = fileio.read(snap, errors="replace")
    except OSError as e:
        return f"ERROR: could not read the snapshot of {rel}: {e}"
    path = index.root / rel
    if not path.is_file():
        n = len(old.splitlines())
        return (f"DIFF {rel} (snapshot {stamp} -> working tree): DELETED "
                f"since the snapshot ({n} lines gone).\n{DIFF_NOTE}")
    try:
        new, _style = fileio.read(path, errors="replace")
    except OSError as e:
        return f"ERROR: could not read {rel}: {e}"
    if old == new:
        return f"DIFF {rel}: unchanged since snapshot {stamp}."
    body = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=f"snapshot/{stamp}/{rel}", tofile=f"working/{rel}",
        lineterm="", n=3))
    cap = max(1, _as_int(max_lines or getattr(cfg, "max_read_lines", 200),
                          200))
    note = ""
    if len(body) > cap:
        body = body[:cap]
        note = f"\n[diff truncated to {cap} lines]"
    return (f"DIFF {rel} (snapshot {stamp} -> working tree):\n"
            + "\n".join(body) + note + f"\n{DIFF_NOTE}")


def tool_diff(index, cfg, file: str = "") -> str:
    """Show what changed in the working tree since Pedacito's backup snapshots
    (`.pedacito/backups/<stamp>/`): every changed file, or one full diff when
    `file` is given. Gated by `allow_diff`."""
    if not getattr(cfg, "allow_diff", True):
        return "ERROR: `diff` is disabled (config allow_diff = false)."
    copies = _snapshot_copies(index)
    if not copies:
        return ("No Pedacito snapshots exist yet (.pedacito/backups/ is "
                "empty). Snapshots are taken before Pedacito writes anything, "
                "so until then there is nothing to diff against.")
    want = _root_rel(index, file) if _as_text(file).strip() else ""
    if _as_text(file).strip() and want is None:
        return (f"ERROR: refusing to diff outside the project root: {file}")
    if want:
        rel = index.resolve_file(want) or want
        pick = next((c for c in copies if c[0] == rel), None)
        if pick is None:
            known = ", ".join(r for r, _, _ in copies[:8])
            more = f" (+{len(copies) - 8} more)" if len(copies) > 8 else ""
            return (f"No snapshot of '{rel}' exists -- Pedacito has never "
                    f"written that file, so there is nothing to diff. "
                    f"Snapshotted files: {known}{more}.")
        return _diff_one(index, cfg, *pick)
    # No file: changed files only, on a char budget (~40 diff lines each).
    budget = max(2000, _as_int(getattr(cfg, "max_read_lines", 200), 200) * 40)
    out: list[str] = []
    used = 0
    changed = 0
    skipped: list[str] = []
    for rel, stamp, snap in copies:
        text = _diff_one(index, cfg, rel, stamp, snap, max_lines=40)
        if text.startswith(f"DIFF {rel}: unchanged"):
            continue
        changed += 1
        if used + len(text) > budget and out:
            skipped.append(rel)
            continue
        out.append(text)
        used += len(text)
    if not changed:
        return ("No changes: every file Pedacito has snapshotted still "
                f"matches its snapshot.\n{DIFF_NOTE}")
    head = f"{changed} file(s) changed since Pedacito snapshotted them:"
    if skipped:
        out.append(f"[+{len(skipped)} more changed file(s) not shown: "
                   + ", ".join(skipped[:8])
                   + "; `diff` one with file=<path>]")
    return "\n\n".join([head] + out)


def tool_todo(index, cfg, content: str = "") -> str:
    """Read or replace the task checklist shown in later prompts (kept in
    `.pedacito/todo.md`, capped, cleared at the start of each task)."""
    from .. import todo as todo_mod
    text = _as_text(content).strip()
    if not text:
        current = todo_mod.read(index.root)
        return ("CURRENT CHECKLIST:\n" + current if current else
                "No checklist is set. Pass content with one '- [ ]' / "
                "'- [x]' line per step to create one.")
    saved = todo_mod.write(index.root, text)
    if not saved:
        return "ERROR: could not write the checklist under .pedacito/."
    return "CHECKLIST UPDATED:\n" + saved


def tool_diagnose(index, cfg, file: str = "") -> str:
    """Run the project's detected linter/typechecker (see diagnostics.py),
    optionally on one file. Gated by allow_shell (the GUI broker can grant
    it for the run when the user answers the permission prompt)."""
    if not getattr(cfg, "allow_shell", False):
        if security.permission_broker_active():
            allowed, msg = security.request_permission(
                category=security.CAT_SHELL,
                action_summary="Run the project's linter/typechecker (`diagnose`)",
                detail=f"diagnose {_as_text(file).strip() or '(changed files)'}",
                risk_level="medium",
                reason="allow_shell is off; `diagnose` executes a check command",
                key="diagnose")
            if not allowed:
                return msg
        else:
            return ("ERROR: `diagnose` is disabled (config allow_shell = false). "
                    "Enable allow_shell to let Pedacito run the project's linter/"
                    "typechecker, or run the check yourself.")
    policy_err = _pkg_call("_policy_denied", cfg, "run", "diagnose", root=index.root)
    if policy_err:
        return policy_err
    from .. import diagnostics
    rel = ""
    if _as_text(file).strip():
        rel = index.resolve_file(_as_text(file)) or _root_rel(index, file) or ""
        if not rel:
            return f"ERROR: refusing to diagnose outside the project root: {file}"
    ok, report = diagnostics.run_changed(
        index.root, cfg, [rel] if rel else None)
    if ok and not rel:
        return report + "\n[No blocking diagnostics.]"
    if ok:
        return report + f"\n[No blocking diagnostics in {rel}.]"
    return report + "\n[Fix these before claiming the task is complete.]"


def tool_api(index, cfg, symbol: str = "", pattern: str = "") -> str:
    """Read-only public-API lookup for one exact task-named library.

    Static declarations first (`.pyi`/`.py`/distribution metadata and
    contained `node_modules/*.d.ts`); optional Go/Rust/Python-inspect
    enrichment only through `api_oracle_exec` + `allow_shell` + policy. The
    observation is bounded and says "unknown" (never "missing") on a miss.
    """
    library = _as_text(symbol).strip()
    query = _as_text(pattern).strip()
    if not library:
        return ("ERROR: api needs the library name in `symbol` (the exact "
                "name from the task) and optionally a symbol fragment in "
                "`pattern`.")
    if not _api_offered(cfg):
        return ("ERROR: `api` is available only when the task names a "
                "library declared in this project's manifests. Read or grep "
                "the project's own source instead.")
    from .. import api_oracle
    named = api_oracle.named_libraries(index.root,
                                       str(getattr(cfg, "_task_text", "") or ""))
    canonical = api_oracle.match_named_library(named, library)
    if not canonical:
        shown = ", ".join(named) or "(none)"
        return (f"ERROR: '{library}' is not one of the exact task-named "
                f"libraries: {shown}. Use `read`/`grep` for project code.")
    resolved = env_resolve.resolve_environment(index.root)
    task_deadline = float(getattr(cfg, "_task_deadline", 0) or 0)
    deadline = time.monotonic() + 8.0
    if task_deadline > 0:
        deadline = min(deadline, task_deadline)
    result = api_oracle.index_api(
        index.root, canonical, environment=resolved, cfg=cfg, deadline=deadline)
    hits = (api_oracle.lookup_api(result, query, limit=12) if query
            else result.symbols[:12])
    return safety.frame(
        API_ACTION,
        api_oracle.render_result(result, hits, package=canonical, query=query),
        cfg)


def tool_lsp(index, cfg, symbol: str = "", file: str = "",
             start: int = 0, end: int = 0) -> str:
    """Definition/references/hover/diagnostics through an optional LSP."""
    if not getattr(cfg, "allow_lsp", False):
        return ("ERROR: `lsp` is disabled (config allow_lsp = false). "
                "Enable it to use a language server.")
    from .. import env_resolve, lsp
    resolved = env_resolve.resolve_environment(index.root)
    op = (_as_text(symbol).strip() or "definition").lower()
    rel = index.resolve_file(_as_text(file)) or _root_rel(index, _as_text(file))
    if not rel:
        return f"ERROR: refusing to use LSP outside the project root: {file}"
    # ARCH-07: resolve first so an in-repo symlink to `.env`/a secret is
    # detected before the file is ever opened by a language server.
    try:
        resolved_path = security.resolve_safe_path(index.root, rel)
    except security.SecurityError:
        return f"ERROR: refusing to use LSP outside the project root: {file}"
    if security.is_sensitive_path(resolved_path):
        return f"ERROR: refusing to use LSP on sensitive file: {rel}"
    if op not in ("definition", "references", "hover", "diagnostics"):
        return ("ERROR: lsp symbol must be definition, references, hover, or "
                "diagnostics.")
    # H7: spawning an external language server is execution; gate it with the
    # unified policy engine (a trusted `[commands].deny` or `plan` mode refuses
    # it) while read-only `lsp` with no server stays allowed.
    lsp_cmd = lsp.command_for(index.root, rel, cfg, environment=resolved)
    if lsp_cmd:
        policy_err = _pkg_call("_policy_denied", cfg, "run", " ".join(lsp_cmd),
                                    root=index.root)
        if policy_err:
            return policy_err
    return lsp.result(index.root, cfg, op, rel,
                      line=_as_int(start, 1) or 1,
                      column=_as_int(end, 1) or 1,
                      environment=resolved)


# ---------------------------------------------------------------------------
# WP-9306 §3 -- economy execution reductions (workstream B)
# ---------------------------------------------------------------------------
#
# The frozen root-scoped ``EconomyExecutionState`` (``session_ctx.py``,
# WP-9306 workstream A) is wired into the tool/loop engine through the
# helpers below. Everything here is strictly OPT-IN: when
# ``economy_state(cfg)`` returns ``None`` (no ``cfg._economy_execution_state``
# carried by the config), every helper is inert and the engine behaves exactly
# as before. Counters are OBJECTIVE observations (provider requests,
# duplicated read bytes, tool-output bytes, planner calls, retries, reasoning
# usage, fan-out) and are never translated into claimed financial savings.

_ECONOMY_READ_CACHE_MAX_ENTRIES = 128
_ECONOMY_READ_CACHE_MAX_BYTES = 4 * 1024 * 1024
_ECONOMY_FAILURE_HISTORY_MAX = 12

from collections import OrderedDict as _OrderedDict

_ECONOMY_LOCK = threading.RLock()
_READ_CACHE_BY_ROOT: dict = {}        # workspace identity -> EconomyReadCache
_READ_CONTEXT_BY_STATE: dict = {}     # state_id -> set of read dedup keys
_FAILURE_LOG_BY_STATE: dict = {}      # state_id -> EconomyFailureLog

ECONOMY_TOOL_LIMIT_TEXT = (
    "ERROR: economy execution bound reached: the tool-call limit for this "
    "root task is exhausted. Stop calling tools; summarize the current state "
    "and call `finish`, or report the blocker.")


def economy_state(cfg):
    """The root economy execution state carried by ``cfg``, or ``None``.

    Strictly opt-in: without ``cfg._economy_execution_state`` every WP-9306
    reduction helper is inert and existing behaviour is unchanged."""
    try:
        from .. import session_ctx
        return session_ctx.economy_state_for_cfg(cfg)
    except Exception:
        return None


def workspace_identity(root) -> str:
    """Stable authorized-workspace identity for read-dedup keys."""
    try:
        return os.path.abspath(str(root or ""))
    except Exception:
        return str(root or "")


class EconomyReadCache:
    """Bounded LRU of rendered read observations.

    Entries are keyed by the full authorization-relevant identity:
    ``(workspace identity, revision, normalized path, content hash, start,
    end)`` -- so a staged overlay, an external edit (content hash change) or
    a different requested range can never collide with an earlier entry, and
    a same-size content change is a miss. Entries only ever serve a compact
    reference while the original text is still registered in context; after
    compaction/invalidation the actual text is served again from source."""

    def __init__(self, *, max_entries: int = _ECONOMY_READ_CACHE_MAX_ENTRIES,
                 max_bytes: int = _ECONOMY_READ_CACHE_MAX_BYTES):
        self._lock = threading.RLock()
        self._entries: dict = _OrderedDict()
        self._max_entries = max(1, int(max_entries))
        self._max_bytes = max(1, int(max_bytes))
        self._bytes = 0

    def get(self, key):
        with self._lock:
            text = self._entries.get(key)
            if text is None:
                return None
            self._entries.move_to_end(key)
            return text

    def put(self, key: tuple, text: str) -> None:
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = text
            self._bytes += len(text.encode("utf-8", "replace"))
            while (len(self._entries) > self._max_entries
                   or self._bytes > self._max_bytes):
                _old_key, old = self._entries.popitem(last=False)
                self._bytes -= len(old.encode("utf-8", "replace"))

    def invalidate_file(self, rel: str) -> None:
        """Drop every entry for one normalized path (external-edit safety)."""
        rel = str(rel or "")
        with self._lock:
            for key in [k for k in self._entries if k[2] == rel]:
                old = self._entries.pop(key)
                self._bytes -= len(old.encode("utf-8", "replace"))

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def economy_read_cache(cfg):
    """The root-scoped shared read cache for ``cfg``, or ``None`` when the
    economy execution state is absent. Shared by ``tool_read`` and
    ``_ToolRunner._t_read`` so both read paths dedup against one another."""
    state = economy_state(cfg)
    if state is None:
        return None
    ident = workspace_identity(getattr(cfg, "_root", None)) or state.root_id
    with _ECONOMY_LOCK:
        cache = _READ_CACHE_BY_ROOT.get(ident)
        if cache is None:
            cache = EconomyReadCache()
            _READ_CACHE_BY_ROOT[ident] = cache
        return cache


def read_dedup_key(root, revision, rel: str, content_hash: str,
                   start: int, end: int) -> tuple:
    """The authorization-relevant dedup key: workspace identity, revision,
    normalized path, content hash and requested range."""
    return (workspace_identity(root), int(revision or 0), str(rel or ""),
            str(content_hash or ""), int(start or 0), int(end or 0))


def register_read_in_context(state_id: str, key: tuple) -> None:
    """Record that the rendered read for ``key`` is in the live context."""
    if not state_id:
        return
    with _ECONOMY_LOCK:
        _READ_CONTEXT_BY_STATE.setdefault(str(state_id), set()).add(tuple(key))


def read_in_context(state_id: str, key: tuple) -> bool:
    if not state_id:
        return False
    with _ECONOMY_LOCK:
        return tuple(key) in _READ_CONTEXT_BY_STATE.get(str(state_id), set())


def clear_read_context(state_id: str) -> None:
    """Conservative invalidation after compaction/folding: the compact
    references may no longer point at live context, so the actual text is
    restored on the next read."""
    with _ECONOMY_LOCK:
        _READ_CONTEXT_BY_STATE.pop(str(state_id), None)


class EconomyFailureLog:
    """Compact, bounded failure history for one economy root (WP-9306 §3).

    Keeps only what an escalation needs: attempted changes, failing checks,
    source ranges and unresolved facts -- never full transcripts."""

    def __init__(self, *, max_entries: int = _ECONOMY_FAILURE_HISTORY_MAX):
        self._lock = threading.RLock()
        self._max = max(1, int(max_entries))
        self._entries: list = []

    def record(self, kind: str, detail: str, *, source_range: str = "",
               checks: tuple = ()) -> None:
        kind = str(kind or "failure")[:40]
        detail = " ".join(str(detail or "").split())[:240]
        if not detail:
            return
        with self._lock:
            self._entries.append({
                "kind": kind, "detail": detail,
                "source_range": str(source_range or "")[:120],
                "checks": [str(c)[:160] for c in list(checks or ())[:6]],
            })
            if len(self._entries) > self._max:
                del self._entries[:-self._max]

    def entries(self) -> list:
        with self._lock:
            return [dict(e) for e in self._entries]

    def redacted_record(self, state, *, unresolved: tuple = ()) -> dict:
        """The redacted escalation record: attempted changes/failing checks/
        source ranges/unresolved facts/remaining limits (no credentials,
        prompts or full histories)."""
        with self._lock:
            entries = [dict(e) for e in self._entries]
        counters = state.snapshot_counters() if state is not None else {}
        limits = state.limits.to_dict() if state is not None else {}
        return {
            "root_id": str(getattr(state, "root_id", "") or ""),
            "attempted": entries,
            "unresolved": [str(u)[:160] for u in list(unresolved or ())[:6]],
            "counters": counters,
            "remaining_limits": {
                "provider_attempts": max(0, int(limits.get(
                    "max_provider_attempts", 0)) - int(counters.get(
                        "attempts_used", 0))),
                "tool_calls": max(0, int(limits.get(
                    "max_tool_calls", 0)) - int(counters.get(
                        "tool_calls", 0))),
                "escalations": max(0, int(limits.get(
                    "max_escalations", 0)) - int(counters.get(
                        "escalations_used", 0))),
            },
        }


def failure_log_for(cfg):
    """The compact failure history for ``cfg``'s economy root, or ``None``."""
    state = economy_state(cfg)
    if state is None:
        return None
    with _ECONOMY_LOCK:
        log = _FAILURE_LOG_BY_STATE.get(state.state_id)
        if log is None:
            log = EconomyFailureLog()
            _FAILURE_LOG_BY_STATE[state.state_id] = log
        return log


def economy_child_gate(cfg):
    """Admit one child spawn against the root's child budget.

    Returns ``(state, allowed)``; ``state`` is ``None`` when the economy
    state is absent (opt-in inert, always allowed)."""
    state = economy_state(cfg)
    if state is None:
        return None, True
    try:
        from ..session_ctx import ECONOMY_ADMISSION_CHILD
        return state, state.admit(ECONOMY_ADMISSION_CHILD)
    except Exception:
        return state, False


def economy_fan_out_gate(cfg):
    """Admit one concurrent fan-out slot against the root's fan-out bound."""
    state = economy_state(cfg)
    if state is None:
        return None, True
    try:
        from ..session_ctx import ECONOMY_ADMISSION_FAN_OUT
        return state, state.admit(ECONOMY_ADMISSION_FAN_OUT)
    except Exception:
        return state, False


def economy_planner_gate(cfg):
    """Admit one paid planner call against the shared provider-attempt bound.

    A refused planner admission means deterministic-first: the loop continues
    with the existing tool_find/outline/diagnose/symbol/targeted-test path and
    the ``avoided_planner_calls`` observation counter rises."""
    state = economy_state(cfg)
    if state is None:
        return None, True
    try:
        from ..session_ctx import ECONOMY_ADMISSION_PLANNER
        allowed = state.admit(ECONOMY_ADMISSION_PLANNER)
        if not allowed:
            state.avoided_planner_calls += 1
        return state, allowed
    except Exception:
        return state, False


def economy_escalation_gate(cfg, *, failed_check: str = "",
                            evidence: str = "", no_progress: int = 0):
    """WP-9306 §3 escalation admission (bounded, evidence-backed).

    Requires a concrete failed check, insufficient evidence or bounded
    repeated no-progress; admits against the root's escalation budget and
    returns ``(allowed, reason, redacted_record)``. WP-9613 scoped-rescue
    consent stays upstream: this gate never replaces the policy verdict."""
    state = economy_state(cfg)
    if state is None:
        return True, "", {}
    reason = ""
    if str(failed_check or "").strip():
        reason = "failed_check"
    elif str(evidence or "").strip().lower() == "insufficient":
        reason = "insufficient_evidence"
    elif int(no_progress or 0) >= 2:
        reason = "bounded_no_progress"
    if not reason:
        return False, ("escalation requires a concrete failed check, "
                       "insufficient evidence or bounded repeated "
                       "no-progress"), {}
    if not state.admit(_ADMISSION_ESCALATION()):
        log = failure_log_for(cfg)
        record = (log.redacted_record(state) if log is not None
                  else state.snapshot_counters())
        return False, "economy escalation budget exhausted", record
    log = failure_log_for(cfg)
    record = (log.redacted_record(state) if log is not None
              else {"root_id": state.root_id})
    return True, reason, record


def _ADMISSION_ESCALATION() -> str:
    from ..session_ctx import ECONOMY_ADMISSION_ESCALATION
    return ECONOMY_ADMISSION_ESCALATION


def inherit_economy_state(parent_cfg, child_cfg):
    """Wire the root economy state into a descendant/scheduled/campaign cfg.

    The child shares THIS root's allowances through ``derive_child`` (the same
    root identity and counters) -- a descendant, scheduled retry or campaign
    phase can never acquire a fresh allowance accidentally. Across a
    restart, ``economy_state_for_cfg`` restores the same root identity and
    counters from the durable ``to_dict`` snapshot."""
    state = economy_state(parent_cfg)
    if state is None:
        return None
    try:
        child_cfg._economy_execution_state = state.derive_child()
    except Exception:
        pass
    return state


_FAILURE_LINE_RE = re.compile(
    r"(FAILED\s+\S+|ERROR\s+\S+|E\s+\S+|\w+Error:.{0,120}|assert\s+.{0,160}"
    r"|={2,}\s*\w*[\w\s]*\b(failures?|errors)\b.{0,80}|tests?/[\w./-]+::[\w:\[\]. -]+"
    r"|[\w./-]+\.py::[\w:\[\]. -]+)", re.IGNORECASE)


def extract_failure_identifiers(obs: str, limit: int = 8) -> list:
    """Failing assertions, test identifiers, statuses and source ranges from
    an oversized failure observation, so a spilled/truncated failure keeps
    its evidence and never turns into a success."""
    found: list = []
    seen = set()
    for line in str(obs or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        for m in _FAILURE_LINE_RE.finditer(stripped):
            item = " ".join(m.group(0).split())[:200]
            if item and item not in seen:
                seen.add(item)
                found.append(item)
            if len(found) >= limit:
                return found
    return found


def economy_spill_note(cfg, obs: str) -> str:
    """The extra failure-evidence note appended to a spilled observation when
    the economy state is active: failing assertions/test identifiers/status
    stay in the compact stub. Empty when economy is off or nothing failed."""
    state = economy_state(cfg)
    if state is None:
        return ""
    low = obs.lower()
    if not any(k in low for k in ("fail", "error", "assert", "exception",
                                  "traceback")):
        return ""
    ids = extract_failure_identifiers(obs)
    if not ids:
        return ""
    log = failure_log_for(cfg)
    if log is not None:
        log.record("spilled_failure", ids[0], checks=tuple(ids[:6]))
    return ("\n[economy failure evidence kept: "
            + " | ".join(ids[:6]) + "]")
