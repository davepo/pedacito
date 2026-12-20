"""Bounded, local-only per-action telemetry (WP-9630 / A4-TELEMETRY).

The recorder is an opt-in, per-run in-memory ledger of observable actions.
It is deliberately independent of the model conversation: attaching a
recorder never changes prompts, messages, tool schemas or cache prefixes.

Schema ``pedacito.actions.v1`` records one bounded entry per logical action
with real wall-clock and monotonic timestamps taken at the dispatch / apply
boundary and again at observation. Raw prompts, hidden reasoning, tool outputs,
diffs, environment values and full raw replies are never stored here; targets
are redacted workspace-relative tokens and strings are capped.

Only the Python standard library and Pedacito's own redaction helpers are used.
Nothing is sent anywhere.
"""
from __future__ import annotations

import hashlib
import json
import math
import posixpath
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import safety, security

SCHEMA_VERSION = "pedacito.actions.v1"

MAX_ENTRIES = 192
MAX_STRING = 240
MAX_TARGETS = 20
MAX_META_KEYS = 16
MAX_SERIALIZED_BYTES = 64 * 1024
MAX_REPLY_PREVIEW = 2000
MAX_REPLIES = 8
MAX_CHANGED = 200

USEFUL_KINDS = frozenset({"lookup", "test_repro", "edit", "reply_citation"})

_LOOKUP_ACTIONS = frozenset({
    "read", "read_file", "grep", "search", "find", "glob", "list", "ls",
    "outline", "context", "symbol", "symbols", "definition", "references",
    "callers", "index", "map", "inspect", "git_status", "git_diff", "git_log",
    "diff", "api", "docs", "fetch", "fetch_url", "web_search", "lookup",
    "diagnose", "sessions", "memory", "skill", "recipe", "change_impact",
    "failure_extraction", "completion_evidence",
})
_EDIT_ACTIONS = frozenset({
    "edit", "edit_file", "write", "write_file", "patch", "apply", "replace",
    "create", "create_file", "modify", "delete", "delete_file", "rename",
    "move", "codemod", "append",
})
_TEST_ACTIONS = frozenset({
    "run_test", "test", "pytest", "repro", "test_repro",
})
_TEST_TOKENS = ("pytest", "unittest", "npm test", "cargo test", "go test",
                "vitest", "jest", "test_", "run_test", "python -m pytest")

_HOME_RE = (
    re.compile(r"(?<![A-Za-z0-9])/(?:home|Users)/[^/\s'\"`]+"),
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\Users\\[^\\\s'\"`]+",
               re.IGNORECASE),
    re.compile(r"(?<![\w.])/root(?=/|\b)"),
)

_DENIED_META_PARTS = (
    "prompt", "reasoning", "thinking", "output", "observation", "obs_",
    "diff", "content", "raw", "reply", "env", "environ", "secret",
    "password", "token", "stdout", "stderr", "message", "text", "command",
    "args", "arguments", "code", "query", "body", "patch", "trace", "context",
)
_ALLOWED_SCALARS = (bool, int, float, str)

_UNSET = object()


def _now_pair() -> tuple[float, float]:
    return float(time.time()), float(time.monotonic())


def scrub_text(text: Any, *, root: Any = None, cap: int = MAX_STRING) -> str:
    """Redact and cap one string; never returns an absolute home path.

    Uses both existing canonical redactors (``safety.scrub`` and
    ``security.redact_secrets_in_text``) and then strips home-directory
    prefixes. Secret-shaped values are masked before capping so a cut cannot
    leave half a secret behind.
    """
    raw = "" if text is None else str(text)
    out = raw
    try:
        out = safety.scrub(out)
    except Exception:
        pass
    try:
        out = security.redact_secrets_in_text(out)
    except Exception:
        pass
    try:
        home = str(Path.home())
        if home and home not in ("/", "\\"):
            out = out.replace(home, "~")
    except Exception:
        pass
    for pat in _HOME_RE:
        out = pat.sub("~", out)
    limit = max(1, int(cap or MAX_STRING))
    if len(out) > limit:
        out = out[:limit]
    return out


def normalize_target(value: Any, *, root: Any = None,
                     cap: int = MAX_STRING) -> str | None:
    """Redact one target; absolute paths under ``root`` become relative."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if root is not None:
        try:
            p = Path(raw)
            if p.is_absolute():
                rel = p.resolve(strict=False).relative_to(
                    Path(root).resolve(strict=False)).as_posix()
                out = scrub_text(rel, root=root, cap=cap)
                return out or None
        except Exception:
            pass
    out = scrub_text(raw, root=root, cap=cap)
    return out or None


def normalize_targets(values: Any, *, root: Any = None,
                      limit: int = MAX_TARGETS) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes, Path)):
        values = [values]
    out: list[str] = []
    seen: set[str] = set()
    try:
        seq = list(values)
    except TypeError:
        seq = [values]
    for item in seq:
        if item is None:
            continue
        t = normalize_target(item, root=root)
        if t and t not in seen:
            seen.add(t)
            out.append(t)
            if len(out) >= max(1, int(limit or MAX_TARGETS)):
                break
    return out


def relative_paths(root: Any, paths: Iterable[Any]) -> list[str]:
    """Bounded, redacted workspace-relative paths (absolute/home paths never leak)."""
    out: list[str] = []
    seen: set[str] = set()
    root_path = None
    if root is not None:
        try:
            root_path = Path(root).resolve(strict=False)
        except Exception:
            root_path = None
    for item in paths or ():
        if item is None:
            continue
        raw = str(item).strip()
        if not raw:
            continue
        rel = ""
        p = Path(raw)
        try:
            if p.is_absolute():
                if root_path is None:
                    continue
                rel = p.resolve(strict=False).relative_to(root_path).as_posix()
            else:
                rel = raw.replace("\\", "/")
                if re.match(r"^[A-Za-z]:", rel):
                    continue
                rel = posixpath.normpath(rel)
                if rel in (".", "") or rel.startswith("../") or rel == "..":
                    continue
        except Exception:
            continue
        rel = scrub_text(rel, root=root, cap=MAX_STRING)
        if rel and rel not in seen:
            seen.add(rel)
            out.append(rel)
            if len(out) >= MAX_CHANGED:
                break
    return out


def reply_preview(text: Any, *, root: Any = None,
                  limit: int = MAX_REPLY_PREVIEW) -> tuple[str, str, int, bool]:
    """Return ``(preview, sha256, chars, truncated)`` for one reply.

    The hash and char count describe the complete reply, while the preview is
    redacted and bounded. The full raw reply is never embedded.
    """
    raw = "" if text is None else str(text)
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()
    chars = len(raw)
    cap = max(1, int(limit or MAX_REPLY_PREVIEW))
    clean = scrub_text(raw, root=root, cap=cap)
    if len(raw) > cap:
        # Redaction can shorten the text; always keep the preview bounded.
        clean = clean[:cap]
    return clean, digest, chars, len(raw) > cap


def _clean_meta_key(key: Any) -> str:
    text = scrub_text(key, cap=48).strip().lower()
    text = re.sub(r"[^a-z0-9_]+", "_", text).strip("_")
    return text[:40]


def _sanitize_meta(meta: Any, *, root: Any = None) -> dict:
    if not isinstance(meta, dict):
        return {}
    out: dict = {}
    for key, value in meta.items():
        k = _clean_meta_key(key)
        if not k or k in out:
            continue
        if any(part in k for part in _DENIED_META_PARTS):
            continue
        if value is None or isinstance(value, bool):
            out[k] = value
        elif isinstance(value, int):
            out[k] = int(value)
        elif isinstance(value, float):
            out[k] = float(value) if math.isfinite(value) else None
        elif isinstance(value, str):
            out[k] = scrub_text(value, root=root, cap=MAX_STRING)
        elif isinstance(value, (list, tuple)):
            vals = []
            for item in list(value)[:8]:
                if item is None or isinstance(item, bool):
                    vals.append(item)
                elif isinstance(item, int):
                    vals.append(int(item))
                elif isinstance(item, float):
                    vals.append(float(item) if math.isfinite(item) else None)
                elif isinstance(item, str):
                    vals.append(scrub_text(item, root=root, cap=120))
            out[k] = vals
        # Nested mappings and arbitrary objects are intentionally dropped:
        # metadata is scalar/flag-shaped only.
        if len(out) >= MAX_META_KEYS:
            break
    return out


def _entry_sort_key(entry: dict) -> tuple:
    return (
        float(entry.get("start_epoch") or 0.0),
        float(entry.get("start_mono") or 0.0),
        int(entry.get("seq") or 0),
    )


def default_classifier(action: str, task_ctx: dict | None = None) -> str | None:
    """Default useful-action taxonomy (mirrors autopsy conventions).

    ``action`` is the raw action name; ``task_ctx`` carries the entry fields so
    a custom frozen classifier can make its own decision without string
    parsing. Rejected/malformed/dry-run actions are never useful.
    """
    ctx = task_ctx if isinstance(task_ctx, dict) else {}
    meta = ctx.get("meta") if isinstance(ctx.get("meta"), dict) else {}
    if ctx.get("ok") is False:
        return None
    if meta.get("rejected") or meta.get("malformed"):
        return None
    if meta.get("cached") or meta.get("duplicate"):
        return None
    if meta.get("dry_run"):
        return None
    act = str(action or ctx.get("action") or "").strip().lower()
    if not act:
        return None
    if act in ("reply", "finish"):
        citation = meta.get("citation", ctx.get("citation"))
        if citation is False:
            return None
        return "reply_citation"
    if act in _EDIT_ACTIONS:
        try:
            if int(meta.get("gate_errors") or 0) > 0:
                return None
        except (TypeError, ValueError):
            pass
        return "edit"
    if act in _TEST_ACTIONS:
        return "test_repro"
    if act in ("run", "shell", "run_command"):
        target = str(ctx.get("target") or meta.get("command") or "").lower()
        if meta.get("test_like") or any(tok in target for tok in _TEST_TOKENS):
            return "test_repro"
        return None
    if act in _LOOKUP_ACTIONS:
        return "lookup"
    return None


def classify(cls: Callable[[str, dict], str | None] | None, action: str,
             ctx: dict) -> str | None:
    if cls is None:
        return default_classifier(action, ctx)
    try:
        value = cls(action, ctx)
    except Exception:
        return None
    if value is None:
        return None
    if isinstance(value, str):
        norm = value.strip().lower()
        aliases = {"read": "lookup", "test": "test_repro"}
        norm = aliases.get(norm, norm)
        return norm[:40] or None
    return None


@dataclass
class ActionHandle:
    """A started action; ``finish`` is idempotent and thread-safe."""

    recorder: "ActionRecorder | None" = None
    seq: int = 0
    action_id: str = ""
    start_epoch: float = 0.0
    start_mono: float = 0.0
    fields: dict = field(default_factory=dict)
    _done: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def finish(self, *, ok: bool = True, target: Any = _UNSET,
               targets: Any = _UNSET, useful_kind: Any = _UNSET,
               meta: dict | None = None, end_epoch: float | None = None,
               end_mono: float | None = None, citation: Any = _UNSET,
               error: Any = None) -> dict | None:
        with self._lock:
            if self._done:
                return None
            self._done = True
        if self.recorder is None:
            return None
        extra_meta = dict(self.fields.get("meta") or {})
        if meta:
            extra_meta.update(meta)
        if error is not None:
            extra_meta.setdefault("error", bool(error))
        if citation is not _UNSET:
            extra_meta["citation"] = bool(citation)
        return self.recorder._commit(
            handle=self,
            ok=bool(ok),
            target=None if target is _UNSET else target,
            targets=None if targets is _UNSET else targets,
            useful_kind=useful_kind,
            meta=extra_meta,
            end_epoch=end_epoch,
            end_mono=end_mono,
        )

    def __enter__(self) -> "ActionHandle":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self.finish(ok=True)
        else:
            self.finish(ok=False)
        return False


class ActionRecorder:
    """Thread-safe bounded action ledger for one task/run (local-only)."""

    def __init__(self, root: Any = None, *, classifier: Any = None,
                 root_task_id: str = "", task_ctx: dict | None = None,
                 max_entries: int = MAX_ENTRIES,
                 max_serialized_bytes: int = MAX_SERIALIZED_BYTES,
                 max_string: int = MAX_STRING,
                 reply_preview_chars: int = MAX_REPLY_PREVIEW,
                 enabled: bool = True):
        self.root = root
        self.enabled = bool(enabled)
        self.classifier = classifier if callable(classifier) else None
        self.root_task_id = str(root_task_id or "")
        self._task_ctx: dict = dict(task_ctx or {})
        self.max_entries = max(1, int(max_entries or MAX_ENTRIES))
        self.max_serialized_bytes = max(256, int(
            max_serialized_bytes or MAX_SERIALIZED_BYTES))
        self.max_string = max(32, int(max_string or MAX_STRING))
        self.reply_preview_chars = max(64, int(
            reply_preview_chars or MAX_REPLY_PREVIEW))
        self._lock = threading.RLock()
        self._seq = 0
        self._entries: list[dict] = []
        self._dropped = 0
        self._truncated = False
        self._replies: list[dict] = []
        self._task_started_epoch: float | None = None
        self._task_started_mono: float | None = None
        self._task_finished_epoch: float | None = None
        self._task_finished_mono: float | None = None
        self._first_useful_seq: int | None = None
        self._first_useful_entry: dict | None = None

    # ------------------------------------------------------------- clocks
    def set_task_start(self, epoch: float | None = None,
                       mono: float | None = None) -> tuple[float, float]:
        now_e, now_m = _now_pair()
        e = now_e if epoch is None else float(epoch)
        m = now_m if mono is None else float(mono)
        with self._lock:
            self._task_started_epoch = e
            self._task_started_mono = m
        return e, m

    def mark_task_start(self, epoch: float | None = None,
                        mono: float | None = None) -> tuple[float, float]:
        """Set the task start only when none was recorded yet."""
        with self._lock:
            if self._task_started_epoch is not None \
                    and self._task_started_mono is not None:
                return self._task_started_epoch, self._task_started_mono
        return self.set_task_start(epoch, mono)

    def mark_task_finished(self, epoch: float | None = None,
                           mono: float | None = None) -> tuple[float, float]:
        now_e, now_m = _now_pair()
        e = now_e if epoch is None else float(epoch)
        m = now_m if mono is None else float(mono)
        with self._lock:
            self._task_finished_epoch = e
            self._task_finished_mono = m
        return e, m

    def timestamps(self, *, finished: bool = False) -> dict:
        with self._lock:
            if finished and (self._task_finished_epoch is None
                             or self._task_finished_mono is None):
                now_e, now_m = _now_pair()
                self._task_finished_epoch = now_e
                self._task_finished_mono = now_m
            return {
                "task_started_epoch": self._task_started_epoch,
                "task_started_mono": self._task_started_mono,
                "task_finished_epoch": self._task_finished_epoch,
                "task_finished_mono": self._task_finished_mono,
            }

    def set_task_context(self, **ctx) -> None:
        with self._lock:
            self._task_ctx.update(ctx)

    def update_scope(self, **fields) -> None:
        with self._lock:
            for key in ("role", "child_id", "parent_action_id", "source"):
                if key in fields and fields[key] is not None:
                    self._task_ctx[key] = fields[key]

    # --------------------------------------------------------------- record
    def begin(self, *, phase: str, action: str,
              source: str = "two_phase", role: Any = None,
              target: Any = None, targets: Any = None,
              root_task_id: str | None = None, attempt_id: Any = None,
              child_id: Any = None, parent_action_id: Any = None,
              meta: dict | None = None, start_epoch: float | None = None,
              start_mono: float | None = None,
              task_ctx: dict | None = None) -> ActionHandle:
        now_e, now_m = _now_pair()
        e = now_e if start_epoch is None else float(start_epoch)
        m = now_m if start_mono is None else float(start_mono)
        if not self.enabled:
            return ActionHandle(recorder=None)
        with self._lock:
            self._seq += 1
            seq = self._seq
        fields = {
            "phase": phase, "action": action, "source": source,
            "role": role, "target": target, "targets": targets,
            "root_task_id": root_task_id, "attempt_id": attempt_id,
            "child_id": child_id, "parent_action_id": parent_action_id,
            "meta": dict(meta or {}),
            "task_ctx": dict(task_ctx or {}),
        }
        return ActionHandle(recorder=self, seq=seq, action_id=str(seq),
                            start_epoch=e, start_mono=m, fields=fields)

    def _commit(self, *, handle: ActionHandle, ok: bool,
                target: Any, targets: Any,
                useful_kind: Any = _UNSET, meta: dict | None = None,
                end_epoch: float | None = None,
                end_mono: float | None = None) -> dict | None:
        if not self.enabled:
            return None
        fields = handle.fields
        now_e, now_m = _now_pair()
        ee = now_e if end_epoch is None else float(end_epoch)
        em = now_m if end_mono is None else float(end_mono)
        start_e = float(handle.start_epoch)
        start_m = float(handle.start_mono)
        if ee < start_e and end_epoch is not None:
            ee = start_e
        if em < start_m and end_mono is not None:
            em = start_m
        duration = max(0.0, round(em - start_m, 6))
        merged_meta = dict(fields.get("meta") or {})
        if meta:
            merged_meta.update(meta)
        clean_meta = _sanitize_meta(merged_meta, root=self.root)

        tgt = (fields.get("target") if target is None else target)
        tgt_norm = normalize_target(tgt, root=self.root,
                                    cap=self.max_string)
        tgts_src = fields.get("targets") if targets is None else targets
        tgts = normalize_targets(tgts_src, root=self.root)
        if tgt_norm is None and tgts:
            tgt_norm = tgts[0]
        if tgt_norm and tgt_norm not in tgts:
            tgts = [tgt_norm] + tgts
            tgts = tgts[:MAX_TARGETS]

        role = fields.get("role") or self._task_ctx.get("role") or "worker"
        source = fields.get("source") or self._task_ctx.get("source") \
            or "two_phase"
        root_task_id = (str(fields.get("root_task_id") or "").strip()
                        or self.root_task_id
                        or str(self._task_ctx.get("root_task_id") or ""))
        attempt_id = fields.get("attempt_id")
        if attempt_id is None:
            attempt_id = self._task_ctx.get("attempt_id")
        child_id = fields.get("child_id")
        if child_id is None:
            child_id = self._task_ctx.get("child_id")
        parent_action_id = fields.get("parent_action_id")
        if parent_action_id is None:
            parent_action_id = self._task_ctx.get("parent_action_id")

        ctx = {
            "phase": str(fields.get("phase") or ""),
            "action": str(fields.get("action") or ""),
            "source": str(source),
            "role": str(role),
            "target": tgt_norm,
            "targets": list(tgts),
            "ok": bool(ok),
            "meta": dict(clean_meta),
            "root_task_id": root_task_id,
            "attempt_id": (str(attempt_id)
                           if attempt_id not in (None, "") else None),
            "child_id": (str(child_id)
                         if child_id not in (None, "") else None),
            "parent_action_id": (str(parent_action_id)
                                 if parent_action_id not in (None, "")
                                 else None),
        }
        ctx.update(self._task_ctx)
        ctx.update(fields.get("task_ctx") or {})
        if useful_kind is _UNSET:
            useful = classify(self.classifier,
                              str(fields.get("action") or ""), ctx)
        else:
            useful = _norm_useful(useful_kind)
        if not ok:
            useful = None
        if clean_meta.get("citation") is False and useful == "reply_citation":
            useful = None

        entry = {
            "seq": int(handle.seq),
            "start_epoch": start_e,
            "end_epoch": ee,
            "start_mono": start_m,
            "end_mono": em,
            "duration_s": duration,
            "phase": scrub_text(fields.get("phase") or "", cap=48),
            "action": scrub_text(fields.get("action") or "", cap=64),
            "source": scrub_text(source, cap=32),
            "role": scrub_text(role, cap=32) or "worker",
            "target": tgt_norm,
            "targets": tgts,
            "ok": bool(ok),
            "useful_kind": useful,
            "root_task_id": scrub_text(root_task_id, cap=120) or None,
            "attempt_id": (scrub_text(attempt_id, cap=64)
                           if attempt_id not in (None, "") else None),
            "child_id": (scrub_text(child_id, cap=64)
                         if child_id not in (None, "") else None),
            "parent_action_id": (scrub_text(parent_action_id, cap=64)
                                 if parent_action_id not in (None, "")
                                 else None),
            "meta": clean_meta,
        }
        with self._lock:
            if useful is not None and (
                    self._first_useful_entry is None
                    or _entry_sort_key(entry)
                    < _entry_sort_key(self._first_useful_entry)):
                self._first_useful_seq = entry["seq"]
                self._first_useful_entry = dict(entry)
            self._store_entry_locked(entry)
        return dict(entry)

    def record(self, *, phase: str, action: str, ok: bool = True,
               source: str = "two_phase", role: Any = None,
               target: Any = None, targets: Any = None,
               root_task_id: str | None = None, attempt_id: Any = None,
               child_id: Any = None, parent_action_id: Any = None,
               meta: dict | None = None, start_epoch: float | None = None,
               start_mono: float | None = None, end_epoch: float | None = None,
               end_mono: float | None = None,
               useful_kind: Any = _UNSET,
               task_ctx: dict | None = None) -> dict | None:
        h = self.begin(
            phase=phase, action=action, source=source, role=role,
            target=target, targets=targets, root_task_id=root_task_id,
            attempt_id=attempt_id, child_id=child_id,
            parent_action_id=parent_action_id, meta=meta,
            start_epoch=start_epoch, start_mono=start_mono,
            task_ctx=task_ctx)
        if h.recorder is None:
            return None
        return h.finish(ok=ok, useful_kind=useful_kind,
                        end_epoch=end_epoch, end_mono=end_mono)

    log_action = record
    add = record
    start_action = begin

    # ------------------------------------------------------------- storage
    def _serialized_len_locked(self, entries: list[dict]) -> int:
        try:
            blob = json.dumps(entries, ensure_ascii=False,
                              separators=(",", ":"), default=str)
            return len(blob.encode("utf-8"))
        except Exception:
            return self.max_serialized_bytes + 1

    def _store_entry_locked(self, entry: dict) -> None:
        self._entries.append(entry)
        self._entries.sort(key=_entry_sort_key)
        while len(self._entries) > self.max_entries:
            self._entries.pop()       # earliest actions are preserved
            self._dropped += 1
            self._truncated = True
        while len(self._entries) > 1 and \
                self._serialized_len_locked(self._entries) > self.max_serialized_bytes:
            self._entries.pop()
            self._dropped += 1
            self._truncated = True
        if self._entries and \
                self._serialized_len_locked(self._entries) > self.max_serialized_bytes:
            last = self._entries[-1]
            for key, empty in (("targets", []), ("target", None), ("meta", {})):
                if self._serialized_len_locked(self._entries) <= self.max_serialized_bytes:
                    break
                last[key] = empty
            if self._serialized_len_locked(self._entries) > self.max_serialized_bytes:
                self._entries.pop()
                self._dropped += 1
                self._truncated = True

    def _sorted_entries_locked(self) -> list[dict]:
        return sorted(self._entries, key=_entry_sort_key)

    def snapshot(self, *, limit: int | None = None) -> list[dict]:
        """Bounded, redacted copy of all entries in (start, seq) order."""
        with self._lock:
            entries = self._sorted_entries_locked()
            if limit is not None:
                entries = entries[:max(0, int(limit))]
            # Deep-copy via JSON round-trip so callers cannot mutate recorder.
            try:
                return json.loads(json.dumps(entries, ensure_ascii=False,
                                             default=str))
            except Exception:
                return [dict(e) for e in entries]

    def entries(self) -> list[dict]:
        return self.snapshot()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def meta(self) -> dict:
        with self._lock:
            truncated = bool(self._truncated or self._dropped > 0)
            return {
                "schema_version": SCHEMA_VERSION,
                "truncated": truncated,
                "dropped": int(self._dropped),
                "complete": not truncated,
            }

    @property
    def truncated(self) -> bool:
        with self._lock:
            return bool(self._truncated or self._dropped > 0)

    @property
    def dropped(self) -> int:
        with self._lock:
            return int(self._dropped)

    # -------------------------------------------------------------- replies
    def note_reply(self, text: Any, *, root: Any = None,
                   max_chars: int | None = None) -> dict:
        limit = self.reply_preview_chars if max_chars is None else max_chars
        preview, digest, chars, truncated = reply_preview(
            text, root=self.root if root is None else root, limit=limit)
        rec = {
            "preview": preview,
            "sha256": digest,
            "chars": int(chars),
            "truncated": bool(truncated),
        }
        with self._lock:
            if self._replies:
                last = self._replies[-1]
                if (str(last.get("sha256") or "") == digest
                        and int(last.get("chars") or 0) == int(chars)):
                    return dict(last)
            self._replies.append(rec)
            if len(self._replies) > MAX_REPLIES:
                del self._replies[:-MAX_REPLIES]
        return dict(rec)

    def replies_list(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._replies]

    def record_reply(self, text: Any, *, phase: str = "answer",
                     source: str = "two_phase", role: Any = None,
                     start_epoch: float | None = None,
                     start_mono: float | None = None,
                     end_epoch: float | None = None,
                     end_mono: float | None = None,
                     ok: bool = True, citation: Any = None,
                     target: Any = None, meta: dict | None = None,
                     useful_kind: Any = _UNSET,
                     child_id: Any = None,
                     parent_action_id: Any = None,
                     task_kind: str | None = None,
                     task_ctx: dict | None = None,
                     **kwargs) -> dict | None:
        self.note_reply(text)
        m = dict(meta or {})
        if citation is not None:
            m["citation"] = bool(citation)
        tctx = dict(task_ctx or {})
        if task_kind:
            tctx.setdefault("task_kind", task_kind)
        h = self.begin(
            phase=phase, action="reply", source=source, role=role,
            target=target, meta=m, start_epoch=start_epoch,
            start_mono=start_mono, child_id=child_id,
            parent_action_id=parent_action_id, task_ctx=tctx)
        if h.recorder is None:
            return None
        return h.finish(ok=ok, useful_kind=useful_kind,
                        end_epoch=end_epoch, end_mono=end_mono)

    # ---------------------------------------------------- first useful action
    def first_useful_action(self, *, task_start_epoch: float | None = None,
                            task_start_mono: float | None = None) -> dict:
        with self._lock:
            entries = self._sorted_entries_locked()
            marker = (dict(self._first_useful_entry)
                      if isinstance(self._first_useful_entry, dict) else None)
            start_e = (self._task_started_epoch if task_start_epoch is None
                       else float(task_start_epoch))
            start_m = (self._task_started_mono if task_start_mono is None
                       else float(task_start_mono))
        candidates = [entry for entry in entries
                      if entry.get("useful_kind") is not None
                      and entry.get("ok", True)]
        if (marker is not None and marker.get("useful_kind") is not None
                and marker.get("ok", True)):
            candidates.append(marker)
        chosen = (min(candidates, key=_entry_sort_key)
                  if candidates else None)
        if chosen is None:
            flags: list[str] = ["no_useful_action"]
            if start_e is None or start_m is None:
                flags.append("missing_task_start")
            return {
                "kind": None,
                "observed": False,
                "timestamp_epoch": None,
                "timestamp_mono": None,
                "elapsed_s": None,
                "epoch_lower": None,
                "epoch_upper": None,
                "precision": None,
                "action_seq": None,
                "missing_flags": flags,
            }
        kind = str(chosen.get("useful_kind"))
        start_epoch = chosen.get("start_epoch")
        start_mono = chosen.get("start_mono")
        end_epoch = chosen.get("end_epoch")
        end_mono = chosen.get("end_mono")
        flags: list[str] = []
        if start_e is None or start_m is None:
            flags.append("missing_task_start")
        if start_epoch is None or start_mono is None:
            flags.append("missing_action_timestamp")
        bounded = kind == "reply_citation" or str(
            chosen.get("action") or "") in ("reply", "finish")
        meta = chosen.get("meta") if isinstance(chosen.get("meta"), dict) else {}
        if meta.get("precision") == "exact":
            bounded = False

        def _elapsed(mono_val: float | None) -> float | None:
            if mono_val is None or start_m is None:
                return None
            return round(max(0.0, float(mono_val) - float(start_m)), 6)

        if bounded:
            if end_epoch is None or end_mono is None:
                flags.append("missing_end_timestamp")
            if start_epoch is None or end_epoch is None:
                flags.append("missing_reply_bounds")
                return {
                    "kind": kind,
                    "observed": False,
                    "timestamp_epoch": None,
                    "timestamp_mono": None,
                    "elapsed_s": None,
                    "epoch_lower": None,
                    "epoch_upper": None,
                    "precision": None,
                    "action_seq": int(chosen.get("seq") or 0) or None,
                    "missing_flags": flags,
                }
            elapsed = _elapsed(start_mono)
            return {
                "kind": kind,
                "observed": True,
                "timestamp_epoch": float(start_epoch),
                "timestamp_mono": float(start_mono),
                "elapsed_s": elapsed,
                "epoch_lower": float(start_epoch),
                "epoch_upper": float(end_epoch),
                "precision": "bounded",
                "action_seq": int(chosen.get("seq") or 0),
                "missing_flags": flags,
            }
        if start_epoch is None or start_mono is None:
            return {
                "kind": kind,
                "observed": False,
                "timestamp_epoch": None,
                "timestamp_mono": None,
                "elapsed_s": None,
                "epoch_lower": None,
                "epoch_upper": None,
                "precision": None,
                "action_seq": int(chosen.get("seq") or 0) or None,
                "missing_flags": flags,
            }
        elapsed = _elapsed(start_mono)
        return {
            "kind": kind,
            "observed": True,
            "timestamp_epoch": float(start_epoch),
            "timestamp_mono": float(start_mono),
            "elapsed_s": elapsed,
            "epoch_lower": float(start_epoch),
            "epoch_upper": float(start_epoch),
            "precision": "exact",
            "action_seq": int(chosen.get("seq") or 0),
            "missing_flags": flags,
        }


    def to_dict(self) -> dict:
        """JSON-ready snapshot: schema, entries, meta and first-useful marker."""
        return {
            "schema_version": SCHEMA_VERSION,
            "actions": self.snapshot(),
            "meta": self.meta(),
            "first_useful_action": self.first_useful_action(),
        }


def _norm_useful(value: Any) -> str | None:
    if value is _UNSET:
        return None
    if value is None or value is False:
        return None
    if value is True:
        return None
    if isinstance(value, str):
        norm = value.strip().lower()
        if not norm or norm in ("false", "0", "no", "none", "null"):
            return None
        aliases = {"read": "lookup", "test": "test_repro"}
        return aliases.get(norm, norm)[:40]
    return None


# ---------------------------------------------------------------------------
# cfg helpers
# ---------------------------------------------------------------------------
def recorder_for(cfg: Any) -> ActionRecorder | None:
    if cfg is None:
        return None
    try:
        rec = getattr(cfg, "_action_recorder", None)
    except Exception:
        rec = None
    return rec if isinstance(rec, ActionRecorder) else None


def attach(cfg: Any, recorder: ActionRecorder | None) -> ActionRecorder | None:
    if cfg is None:
        return recorder
    try:
        setattr(cfg, "_action_recorder", recorder)
    except Exception:
        pass
    return recorder


def ensure_recorder(cfg: Any, *, root: Any = None, root_task_id: str = "",
                    classifier: Any = None, **kwargs) -> ActionRecorder:
    rec = recorder_for(cfg)
    if rec is not None:
        return rec
    rec = ActionRecorder(root=root, root_task_id=root_task_id,
                         classifier=classifier, **kwargs)
    attach(cfg, rec)
    return rec


def _scope_for(cfg: Any, recorder: ActionRecorder | None) -> dict:
    role = ""
    source = ""
    child_id = None
    parent_action_id = None
    root_task_id = ""
    attempt_id = None
    task_kind = getattr(cfg, "_action_task_kind", "") if cfg is not None else ""
    if cfg is not None:
        role = (getattr(cfg, "_action_role", "")
                or getattr(cfg, "_subagent_role", "") or "")
        source = (getattr(cfg, "_action_source_override", "")
                  or getattr(cfg, "_action_source", "") or "")
        child_id = getattr(cfg, "_action_child_id", None)
        parent_action_id = getattr(cfg, "_action_parent_action_id", None)
        root_task_id = str(getattr(cfg, "_root_task_id", "") or "")
        attempt_id = getattr(cfg, "_attempt_id", None)
        ctx = getattr(cfg, "_task_context", None)
        if ctx is not None:
            if not root_task_id:
                root_task_id = str(getattr(ctx, "root_task_id", "") or "")
            if attempt_id is None:
                attempt_id = getattr(ctx, "attempt_id", None)
    if not role:
        role = "worker"
    if recorder is not None and recorder.root_task_id:
        root_task_id = recorder.root_task_id
    return {
        "role": role,
        "source": source or None,
        "child_id": child_id,
        "parent_action_id": parent_action_id,
        "root_task_id": root_task_id or None,
        "attempt_id": attempt_id,
        "task_kind": task_kind,
    }


def begin(cfg: Any, *, phase: str, action: str,
          source: str | None = None, **kwargs) -> ActionHandle:
    rec = recorder_for(cfg)
    if rec is None:
        return ActionHandle(recorder=None)
    scope = _scope_for(cfg, rec)
    if kwargs.get("role") is None:
        kwargs["role"] = scope["role"]
    if kwargs.get("source") is None:
        kwargs["source"] = source or scope["source"] or "two_phase"
    if kwargs.get("child_id") is None:
        kwargs["child_id"] = scope["child_id"]
    if kwargs.get("parent_action_id") is None:
        kwargs["parent_action_id"] = scope["parent_action_id"]
    if kwargs.get("root_task_id") is None:
        kwargs["root_task_id"] = scope["root_task_id"]
    if kwargs.get("attempt_id") is None:
        kwargs["attempt_id"] = scope["attempt_id"]
    tctx = dict(kwargs.get("task_ctx") or {})
    tctx.setdefault("task_kind", scope["task_kind"])
    kwargs["task_ctx"] = tctx
    return rec.begin(phase=phase, action=action, **kwargs)


def record(cfg: Any, *, phase: str, action: str,
           source: str | None = None, **kwargs) -> dict | None:
    rec = recorder_for(cfg)
    if rec is None:
        return None
    scope = _scope_for(cfg, rec)
    if kwargs.get("role") is None:
        kwargs["role"] = scope["role"]
    if kwargs.get("source") is None:
        kwargs["source"] = source or scope["source"] or "two_phase"
    if kwargs.get("child_id") is None:
        kwargs["child_id"] = scope["child_id"]
    if kwargs.get("parent_action_id") is None:
        kwargs["parent_action_id"] = scope["parent_action_id"]
    if kwargs.get("root_task_id") is None:
        kwargs["root_task_id"] = scope["root_task_id"]
    if kwargs.get("attempt_id") is None:
        kwargs["attempt_id"] = scope["attempt_id"]
    tctx = dict(kwargs.get("task_ctx") or {})
    tctx.setdefault("task_kind", scope["task_kind"])
    kwargs["task_ctx"] = tctx
    return rec.record(phase=phase, action=action, **kwargs)


def step_target(step: dict) -> tuple[str | None, list[str]]:
    """Redacted primary target + targets for one parsed two-phase step dict."""
    if not isinstance(step, dict):
        return None, []
    action = str(step.get("action") or "").strip().lower()
    targets: list[str] = []
    file_val = step.get("file")
    to_val = step.get("to")
    if file_val:
        targets.append(str(file_val))
    if action in ("move", "rename") and to_val:
        targets.append(str(to_val))
    primary = None
    if action in ("read", "context", "write", "append", "delete", "create",
                  "write_file", "create_file", "edit", "edit_file",
                  "rename", "move", "outline", "diagnose", "diff"):
        primary = file_val
    elif action in ("grep", "find", "search"):
        primary = file_val or step.get("pattern")
        if step.get("pattern") and file_val:
            targets.append(str(step.get("pattern")))
    elif action in ("mcp_call", "mcp", "mcp_code"):
        server = str(step.get("server") or "").strip()
        tool = str(step.get("tool") or "").strip()
        primary = f"{server}.{tool}" if server or tool else step.get("symbol")
    elif action in ("run", "run_test", "browser", "screenshot", "fetch_url",
                    "web_search"):
        primary = (step.get("command") or step.get("target")
                   or step.get("file") or step.get("url")
                   or step.get("query") or step.get("pattern"))
    elif action == "task":
        primary = step.get("role") or "delegate"
    else:
        primary = (file_val or step.get("pattern") or step.get("symbol")
                   or step.get("command"))
    if primary is not None and not str(primary).strip():
        primary = None
    return (str(primary) if primary is not None else None,
            [str(x) for x in targets if str(x).strip()])


def reply_has_citation(text: Any) -> bool:
    """True when prose names a concrete file/line citation."""
    s = str(text or "")
    if not s.strip():
        return False
    if re.search(r"[A-Za-z0-9_./-]+\.[A-Za-z][A-Za-z0-9]{0,7}(?::\d+)?", s):
        return True
    if re.search(r"\bline\s+\d+\b", s, re.IGNORECASE):
        return True
    if re.search(r"`[^`\n]{2,80}`", s):
        return True
    return False


def record_reply(cfg: Any, text: Any, *, phase: str = "answer",
                 source: str | None = None,
                 start_epoch: float | None = None,
                 start_mono: float | None = None,
                 end_epoch: float | None = None,
                 end_mono: float | None = None,
                 ok: bool = True, citation: Any = None,
                 task_kind: str | None = None, meta: dict | None = None,
                 **kwargs) -> dict | None:
    rec = recorder_for(cfg)
    if rec is None:
        return None
    scope = _scope_for(cfg, rec)
    effective_source = source or scope["source"] or "two_phase"
    if citation is None and task_kind is None:
        kind = scope["task_kind"]
        if kind == "question" or effective_source == "explain":
            citation = bool(str(text or "").strip())
        else:
            citation = reply_has_citation(text)
    m = dict(meta or {})
    if citation is not None:
        m.setdefault("citation", bool(citation))
    return rec.record_reply(
        text, phase=phase, source=effective_source, role=scope["role"],
        start_epoch=start_epoch, start_mono=start_mono,
        end_epoch=end_epoch, end_mono=end_mono, ok=ok,
        citation=citation, meta=m, child_id=scope["child_id"],
        parent_action_id=scope["parent_action_id"],
        task_ctx={"task_kind": task_kind or scope["task_kind"]},
        **kwargs)


def changed_from_entries(entries: Iterable[dict], *, root: Any = None) -> list[str]:
    paths: list[str] = []
    edit_actions = _EDIT_ACTIONS | {"edit", "write", "delete", "move",
                                    "rename"}
    for entry in entries or ():
        if not isinstance(entry, dict) or not entry.get("ok"):
            continue
        if str(entry.get("action") or "").lower() not in edit_actions:
            continue
        tgt = entry.get("target")
        if tgt:
            paths.append(tgt)
        for t in entry.get("targets") or ():
            if t:
                paths.append(t)
    return relative_paths(root, paths)


def telemetry_fields(recorder: ActionRecorder | None, *, root: Any = None,
                     changed: Iterable[Any] = (),
                     reply: Any = None,
                     mark_finished: bool = True) -> dict:
    """Assemble the additive row fields shared by eval/rubric/build results."""
    if recorder is None:
        recorder = ActionRecorder(root=root)
    if mark_finished:
        recorder.mark_task_finished()
    entries = recorder.snapshot()
    replies = recorder.replies_list()
    if reply is None:
        if replies:
            last = replies[-1]
            r_preview = str(last.get("preview") or "")
            r_sha = str(last.get("sha256") or "")
            r_chars = int(last.get("chars") or 0)
        else:
            r_preview, r_sha, r_chars = "", hashlib.sha256(b"").hexdigest(), 0
    else:
        r_preview, r_sha, r_chars, _trunc = reply_preview(
            reply, root=root, limit=recorder.reply_preview_chars)
        if not any(r.get("sha256") == r_sha and int(r.get("chars") or 0) == r_chars
                   for r in replies):
            replies.append({
                "preview": r_preview,
                "sha256": r_sha,
                "chars": r_chars,
                "truncated": len(str(reply or "")) > recorder.reply_preview_chars,
            })
            replies = replies[-MAX_REPLIES:]
    return {
        "action_log": entries,
        "action_log_meta": recorder.meta(),
        "reply": r_preview,
        "replies": replies,
        "reply_sha256": r_sha,
        "reply_chars": int(r_chars),
        "changed": relative_paths(root, changed),
        "timestamps": recorder.timestamps(finished=mark_finished),
        "first_useful_action": recorder.first_useful_action(),
    }


__all__ = [
    "SCHEMA_VERSION", "MAX_ENTRIES", "MAX_STRING", "MAX_TARGETS",
    "MAX_SERIALIZED_BYTES", "MAX_REPLY_PREVIEW", "USEFUL_KINDS",
    "ActionRecorder", "ActionHandle", "default_classifier", "classify",
    "scrub_text", "normalize_target", "normalize_targets", "relative_paths",
    "reply_preview", "recorder_for", "attach", "ensure_recorder", "begin",
    "record", "record_reply", "step_target", "reply_has_citation",
    "changed_from_entries", "telemetry_fields",
]
