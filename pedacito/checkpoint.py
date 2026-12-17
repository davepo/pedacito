"""Read-only migration adapter over legacy conversation checkpoints.

    from . import checkpoint
    cp = checkpoint.latest(root, "chat")
    print(checkpoint.render(cp))
    checkpoint.import_legacy(root)          # read legacy files -> SessionStore

The legacy conversation checkpoints (`.pedacito/checkpoints/*.json`) written by
older releases are now a historical record. `SessionStore` (``session_store``)
is the single source of truth for conversation history; this module only reads
the legacy files and re-records them there via `import_legacy` /
`import_into_store`. `load` / `latest` / `paths` / `render` / `render_list`
remain as read-only views over the legacy files for the few callers and tests
that still consume them, and `save` is retained for backwards compatibility
(the CLI already mirrors every run into `SessionStore` independently, so a
legacy checkpoint is never the authoritative write).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import fileio, memory, safety, workspace
from .index import state_dir

CHECKPOINT_DIR = "checkpoints"
VERSION = 1


def _dir(root) -> Path:
    return state_dir(Path(root), CHECKPOINT_DIR)


def _safe_cmd(cmd: str) -> str:
    return "".join(c for c in (cmd or "task").lower()
                   if c.isalnum() or c in "-_") or "task"


def save(root, cmd: str, task: str, messages, reply: str,
         cfg=None, extra: dict | None = None,
         obligations: list | None = None) -> Path | None:
    """Write one checkpoint. Returns its path, or None when session logging is
    disabled. Existing files are never overwritten (a numeric suffix is added).

    `obligations` (WP06) records the explicit outstanding obligations of the
    finished task -- requirement rows the run ended without reaching a final
    verified state -- so a continuation can honour them without re-mining the
    prior transcript. Accepts dicts or plain strings."""
    if cfg is not None and not getattr(cfg, "log_sessions", True):
        return None
    root = Path(root).resolve()
    d = _dir(root)
    d.mkdir(parents=True, exist_ok=True)
    stamp = workspace.stamp()
    path = d / f"{stamp}-{_safe_cmd(cmd)}.json"
    n = 2
    while path.exists():
        path = d / f"{stamp}-{_safe_cmd(cmd)}-{n}.json"
        n += 1
    redact = bool(getattr(cfg, "redact_secrets", True)) if cfg else False

    def clean(text) -> str:
        text = str(text or "")
        return safety.scrub(text) if redact else text

    msgs = []
    for m in list(messages or [])[-60:]:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, list):
            content = "\n".join(
                str(p.get("text") or "") for p in content
                if isinstance(p, dict))
        msgs.append({"role": str(m.get("role") or ""),
                     "content": clean(content)[:6000]})
    rec = {
        "version": VERSION,
        "cmd": cmd,
        "task": clean(task)[:4000],
        "model": getattr(cfg, "model", "") if cfg else "",
        "profile": getattr(cfg, "active_profile", "") if cfg else "",
        "ts": time.time(),
        "messages": msgs,
        "reply": clean(reply)[:20000],
    }
    if obligations:
        rows = []
        for item in list(obligations):
            if isinstance(item, dict):
                text = str(item.get("text") or item.get("requirement")
                           or "").strip()
                if not text:
                    continue
                row = dict(item)
                row["text"] = clean(text)[:400]
                rows.append(row)
            elif isinstance(item, str) and item.strip():
                rows.append({"text": clean(item.strip())[:400]})
        if rows:
            rec["outstanding_obligations"] = rows
    if extra:
        for k, v in extra.items():
            if isinstance(v, (str, int, float, bool, list, dict)) or v is None:
                rec[k] = v
    fileio.write_bytes(
        path, json.dumps(rec, indent=1, ensure_ascii=False).encode("utf-8"))
    return path


def paths(root, cmd: str = "") -> list[Path]:
    """Checkpoint files, newest first; optionally filtered by command."""
    d = _dir(Path(root))
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.json"), reverse=True):
        # `.pedacito/checkpoints/index.json` belongs to the time-travel tree
        # (pedacito.checkpoints), not to conversation checkpoints.
        if p.name == "index.json":
            continue
        if not cmd:
            out.append(p)
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if rec.get("cmd") == cmd:
            out.append(p)
    return out


def load(root, name: str = "") -> dict | None:
    """Load a named checkpoint (basename only) or the newest one."""
    root = Path(root).resolve()
    if name:
        base = Path(str(name)).name
        if base == "index.json":
            return None
        p = _dir(root) / base
        if not p.is_file() and not base.endswith(".json"):
            p = _dir(root) / (base + ".json")
    else:
        found = paths(root)
        p = found[0] if found else None
    if p is None or not p.is_file():
        return None
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("version") != VERSION:
        return None
    rec["_path"] = str(p)
    return rec


def latest(root, cmd: str = "") -> dict | None:
    """Newest checkpoint, optionally for one command (`ask` / `chat`)."""
    found = paths(root, cmd)
    return load(root, found[0].name) if found else None


def outstanding_obligations(cp: dict | None) -> list[dict]:
    """The explicit outstanding obligations recorded in a checkpoint (WP06).

    Normalised rows a continuation can hand to
    ``verify.RequirementTracker.record_outstanding_obligations`` so the prior
    session's unfinished work stays explicit instead of being re-mined from
    the transcript. Records that carry none return an empty list."""
    rows: list[dict] = []
    for item in (cp or {}).get("outstanding_obligations") or ():
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("requirement")
                       or "").strip()
            if text:
                row = dict(item)
                row["text"] = text
                rows.append(row)
        elif isinstance(item, str) and item.strip():
            rows.append({"text": item.strip()})
    return rows


def render(cp: dict | None, max_chars: int = 3000) -> str:
    """Compact continuation context: the prior task, reply, and the last few
    conversation turns. Empty for a missing checkpoint.

    WP06 (R10): the whole block is wrapped in explicit prior-context markers
    (``PRIOR_CONTEXT_START`` / ``PRIOR_CONTEXT_END`` of
    ``verify.requirements``) so requirement extraction can tell historical
    transcript text apart from the current user instructions. Both markers
    survive truncation, and the task-precedence rule stays last (D3): the
    current task outranks whatever the prior conversation says was done."""
    if not cp:
        return ""
    from .verify.requirements import PRIOR_CONTEXT_END, PRIOR_CONTEXT_START
    bits = [("PRIOR CONVERSATION (resume/continue; verify current source "
             "before editing):")]
    if cp.get("task"):
        bits.append("Previous task: " + str(cp["task"]))
    reply = str(cp.get("reply") or "").strip()
    if reply:
        bits.append("Previous reply:\n" + reply)
    # The last few turns add continuity without replaying a huge transcript.
    turns = []
    for m in (cp.get("messages") or [])[-6:]:
        role = str(m.get("role") or "?")
        text = str(m.get("content") or "").strip()
        if not text:
            continue
        if len(text) > 700:
            text = text[:700] + "..."
        turns.append(f"[{role}] {text}")
    if turns:
        bits.append("Recent turns:\n" + "\n".join(turns))
    # WP06 (R05): the prior session's explicit outstanding obligations ride
    # along as prior context -- the continuation honours them or the current
    # task supersedes them; it never has to re-derive them from the transcript.
    obligations = outstanding_obligations(cp)
    if obligations:
        lines = ["- " + str(ob.get("text") or "")
                 for ob in obligations if str(ob.get("text") or "").strip()]
        if lines:
            bits.append("Outstanding obligations from the prior session "
                        "(still to honour unless the current task supersedes "
                        "them):\n" + "\n".join(lines))
    text = "\n\n".join(bits).strip()
    limit = max(300, int(max_chars or 3000))
    # Budget the delimited block so BOTH markers always survive truncation:
    # the body is clipped inside the markers, and the precedence rule is
    # appended after them (D3).
    overhead = len(PRIOR_CONTEXT_START) + len(PRIOR_CONTEXT_END) + 4
    body_limit = max(200, limit - overhead)
    if len(text) > body_limit:
        suffix = "\n[... checkpoint truncated ...]"
        text = text[:max(0, body_limit - len(suffix))].rstrip() + suffix
    # Appended AFTER truncation so the precedence rule always survives: the
    # current task outranks whatever the prior conversation says was done.
    return (PRIOR_CONTEXT_START + "\n" + text + "\n" + PRIOR_CONTEXT_END
            + "\n\n" + memory.TASK_PRECEDENCE_RULE)


def render_list(root, limit: int = 10) -> str:
    """Human-readable list of recent checkpoints."""
    found = paths(root)[:max(1, int(limit or 10))]
    if not found:
        return ("No conversation checkpoints. They are written after "
                "`ask`/`chat` tasks when log_sessions is on.")
    lines = []
    for p in found:
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        task = str(rec.get("task") or "").splitlines()[0][:80]
        lines.append(f"{p.name:<34} {rec.get('cmd', '?'):<5} {task}")
    return "\n".join(lines)


# ---------------------------------------------------- read-only migration
# The legacy checkpoint files are only ever read here; the durable re-record
# goes through `SessionStore.import_legacy_checkpoint` (the single source of
# truth). Nothing under `.pedacito/checkpoints/` is modified by these helpers.

# Keys carried from a legacy checkpoint record into the imported session's
# metadata, so task-result flags (`steps`, `applied`, ...) survive the move.
_LEGACY_META_SKIP = frozenset({"version", "task", "messages", "reply", "_path"})


def _legacy_metadata(cp: dict) -> dict:
    """The non-conversation fields of a legacy checkpoint, for the store."""
    meta: dict = {}
    for key, value in (cp or {}).items():
        if key in _LEGACY_META_SKIP:
            continue
        if isinstance(value, (str, int, float, bool, list, dict)) or value is None:
            meta[key] = value
    return meta


def import_into_store(store, cp: dict | None, *, mode: str = "") -> str:
    """Re-record one loaded legacy checkpoint (`load`/`latest` shape) into a
    `SessionStore`. Read-only over the legacy file: only the store is written.

    Returns the created session id (``""`` when nothing was recorded)."""
    from .session_store import SessionStore
    if not isinstance(store, SessionStore) or not isinstance(cp, dict):
        return ""
    return store.import_legacy_checkpoint(
        task=str(cp.get("task") or ""),
        reply=str(cp.get("reply") or ""),
        messages=[m for m in (cp.get("messages") or []) if isinstance(m, dict)],
        mode=str(mode or cp.get("cmd") or "ask"),
        model=str(cp.get("model") or ""),
        profile=str(cp.get("profile") or ""),
        metadata=_legacy_metadata(cp),
    ).session_id


def import_legacy(root, store=None, cmd: str = "") -> dict:
    """Import legacy conversation checkpoints into a `SessionStore`.

    Reads the legacy ``.pedacito/checkpoints/*.json`` files (optionally
    filtered by ``cmd``) and re-records each as a `SessionStore` session +
    turns, oldest first so the newest checkpoint ends up the store's latest
    session. Read-only over the legacy files. Returns
    ``{"imported": <n>, "session_ids": [...]}``.
    """
    from .session_store import SessionStore
    owns = store is None
    if owns:
        store = SessionStore(root)
    try:
        imported: list[str] = []
        for p in reversed(paths(root, cmd)):
            cp = load(root, p.name)
            if not cp:
                continue
            sid = import_into_store(store, cp, mode=cmd)
            if sid:
                imported.append(sid)
        return {"imported": len(imported), "session_ids": imported}
    finally:
        if owns:
            store.close()
