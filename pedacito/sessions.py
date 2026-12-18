"""Read and search prior task session history.

Usage
-----
    from . import sessions

    sessions.recent(root)                 # what has happened lately
    sessions.search(root, "retry")        # find a topic across runs
    sessions.read(root, "20260101-120000.md")
    sessions.store_sessions(root)         # live view over SessionStore

`SessionStore` (``session_store``) is the single source of truth for
conversation/session history; this module is a read-only *view* over it
(`store_sessions`) plus the legacy markdown-log reader that predates the
store. Logs live in `<root>/.pedacito/sessions/*.md` (written by
`workspace.write_session`) and are not in the code index. A run with no
project root (the GUI's project-less mode, and anything else that passes
`root=None`) keeps its logs in the per-user state folder instead:
`sessions/global/` under `config.USER_STATE_DIR`.

One retention model (see `RETENTION_MODEL`): `SessionStore.gc()` is the only
authority over conversation history, while the legacy markdown logs and
legacy conversation checkpoints are read here but never deleted, and the
time-travel checkpoint DAG keeps its own quota accounting in `checkpoint_gc`.
"""

from __future__ import annotations

import os
import logging
import re
import sqlite3
from pathlib import Path

from .index import SESSION_DIR, state_dir

logger = logging.getLogger(__name__)

# Project-less session logs: <user state>/sessions/global/*.md.
GLOBAL_SESSIONS_SUBDIR = Path("sessions") / "global"
MAX_LIST = 10
MAX_HITS = 20
MAX_READ_LINES = 200

# The one retention model this module documents. SessionStore.gc() is the only
# authority over conversation history; the legacy markdown logs and legacy
# conversation checkpoints are historical records read here but never deleted;
# the time-travel checkpoint DAG keeps its own quota accounting in
# `checkpoint_gc`, independent of session retention.
RETENTION_MODEL = (
    "Retention is governed by a single model. SessionStore.gc() is the only "
    "authority over conversation history: unpinned sessions older than "
    "auto_archive_days are archived (pinned sessions are never touched), tool "
    "output older than tool_output_gc_days is compacted to a short receipt, "
    "and scratch logs older than scratch_max_age_days are removed. The legacy "
    "markdown logs (.pedacito/sessions/*.md) and legacy conversation "
    "checkpoints (.pedacito/checkpoints/*.json) are historical records this "
    "module reads but never deletes; the time-travel checkpoint DAG has its "
    "own quota accounting in checkpoint_gc, independent of session retention."
)

# Directories that never count toward "the workspace still has source":
# vendored dependencies and build output. Hidden directories (.git,
# .pedacito, .venv, ...) are skipped by their leading dot alone.
_CLEAN_SLATE_SKIP = frozenset({
    "node_modules", "bower_components", "web_modules", "dist", "build",
    "out", "venv", "env", "__pycache__", "coverage", "vendor", "target",
    ".next", ".cache", ".tox",
})


def clean_slate(root) -> bool:
    """True when the workspace holds no visible source files at all: every
    non-hidden regular file is gone (hidden state like .pedacito/ and .git/,
    and vendored/build directories, do not count). A run on a clean slate
    must not inherit handoffs, attempts or lessons about the deleted
    project -- they describe files that no longer exist."""
    if root is None:
        return False
    root = Path(root)
    if not root.is_dir():
        return False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".") and d not in _CLEAN_SLATE_SKIP]
        for name in filenames:
            if name.startswith("."):
                continue
            if (Path(dirpath) / name).is_file():
                return False
    return True


# The edit record of a session log: the files it applied or failed to apply.
_SESSION_FILE_RE = re.compile(r"^- (?:applied|FAILED) `([^`]+)`", re.M)


def _session_files(text: str) -> list[str]:
    """Project-relative paths a session log's edit record names."""
    return [m.group(1) for m in _SESSION_FILE_RE.finditer(text)]


def session_dir(root) -> Path:
    """Path of the session directory: the project's, or the shared per-user
    one when a run has no project root."""
    if root is None:
        from . import instance_paths
        return instance_paths.user_state_dir() / GLOBAL_SESSIONS_SUBDIR
    return state_dir(Path(root), SESSION_DIR)


def paths(root) -> list[Path]:
    """Session log files, newest first."""
    d = session_dir(root)
    if not d.exists():
        return []
    return sorted((p for p in d.glob("*.md") if p.is_file()), reverse=True)


def store_sessions(root, *, limit: int = MAX_LIST, mode: str = "",
                   include_archived: bool = False) -> list[dict]:
    """A read-only view of the `SessionStore` sessions -- the single source of
    truth for conversation history -- newest first. Each row is a plain,
    redacted dict. Empty when the store cannot be opened or has no sessions.

    This is the SessionStore-backed counterpart to `recent()` / `timeline()`'s
    legacy markdown view: prefer it for live history, and fall back to the
    markdown logs only for pre-SessionStore records.
    """
    from . import session_store
    try:
        with session_store.SessionStore(root) as store:
            records = store.list_sessions(
                limit=max(1, int(limit or MAX_LIST)),
                mode=str(mode or ""),
                include_archived=bool(include_archived))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError,
            sqlite3.Error) as exc:
        logger.debug("Could not list stored sessions: %s", exc)
        return []
    rows: list[dict] = []
    for r in records:
        rows.append({
            "session_id": r.session_id,
            "title": session_store.SessionStore._redact_always(r.title),
            "mode": r.mode,
            "active_branch": r.active_branch,
            "pinned": r.pinned,
            "archived": r.archived,
            "git_branch": r.git_branch,
            "pr_url": session_store.SessionStore._redact_always(r.pr_url),
            "updated_at": r.updated_at,
            "created_at": r.created_at,
        })
    return rows


def _resolve(root, name: str) -> Path | None:
    """Resolve a session filename to a file under the sessions dir. Only the
    basename is used, so a model-supplied path traversal (e.g. ``../../x``) is
    harmless."""
    name = (name or "").strip().strip("`\"'").replace("\\", "/")
    if not name:
        return None
    base = Path(name).name
    if base in ("", ".", ".."):
        return None
    p = session_dir(root) / base
    if p.is_file():
        return p
    # The timestamp may come without the .md suffix.
    if not base.endswith(".md"):
        p = session_dir(root) / (base + ".md")
        if p.is_file():
            return p
    return None


def _task(text: str) -> str:
    """The `**Task:**` line from a session log, or a placeholder.

    An `auto`/`new --complex` goal is written as a two-line Task field: the
    harness's "ORIGINAL USER GOAL (background ...)" preamble, then the goal's
    own first heading. Returning only the preamble lost the real goal in
    session listings and in the consolidation handoff, so skip it and take
    the next non-empty line.
    """
    lines = text.splitlines()
    for i, line in enumerate(lines[:40]):
        if not line.startswith("**Task:**"):
            continue
        task = line[len("**Task:**"):].strip()
        if task.startswith("ORIGINAL USER GOAL"):
            for nxt in lines[i + 1:]:
                if nxt.strip() and not nxt.startswith("**"):
                    task = nxt.strip()
                    break
        return task
    return "(no task recorded)"


def _edit_count(text: str) -> int:
    return sum(1 for line in text.splitlines()
               if line.startswith(("- applied ", "- FAILED ")))


def _read_text(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def recent(root) -> str:
    """List recent session logs with their task and edit count. On a clean
    slate (no source files left) the logs are archived history about a
    deleted project, and a log whose every named file is gone is annotated
    stale -- neither may pass for current state."""
    ps = paths(root)
    if not ps:
        return ("No prior sessions are recorded for this project. Session "
                "logging may be off (`log_sessions = false`).")
    if clean_slate(root):
        return (f"Clean slate: this workspace has no source files left. "
                f"{len(ps)} prior session log(s) are archived history about "
                "a project that was deleted -- they are not current state. "
                "Do not re-create what they describe unless the task asks "
                "for it.")
    shown = ps[:MAX_LIST]
    out = [f"Prior sessions (most recent first; {len(ps)} total):"]
    for p in shown:
        try:
            text = _read_text(p)
        except OSError:
            continue
        n = _edit_count(text)
        tail = f"  [{n} edit(s)]" if n else ""
        stale = ""
        if root is not None:
            files = _session_files(text)
            if files and not any((Path(root) / f).exists() for f in files):
                stale = "  [stale: every file it names was deleted]"
        out.append(f"  {p.name}  {_task(text)}{tail}{stale}")
    if len(ps) > len(shown):
        out.append(f"  ... {len(ps) - len(shown)} older session(s) not shown")
    out.append("[Read one with `sessions` file=<name>, or search all with "
               "pattern=<text>. These are historical records, not current "
               "source -- verify with `read` before editing.]")
    return "\n".join(out)


def read(root, name: str, start: int = 1, end: int = 0,
         max_lines: int = MAX_READ_LINES) -> str:
    """Return numbered lines from one session log."""
    p = _resolve(root, name)
    if p is None:
        return (f"ERROR: no session named '{name}'. Use `sessions` with no "
                "`file` to list the available ones.")
    try:
        lines = _read_text(p).splitlines()
    except OSError as e:
        return f"ERROR: could not read {p.name}: {e}"
    if lines and lines[-1] == "" and len(lines) > 1:
        lines = lines[:-1]

    def _int(value, default):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    start = max(1, _int(start, 1))
    end = _int(end, 0) or len(lines)
    end = min(end, len(lines))
    if start > len(lines):
        return f"ERROR: {p.name} has only {len(lines)} lines."
    if end < start:
        end = min(start + max_lines - 1, len(lines))
    note = ""
    if end - start + 1 > max_lines:
        end = start + max_lines - 1
        note = f"\n[truncated to {max_lines} lines; read again from {end + 1}]"
    width = len(str(end))
    body = "\n".join(f"{i:>{width}} | {ln}"
                     for i, ln in enumerate(lines[start - 1:end], start))
    return (f"{p.name} (session log, not source) lines {start}-{end}:\n"
            f"{body}{note}")


def _compile(query: str) -> tuple[re.Pattern, list[str]]:
    """Compile a query, falling back to literal text like the grep tool."""
    notes: list[str] = []
    needle = query
    try:
        re.compile(query)
    except re.error:
        needle = re.escape(query)
        notes.append("[note: query was not valid regex; searched literally]")
    return re.compile(needle), notes


def search(root, query: str, scope: str = "") -> str:
    """Search session logs and return grouped matching lines."""
    q = (query or "").strip()
    if not q:
        return recent(root)
    ps = paths(root)
    if not ps:
        return "No prior sessions are recorded for this project."
    notes: list[str] = []
    if scope:
        one = _resolve(root, scope)
        if one is not None:
            ps = [one]
        else:
            notes.append(f"[note: '{scope}' is not a session; searched all "
                         f"{len(ps)} session(s)]")

    rx, compile_notes = _compile(q)
    notes += compile_notes

    lines_cache: dict[Path, list[str]] = {}

    def lines_of(p: Path) -> list[str]:
        if p not in lines_cache:
            try:
                lines_cache[p] = _read_text(p).splitlines()
            except OSError:
                lines_cache[p] = []
        return lines_cache[p]

    def scan(rx: re.Pattern) -> list[str]:
        out: list[str] = []
        per_file = max(3, MAX_HITS // 4)
        for p in ps:
            file_hits = 0
            for i, line in enumerate(lines_of(p), 1):
                if not rx.search(line):
                    continue
                if file_hits >= per_file:
                    out.append(f"  {p.name}: [more matches; search this session]")
                    break
                text = line[:200].rstrip()
                cut = " ...[truncated]" if len(line) > 200 else ""
                out.append(f"  {p.name}:{i}: {text}{cut}")
                file_hits += 1
                if len(out) >= MAX_HITS:
                    out.append(f"  [stopped at {MAX_HITS} hits; narrow the query]")
                    return out
        return out

    hits = scan(rx)
    if not hits:
        hits = scan(re.compile(rx.pattern, re.IGNORECASE))
        if hits:
            notes.append("[note: no case-sensitive matches; retried "
                         "case-insensitively]")
    note_text = ("\n".join(notes) + "\n") if notes else ""
    if not hits:
        return note_text + f"No session matches for /{q}/."
    return (note_text
            + "[Session logs are historical. Verify current code with `read` "
              "or `grep` before editing.]\n"
            + "\n".join(hits))


# --------------------------------------------------- export and history views
_EDIT_RE = re.compile(r"^- (applied|FAILED) `([^`]+)`:?\s*(.*)$")
_SECTIONS = ("Lookups", "Response", "Edits")


def resolve_ref(root, ref: str = "last") -> Path | None:
    """The session log a reference names; `last` (or empty) is the newest."""
    name = (ref or "").strip()
    if not name or name.lower() == "last":
        ps = paths(root)
        return ps[0] if ps else None
    return _resolve(root, name)


def parse(text: str) -> dict:
    """The parts of one session log: task, lookups, response and edit records.
    Only the known section headings split the log, so a `## heading` inside a
    model reply stays part of the reply."""
    sections: dict[str, list[str]] = {}
    cur = ""
    for line in text.splitlines():
        if line.startswith("## "):
            head = line[3:].strip()
            if head in _SECTIONS or head.startswith("Raw reply"):
                cur = head if head in _SECTIONS else "Raw"
                sections.setdefault(cur, [])
                continue
        sections.setdefault(cur, []).append(line)
    lookups = [ln[2:].strip() for ln in sections.get("Lookups", [])
               if ln.startswith("- ")]
    edits = []
    for ln in sections.get("Edits", []):
        m = _EDIT_RE.match(ln)
        if m:
            edits.append({"status": m.group(1), "file": m.group(2),
                          "message": m.group(3).strip()})
    return {
        "task": _task(text),
        "lookups": [x for x in lookups if x != "(none)"],
        "response": "\n".join(sections.get("Response", [])).strip(),
        "edits": edits,
    }


def usage_totals(root) -> dict:
    """LLM call counts, tokens and cost summed from the project's event logs.
    Numbers only, plus model names passed through the redaction pipeline."""
    from . import events
    from .export import scrub
    totals = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
              "cost": 0.0, "models": []}
    if root is None:
        return totals
    models: set[str] = set()
    for rec in events.load(root, limit_files=10_000):
        if rec.get("kind") != "call":
            continue
        totals["calls"] += 1
        totals["prompt_tokens"] += int(rec.get("prompt_tokens") or 0)
        totals["completion_tokens"] += int(rec.get("completion_tokens") or 0)
        totals["cost"] += float(rec.get("cost") or 0.0)
        if rec.get("model"):
            models.add(str(rec["model"]))
    totals["cost"] = round(totals["cost"], 6)
    totals["models"] = sorted(scrub(m) for m in models)
    return totals


def timeline(root, *, limit: int = 0, query: str = "") -> list[dict]:
    """Session logs and checkpoints as one list, newest first, redacted.
    `query` keeps rows whose kind, id, title or detail contain it (case
    insensitive); `limit` keeps the newest N (0 keeps all)."""
    from . import checkpoints
    from .export import scrub
    rows: list[dict] = []
    for p in paths(root):
        try:
            text = _read_text(p)
        except OSError:
            continue
        rows.append({"kind": "session", "time": p.stem, "id": p.name,
                     "title": _task(text),
                     "detail": f"{_edit_count(text)} edit(s)"})
    if root is not None:
        try:
            cps = checkpoints.list_checkpoints(root)
        except (OSError, ValueError, checkpoints.CheckpointError):
            cps = []
        for cp in cps:
            rows.append({
                "kind": "checkpoint",
                "time": str(cp.get("timestamp") or ""),
                "id": str(cp.get("id") or ""),
                "title": str(cp.get("label") or cp.get("mode") or ""),
                "detail": f"{int(cp.get('changed_file_count') or 0)} changed file(s)",
            })
    for row in rows:
        for key in ("id", "title", "detail"):
            row[key] = scrub(row[key])

    def _key(row: dict) -> str:
        return re.sub(r"\D", "", row["time"])[:14].ljust(14, "0")

    rows.sort(key=_key, reverse=True)
    q = (query or "").strip().lower()
    if q:
        rows = [r for r in rows if q in " ".join(
            (r["kind"], r["id"], r["title"], r["detail"])).lower()]
    if limit > 0:
        rows = rows[:limit]
    return rows
