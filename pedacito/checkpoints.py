"""Time-travel checkpoints: snapshots, per-file diffs, restore and branching.

Every Task, Auto step and New scaffold records a checkpoint under
``.pedacito/checkpoints/``.  A checkpoint is a full snapshot of the tracked
workspace source files plus one entry in ``index.json``::

    .pedacito/checkpoints/
        index.json                 metadata, the active head and the sequence
        snapshots/<cp_id>/...      the workspace tree at that checkpoint

The ``parent_id`` on every entry forms the tree.  Restoring an earlier
checkpoint makes it the active head, so the next checkpoint is recorded as its
child -- that is how a user branches a new run from an old checkpoint without
losing the history they already had.

Only project files are snapshotted.  State (``.pedacito``), VCS data
(``.git``), dependency/build trees and caches are skipped, as are binary
artifacts above 2 MB.  Symlinks are never followed, and every restore goes
through :mod:`pedacito.security` so a hand-edited snapshot cannot write outside
the project root.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import fileio, recovery_store, security, workspace
from .index import state_dir

_REAL_COPY_FILE_ATOMIC = fileio.copy_file_atomic

CHECKPOINT_DIR = "checkpoints"
CHECKPOINTS_DIR = CHECKPOINT_DIR        # compatibility alias
INDEX_FILE = "index.json"
SNAPSHOT_DIR = "snapshots"
SNAPSHOTS_DIR = SNAPSHOT_DIR            # compatibility alias
MANIFEST_DIR = "manifests"
# A recovery manifest records the exact tracked paths and full SHA-256 hashes
# captured with one snapshot. Version 1 is the first (and current) format.
SNAPSHOT_MANIFEST_VERSION = 1
VERSION = 1

# Directories that never belong in a source snapshot.  The list starts with
# the six the checkpoint contract names and adds the usual dependency, cache
# and build trees a project may carry.
EXCLUDED_DIRS = frozenset({
    ".git", ".hg", ".svn",
    ".pedacito",
    ".venv", "venv", "env", ".venvs", "site-packages",
    "node_modules", "__pycache__",
    "dist", "build",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".nox",
    ".idea", ".vscode", ".next", ".nuxt", ".output", ".turbo",
    ".gradle", "target", "vendor", "Pods", "Carthage",
    "Library", "Temp", "Obj", "Intermediate", "Saved",
    "DerivedDataCache", "Binaries", ".godot",
})

# pytest's per-run temp tree is a PREFIX (`pytest-of-<user>`), not a fixed
# name, so it is matched separately from the exact-name set above (BUG-009).
_PYTEST_OF_PREFIX = "pytest-of-"


def _excluded_dir(name: str) -> bool:
    """True when `name` is a directory a checkpoint must never snapshot."""
    return name in EXCLUDED_DIRS or name.startswith(_PYTEST_OF_PREFIX)

BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tif",
    ".tiff", ".pdf", ".zip", ".gz", ".bz2", ".xz", ".7z", ".rar", ".tar",
    ".exe", ".dll", ".so", ".dylib", ".a", ".o", ".obj", ".pyc", ".pyo",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".webm",
    ".ogg", ".wav", ".mov", ".avi", ".mkv", ".sqlite", ".db", ".wasm",
    # Game, scientific, and ML binary/columnar artifacts.
    ".uasset", ".fbx", ".glb", ".dds", ".ktx2",
    ".h5", ".hdf5", ".nc", ".npy", ".npz", ".fits", ".vtk",
    ".safetensors", ".gguf", ".pt", ".pth", ".ckpt", ".onnx",
    ".parquet", ".arrow",
})

MAX_BINARY_BYTES = 2_000_000       # "binary artifacts over 2MB" are skipped
MAX_TEXT_BYTES = 8_000_000         # sanity cap for very large text files
MAX_LABEL = 200

MODES = ("task", "auto", "new", "manual", "restore", "cancelled")


# --- accepted workspace effects (WP00) ---------------------------------------
#
# Ownership of a workspace change is recorded at the moment Pedacito accepts
# it, not inferred later from two whole-tree checkpoints.  Every accepted file
# operation produces a durable record in the recovery store containing the
# task/run identity, path, operation, exact pre/post image digests (the bytes
# live content-addressed in the recovery store) and the acceptance identity
# (checkpoint/review/operation id).  Selective undo uses these records as the
# ONLY proof of ownership; a file absent from them is never overwritten.

_EFFECT_CAPTURE_LOCK = threading.RLock()
_ACTIVE_EFFECT_RUNS: dict[str, dict] = {}
_EFFECT_CAPTURE_INSTALLED = False
_EFFECT_CAPTURE_GUARD = threading.local()


def _effect_capture_suppressed() -> bool:
    return int(getattr(_EFFECT_CAPTURE_GUARD, "depth", 0) or 0) > 0


@contextmanager
def _suppress_effect_capture():
    depth = int(getattr(_EFFECT_CAPTURE_GUARD, "depth", 0) or 0)
    _EFFECT_CAPTURE_GUARD.depth = depth + 1
    try:
        yield
    finally:
        _EFFECT_CAPTURE_GUARD.depth = depth


def _capture_read_bytes(path: Path) -> bytes | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return path.read_bytes()
    except OSError:
        return None


def _capture_lookup(path) -> tuple[str, dict | None, str]:
    try:
        p = Path(path).resolve()
    except (OSError, NotImplementedError):
        return "", None, ""
    with _EFFECT_CAPTURE_LOCK:
        roots = sorted(_ACTIVE_EFFECT_RUNS.items(),
                       key=lambda kv: len(kv[0]), reverse=True)
    for root_key, ctx in roots:
        root_p = Path(root_key)
        try:
            rel = p.relative_to(root_p).as_posix()
        except ValueError:
            continue
        parts = rel.split("/")
        if not rel or any(part in ("", ".", "..") for part in parts):
            continue
        if _excluded_dir(parts[0]):
            continue
        try:
            if security.is_sensitive_path(rel):
                continue
        except Exception:
            continue
        return root_key, ctx, rel
    return "", None, ""


def _capture_baseline_contains(ctx: dict | None, rel: str) -> bool:
    """True when `rel` existed in the active run's baseline checkpoint."""
    if not ctx:
        return False
    with _EFFECT_CAPTURE_LOCK:
        cached = ctx.get("baseline_paths")
        if cached is not None:
            return rel in cached
    try:
        snap = _checkpoint_snapshot_map(
            Path(str(ctx.get("root") or "")),
            str(ctx.get("checkpoint_id") or ""))
        paths = set(snap.keys())
    except Exception:
        paths = set()
    with _EFFECT_CAPTURE_LOCK:
        if ctx.get("baseline_paths") is None:
            ctx["baseline_paths"] = paths
        return rel in (ctx.get("baseline_paths") or set())


def _capture_record(ctx: dict | None, rel: str, before: bytes | None,
                    after: bytes | None) -> None:
    if ctx is None or not rel:
        return
    if before == after:
        return
    with _EFFECT_CAPTURE_LOCK:
        entries = ctx.setdefault("entries", {}).setdefault(rel, [])
        seq = int(ctx.get("next_seq") or 1)
        ctx["next_seq"] = seq + 1
        entries.append({"seq": seq, "before": before, "after": after,
                        "recorded_at": time.time()})


def _install_effect_capture_hooks() -> None:
    """Install process-local write/delete capture for active Pedacito runs.

    The wrappers are inert unless a run context was opened for the resolved
    project root, and ignore state directories (``.pedacito``/``.git`` and
    other excluded trees).  External edits from another process (or a direct
    ``Path.write_text`` from outside Pedacito's write helpers) never enter the
    captured stream, which is exactly the ownership distinction legacy
    whole-tree checkpoint diffs could not make.
    """
    global _EFFECT_CAPTURE_INSTALLED
    with _EFFECT_CAPTURE_LOCK:
        if not getattr(fileio.write_bytes, "_pedacito_effect_capture", False):
            orig_write_bytes = fileio.write_bytes

            def _wrapped_write_bytes(path, data, *args, **kwargs):
                if _effect_capture_suppressed():
                    return orig_write_bytes(path, data, *args, **kwargs)
                _root, ctx, rel = _capture_lookup(path)
                if ctx is None:
                    return orig_write_bytes(path, data, *args, **kwargs)
                before = _capture_read_bytes(Path(path))
                result = orig_write_bytes(path, data, *args, **kwargs)
                try:
                    after = bytes(data) if data is not None else b""
                except Exception:
                    after = _capture_read_bytes(Path(path))
                _capture_record(ctx, rel, before, after)
                return result

            _wrapped_write_bytes._pedacito_effect_capture = True
            fileio.write_bytes = _wrapped_write_bytes
        if not getattr(Path.unlink, "_pedacito_effect_capture", False):
            orig_unlink = Path.unlink

            def _wrapped_unlink(self, *args, **kwargs):
                if _effect_capture_suppressed():
                    return orig_unlink(self, *args, **kwargs)
                _root, ctx, rel = _capture_lookup(self)
                if ctx is None:
                    return orig_unlink(self, *args, **kwargs)
                with _EFFECT_CAPTURE_LOCK:
                    prior_capture = bool(
                        (ctx.get("entries") or {}).get(rel))
                # A delete is accepted-owned only when the file existed at
                # the run baseline or Pedacito created it during this run.
                # Deleting an external file that appeared after the baseline
                # is not promoted into a Pedacito-owned deletion (which
                # would make undo resurrect someone else's file).
                if not prior_capture and not _capture_baseline_contains(
                        ctx, rel):
                    return orig_unlink(self, *args, **kwargs)
                before = _capture_read_bytes(Path(self))
                result = orig_unlink(self, *args, **kwargs)
                _capture_record(ctx, rel, before, None)
                return result

            _wrapped_unlink._pedacito_effect_capture = True
            Path.unlink = _wrapped_unlink
        _EFFECT_CAPTURE_INSTALLED = True

def _ensure_active_effect_run(root, entry: dict, *, task_id: str = "",
                              root_task_id: str = "", run_id: str = "",
                              wal_id: str = "") -> dict | None:
    """Open or refresh the in-memory capture context for a pre-run baseline.

    The context is keyed by the resolved project root and tied to the active
    checkpoint id so later accepted writes can be attributed to the run that
    produced them.  Persistence happens when the post-run checkpoint accepts
    those effects (or immediately through :func:`record_accepted_effect`).
    """
    _install_effect_capture_hooks()
    if not isinstance(entry, dict) or not entry.get("id"):
        return None
    key = str(Path(root).resolve())
    cp_id = str(entry.get("id") or "")
    with _EFFECT_CAPTURE_LOCK:
        ctx = _ACTIVE_EFFECT_RUNS.get(key)
        if ctx is None or str(ctx.get("checkpoint_id") or "") != cp_id:
            rid = (str(run_id or "").strip()
                   or str(wal_id or "").strip()
                   or str(root_task_id or "").strip()
                   or cp_id)
            ctx = {
                "root": key,
                "checkpoint_id": cp_id,
                "run_id": rid,
                "task_id": str(task_id or ""),
                "root_task_id": str(root_task_id or entry.get("root_task_id")
                                    or ""),
                "wal_id": str(wal_id or entry.get("wal_id") or ""),
                "label": str(entry.get("label") or ""),
                "entries": {},
                "next_seq": 1,
                "started_at": time.time(),
            }
            _ACTIVE_EFFECT_RUNS[key] = ctx
        else:
            if task_id:
                ctx["task_id"] = str(task_id)
            if root_task_id:
                ctx["root_task_id"] = str(root_task_id)
            if run_id:
                ctx["run_id"] = str(run_id)
            if wal_id:
                ctx["wal_id"] = str(wal_id)
        return ctx


def _peek_active_effect_run(root) -> dict | None:
    try:
        key = str(Path(root).resolve())
    except OSError:
        return None
    with _EFFECT_CAPTURE_LOCK:
        return _ACTIVE_EFFECT_RUNS.get(key)


def _clear_active_effect_run(root, expected_id: str = "") -> None:
    key = str(Path(root).resolve())
    with _EFFECT_CAPTURE_LOCK:
        ctx = _ACTIVE_EFFECT_RUNS.get(key)
        if ctx is None:
            return
        if expected_id and str(ctx.get("checkpoint_id") or "") != str(expected_id):
            return
        _ACTIVE_EFFECT_RUNS.pop(key, None)


def _collapse_captured_effects(ctx: dict | None) -> list[dict]:
    if not ctx:
        return []
    out: list[dict] = []
    with _EFFECT_CAPTURE_LOCK:
        items = sorted((ctx.get("entries") or {}).items())
    for rel, events in items:
        if not events:
            continue
        events = sorted(events, key=lambda e: int(e.get("seq") or 0))
        first_before = events[0].get("before")
        last_after = events[-1].get("after")
        if first_before == last_after:
            continue
        chain_mismatch = False
        for prev, cur in zip(events, events[1:]):
            if prev.get("after") != cur.get("before"):
                chain_mismatch = True
                break
        out.append({
            "path": rel,
            "before": first_before,
            "after": last_after,
            "capture_count": len(events),
            "chain_mismatch": chain_mismatch,
        })
    return out


def _finalize_accepted_effects_for_checkpoint(
    root: Path,
    cp_id: str,
    active_ctx: dict | None,
    explicit_effects,
    *,
    task_id: str = "",
    run_id: str = "",
    root_task_id: str = "",
    wal_id: str = "",
    acceptance_id: str = "",
    acceptance_type: str = "",
    label: str = "",
    metadata: dict | None = None,
) -> list[dict]:
    store = _recovery_store(root)
    ctx = active_ctx or {}
    tid = (str(task_id or "").strip()
           or str(ctx.get("task_id") or "").strip()
           or str(label or "").strip())
    rid = (str(run_id or "").strip()
           or str(ctx.get("run_id") or "").strip()
           or str(wal_id or "").strip()
           or str(ctx.get("wal_id") or "").strip()
           or cp_id)
    rtid = (str(root_task_id or "").strip()
            or str(ctx.get("root_task_id") or "").strip())
    wid = (str(wal_id or "").strip()
           or str(ctx.get("wal_id") or "").strip())
    acc_id = str(acceptance_id or "").strip() or cp_id
    acc_type = (str(acceptance_type or "").strip()
                or ("review" if str(label or "").lower().startswith("review")
                    else "checkpoint"))
    records: list[dict] = []
    seq = 0
    for item in _collapse_captured_effects(active_ctx):
        seq += 1
        rel = item["path"]
        rec_meta = {
            "source": "captured_write",
            "capture_count": item.get("capture_count", 1),
            "label": str(label or ""),
        }
        if wid:
            rec_meta["wal_id"] = wid
        if item.get("chain_mismatch"):
            rec_meta["chain_mismatch"] = True
        if metadata:
            rec_meta.update(dict(metadata))
        records.append(store.record_accepted_effect(
            rel,
            before=item.get("before"),
            after=item.get("after"),
            task_id=tid,
            run_id=rid,
            root_task_id=rtid,
            acceptance_id=acc_id,
            acceptance_type=acc_type,
            checkpoint_id=cp_id,
            effect_id=f"accepted:{cp_id}:{rel}",
            sequence=seq,
            metadata=rec_meta,
            workspace_root=root,
        ))
    if explicit_effects is not None:
        if isinstance(explicit_effects, dict):
            explicit_effects = [explicit_effects]
        for i, item in enumerate(list(explicit_effects or [])):
            if not isinstance(item, dict):
                continue
            rel = (item.get("path") or item.get("rel")
                   or item.get("file") or "")
            if not str(rel or "").strip():
                continue
            seq += 1
            kwargs: dict = {
                "operation": item.get("operation", item.get("op", "")),
                "task_id": str(item.get("task_id", tid) or tid),
                "run_id": str(item.get("run_id", rid) or rid),
                "root_task_id": str(item.get("root_task_id", rtid) or rtid),
                "acceptance_id": str(item.get("acceptance_id", acc_id)
                                     or acc_id),
                "acceptance_type": str(item.get("acceptance_type", acc_type)
                                       or acc_type),
                "checkpoint_id": str(item.get("checkpoint_id", cp_id) or cp_id),
                "sequence": item.get("sequence", seq),
                "hunk": item.get("hunk"),
                "metadata": dict(item.get("metadata") or {}),
                "workspace_root": root,
            }
            if item.get("effect_id"):
                kwargs["effect_id"] = str(item["effect_id"])
            else:
                kwargs["effect_id"] = f"accepted:{cp_id}:{rel}:{i}"
            for key in ("before_exists", "before_sha", "after_exists",
                        "after_sha"):
                if key in item:
                    kwargs[key] = item[key]
            if "pre_sha" in item and "before_sha" not in kwargs:
                kwargs["before_sha"] = item["pre_sha"]
            if "post_sha" in item and "after_sha" not in kwargs:
                kwargs["after_sha"] = item["post_sha"]
            if "pre_exists" in item and "before_exists" not in kwargs:
                kwargs["before_exists"] = item["pre_exists"]
            if "post_exists" in item and "after_exists" not in kwargs:
                kwargs["after_exists"] = item["post_exists"]
            for bkey in ("before_bytes", "before", "before_text",
                         "pre_image", "before_image", "preimage"):
                if bkey in item:
                    val = item[bkey]
                    if bkey == "before_text" and not isinstance(val, dict):
                        val = str(val).encode("utf-8")
                    kwargs["before"] = val
                    break
            for akey in ("after_bytes", "after", "after_text",
                         "post_image", "after_image", "postimage"):
                if akey in item:
                    val = item[akey]
                    if akey == "after_text" and not isinstance(val, dict):
                        val = str(val).encode("utf-8")
                    kwargs["after"] = val
                    break
            if metadata:
                merged = dict(metadata)
                merged.update(kwargs.get("metadata") or {})
                kwargs["metadata"] = merged
            records.append(store.record_accepted_effect(rel, **kwargs))
    # Link any explicitly pre-recorded effect whose acceptance identity names
    # this checkpoint (callers may record before creating the checkpoint).
    known_ids = {str(r.get("effect_id") or "") for r in records}
    try:
        for rec in store.list_accepted_effects(
                acceptance_id=acc_id, strict=True):
            if str(rec.get("effect_id") or "") in known_ids:
                continue
            if str(rec.get("checkpoint_id") or "") in ("", cp_id):
                if not rec.get("checkpoint_id"):
                    # Attach checkpoint identity to a pre-recorded effect.
                    data_before = None
                    data_after = None
                    if not rec.get("before_exists"):
                        data_before = None
                    else:
                        bsha = (rec.get("before") or {}).get("sha256") \
                            if isinstance(rec.get("before"), dict) else None
                        data_before = store.get(bsha) if bsha else None
                    if not rec.get("after_exists"):
                        data_after = None
                    else:
                        asha = (rec.get("after") or {}).get("sha256") \
                            if isinstance(rec.get("after"), dict) else None
                        data_after = store.get(asha) if asha else None
                    rec = store.record_accepted_effect(
                        rec.get("path") or "",
                        before=data_before, after=data_after,
                        operation=rec.get("operation") or "",
                        task_id=rec.get("task_id") or tid,
                        run_id=rec.get("run_id") or rid,
                        root_task_id=rec.get("root_task_id") or rtid,
                        acceptance_id=acc_id,
                        acceptance_type=rec.get("acceptance_type") or acc_type,
                        checkpoint_id=cp_id,
                        effect_id=rec.get("effect_id") or "",
                        sequence=rec.get("sequence") or seq + len(records) + 1,
                        hunk=rec.get("hunk"),
                        metadata=rec.get("metadata") or {},
                        workspace_root=root,
                    )
                records.append(rec)
                known_ids.add(str(rec.get("effect_id") or ""))
    except (OSError, ValueError):
        pass
    # Also link pre-recorded effects that carry the explicit run id and have
    # not yet been bound to a checkpoint.
    try:
        run_candidates = []
        for cand in (str(run_id or "").strip(),
                     str(ctx.get("run_id") or "").strip()):
            if cand and cand not in run_candidates:
                run_candidates.append(cand)
        for rid_cand in run_candidates:
            for rec in store.list_accepted_effects(
                    run_id=rid_cand, strict=True):
                eid = str(rec.get("effect_id") or "")
                if not eid or eid in known_ids:
                    continue
                if str(rec.get("checkpoint_id") or "") not in ("", cp_id):
                    continue
                b_sha = ((rec.get("before") or {}).get("sha256")
                         if isinstance(rec.get("before"), dict) else None)
                a_sha = ((rec.get("after") or {}).get("sha256")
                         if isinstance(rec.get("after"), dict) else None)
                rec = store.record_accepted_effect(
                    rec.get("path") or "",
                    before=(store.get(b_sha)
                            if rec.get("before_exists") and b_sha else None),
                    after=(store.get(a_sha)
                           if rec.get("after_exists") and a_sha else None),
                    operation=rec.get("operation") or "",
                    task_id=rec.get("task_id") or tid,
                    run_id=rec.get("run_id") or rid,
                    root_task_id=rec.get("root_task_id") or rtid,
                    acceptance_id=acc_id,
                    acceptance_type=rec.get("acceptance_type") or acc_type,
                    checkpoint_id=cp_id,
                    effect_id=eid,
                    sequence=rec.get("sequence") or seq + len(records) + 1,
                    hunk=rec.get("hunk"),
                    metadata=rec.get("metadata") or {},
                    workspace_root=root,
                )
                records.append(rec)
                known_ids.add(eid)
    except (OSError, ValueError):
        pass
    return records


def record_accepted_effect(root, path=None, *, rel=None, file=None, **kwargs):
    """Public entry point for recording one authoritative accepted effect.

    Accepts either raw bytes (``before``/``after`` or ``before_bytes``/
    ``after_bytes``), text (``before_text``/``after_text``), or verified blob
    references (``before_exists``/``before_sha``/``after_exists``/
    ``after_sha``).  The record is persisted atomically under
    ``.pedacito/recovery/accepted_effects`` and carries task/run/acceptance
    identity plus exact pre/post images.
    """
    root_p = Path(root).resolve()
    target = path if path is not None else rel
    if target is None:
        target = file
    if target is None:
        target = kwargs.pop("path", None) or kwargs.pop("rel", None)
    if target is None:
        raise ValueError("record_accepted_effect requires a path")
    if "before_text" in kwargs and "before" not in kwargs \
            and "before_bytes" not in kwargs and "before_sha" not in kwargs:
        kwargs["before"] = str(kwargs.pop("before_text")).encode("utf-8")
    if "after_text" in kwargs and "after" not in kwargs \
            and "after_bytes" not in kwargs and "after_sha" not in kwargs:
        kwargs["after"] = str(kwargs.pop("after_text")).encode("utf-8")
    alias_map = {
        "pre_image": "before", "before_image": "before",
        "preimage": "before", "post_image": "after",
        "after_image": "after", "postimage": "after",
        "pre_sha": "before_sha", "before_bytes_sha": "before_sha",
        "post_sha": "after_sha",
        "pre_exists": "before_exists", "post_exists": "after_exists",
    }
    for src, dst in alias_map.items():
        if src in kwargs:
            val = kwargs.pop(src)
            kwargs.setdefault(dst, val)
    if "rel" in kwargs:
        kwargs.pop("rel", None)
    if "file" in kwargs:
        kwargs.pop("file", None)
    kwargs.setdefault("workspace_root", root_p)
    return _recovery_store(root_p).record_accepted_effect(str(target), **kwargs)


def record_accepted_effects(root, effects, **defaults):
    """Record several accepted effects in order, applying shared defaults."""
    root_p = Path(root).resolve()
    out: list[dict] = []
    for item in list(effects or []):
        if not isinstance(item, dict):
            continue
        data = dict(defaults)
        data.update(item)
        path = (data.pop("path", None) or data.pop("rel", None)
                or data.pop("file", None))
        if not path:
            continue
        out.append(record_accepted_effect(root_p, path, **data))
    return out


def list_accepted_effects(root, **kwargs) -> list[dict]:
    """List durable accepted-effect records for `root`."""
    return _recovery_store(Path(root).resolve()).list_accepted_effects(
        strict=bool(kwargs.pop("strict", True)), **kwargs)


def get_accepted_effect(root, effect_id: str) -> dict | None:
    """Return one durable accepted-effect record by id, or None."""
    return _recovery_store(Path(root).resolve()).get_accepted_effect(
        effect_id)


# Useful aliases for callers that name the operation explicitly.
record_workspace_effect = record_accepted_effect
record_effect_owned_change = record_accepted_effect


@contextmanager
def _ckpt_index_lock(root):
    """A per-root cross-process advisory file lock guarding the checkpoint
    ``index.json`` read-modify-write (WP-8102 F2 / WP-9003).

    Keyed by the canonical resolved root, so unrelated projects never serialize
    on each other, and re-entrant (backed by :class:`recovery_store.FileLock`),
    so ``restore_checkpoint`` can nest ``create_checkpoint`` and ``_set_head``
    on the same root.  The lock file is ``.pedacito/checkpoints/index.lock``;
    it is separate from the project ``run.lock`` (which an active GUI job holds
    exclusively for its whole life), so a checkpoint-metadata write never
    contends with an unrelated live run.
    """
    d = checkpoint_root(root)
    d.mkdir(parents=True, exist_ok=True)
    with recovery_store.FileLock(d / "index.lock"):
        yield


class CheckpointError(ValueError):
    """A checkpoint id, path or request is invalid."""


class CheckpointRequiredError(CheckpointError):
    """A mutating run could not acquire its required pre-run checkpoint.

    Raised fail-closed: when checkpoints are enabled, the run must stop before
    touching any source file rather than proceeding without a verified recovery
    point (W059).
    """


# --- index --------------------------------------------------------------------

def checkpoint_root(root) -> Path:
    return state_dir(Path(root), CHECKPOINT_DIR)


def index_path(root) -> Path:
    return checkpoint_root(root) / INDEX_FILE


def snapshot_dir(root, checkpoint_id: str) -> Path:
    cid = str(checkpoint_id or "")
    # A checkpoint id becomes a directory name under `.pedacito/checkpoints/
    # snapshots/`; anything with a separator or a parent component could walk
    # outside that tree, so only the ids the index actually generates are
    # accepted (`cp_0001_deadbe` -- letters, digits, `-`, `_`).
    if (not cid or "/" in cid or "\\" in cid or ".." in cid
            or not re.fullmatch(r"[A-Za-z0-9_-]+", cid)):
        raise CheckpointError(f"invalid checkpoint id {checkpoint_id!r}")
    return checkpoint_root(root) / SNAPSHOT_DIR / cid


def snapshot_manifest_path(root, checkpoint_id: str) -> Path:
    """Where one checkpoint's integrity manifest is stored.

    The manifest lives beside (not inside) the snapshot tree so it can never be
    mistaken for a tracked project file or copied back by a legacy restore.
    """
    cid = str(checkpoint_id or "")
    snapshot_dir(root, cid)              # validates the id before using it
    return checkpoint_root(root) / MANIFEST_DIR / f"{cid}.json"


def _empty_index() -> dict:
    return {"version": VERSION, "next_seq": 1, "head_id": None,
            "checkpoints": [], "hunks": {}}


def _load_index(root) -> dict:
    path = index_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_index()
    if not isinstance(data, dict):
        return _empty_index()
    out = _empty_index()
    cps = data.get("checkpoints")
    out["checkpoints"] = [c for c in cps if isinstance(c, dict)] \
        if isinstance(cps, list) else []
    try:
        out["next_seq"] = max(1, int(data.get("next_seq") or 1))
    except (TypeError, ValueError):
        out["next_seq"] = 1
    out["head_id"] = str(data.get("head_id") or "") or None
    hunks = data.get("hunks")
    out["hunks"] = ({str(k): [dict(r) for r in v if isinstance(r, dict)]
                     for k, v in hunks.items() if isinstance(v, list)}
                    if isinstance(hunks, dict) else {})
    # Repair a missing head: the newest checkpoint is the natural one.
    if out["head_id"] is None and out["checkpoints"]:
        out["head_id"] = str(out["checkpoints"][-1].get("id") or "") or None
    return out


def _save_index(root, data: dict) -> None:
    path = index_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": VERSION,
        "next_seq": int(data.get("next_seq") or 1),
        "head_id": data.get("head_id"),
        "checkpoints": list(data.get("checkpoints") or []),
    }
    if data.get("hunks"):
        payload["hunks"] = {
            str(k): [dict(r) for r in v] for k, v in data["hunks"].items()
            if isinstance(v, list)}
    fileio.write_bytes(
        path,
        (json.dumps(payload, indent=1, ensure_ascii=False) + "\n").encode(
            "utf-8"))


def _find_entry(data: dict, checkpoint_id: str) -> dict | None:
    for entry in data.get("checkpoints") or []:
        if str(entry.get("id")) == str(checkpoint_id):
            return entry
    return None


def resolve_id(root, checkpoint_id: str) -> str:
    """Resolve an exact id or a unique prefix to a full checkpoint id."""
    wanted = str(checkpoint_id or "").strip()
    if not wanted:
        raise CheckpointError("A checkpoint id is required.")
    data = _load_index(root)
    exact = _find_entry(data, wanted)
    if exact is not None:
        return str(exact["id"])
    matches = [str(c.get("id")) for c in data["checkpoints"]
               if str(c.get("id", "")).startswith(wanted)]
    if not matches:
        raise CheckpointError(f"No checkpoint matches {wanted!r}.")
    if len(matches) > 1:
        raise CheckpointError(
            f"{wanted!r} is ambiguous ({', '.join(matches[:5])}).")
    return matches[0]


def head_id(root) -> str:
    return str(_load_index(root).get("head_id") or "")


def baseline_id(root) -> str:
    """Id of the PRISTINE workspace baseline checkpoint, or '' when none.

    R13-010: `pdc restore` reverts one run (the newest backup), so a user who
    wants the original bytes had to discover `pdc checkout <baseline-id>`.
    The pristine baseline is the oldest checkpoint in the tree with no parent
    (what `ensure_baseline` records before the first run); when every entry
    carries a parent the chronologically first entry is used.
    """
    data = _load_index(root)
    entries = [dict(c) for c in (data.get("checkpoints") or [])]
    if not entries:
        return ""
    for entry in entries:
        cid = str(entry.get("id") or "")
        if cid and not str(entry.get("parent_id") or ""):
            return cid
    return str(entries[0].get("id") or "")


def _set_head(root, checkpoint_id: str) -> None:
    with _ckpt_index_lock(root):
        data = _load_index(root)
        data["head_id"] = checkpoint_id
        _save_index(root, data)


def remove_checkpoint_entries(root, checkpoint_ids) -> list[str]:
    """Atomically drop checkpoint entries (and their snapshots' index rows).

    Called by checkpoint GC after it has deleted the snapshot trees, so a GC'd
    checkpoint never lingers in ``index.json`` as a dangling entry whose missing
    snapshot would later be mistaken for an empty file map (ARCH-01).  Rewrites
    ``index.json`` under the index lock, removes every entry whose id is in
    ``checkpoint_ids``, and re-points ``head_id`` at the newest remaining
    checkpoint (or ``None``).  Returns the ids actually removed.
    """
    root = Path(root).resolve()
    remove = {str(c) for c in checkpoint_ids}
    removed: list[str] = []
    with _ckpt_index_lock(root):
        data = _load_index(root)
        kept = [c for c in data["checkpoints"]
                if str(c.get("id")) not in remove]
        removed = [str(c["id"]) for c in data["checkpoints"]
                   if str(c.get("id")) in remove]
        if not removed:
            return removed
        head = str(data.get("head_id") or "")
        data["checkpoints"] = kept
        if head in remove:
            data["head_id"] = str(kept[-1].get("id")) if kept else None
        _save_index(root, data)
    return removed


# --- workspace files ----------------------------------------------------------

def _is_binary_bytes(chunk: bytes) -> bool:
    return b"\x00" in chunk[:4096]


def _is_binary(path: Path) -> bool:
    if path.suffix.lower() in BINARY_EXTS:
        return True
    try:
        with path.open("rb") as fh:
            return _is_binary_bytes(fh.read(4096))
    except OSError:
        return True


SQLITE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})


def _is_live_db(path: Path) -> bool:
    """True when `path` is a SQLite database or one of its live sidecars.

    A live database can change mid-run (or mid-copy), so a checkpoint snapshot
    of it is never a consistent code-Undo backup. It is omitted from snapshots
    entirely rather than promised as restorable (G4 / W062).
    """
    name = path.name.lower()
    if name.endswith("-wal") or name.endswith("-shm") \
            or name.endswith("-journal"):
        return True
    return path.suffix.lower() in SQLITE_SUFFIXES


def _trackable(path: Path) -> bool:
    """True when `path` is a regular source/asset file worth snapshotting."""
    try:
        if path.is_symlink() or security.is_junction_or_reparse(path) \
                or not path.is_file():
            return False
        size = path.stat().st_size
    except OSError:
        return False
    # Live SQLite DBs are never a consistent snapshot, so they are omitted
    # (and therefore never misclassified as newly-created on Undo).
    if _is_live_db(path):
        return False
    binary = _is_binary(path)
    if binary:
        return size <= MAX_BINARY_BYTES
    # Text files are always tracked: a checkpoint must be able to restore
    # every source/data file a run may touch, regardless of its line count or
    # byte size (a large dirty text fixture is still restorable baseline).
    return True


def iter_workspace_files(root) -> list[tuple[str, Path]]:
    """Every snapshot-tracked file under `root`, as (relative POSIX, path).

    Respects ``.pedacitoignore`` and ``.gitignore`` (and their built-in
    defaults) via :class:`~pedacito.select.Matcher`, so an ignored file or
    directory is never snapshotted into a checkpoint (WP-9102.6)."""
    root = Path(root).resolve()
    out: list[tuple[str, Path]] = []
    if not root.is_dir():
        return out
    try:
        from .select import Matcher
        matcher = Matcher.from_files(root)
    except Exception:                       # never block a checkpoint on ignore IO
        matcher = None
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            child = d / name
            if _excluded_dir(name) or child.is_symlink() \
                    or security.is_junction_or_reparse(child):
                continue
            if matcher is not None and matcher.prunable_dir(
                    child.relative_to(root).as_posix()):
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            p = d / name
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                continue
            if matcher is not None and matcher.excluded(rel):
                continue
            # Defense in depth: secret/credential material is never opened,
            # hashed or copied into `.pedacito/checkpoints/snapshots/<id>/`
            # (or anywhere else the checkpoint store can restore from).
            if security.is_sensitive_path(rel):
                continue
            if not _trackable(p):
                continue
            out.append((rel, p))
    return out


def _file_hash(path: Path) -> str:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return ""


def _file_sha256(path: Path) -> str:
    """The full SHA-256 of a file (used by recovery integrity manifests)."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_and_hash_atomic(src: Path, dest: Path) -> str:
    """Stream-copy `src` to `dest` and return its full SHA-256, in a single
    pass: read `src` once in 64 KiB chunks, hashing while writing to a temp
    file in `dest.parent`, close the temp file, then ``os.replace`` it over
    `dest` (Windows safety: the temp handle is closed before the rename).

    This replaces the old read-src + copy + read-dest triple read with one
    read of `src` and one write, so a snapshot no longer double-reads its
    source files."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=dest.name + ".", suffix=".pedacito-tmp",
                               dir=str(dest.parent))
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as dst_fh, src.open("rb") as src_fh:
            for chunk in iter(lambda: src_fh.read(64 * 1024), b""):
                h.update(chunk)
                dst_fh.write(chunk)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return h.hexdigest()


_MANIFEST_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def _write_snapshot_manifest(root, checkpoint_id: str, wal_id: str,
                             hashes: dict[str, str],
                             storage: str = "directory") -> Path:
    """Write the versioned, WAL-bound integrity manifest for a snapshot.

    ``storage`` is ``"directory"`` (the legacy tree snapshot) or
    ``"content_addressed"`` (the bytes live in the recovery store's object
    tree, keyed by their full SHA-256).
    """
    path = snapshot_manifest_path(root, checkpoint_id)
    files = {str(rel): str(hashes[rel]) for rel in sorted(hashes)}
    payload = {
        "version": SNAPSHOT_MANIFEST_VERSION,
        "complete": True,
        "storage": str(storage or "directory"),
        "checkpoint_id": str(checkpoint_id),
        "wal_id": str(wal_id or ""),
        "created_at": _now_iso(),
        "count": len(files),
        "files": files,
    }
    data = (json.dumps(payload, indent=1, ensure_ascii=False,
                       sort_keys=True) + "\n").encode("utf-8")
    fileio.write_bytes(path, data)
    return path


def verify_recovery_snapshot(root, checkpoint_id: str,
                             wal_id: str) -> tuple[bool, str]:
    """Verify a WAL-bound snapshot manifest and every file it names.

    Read-only and fail-closed: an absent/incomplete/altered manifest, an extra
    or missing snapshot file, a hash mismatch, an unsafe path, or a symlink/
    junction anywhere in the snapshot tree returns ``(False, reason)``. A
    genuine empty snapshot passes only when its verified manifest says zero
    files. This is the recovery-only gate; ordinary ``checkout``/``undo`` keep
    their legacy snapshot behavior.

    Handles both storage formats transparently: a legacy directory snapshot
    (``storage == "directory"``) is walked and every file re-hashed, while a
    content-addressed snapshot (``storage == "content_addressed"``) verifies
    that each named SHA-256 blob exists in the recovery store and still hashes
    to its digest.
    """
    root = Path(root)
    cid = str(checkpoint_id or "")
    expected_wal = str(wal_id or "")
    if not expected_wal:
        return False, "the journal has no WAL identity"
    try:
        manifest_path = snapshot_manifest_path(root, cid)
        store_root = checkpoint_root(root).resolve()
    except (CheckpointError, OSError) as exc:
        return False, f"the checkpoint path is unsafe: {exc}"

    # The manifest must live inside the checkpoint store; a junction or
    # symlinked parent would otherwise redirect the read.
    if manifest_path.is_symlink() \
            or security.is_junction_or_reparse(manifest_path):
        return False, "the snapshot manifest is a symlink or junction"
    try:
        if not manifest_path.resolve().is_relative_to(store_root):
            return False, "the snapshot manifest escapes the checkpoint store"
    except OSError as exc:
        return False, f"the snapshot manifest path cannot be resolved: {exc}"

    # Ownership is recorded twice: on the index entry and in the manifest.
    data = _load_index(root)
    entry = _find_entry(data, cid)
    if entry is None:
        return False, "the checkpoint is not in the index"
    if str(entry.get("wal_id") or "") != expected_wal:
        return False, "the checkpoint is not bound to this WAL"

    try:
        raw = manifest_path.read_bytes()
    except OSError as exc:
        return False, f"the snapshot manifest is missing or unreadable: {exc}"
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return False, f"the snapshot manifest is not valid JSON: {exc}"
    if not isinstance(manifest, dict):
        return False, "the snapshot manifest is not an object"
    version = manifest.get("version")
    if not isinstance(version, int) or isinstance(version, bool) \
            or version != SNAPSHOT_MANIFEST_VERSION:
        return False, "the snapshot manifest has an unsupported version"
    if manifest.get("complete") is not True:
        return False, "the snapshot manifest is not marked complete"
    if str(manifest.get("checkpoint_id") or "") != cid:
        return False, "the snapshot manifest belongs to another checkpoint"
    if str(manifest.get("wal_id") or "") != expected_wal:
        return False, "the snapshot manifest is not bound to this WAL"
    files = manifest.get("files")
    if not isinstance(files, dict):
        return False, "the snapshot manifest has no file table"
    count = manifest.get("count")
    if not isinstance(count, int) or isinstance(count, bool) \
            or count != len(files):
        return False, "the snapshot manifest file count is inconsistent"

    hashes: dict[str, str] = {}
    for rel, digest in files.items():
        if not isinstance(rel, str) or not isinstance(digest, str) \
                or not _MANIFEST_HASH_RE.fullmatch(digest):
            return False, "the snapshot manifest has a malformed file entry"
        try:
            safe = _safe_relative(root, rel)
        except CheckpointError as exc:
            return False, f"the snapshot manifest path is unsafe: {exc}"
        if safe != rel:
            return False, "the snapshot manifest path is not normalized"
        hashes[rel] = digest

    storage = str(manifest.get("storage") or "directory")
    if storage == "content_addressed":
        store = _recovery_store(root)
        for rel in sorted(hashes):
            digest = hashes[rel]
            try:
                blob = store.object_path(digest)
            except ValueError:
                return False, f"the snapshot names an invalid digest for {rel}"
            if not blob.is_file():
                return False, (f"the snapshot is missing its content-addressed "
                               f"blob for {rel!r}")
            try:
                actual_digest = _file_sha256(blob)
            except OSError as exc:
                return False, f"the snapshot blob cannot be read: {rel} ({exc})"
            if actual_digest != digest:
                return False, f"the snapshot blob hash does not match: {rel}"
        return True, ""

    # Legacy directory snapshot.
    snapshot_root = snapshot_dir(root, cid)
    if snapshot_root.is_symlink() \
            or security.is_junction_or_reparse(snapshot_root):
        return False, "the snapshot directory is a symlink or junction"
    try:
        if not snapshot_root.resolve().is_relative_to(store_root):
            return False, "the snapshot directory escapes the checkpoint store"
    except OSError as exc:
        return False, f"the snapshot path cannot be resolved: {exc}"
    if not snapshot_root.is_dir():
        return False, "the snapshot directory is missing"

    actual: dict[str, Path] = {}
    try:
        for dirpath, dirnames, filenames in os.walk(snapshot_root,
                                                    followlinks=False):
            directory = Path(dirpath)
            for name in list(dirnames):
                child = directory / name
                rel = child.relative_to(snapshot_root).as_posix()
                if child.is_symlink() \
                        or security.is_junction_or_reparse(child):
                    return False, f"the snapshot contains an unsafe link: {rel}"
            for name in filenames:
                child = directory / name
                rel = child.relative_to(snapshot_root).as_posix()
                if child.is_symlink() \
                        or security.is_junction_or_reparse(child) \
                        or not child.is_file():
                    return False, f"the snapshot contains an unsafe file: {rel}"
                actual[rel] = child
    except OSError as exc:
        return False, f"the snapshot cannot be walked: {exc}"

    missing = sorted(set(hashes) - set(actual))
    if missing:
        return False, ("the snapshot is missing manifest file(s): "
                       + ", ".join(missing[:5]))
    extra = sorted(set(actual) - set(hashes))
    if extra:
        return False, ("the snapshot contains file(s) absent from the "
                       "manifest: " + ", ".join(extra[:5]))

    for rel in sorted(hashes):
        try:
            digest = _file_sha256(actual[rel])
        except OSError as exc:
            return False, f"the snapshot file cannot be read: {rel} ({exc})"
        if digest != hashes[rel]:
            return False, f"the snapshot file hash does not match: {rel}"
    return True, ""


def _snapshot_map(path: Path) -> dict[str, Path]:
    """Files in one snapshot directory, keyed by project-relative path."""
    out: dict[str, Path] = {}
    if not path.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames.sort()
        d = Path(dirpath)
        for name in sorted(filenames):
            p = d / name
            if p.is_symlink() or not p.is_file():
                continue
            out[p.relative_to(path).as_posix()] = p
    return out


def _recovery_store(root) -> "recovery_store.RecoveryStore":
    """The content-addressed recovery store shared by every rollback store.

    Blobs live under ``.pedacito/recovery/objects/<sha[:2]>/<sha>``, so a
    checkpoint snapshot, a pre-edit backup, a ratchet step, an atomic preimage
    and an external-file preimage that hold identical bytes share one blob.
    """
    return recovery_store.RecoveryStore(state_dir(Path(root), "recovery"))


def _checkpoint_snapshot_map(root: Path, checkpoint_id: str) -> dict[str, Path]:
    """Files in one checkpoint snapshot, keyed by project-relative path.

    Reads both storage formats transparently:

    * the legacy directory snapshot (``snapshots/<cp_id>/<rel>``), and
    * a content-addressed snapshot (a manifest whose ``storage`` field is
      ``"content_addressed"``, with the bytes deduplicated in the recovery
      store's ``objects/<sha[:2]>/<sha>`` tree).

    A content-addressed file is resolved to its verified blob in the recovery
    store, so every returned path is a real, readable file and the existing
    copy/diff/undo code is unchanged.

    Fails loudly with :class:`CheckpointError` when a checkpoint is present in
    ``index.json`` but has no snapshot at all -- neither a directory tree nor a
    content-addressed manifest -- so a missing snapshot can never be mistaken
    for an empty file map that deletes every tracked workspace file (ARCH-01).
    """
    sdir = snapshot_dir(root, checkpoint_id)
    if sdir.is_dir():
        return _snapshot_map(sdir)
    # No directory tree: the checkpoint is content-addressed, or broken.
    try:
        raw = snapshot_manifest_path(root, checkpoint_id).read_text(
            encoding="utf-8")
    except OSError:
        raw = None
    if raw is not None:
        try:
            manifest = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            manifest = None
        if isinstance(manifest, dict) \
                and manifest.get("storage") == "content_addressed" \
                and isinstance(manifest.get("files"), dict):
            store = _recovery_store(root)
            out: dict[str, Path] = {}
            for rel, digest in manifest["files"].items():
                if not isinstance(rel, str) or not isinstance(digest, str) \
                        or not _MANIFEST_HASH_RE.fullmatch(digest):
                    raise CheckpointError(
                        f"checkpoint {checkpoint_id!r} has a malformed "
                        "content-addressed manifest")
                blob = store.object_path(digest)
                if not blob.is_file():
                    raise CheckpointError(
                        f"checkpoint {checkpoint_id!r} is missing its "
                        f"content-addressed blob for {rel!r} ({digest})")
                out[rel] = blob
            return out
    raise CheckpointError(
        f"checkpoint {checkpoint_id!r} is missing its snapshot: neither the "
        "snapshot directory nor a content-addressed manifest exists. Refusing "
        "to restore an empty file map (this would delete every tracked "
        "workspace file).")


def _hash_map(files: dict[str, Path]) -> dict[str, str]:
    return {rel: _file_hash(p) for rel, p in files.items()}


def _changed_paths(old: dict[str, Path], new: dict[str, Path]) -> list[str]:
    old_h = _hash_map(old)
    new_h = _hash_map(new)
    changed = []
    for rel in sorted(set(old_h) | set(new_h)):
        if old_h.get(rel) != new_h.get(rel):
            changed.append(rel)
    return changed


def _diff_hashes(old_h: dict[str, str], new_h: dict[str, str]) -> list[str]:
    """Rel paths whose digest differs between two hash maps (O(N), no I/O)."""
    changed = []
    for rel in sorted(set(old_h) | set(new_h)):
        if old_h.get(rel) != new_h.get(rel):
            changed.append(rel)
    return changed


def _load_manifest_hashes(root: Path, checkpoint_id: str) -> dict[str, str]:
    """The parent snapshot's ``{rel: sha256}`` from its integrity manifest.

    Raises ``OSError``/``ValueError`` when the manifest is absent or invalid,
    so the caller can fall back to the legacy walk-and-hash diff. Each digest
    must be a full 64-hex SHA-256 (the manifest invariant).
    """
    path = snapshot_manifest_path(root, checkpoint_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("manifest is not an object")
    if data.get("version") != SNAPSHOT_MANIFEST_VERSION \
            or data.get("complete") is not True:
        raise ValueError("manifest is not a complete v1 snapshot")
    files = data.get("files")
    if not isinstance(files, dict):
        raise ValueError("manifest has no file table")
    out: dict[str, str] = {}
    for rel, digest in files.items():
        if not isinstance(rel, str) or not isinstance(digest, str) \
                or not _MANIFEST_HASH_RE.fullmatch(digest):
            raise ValueError("manifest has a malformed file entry")
        out[rel] = digest
    return out


def _changed_paths_fast(root: Path, parent_id: str | None,
                        copied_hashes: dict[str, str],
                        copied: dict[str, Path]) -> list[str]:
    """The files this checkpoint changes versus its parent, diffing the parent's
    integrity manifest against the just-computed digests in O(N) memory without
    re-walking or re-hashing the parent snapshot (or the freshly copied files).
    A legacy manifest-less parent falls back to ``_snapshot_map`` +
    ``_changed_paths``."""
    if parent_id:
        try:
            parent_hashes = _load_manifest_hashes(root, parent_id)
        except (OSError, ValueError, CheckpointError):
            parent_hashes = None
    else:
        parent_hashes = {}
    if parent_hashes is None:
        base = (_snapshot_map(snapshot_dir(root, parent_id))
                if parent_id else {})
        return _changed_paths(base, copied)
    return _diff_hashes(parent_hashes, copied_hashes)


# A repair round labels its checkpoint with the fix prompt's first line, which
# is boilerplate with no identifying detail ("Your last change failed this
# check:"). Fold that bare prefix to a clean, generic label so the checkpoint
# list does not show a wall of identical, uninformative titles.
_BARE_LABEL_PREFIX = "your last change failed this check"
_BARE_LABELS = {
    _BARE_LABEL_PREFIX: "repair",
    _BARE_LABEL_PREFIX + ":": "repair",
}


def _clean_label(label) -> str:
    text = " ".join(str(label or "").split())
    if not text:
        text = "checkpoint"
    low = text.lower().rstrip(":")
    if low == _BARE_LABEL_PREFIX or low.startswith(_BARE_LABEL_PREFIX + ":"):
        text = "repair"
    return text[:MAX_LABEL]


def _now_iso() -> str:
    return (datetime.now(timezone.utc).isoformat(timespec="seconds")
            .replace("+00:00", "Z"))


def _new_id(seq: int, label: str) -> str:
    seed = f"{time.time_ns()}:{seq}:{label}".encode("utf-8", "replace")
    return f"cp_{int(seq):04d}_{hashlib.sha1(seed).hexdigest()[:6]}"


def _git_head(root: Path) -> str:
    """The repository's current ``HEAD`` SHA, or '' outside a git checkout.

    Bounded and argv-only: a missing ``git``, a non-repository folder or a
    slow/hung process must never delay a checkpoint or an undo. The result is
    recorded with each checkpoint so ``undo`` can notice a commit made after
    the run instead of silently restoring over it (DF-005).
    """
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=2,
            stdin=subprocess.DEVNULL, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _short_sha(sha: str) -> str:
    text = str(sha or "").strip()
    return text[:8] if text else "?"


# --- create / list ------------------------------------------------------------

def create_checkpoint(root, label: str, mode: str = "task",
                      parent_id: str | None = None,
                      wal_id: str = "",
                      require_complete: bool = False,
                      content_addressed: bool = True,
                      root_task_id: str = "",
                      metadata: dict | None = None,
                      session_id: str = "",
                      branch_name: str = "",
                      turn_id: str = "",
                      accepted_effects=None,
                      task_id: str = "",
                      run_id: str = "",
                      acceptance_id: str = "",
                      acceptance_type: str = "") -> dict:
    """Snapshot the tracked workspace and append one checkpoint.

    `parent_id` defaults to the active head, which makes the normal case a
    linear history and a create-after-restore a branch.  The new checkpoint
    becomes the active head.

    `wal_id` binds the checkpoint to the WAL (task journal) that recorded it;
    recovery verifies this exact association before restoring, so a checkpoint
    created by another task can never be substituted.

    ``require_complete`` makes this strict: if any tracked file cannot be
    copied and hash-verified, or its integrity manifest cannot be written, no
    checkpoint entry is added and ``CheckpointError`` is raised. Pre-run and
    pre-restore safety checkpoints use it so recovery can never offer an
    incomplete safety net. The default preserves legacy non-recovery behavior
    (an incomplete checkpoint remains usable by ``checkout``/``undo`` but is
    explicitly refused by recovery because it has no verified manifest).

    ``content_addressed`` stores the snapshot bytes in the shared recovery
    store (``.pedacito/recovery/objects/...``) instead of a per-checkpoint
    directory tree, and records a manifest whose ``storage`` is
    ``"content_addressed"``. :func:`restore_checkpoint` reads both formats
    transparently; ``content_addressed=True`` is the default (WP-9102.6), so
    a fresh checkpoint never copies a redundant full-tree directory snapshot.
    Pass ``content_addressed=False`` for a legacy directory snapshot.
    """
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    _install_effect_capture_hooks()
    active_at_start = _peek_active_effect_run(root)
    eff_root_task_id = (
        str(root_task_id or "").strip()
        or str((active_at_start or {}).get("root_task_id") or "").strip())
    if mode not in MODES:
        raise CheckpointError(
            f"Unknown checkpoint mode {mode!r}; choose from {', '.join(MODES)}.")
    label = _clean_label(label)
    # The git HEAD is read outside the index lock: `git rev-parse` is a
    # subprocess that can block, and it must never be held under the
    # cross-process `_ckpt_index_lock` (WP-9102.6).
    git_head = _git_head(root)

    with _ckpt_index_lock(root):
        data = _load_index(root)
        head_before = str(data.get("head_id") or "")
        last_id = (str(data["checkpoints"][-1].get("id") or "")
                   if data["checkpoints"] else "")
        parent = str(parent_id) if parent_id else None
        if parent is not None and _find_entry(data, parent) is None:
            raise CheckpointError(f"No parent checkpoint {parent!r}.")
        if parent is None:
            parent = data.get("head_id")
        # A checkpoint created while the active head is an older checkpoint
        # (or attached to a non-head parent) is a branch, not linear history.
        # Remember it so GC never deletes an active user branch even if the
        # head later moves back to its sibling (R6-NEW-02).
        branch_created = bool(
            parent_id and str(parent_id) != head_before
            or (head_before and last_id and head_before != last_id))

        seq = int(data.get("next_seq") or 1)
        cp_id = _new_id(seq, label)
        while _find_entry(data, cp_id) is not None \
                or snapshot_dir(root, cp_id).exists():
            seq += 1
            cp_id = _new_id(seq, label)

        target = snapshot_dir(root, cp_id)
        tmp = target.with_name(target.name + ".tmp")
        current = dict(iter_workspace_files(root))
        copied: dict[str, Path] = {}
        hashes: dict[str, str] = {}
        failed: list[str] = []
        if content_addressed:
            # Store each tracked file once in the shared recovery store, keyed
            # by its full SHA-256; the snapshot manifest then names digests
            # instead of a directory tree.
            store = _recovery_store(root)
            for rel, src in current.items():
                try:
                    blob = src.read_bytes()
                except OSError:
                    failed.append(rel)
                    continue
                digest = hashlib.sha256(blob).hexdigest()
                try:
                    store.put(blob)
                except OSError:
                    failed.append(rel)
                    continue
                copied[rel] = store.object_path(digest)
                hashes[rel] = digest
            if failed:
                # A content-addressed snapshot has no directory tree to fall
                # back on: a partial store is un-restorable, so fail cleanly
                # rather than record a checkpoint without a usable recovery
                # point (W059). Any blob already written is immutable and
                # deduplicated, so nothing existing is corrupted.
                sample = ", ".join(sorted(failed)[:5])
                try:
                    snapshot_manifest_path(root, cp_id).unlink()
                except OSError:
                    pass
                raise CheckpointError(
                    f"snapshot incomplete: {len(failed)} file(s) could not be "
                    f"copied and verified ({sample})")
        else:
            # The temp tree is only built for a legacy directory snapshot; a
            # content-addressed snapshot never touches `snapshots/`.
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True, exist_ok=True)
            use_fast_copy = (fileio.copy_file_atomic is _REAL_COPY_FILE_ATOMIC)
            for rel, src in current.items():
                dest = tmp / rel
                try:
                    if use_fast_copy:
                        digest = _copy_and_hash_atomic(src, dest)
                    else:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        digest = _file_sha256(src)
                        fileio.copy_file_atomic(src, dest)
                except OSError:
                    failed.append(rel)
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                    continue
                if require_complete and _file_sha256(dest) != digest:
                    failed.append(rel)
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                    continue
                copied[rel] = dest
                hashes[rel] = digest
            if failed and require_complete:
                shutil.rmtree(tmp, ignore_errors=True)
                sample = ", ".join(sorted(failed)[:5])
                raise CheckpointError(
                    f"snapshot incomplete: {len(failed)} file(s) could not be "
                    f"copied and verified ({sample})")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(target, ignore_errors=True)
            os.replace(tmp, target)
            # The temporary directory no longer exists under its old name;
            # point every record at the final snapshot so the hash comparison
            # reads the copied bytes instead of empty paths.
            copied = {rel: target / rel for rel in copied}

        # Only a complete copy gets a manifest. A failed copy remains a legacy
        # checkpoint (normal undo/checkout still work) but recovery refuses it.
        if not failed:
            try:
                _write_snapshot_manifest(
                    root, cp_id, str(wal_id or ""), hashes,
                    storage="content_addressed" if content_addressed
                    else "directory")
            except (OSError, CheckpointError) as exc:
                # A content-addressed checkpoint is unusable without its
                # manifest (there is no directory tree to fall back on), so it
                # fails cleanly regardless of `require_complete` (W059).
                if require_complete or content_addressed:
                    shutil.rmtree(target, ignore_errors=True)
                    try:
                        snapshot_manifest_path(root, cp_id).unlink()
                    except OSError:
                        pass
                    raise CheckpointError(
                        f"snapshot manifest could not be written: {exc}") from exc
                # Keep the legacy directory checkpoint; it simply has no
                # verified manifest, so recovery will refuse it.

        try:
            changed = _changed_paths_fast(root, parent, hashes, copied)

            entry = {
                "id": cp_id,
                "parent_id": parent,
                "timestamp": _now_iso(),
                "mode": mode,
                "label": label,
                "wal_id": str(wal_id or ""),
                # The git HEAD at snapshot time lets `undo` refuse a restore that
                # would overwrite a commit made after the run (DF-005). Pre-existing
                # checkpoints simply lack the key and stay fully usable.
                "git_head": git_head,
                "files_changed": changed,
                # BUG-14: `file_count` used to mean "files in the snapshot", so a
                # 14-file project with 3 changed files looked like "14 files
                # changed". Keep `file_count` as the changed count and name both
                # totals explicitly.
                "file_count": len(changed),
                "changed_file_count": len(changed),
                "snapshot_file_count": len(copied),
                # Root-task attribution (WP-9314 / Slice 14C): lets a
                # multi-run undo collect every checkpoint belonging to one
                # durable root task without guessing from labels.
                "root_task_id": eff_root_task_id,
                # WP-9316 (Slice 16B): optional conversation-branch link so a
                # checkpoint can be forked back into a session branch.
                "session_id": str(session_id or ""),
                "branch_name": str(branch_name or ""),
                "turn_id": str(turn_id or ""),
            }
            accepted_records: list[dict] = []
            if mode != "restore":
                capture_ctx = (active_at_start
                               if active_at_start is not None else None)
                if capture_ctx is not None or accepted_effects is not None:
                    accepted_records = _finalize_accepted_effects_for_checkpoint(
                        root, cp_id, capture_ctx, accepted_effects,
                        task_id=task_id,
                        run_id=run_id,
                        root_task_id=eff_root_task_id,
                        wal_id=wal_id,
                        acceptance_id=acceptance_id,
                        acceptance_type=acceptance_type,
                        label=label,
                        metadata=metadata,
                    )
            if accepted_records or accepted_effects is not None:
                entry["effect_owned"] = True
                entry["accepted_effects"] = [
                    str(r.get("effect_id") or "")
                    for r in accepted_records
                    if str(r.get("effect_id") or "")]
                entry["accepted_effect_count"] = len(accepted_records)
                entry["acceptance_id"] = str(acceptance_id or "").strip() or cp_id
            eff_task = (str(task_id or "").strip()
                        or str((active_at_start or {}).get("task_id") or "").strip())
            eff_run = (str(run_id or "").strip()
                       or str((active_at_start or {}).get("run_id") or "").strip())
            if eff_task:
                entry["task_id"] = eff_task
            if eff_run:
                entry["run_id"] = eff_run
            if metadata:
                entry["metadata"] = dict(metadata)
            if branch_created:
                entry["branch"] = True
            data["checkpoints"].append(entry)
            data["head_id"] = cp_id
            data["next_seq"] = seq + 1
            _save_index(root, data)
            if mode != "restore":
                if active_at_start is not None:
                    _clear_active_effect_run(
                        root,
                        expected_id=str(active_at_start.get("checkpoint_id")
                                        or ""))
                if mode not in ("restore", "cancelled"):
                    _ensure_active_effect_run(
                        root, entry, task_id=task_id,
                        root_task_id=eff_root_task_id,
                        run_id=run_id, wal_id=wal_id)
        except BaseException:
            # R6-NEW-04 / W059: a failed checkpoint must never leave an
            # unindexed manifest (or snapshot tree) behind, regardless of
            # `require_complete` -- post-run callers use the default False.
            shutil.rmtree(target, ignore_errors=True)
            try:
                snapshot_manifest_path(root, cp_id).unlink()
            except OSError:
                pass
            raise
        return dict(entry)


def _baseline_checkpoint_strict(root, label: str, mode: str,
                                root_task_id: str = "") -> dict:
    """`ensure_baseline` without swallowing a snapshot failure."""
    with _ckpt_index_lock(root):
        data = _load_index(root)
        if data["checkpoints"]:
            entry = _find_entry(data, data.get("head_id") or "")
            if entry is not None:
                return dict(entry)
            raise CheckpointError(
                "the active checkpoint head is missing from index.json")
    return create_checkpoint(root, label, mode=mode, require_complete=True,
                             root_task_id=root_task_id)


_LAST_CHECKPOINT_ERROR: BaseException | None = None


def ensure_baseline(root, label: str = "baseline",
                    mode: str = "task", root_task_id: str = "") -> dict | None:
    """Record the pre-run baseline only when no checkpoint exists yet.

    Returns the baseline entry (existing or newly created), or None when the
    workspace cannot be snapshotted.
    """
    global _LAST_CHECKPOINT_ERROR
    try:
        entry = _baseline_checkpoint_strict(root, label, mode, root_task_id)
        if isinstance(entry, dict) and entry.get("id"):
            _ensure_active_effect_run(
                root, entry, root_task_id=root_task_id)
        return entry
    except (OSError, CheckpointError) as exc:
        _LAST_CHECKPOINT_ERROR = exc
        return None


def _probe_checkpoint_storage_writable(root) -> None:
    """Fail closed when the checkpoint store cannot be written (W059).

    The unchanged-head fast path normally reuses an existing checkpoint
    without writing anything, so a read-only ``.pedacito/checkpoints``
    directory used to pass the pre-run guard and let a mutating command
    (e.g. ``pdc rename --apply``) rewrite workspace files with no writable
    recovery store.  Create and unlink a tiny probe file in the checkpoint
    directory so the fast path still proves storage is writable before
    returning an existing head.
    """
    d = checkpoint_root(root)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CheckpointError(
            f"checkpoint storage is not writable: {d} ({exc})") from exc
    probe = d / f".write-probe-{os.getpid()}-{time.time_ns()}.tmp"
    fd = None
    try:
        fd = os.open(str(probe), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, b"pedacito checkpoint writability probe\n")
        os.fsync(fd)
        os.close(fd)
        fd = None
        probe.unlink()
    except PermissionError as exc:
        raise PermissionError(
            f"checkpoint storage is not writable: {d} ({exc})") from exc
    except OSError as exc:
        raise CheckpointError(
            f"checkpoint storage is not writable: {d} ({exc})") from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            probe.unlink()
        except OSError:
            pass


def _ensure_pre_run_checkpoint_strict(root, label: str, mode: str,
                                      wal_id: str,
                                      root_task_id: str = "") -> dict:
    """The failing body of `ensure_pre_run_checkpoint` (raises on error)."""
    with _ckpt_index_lock(root):
        if not wal_id:
            data = _load_index(root)
            if data["checkpoints"]:
                head = _find_entry(data, data.get("head_id") or "")
                if head is None:
                    head = data["checkpoints"][-1]
                # `_checkpoint_snapshot_map` reads both the legacy
                # directory snapshot and a content-addressed snapshot, so
                # the "unchanged head" fast path works either way.
                try:
                    head_map = _checkpoint_snapshot_map(
                        root, str(head.get("id") or ""))
                except CheckpointError:
                    head_map = None
                if head_map is not None:
                    live = dict(iter_workspace_files(root))
                    if not _changed_paths(head_map, live):
                        _probe_checkpoint_storage_writable(root)
                        return dict(head)
        entry = create_checkpoint(root, label, mode=mode, wal_id=wal_id,
                                  require_complete=True,
                                  root_task_id=root_task_id)
        _mark_pre_run(root, str(entry.get("id") or ""))
        entry["pre_run"] = True
        return entry


def ensure_pre_run_checkpoint(root, label: str = "pre-run",
                              mode: str = "task", wal_id: str = "",
                              root_task_id: str = "") -> dict | None:
    """Record a pre-run checkpoint that ALWAYS matches the live workspace.

    Unlike :func:`ensure_baseline` (which only snapshots when no checkpoint
    exists yet), this re-snapshots whenever the tracked files have drifted
    from the active head since it was recorded -- a manual edit, a
    ``git commit`` or a ``pedacito rename`` between runs. The returned
    checkpoint (existing or freshly created) is then the exact ``parent_id``
    for the task's post-run checkpoint, so Undo restores the true pre-task
    state instead of an older one.

    With ``wal_id`` (the owning WAL's UUID), a *fresh* checkpoint bound to that
    UUID is always recorded -- the historical "reuse the unchanged head" fast
    path cannot bind a shared head to a new task, and rollback must be able to
    verify the exact UUID association. Without ``wal_id`` (legacy callers) the
    fast path is preserved.

    Returns None when the workspace cannot be snapshotted (legacy behavior).
    Mutating runs use :func:`acquire_pre_run_checkpoint`, which fails closed.
    """
    global _LAST_CHECKPOINT_ERROR
    try:
        entry = _ensure_pre_run_checkpoint_strict(
            root, label, mode, wal_id, root_task_id=root_task_id)
        if isinstance(entry, dict) and entry.get("id"):
            _ensure_active_effect_run(
                root, entry, wal_id=wal_id,
                root_task_id=root_task_id)
        return entry
    except (OSError, CheckpointError) as exc:
        _LAST_CHECKPOINT_ERROR = exc
        return None


def _checkpoint_required_message(action: str, exc: BaseException,
                                 root) -> str:
    try:
        store = str(checkpoint_root(root))
    except Exception:
        store = ".pedacito/checkpoints"
    return (f"{action} failed: {exc}. No files were changed because a valid "
            "recovery point is required before editing. Check free disk space "
            f"and write permissions for {store} (and the recovery store under "
            ".pedacito/recovery), then retry. If you intentionally run without "
            "checkpoints, disable them in config.")


def acquire_pre_run_checkpoint(root, label: str = "pre-run", *,
                               mode: str = "task", wal_id: str = "",
                               enabled: bool = True, baseline: bool = False,
                               require: bool = True, on_error=None,
                               root_task_id: str = "") -> dict | None:
    """The ONE front-door helper for a pre-run checkpoint (W059).

    When ``enabled`` is false (``checkpoints = false``), returns None and the
    caller may proceed without a checkpoint. Otherwise a missing/failed
    checkpoint raises :class:`CheckpointRequiredError` by default, so every
    mutating surface (task loop, interleaved, scaffold, rename, codemod, GUI)
    blocks before touching source files instead of swallowing the error.
    ``require=False`` is only for read-only/review paths where the baseline is
    best-effort.
    """
    global _LAST_CHECKPOINT_ERROR
    if not enabled:
        return None
    action = ("baseline checkpoint" if baseline else "pre-run checkpoint")
    try:
        _LAST_CHECKPOINT_ERROR = None
        if baseline:
            entry = ensure_baseline(root, label, mode=mode,
                                    root_task_id=root_task_id)
        else:
            entry = ensure_pre_run_checkpoint(
                root, label, mode=mode, wal_id=wal_id,
                root_task_id=root_task_id)
        if entry is None:
            cause = _LAST_CHECKPOINT_ERROR
            raise (cause if cause is not None else CheckpointError(
                "snapshot could not be created"))
        if not isinstance(entry, dict) or not entry.get("id"):
            raise CheckpointError(
                "checkpoint creation returned no checkpoint id")
        return entry
    except Exception as exc:
        if require:
            raise CheckpointRequiredError(
                _checkpoint_required_message(action, exc, root)) from exc
        if on_error is not None:
            try:
                on_error(str(exc))
            except Exception:
                pass
        else:
            try:
                from . import workspace
                workspace.log_event(
                    root, f"{action} skipped: {exc}", "WARN")
            except Exception:
                pass
        return None


def record_checkpoint(root, label: str, *, mode: str = "task",
                      wal_id: str = "", enabled: bool = True,
                      require_complete: bool = False,
                      prefix: str = "checkpoint",
                      on_error=None, root_task_id: str = "",
                      accepted_effects=None, task_id: str = "",
                      run_id: str = "",
                      acceptance_id: str = "",
                      acceptance_type: str = "") -> dict | None:
    """Best-effort post-run checkpoint through one shared error boundary.

    Unlike a pre-run checkpoint, a post-run failure does not block a run whose
    edits already landed; it is logged and None returned. `create_checkpoint`
    itself now cleans up any manifest/snapshot it staged on failure, so this
    helper can never leak an orphan manifest (R6-NEW-04).
    """
    if not enabled:
        return None
    try:
        entry = create_checkpoint(root, label, mode=mode, wal_id=wal_id,
                                  require_complete=require_complete,
                                  root_task_id=root_task_id,
                                  accepted_effects=accepted_effects,
                                  task_id=task_id, run_id=run_id,
                                  acceptance_id=acceptance_id,
                                  acceptance_type=acceptance_type)
        if not isinstance(entry, dict) or not entry.get("id"):
            raise CheckpointError(
                "checkpoint creation returned no checkpoint id")
        return entry
    except Exception as exc:
        if on_error is not None:
            try:
                on_error(str(exc))
            except Exception:
                pass
        else:
            try:
                from . import workspace
                workspace.log_event(root, f"{prefix} skipped: {exc}", "WARN")
            except Exception:
                pass
        return None


def _mark_pre_run(root, checkpoint_id: str) -> None:
    """Stamp a freshly created pre-run checkpoint as a run baseline.

    ``undo_last_run`` uses the flag to tell a pre-run baseline (a run was
    interrupted before recording its post checkpoint) from a completed run's
    post checkpoint, so a cancelled run's partial edits revert to the baseline
    itself instead of jumping to the baseline's parent -- the *previous*
    completed run (WP-9103.6)."""
    if not checkpoint_id:
        return
    with _ckpt_index_lock(root):
        data = _load_index(root)
        entry = _find_entry(data, checkpoint_id)
        if entry is not None:
            entry["pre_run"] = True
            _save_index(root, data)


def record_cancelled_checkpoint(root, label: str = "cancelled run",
                                mode: str = "cancelled",
                                wal_id: str = "",
                                root_task_id: str = "") -> dict | None:
    """Record a `cancelled` partial-edit checkpoint after a run is interrupted
    mid-write (WP-9103.6).

    The new checkpoint snapshots the current (partially edited) workspace with
    the run's ``pre`` baseline as its parent, so ``undo_last_run`` reverts ONLY
    the cancelled run's partial edits back to that baseline without a false
    clobber error. A clean cancellation (no tracked file actually changed) is a
    no-op and returns ``None`` -- there is nothing to revert.
    """
    root = Path(root).resolve()
    data = _load_index(root)
    head_id = str(data.get("head_id") or "")
    if not head_id:
        return None
    try:
        head_map = _checkpoint_snapshot_map(root, head_id)
    except CheckpointError:
        head_map = None
    if head_map is None:
        return None
    live = dict(iter_workspace_files(root))
    if not _changed_paths(head_map, live):
        return None
    return create_checkpoint(root, label, mode=mode, wal_id=wal_id,
                             root_task_id=root_task_id)


class CheckpointList(list):
    """The checkpoint list, carrying the active head as an attribute.

    The list itself is chronological; every entry also gains computed
    `head`, `depth` and `children` fields so a UI can draw the tree without
    a second round trip.
    """

    @property
    def head_id(self) -> str:
        return str(getattr(self, "_head_id", "") or "")

    @property
    def active_head_id(self) -> str:
        return self.head_id


def list_checkpoints(root) -> CheckpointList:
    """Chronological checkpoints with tree annotations and the active head."""
    data = _load_index(root)
    entries = [dict(c) for c in data["checkpoints"]]
    by_id = {str(c.get("id")): c for c in entries}
    head = str(data.get("head_id") or "")

    # Index children in one O(C) pass (was O(C^2): every entry re-scanned the
    # whole list) -- WP-9102.6.
    children_map: dict[str, list[str]] = {}
    for c in entries:
        pid = str(c.get("parent_id") or "")
        if pid:
            children_map.setdefault(pid, []).append(str(c.get("id")))

    # Memoized depth: each ancestor chain is walked once, so the total cost is
    # O(C) instead of O(C^2). Iterative (no recursion) to survive long linear
    # histories, and cycle-guarded.
    depth_by_id: dict[str, int] = {}

    def depth(cid: str) -> int:
        if cid in depth_by_id:
            return depth_by_id[cid]
        path: list[str] = []
        cur = cid
        seen: set[str] = set()
        while cur and cur in by_id and cur not in seen and cur not in depth_by_id:
            path.append(cur)
            seen.add(cur)
            cur = str(by_id[cur].get("parent_id") or "")
        # `cur` is now the first cached ancestor (base = its depth), or a
        # parentless/broken id (base = -1, so the nearest path node above it
        # gets depth 0).
        base = depth_by_id[cur] if cur in depth_by_id else -1
        for node in reversed(path):
            base += 1
            depth_by_id[node] = base
        return depth_by_id.get(cid, 0)

    for entry in entries:
        cid = str(entry.get("id"))
        entry["head"] = cid == head
        entry["is_head"] = cid == head
        entry["depth"] = depth(cid)
        entry["children"] = children_map.get(cid, [])

    out = CheckpointList(entries)
    out._head_id = head
    return out


# --- diff ---------------------------------------------------------------------

def _read_text_file(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if _is_binary_bytes(data):
        return None
    return data.decode("utf-8", errors="replace")


def _diff_pair(rel: str, before: Path | None, after: Path | None) -> dict:
    old_text = _read_text_file(before) if before is not None else ""
    new_text = _read_text_file(after) if after is not None else ""
    old_missing = before is not None and old_text is None
    new_missing = after is not None and new_text is None
    binary = old_missing or new_missing
    if old_text is None:
        old_text = ""
    if new_text is None:
        new_text = ""
    if binary:
        diff = ""
        added = removed = 0
    else:
        old_lines = old_text.splitlines(keepends=True)
        new_lines = new_text.splitlines(keepends=True)
        diff = "".join(difflib.unified_diff(
            old_lines, new_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}",
            n=3))
        added = sum(1 for ln in diff.splitlines()
                    if ln.startswith("+") and not ln.startswith("+++"))
        removed = sum(1 for ln in diff.splitlines()
                      if ln.startswith("-") and not ln.startswith("---"))
    if before is None:
        status = "added"
    elif after is None:
        status = "deleted"
    else:
        status = "modified"
    return {"path": rel, "status": status, "diff": diff, "binary": binary,
            "added": added, "removed": removed}


def _checkpoint_entry(root, checkpoint_id: str) -> tuple[dict, dict]:
    data = _load_index(root)
    cp_id = resolve_id(root, checkpoint_id)
    entry = _find_entry(data, cp_id)
    if entry is None:
        raise CheckpointError(f"No checkpoint {checkpoint_id!r}.")
    return data, entry


def diff_checkpoint(root, checkpoint_id: str,
                    against: str = "workspace") -> dict:
    """Unified diffs between a checkpoint and its parent or the live tree.

    `against="parent"` diffs parent -> checkpoint (what that run changed).
    `against="workspace"` diffs checkpoint -> current working tree (what is
    different right now).  Returns per-file records plus a combined diff.
    """
    root = Path(root).resolve()
    against = str(against or "workspace").lower()
    if against not in ("parent", "workspace"):
        raise CheckpointError(
            "against must be 'parent' or 'workspace'.")
    data, entry = _checkpoint_entry(root, checkpoint_id)
    cp_id = str(entry["id"])
    snap = _checkpoint_snapshot_map(root, cp_id)

    if against == "parent":
        parent_id = str(entry.get("parent_id") or "")
        base = (_checkpoint_snapshot_map(root, parent_id)
                if parent_id else {})
        # Parent -> checkpoint: files present now were added, files only in
        # the parent were deleted.
        before, after = base, snap
    else:
        base = snap
        after = dict(iter_workspace_files(root))
        before = base

    changed = _changed_paths(before, after)
    files = []
    for rel in changed:
        rec = _diff_pair(rel, before.get(rel), after.get(rel))
        # The status names the move parent->checkpoint, or checkpoint->live.
        files.append(rec)

    combined = "\n".join(f["diff"] for f in files if f["diff"])
    return {
        "id": cp_id,
        "label": entry.get("label", ""),
        "against": against,
        "base_id": str(entry.get("parent_id") or "")
        if against == "parent" else cp_id,
        "files": files,
        "file_diffs": {f["path"]: f["diff"] for f in files},
        "diffs": {f["path"]: f["diff"] for f in files},
        "changed_files": [f["path"] for f in files],
        "changed": [f["path"] for f in files],
        "paths": [f["path"] for f in files],
        "diff": combined,
        "added": sum(int(f["added"]) for f in files),
        "removed": sum(int(f["removed"]) for f in files),
        "count": len(files),
    }


# --- WP-9316 (Slice 16B): branch links, checkpoint diffs/auth, hunk revisions


def link_checkpoint_branch(root, checkpoint_id: str, *, session_id: str = "",
                           branch_name: str = "", turn_id: str = "",
                           metadata: dict | None = None) -> dict:
    """Attach a conversation session/branch/turn link to a checkpoint entry.

    The link is metadata only: the checkpoint snapshot and parent chain are
    unchanged.  Returns the updated entry.
    """
    root = Path(root).resolve()
    with _ckpt_index_lock(root):
        data, entry = _checkpoint_entry(root, checkpoint_id)
        if session_id:
            entry["session_id"] = str(session_id)
        if branch_name:
            entry["branch_name"] = str(branch_name)
        if turn_id:
            entry["turn_id"] = str(turn_id)
        if metadata:
            merged = dict(entry.get("metadata") or {})
            merged.update(metadata)
            entry["metadata"] = merged
        _save_index(root, data)
        return dict(entry)


set_checkpoint_branch = link_checkpoint_branch
link_branch = link_checkpoint_branch


def checkpoint_branches(root, checkpoint_id: str = "",
                        session_id: str = "") -> list[dict]:
    """Checkpoint entries linked to a checkpoint / session / branch."""
    root = Path(root).resolve()
    data = _load_index(root)
    out: list[dict] = []
    cid = str(checkpoint_id or "").strip()
    sid = str(session_id or "").strip()
    if cid:
        try:
            cid = resolve_id(root, cid)
        except CheckpointError:
            return []
    for entry in data.get("checkpoints") or []:
        if cid and str(entry.get("id")) != cid:
            continue
        if sid and str(entry.get("session_id") or "") != sid:
            continue
        if not cid and not sid:
            if not (entry.get("session_id") or entry.get("branch_name")):
                continue
        out.append(dict(entry))
    return out


branches_for_checkpoint = checkpoint_branches


def branch_from_checkpoint(root, checkpoint_id: str, label: str = "branch",
                           mode: str = "task", *,
                           metadata: dict | None = None,
                           session_id: str = "",
                           branch_name: str = "",
                           turn_id: str = "",
                           require_complete: bool = False) -> dict:
    """Create a new checkpoint branched from an existing one (parent chain
    preserved, active head moved to the new branch)."""
    root = Path(root).resolve()
    parent = resolve_id(root, checkpoint_id)
    entry = create_checkpoint(
        root, label, mode=mode, parent_id=parent,
        require_complete=require_complete, metadata=metadata,
        session_id=session_id, branch_name=branch_name, turn_id=turn_id)
    return entry


fork_checkpoint = branch_from_checkpoint


def diff_checkpoints(root, checkpoint_a: str, checkpoint_b: str) -> dict:
    """Diff two checkpoint snapshots directly (checkpoint A -> B)."""
    root = Path(root).resolve()
    data_a, entry_a = _checkpoint_entry(root, checkpoint_a)
    data_b, entry_b = _checkpoint_entry(root, checkpoint_b)
    id_a, id_b = str(entry_a["id"]), str(entry_b["id"])
    before = _checkpoint_snapshot_map(root, id_a)
    after = _checkpoint_snapshot_map(root, id_b)
    changed = _changed_paths(before, after)
    files = [_diff_pair(rel, before.get(rel), after.get(rel))
             for rel in changed]
    combined = "\n".join(f["diff"] for f in files if f["diff"])
    return {
        "a": id_a,
        "b": id_b,
        "from_id": id_a,
        "to_id": id_b,
        "label_a": entry_a.get("label", ""),
        "label_b": entry_b.get("label", ""),
        "files": files,
        "changed_files": [f["path"] for f in files],
        "changed": [f["path"] for f in files],
        "diff": combined,
        "unified_diff": combined,
        "added": sum(int(f["added"]) for f in files),
        "removed": sum(int(f["removed"]) for f in files),
        "count": len(files),
        "same": not files,
    }


compare_checkpoints = diff_checkpoints
compare_attempts = diff_checkpoints


class _RevisionResult(dict):
    @property
    def ok(self) -> bool:
        return bool(self.get("ok"))

    def __bool__(self) -> bool:
        return self.ok


def _now_iso_cp() -> str:
    from datetime import datetime, timezone
    return (datetime.now(timezone.utc).isoformat(timespec="seconds")
            .replace("+00:00", "Z"))


def record_hunk(root, hunk_id: str, *, file: str = "", before: str = "",
                after: str = "", requirement_id: str = "",
                metadata: dict | None = None) -> _RevisionResult:
    """Record the first revision of a review hunk in the checkpoint index."""
    root = Path(root).resolve()
    hid = str(hunk_id or "").strip()
    if not hid:
        return _RevisionResult(ok=False, status="rejected",
                               reason="missing_hunk_id")
    with _ckpt_index_lock(root):
        data = _load_index(root)
        rows = data.setdefault("hunks", {}).setdefault(hid, [])
        if rows:
            return revise_hunk(
                root, hid, before=before, after=after, file=file,
                base_revision=len(rows), requirement_id=requirement_id,
                metadata=metadata)
        entry = {
            "hunk_id": hid, "revision": 1, "base_revision": 0,
            "file": str(file or ""), "before": str(before or ""),
            "after": str(after or ""), "original": str(before or ""),
            "revised": str(after or ""),
            "requirement_id": str(requirement_id or ""),
            "status": "recorded", "created_at": _now_iso_cp(),
            "metadata": dict(metadata or {}),
        }
        rows.append(entry)
        _save_index(root, data)
        out = _RevisionResult(dict(entry))
        out.update(ok=True)
        return out


def revise_hunk(root, hunk_id: str, *, before: str | None = None,
                after: str | None = None, original: str | None = None,
                revised: str | None = None, file: str = "",
                base_revision: int | None = None, reason: str = "",
                requirement_id: str = "", metadata: dict | None = None,
                strict: bool = False) -> _RevisionResult:
    """Append a new hunk revision; stale/unknown bases are rejected and old
    revisions stay untouched."""
    import copy as _copy
    root = Path(root).resolve()
    hid = str(hunk_id or "").strip()
    with _ckpt_index_lock(root):
        data = _load_index(root)
        rows = data.setdefault("hunks", {}).setdefault(hid, [])
        current = len(rows)
        if base_revision is None and current:
            base_revision = current
        if base_revision is not None:
            try:
                base = int(base_revision)
            except (TypeError, ValueError):
                out = _RevisionResult(ok=False, status="rejected",
                                      reason="malformed_hunk_revision",
                                      hunk_id=hid, current_revision=current)
                if strict:
                    raise CheckpointError(str(out["reason"]))
                return out
            if base != current:
                stale = base < current
                out = _RevisionResult(
                    ok=False, status="rejected",
                    reason=("stale_hunk_revision" if stale
                            else "unknown_hunk_revision"),
                    hunk_id=hid, base_revision=base, revision=current)
                if strict:
                    raise CheckpointError(str(out["reason"]))
                return out
        new_before = (before if before is not None
                      else original if original is not None
                      else (rows[-1].get("after", "") if rows else ""))
        new_after = (after if after is not None
                     else revised if revised is not None
                     else (rows[-1].get("after", "") if rows else ""))
        entry = {
            "hunk_id": hid, "revision": current + 1,
            "base_revision": current,
            "file": str(file or (rows[-1].get("file", "") if rows else "")),
            "before": str(new_before or ""), "after": str(new_after or ""),
            "original": str(new_before or ""),
            "revised": str(new_after or ""),
            "requirement_id": str(
                requirement_id or (rows[-1].get("requirement_id", "")
                                    if rows else "")),
            "reason": str(reason or ""), "status": "revised",
            "created_at": _now_iso_cp(),
            "metadata": _copy.deepcopy(metadata or {}),
        }
        rows.append(entry)
        _save_index(root, data)
        out = _RevisionResult(_copy.deepcopy(entry))
        out.update(ok=True)
        return out


record_hunk_revision = revise_hunk


def hunk_revisions(root, hunk_id: str = "") -> list[dict]:
    root = Path(root).resolve()
    data = _load_index(root)
    hunks = data.get("hunks") or {}
    if hunk_id:
        return [dict(r) for r in hunks.get(str(hunk_id), [])]
    out: list[dict] = []
    for rows in hunks.values():
        out.extend(dict(r) for r in rows)
    return out


def diff_hunk_revisions(root, hunk_id: str, rev_a: Any = None,
                        rev_b: Any = None) -> dict:
    import difflib
    rows = hunk_revisions(root, hunk_id)
    def _pick(rev):
        if rev is None:
            return None
        try:
            want = int(rev)
        except (TypeError, ValueError):
            return None
        return next((r for r in rows
                     if int(r.get("revision") or 0) == want), None)
    a = _pick(rev_a) if rev_a is not None else (
        rows[-2] if len(rows) >= 2 else None)
    b = _pick(rev_b) if rev_b is not None else (rows[-1] if rows else None)
    old_text = str((a or {}).get("after") or "")
    new_text = str((b or {}).get("after") or "")
    diff = "".join(difflib.unified_diff(
        old_text.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=f"{hunk_id}@{(a or {}).get('revision', '?')}",
        tofile=f"{hunk_id}@{(b or {}).get('revision', '?')}"))
    return {"hunk_id": str(hunk_id), "a": a, "b": b,
            "revision_a": (a or {}).get("revision"),
            "revision_b": (b or {}).get("revision"),
            "diff": diff, "changed": old_text != new_text}


# --- restore ------------------------------------------------------------------

def _safe_relative(root: Path, rel) -> str:
    """Normalise `rel` and prove it stays inside `root`."""
    text = str(rel or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text:
        raise CheckpointError("An empty file path cannot be restored.")
    candidate = Path(text)
    if candidate.is_absolute():
        raise CheckpointError(f"Refusing an absolute path: {rel!r}")
    try:
        security.resolve_safe_path(root, text)
    except (security.SecurityError, OSError, ValueError, RuntimeError) as exc:
        raise CheckpointError(f"Refusing unsafe path {rel!r}: {exc}") from exc
    return Path(text).as_posix()


def _prune_empty_dirs(root: Path, start: Path) -> None:
    parent = start
    resolved_root = root.resolve()
    # Path containment, not a string prefix: `/proj` must not also match the
    # sibling `/project/...` (str.startswith would), and a parent reached
    # through a symlink or `..` must not be climbed past the real root.
    while parent != root and parent.resolve().is_relative_to(resolved_root):
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def _delete_tracked(root: Path, rel: str) -> bool:
    # A restore must never unlink secret/credential material, even by accident.
    if security.is_sensitive_path(rel):
        return False
    p = root / rel
    if p.is_symlink() or security.is_junction_or_reparse(p):
        try:
            p.unlink()
            return True
        except OSError:
            return False
    if not p.is_file():
        return False
    try:
        p.unlink()
    except OSError:
        return False
    _prune_empty_dirs(root, p.parent)
    return True


def _restore_checkpoint_impl(root, checkpoint_id: str, files=None,
                             dry_run: bool = False) -> dict:
    """Restore selected files, or the whole workspace, from a checkpoint.

    Any dirty changes are captured as a ``restore`` checkpoint first, so the
    one-click undo is itself undoable.  The restored checkpoint becomes the
    active head: the next run branches from it.  With ``dry_run=True`` the
    preview computes every restore/delete/identical entry WITHOUT writing any
    file, creating a safety checkpoint or moving the active head (R6-NEW-01).
    """
    root = Path(root).resolve()
    # `_ckpt_index_lock` (a per-root re-entrant cross-process lock) is held
    # across the whole operation (read snapshot, capture the safety checkpoint,
    # restore files, set the head) so a concurrent checkpoint create/restore
    # cannot interleave a snapshot write with this restore's read-modify-write
    # of the index.  It is re-entrant, so the nested
    # `create_checkpoint`/`_set_head` acquisitions are safe.
    lock_ctx = nullcontext() if dry_run else _ckpt_index_lock(root)
    with lock_ctx:
        data, entry = _checkpoint_entry(root, checkpoint_id)
        cp_id = str(entry["id"])
        snap = _checkpoint_snapshot_map(root, cp_id)

        if files is not None:
            if isinstance(files, (str, Path)):
                files = [files]
            selected = []
            for item in files:
                if isinstance(item, dict):
                    item = item.get("path") or item.get("rel") or item.get("file")
                selected.append(_safe_relative(root, item))
            selected = sorted(set(selected))
            target = {rel: snap[rel] for rel in selected if rel in snap}
            current = {rel: root / rel for rel in selected
                       if (root / rel).is_file()
                       and not (root / rel).is_symlink()}
            affected = selected
        else:
            target = dict(snap)
            current = dict(iter_workspace_files(root))
            affected = sorted(set(target) | set(current))

        # Dirty only when an affected path differs from the checkpoint.  A
        # clean restore (same bytes) needs no safety snapshot.
        target_hashes = {rel: _file_hash(p) for rel, p in target.items()}
        current_hashes = {rel: _file_hash(p) for rel, p in current.items()}
        dirty = any(target_hashes.get(rel) != current_hashes.get(rel)
                    for rel in affected)

        safety = None
        if dirty and not dry_run:
            safety = create_checkpoint(
                root,
                f"Before restoring {entry.get('label') or cp_id}",
                mode="restore",
                parent_id=str(data.get("head_id")
                              or entry.get("parent_id") or "")
                or None,
                require_complete=True)

        restored: list[str] = []
        deleted: list[str] = []
        skipped: list[str] = []
        identical: list[str] = []

        if files is not None:
            # Explicit files: copy when the checkpoint has them, remove when
            # the checkpoint says they did not exist yet.
            for rel in affected:
                dest = root / rel
                if rel in target:
                    if target_hashes.get(rel) == current_hashes.get(rel) \
                            and current_hashes.get(rel) is not None:
                        # The bytes on disk already match the checkpoint; skip
                        # the copy so an unchanged file's mtime is never
                        # rewritten (W090). A single-file restore must never
                        # touch every other file across the repo.
                        identical.append(rel)
                        continue
                    if dry_run:
                        restored.append(rel)
                    else:
                        try:
                            fileio.copy_file_atomic(target[rel], dest)
                            restored.append(rel)
                        except OSError:
                            skipped.append(rel)
                elif dry_run:
                    if rel in affected and (root / rel).is_file():
                        deleted.append(rel)
                elif _delete_tracked(root, rel):
                    deleted.append(rel)
        else:
            for rel, src in target.items():
                try:
                    _safe_relative(root, rel)
                except CheckpointError:
                    skipped.append(rel)
                    continue
                dest = root / rel
                if target_hashes.get(rel) == current_hashes.get(rel) \
                        and current_hashes.get(rel) is not None:
                    # Skip the copy: the file is already identical, so its
                    # mtime must stay untouched (W090).
                    identical.append(rel)
                    continue
                if dry_run:
                    restored.append(rel)
                    continue
                try:
                    fileio.copy_file_atomic(src, dest)
                    restored.append(rel)
                except OSError:
                    skipped.append(rel)
            for rel in current:
                if rel in target:
                    continue
                try:
                    _safe_relative(root, rel)
                except CheckpointError:
                    skipped.append(rel)
                    continue
                if dry_run:
                    deleted.append(rel)
                elif _delete_tracked(root, rel):
                    deleted.append(rel)

        previous_head = str(data.get("head_id") or "")
        if not dry_run:
            _set_head(root, cp_id)
        return {
            "ok": True,
            "checkpoint": cp_id,
            "label": entry.get("label", ""),
            "head_id": previous_head if dry_run else cp_id,
            "dry_run": bool(dry_run),
            "restored": sorted(restored),
            "restored_files": sorted(restored),
            "deleted": sorted(deleted),
            "deleted_files": sorted(deleted),
            "skipped": sorted(set(skipped)),
            "identical": sorted(set(identical)),
            "files": len(restored),
            "safety": safety,
            "safety_id": str(safety.get("id")) if safety else "",
        }


def restore_checkpoint(root, checkpoint_id: str, files=None,
                       dry_run: bool = False) -> dict:
    """Checkpoint restore with effect-capture suppressed.

    A restore (checkout/undo) is itself a reversal, never a new Pedacito
    accepted edit, so its writes/deletes must not enter the active run's
    accepted-effect capture stream.
    """
    with _suppress_effect_capture():
        result = _restore_checkpoint_impl(
            root, checkpoint_id, files=files, dry_run=dry_run)
    if not dry_run:
        _cleanup_workspace_lock_artifacts(root)
    return result


def _cleanup_workspace_lock_artifacts(root) -> None:
    """Remove zero-byte PLAN.md.lock / memory.md.lock after a restore/undo."""
    root_p = Path(root)
    for target in (root_p / "PLAN.md",
                   root_p / ".pedacito" / "memory.md",
                   root_p / ".pedacito" / "memory_records.json"):
        try:
            workspace.cleanup_empty_lock_file(target)
        except Exception:
            pass


def _undo_clobber_warning(root, head_entry: dict) -> str:
    """A non-empty warning when reverting to the pre-run state would overwrite
    workspace changes the last checkpoint's own delta does not cover -- a
    manual edit, a ``pedacito rename`` or a ``git commit`` made after the run.
    Returns '' when the live tree still matches the checkpoint (or drifted
    only in files the run itself changed, which undo is meant to revert)."""
    head_id = str(head_entry.get("id") or "")
    own = set(head_entry.get("files_changed") or [])
    try:
        head_map = _checkpoint_snapshot_map(root, head_id)
    except CheckpointError:
        return ""
    try:
        live = dict(iter_workspace_files(root))
        changed = _changed_paths(head_map, live)
    except OSError:
        return ""
    external = [rel for rel in changed if rel not in own]
    if not external:
        return ""
    listed = ", ".join(sorted(external)[:5])
    more = f" (+{len(external) - 5} more)" if len(external) > 5 else ""
    return (f"the working tree changed since that run in file(s) it did not "
            f"touch ({listed}{more}) -- a manual edit, rename or git commit. "
            "Undo would overwrite them.")


def _undo_git_head_warning(root, head_entry: dict) -> str:
    """A refusal message when the repo's ``HEAD`` moved after the checkpoint.

    Checkpoints created before this field existed (or in a non-git folder)
    carry no ``git_head`` and never block. Any failure to read git's HEAD is
    treated the same way: never turn an undo into a hard failure just because
    git is absent or slow.
    """
    recorded = str(head_entry.get("git_head") or "").strip()
    if not recorded:
        return ""
    current = _git_head(root)
    if not current or current == recorded:
        return ""
    return (f"git HEAD moved since that run "
            f"({_short_sha(recorded)} -> {_short_sha(current)}). "
            "Undo would restore files over a newer commit.")


def _undo_pending_external_backup(root) -> dict:
    """Revert the most recent un-restored external backup for `root`, if any.

    Returns the `external_backups` result dict (``{"ok": ..., "external_restored":
    [...], ...}``), or ``{"ok": False, "external_restored": []}`` when there is
    nothing to restore or the revert failed. Shared by the CLI, GUI and TUI undo
    paths so a broken host-app config is reverted in the same step everywhere
    (WP-8501 / WP-8521 BUG-019)."""
    try:
        from . import external_backups
        pending = [
            b for b in external_backups.list_external_backups(root)
            if not b.get("restored")
        ]
        if pending:
            return external_backups.undo_last_external_write(root)
    except Exception:
        pass
    return {"ok": False, "external_restored": []}


def _external_only_undo(ext: dict, note: str = "") -> dict:
    """The undo result for a step that reverted only an external file (no
    workspace checkpoint restore)."""
    result = {
        "ok": True,
        "undone_to": "",
        "from": "",
        "from_label": "external backup",
        "restored": [],
        "deleted": [],
        "identical": [],
        "files": 0,
        "safety_id": "",
        "external_restored": ext.get("external_restored", []),
    }
    if note:
        result["external_note"] = note
    return result


def _selective_undo_files(root, head_entry: dict, target_id: str) -> list[str]:
    """The paths the head checkpoint's legacy ``files_changed`` recorded.

    WP00: this is the conservative legacy fallback only. It never infers
    ownership from a whole-tree snapshot difference when the checkpoint has
    no recorded ownership list -- an unproven legacy checkpoint cannot justify
    an automatic selective overwrite. New checkpoints use accepted-effect
    records instead (``entry["effect_owned"]`` / ``accepted_effects``).
    """
    if not isinstance(head_entry, dict):
        return []
    recorded = head_entry.get("files_changed")
    if not isinstance(recorded, list):
        return []
    return sorted({str(p).replace("\\", "/") for p in recorded
                   if str(p or "").strip()})


def _checkpoint_root_task_id(entry: dict) -> str:
    """Best-effort root-task identity stored on a checkpoint entry."""
    if not isinstance(entry, dict):
        return ""
    for key in ("root_task_id", "task_root_id", "root_task"):
        val = entry.get(key)
        if isinstance(val, dict):
            val = (val.get("root_task_id") or val.get("id")
                   or val.get("task_id") or "")
        text = str(val or "").strip()
        if text:
            return text
    meta = entry.get("metadata")
    if isinstance(meta, dict):
        for key in ("root_task_id", "task_root_id"):
            text = str(meta.get(key) or "").strip()
            if text:
                return text
    return ""


def _verify_checkpoint_for_undo(root: Path, checkpoint_id: str) -> tuple[bool, str]:
    """Fail-closed snapshot integrity check used before a multi-run undo."""
    try:
        snap = _checkpoint_snapshot_map(root, checkpoint_id)
    except (CheckpointError, OSError, ValueError) as exc:
        return False, str(exc)
    manifest_path = snapshot_manifest_path(root, checkpoint_id)
    if manifest_path.is_file():
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            return False, f"snapshot manifest is unreadable/corrupt: {exc}"
        if not isinstance(raw, dict):
            return False, "snapshot manifest is not an object"
        if raw.get("complete") is not True:
            return False, "snapshot manifest is incomplete"
        files = raw.get("files")
        if not isinstance(files, dict):
            return False, "snapshot manifest has no file table"
        if int(raw.get("count") or 0) != len(files):
            return False, "snapshot manifest file count is inconsistent"
        for rel, digest in files.items():
            if not isinstance(rel, str) or not isinstance(digest, str) \
                    or not _MANIFEST_HASH_RE.fullmatch(digest):
                return False, f"snapshot manifest entry is malformed for {rel!r}"
            blob = snap.get(rel)
            if blob is None:
                return False, f"snapshot is missing file {rel!r}"
            try:
                actual = _file_sha256(blob)
            except OSError as exc:
                return False, f"snapshot file {rel!r} is unreadable: {exc}"
            if actual != digest:
                return False, f"snapshot file {rel!r} hash does not match"
        extra = sorted(set(snap) - set(files))
        if extra:
            return False, "snapshot has files absent from manifest: " + ", ".join(extra[:5])
    return True, ""


def _snapshot_full_hashes(root: Path, checkpoint_id: str) -> dict[str, str]:
    """``{rel: full_sha256}`` for an already-validated snapshot."""
    out: dict[str, str] = {}
    for rel, path in _checkpoint_snapshot_map(root, checkpoint_id).items():
        out[rel] = _file_sha256(path)
    return out


def _git_dirty_paths(root: Path) -> list[str]:
    """Read-only list of staged/unstaged/untracked paths for reporting."""
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain=v1", "-z"],
            shell=False, capture_output=True, timeout=2,
            stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    entries = (proc.stdout or b"").decode("utf-8", "replace").split("\0")
    out: list[str] = []
    i = 0
    while i < len(entries):
        item = entries[i]
        i += 1
        if not item or len(item) < 4:
            continue
        code, rel = item[:2], item[3:]
        if code[0] in "RC" or code[1] in "RC":
            i += 1
        if rel and rel not in out:
            out.append(rel)
    return sorted(out)


def _root_task_runs(root: Path, data: dict, root_task_id: str) -> dict:
    """Resolve the completed run entries belonging to `root_task_id`.

    Walks the parent chain of the newest matching checkpoint so a branch that
    merely shares an older root-task tag is not swept in. Returns a dict with
    `runs`, `entries`, `target_id`, `latest_id`, and `files` (the union of
    files changed by those runs)."""
    rid = str(root_task_id or "").strip()
    checkpoints_list = list(data.get("checkpoints") or [])
    by_id = {str(c.get("id") or ""): c for c in checkpoints_list}
    matches = [c for c in checkpoints_list
               if rid and _checkpoint_root_task_id(c) == rid]
    if not matches:
        return {"runs": [], "entries": [], "target_id": "",
                "latest_id": "", "files": []}
    latest = matches[-1]
    chain: list[dict] = []
    seen: set[str] = set()
    cur = latest
    while isinstance(cur, dict):
        cid = str(cur.get("id") or "")
        if not cid or cid in seen:
            break
        seen.add(cid)
        if _checkpoint_root_task_id(cur) == rid:
            chain.append(cur)
        parent = str(cur.get("parent_id") or "")
        cur = by_id.get(parent) if parent else None
    chain.reverse()
    if not chain:
        chain = matches
    runs = [c for c in chain
            if not c.get("pre_run") and str(c.get("mode") or "") != "restore"]
    # A root-task-tagged baseline with no parent (ensure_baseline) is the
    # pre-run target, not a run that changed every file.
    baseline_target = ""
    if (len(runs) >= 2 and runs[0] is chain[0]
            and not runs[0].get("parent_id")):
        baseline_target = str(runs[0].get("id") or "")
        runs = runs[1:]
    if not runs:
        return {"runs": [], "entries": chain, "target_id": "",
                "latest_id": "", "files": []}
    first = runs[0]
    target_id = baseline_target or str(
        first.get("parent_id") or first.get("id") or "")
    # If a tagged pre-run baseline exists earlier on the chain, its id is the
    # true pre-first-run snapshot target.
    pre_tagged = [c for c in chain
                  if c.get("pre_run") and _checkpoint_root_task_id(c) == rid]
    if pre_tagged:
        first_pre_idx = next(
            (i for i, c in enumerate(chain) if c is pre_tagged[0]), None)
        first_run_idx = next(
            (i for i, c in enumerate(chain) if c is first), None)
        if first_pre_idx is not None and first_run_idx is not None \
                and first_pre_idx < first_run_idx:
            # The run's parent is normally this baseline; if a legacy record
            # lacks the parent link, restore to the tagged pre-run snapshot.
            if not first.get("parent_id"):
                target_id = str(pre_tagged[0].get("id") or target_id)
    latest_id = str(runs[-1].get("id") or "")
    files: set[str] = set()
    for run in runs:
        own = run.get("files_changed")
        if isinstance(own, list):
            files.update(str(p) for p in own if str(p or "").strip())
        # WP00 legacy policy: a run without a recorded files_changed list
        # provides no ownership proof, so its whole-tree snapshot difference
        # is never promoted into Pedacito-owned paths.
    return {"runs": runs, "entries": chain, "target_id": target_id,
            "latest_id": latest_id, "files": sorted(files)}



# --- effect-owned reversal planner (WP00) ------------------------------------

def _effect_image_state(rec: dict, side: str) -> tuple[bool, str | None]:
    """Extract (exists, sha256) for one side of an accepted-effect record."""
    img = rec.get(f"{side}_image")
    if not isinstance(img, dict):
        img = rec.get(side) if isinstance(rec.get(side), dict) else {}
    exists = img.get("exists") if "exists" in img else None
    sha = img.get("sha256") if isinstance(img, dict) else None
    if sha is None and isinstance(img, dict):
        sha = img.get("sha")
    if sha is None:
        sha = rec.get(f"{side}_sha")
    if sha is None:
        sha = rec.get("pre_sha" if side == "before" else "post_sha")
    if exists is None:
        exists = rec.get(f"{side}_exists")
    if exists is None:
        exists = bool(sha)
    if exists and not sha:
        return True, None
    return bool(exists), (str(sha) if sha else None)


def _checkpoint_effect_records(root: Path, entry: dict, store=None
                               ) -> tuple[list[dict], bool, str]:
    """Accepted-effect records attached to one checkpoint and whether the
    checkpoint claims authoritative effect ownership."""
    store = store or _recovery_store(root)
    cid = str((entry or {}).get("id") or "")
    marker = (entry or {}).get("accepted_effects")
    marker_ids = [str(x) for x in marker if str(x or "")] \
        if isinstance(marker, list) else []
    claimed = bool((entry or {}).get("effect_owned")) or bool(marker_ids)
    by_id: dict[str, dict] = {}
    try:
        for rec in store.list_accepted_effects(checkpoint_id=cid, strict=True):
            eid = str(rec.get("effect_id") or "")
            if eid:
                by_id[eid] = rec
        acc_ids = []
        for cand in (cid, str((entry or {}).get("acceptance_id") or "").strip()):
            if cand and cand not in acc_ids:
                acc_ids.append(cand)
        for acc_id in acc_ids:
            for rec in store.list_accepted_effects(
                    acceptance_id=acc_id, strict=True):
                if str(rec.get("checkpoint_id") or "") in ("", cid):
                    eid = str(rec.get("effect_id") or "")
                    if eid:
                        by_id.setdefault(eid, rec)
    except (OSError, ValueError) as exc:
        return [], True, f"accepted effect ledger is unreadable/corrupt: {exc}"
    if marker_ids:
        for eid in marker_ids:
            if eid in by_id:
                continue
            rec = store.get_accepted_effect(eid)
            if rec is None:
                return [], True, (
                    f"accepted effect record {eid!r} is missing for "
                    f"checkpoint {cid!r}")
            by_id[eid] = rec
    if by_id:
        claimed = True
    return list(by_id.values()), claimed, ""


def _collapse_effect_records_to_entries(
    root: Path, store, run_records: list[tuple[dict, list[dict]]]
) -> tuple[list[dict], list[dict], str, str]:
    """Turn accepted-effect records from one or more runs into ordered
    per-path reversal entries, checking blob integrity and run-to-run chain
    continuity without mutating anything."""
    by_path: dict[str, list[tuple[int, dict]]] = {}
    for run_idx, (_run, recs) in enumerate(run_records):
        for rec in recs:
            path_raw = str(rec.get("path") or "").strip()
            try:
                rel = _safe_relative(root, path_raw)
            except CheckpointError as exc:
                return [], [], "ambiguous_effect", (
                    f"accepted effect has an unsafe path {path_raw!r}: {exc}")
            by_path.setdefault(rel, []).append((run_idx, rec))
    entries: list[dict] = []
    conflicts: list[dict] = []
    for rel, items in sorted(by_path.items()):
        items.sort(key=lambda pair: (
            pair[0],
            int(pair[1].get("sequence") or 0),
            float(pair[1].get("created_at") or 0.0),
            str(pair[1].get("effect_id") or "")))
        chain: list[dict] = []
        chain_conflict = False
        for run_idx, rec in items:
            status = str(rec.get("status") or "accepted")
            if status != "accepted":
                return [], [], "ambiguous_effect", (
                    f"accepted effect {rec.get('effect_id')!r} for {rel!r} "
                    f"has non-accepted status {status!r}")
            rec_meta = rec.get("metadata")
            if isinstance(rec_meta, dict) and rec_meta.get("chain_mismatch"):
                conflicts.append({
                    "path": rel,
                    "code": "overlap_conflict",
                    "expected": str((rec.get("before") or {}).get("sha256")
                                    or rec.get("before_sha") or ""),
                    "actual": str((rec.get("after") or {}).get("sha256")
                                  or rec.get("after_sha") or ""),
                    "detail": ("outside edit between accepted writes "
                               "overlaps reversal"),
                })
                chain_conflict = True
                break
            ok, reason = store.verify_accepted_effect(rec)
            if not ok:
                return [], [], "stale_checkpoint", (
                    f"accepted effect for {rel!r} is stale or damaged: {reason}")
            b_exists, b_sha = _effect_image_state(rec, "before")
            a_exists, a_sha = _effect_image_state(rec, "after")
            if b_exists and not b_sha:
                return [], [], "stale_checkpoint", (
                    f"accepted effect for {rel!r} has no pre-image digest")
            if a_exists and not a_sha:
                return [], [], "stale_checkpoint", (
                    f"accepted effect for {rel!r} has no post-image digest")
            if chain:
                prev = chain[-1]
                if (prev["after_exists"], prev["after_sha"] or "") != (
                        b_exists, b_sha or ""):
                    conflicts.append({
                        "path": rel,
                        "code": "overlap_conflict",
                        "expected": prev["after_sha"] or "",
                        "actual": b_sha or "",
                        "detail": (
                            "outside edit between accepted effects overlaps "
                            "reversal"),
                    })
                    chain_conflict = True
                    break
            chain.append({
                "run_idx": run_idx,
                "record": rec,
                "before_exists": b_exists,
                "before_sha": b_sha,
                "after_exists": a_exists,
                "after_sha": a_sha,
            })
        if chain_conflict or not chain:
            continue
        first = chain[0]
        last = chain[-1]
        if (first["before_exists"], first["before_sha"] or "") == (
                last["after_exists"], last["after_sha"] or ""):
            continue
        entries.append({
            "path": rel,
            "source": "effect",
            "effect_ids": [str(c["record"].get("effect_id") or "")
                           for c in chain],
            "operation": first["record"].get("operation") or "",
            "target_exists": first["before_exists"],
            "target_sha": first["before_sha"] or "",
            "expected_exists": last["after_exists"],
            "expected_sha": last["after_sha"] or "",
            "target_data": None,
            "target_blob": (first["before_sha"]
                            if first["before_exists"] else None),
        })
    return entries, conflicts, "", ""


def _snapshot_state_bytes(snap_map: dict[str, Path], rel: str
                          ) -> tuple[bool, str, bytes | None, str]:
    src = snap_map.get(rel)
    if src is None:
        return False, "", None, ""
    try:
        data = src.read_bytes()
    except OSError as exc:
        return False, "", None, f"snapshot file {rel!r} is unreadable: {exc}"
    return True, hashlib.sha256(data).hexdigest(), data, ""


def _legacy_reversal_entries(
    root: Path,
    target_map: dict[str, Path],
    latest_map: dict[str, Path],
    own_paths: list[str],
) -> tuple[list[dict], str, str]:
    entries: list[dict] = []
    for rel in sorted(set(str(p) for p in own_paths if str(p or "").strip())):
        try:
            safe = _safe_relative(root, rel)
        except CheckpointError as exc:
            return [], "stale_checkpoint", str(exc)
        t_exists, t_sha, t_data, t_err = _snapshot_state_bytes(target_map, safe)
        if t_err:
            return [], "stale_checkpoint", t_err
        e_exists, e_sha, _e_data, e_err = _snapshot_state_bytes(
            latest_map, safe)
        if e_err:
            return [], "stale_checkpoint", e_err
        if (t_exists, t_sha) == (e_exists, e_sha):
            # Still keep the path in would_change accounting, but a no-op
            # entry needs no write and cannot conflict.
            entries.append({
                "path": safe, "source": "legacy_snapshot",
                "effect_ids": [], "operation": "",
                "target_exists": t_exists, "target_sha": t_sha,
                "expected_exists": e_exists, "expected_sha": e_sha,
                "target_data": t_data, "target_blob": None,
                "noop": True,
            })
            continue
        entries.append({
            "path": safe,
            "source": "legacy_snapshot",
            "effect_ids": [],
            "operation": ("create" if not t_exists
                          else "delete" if not e_exists else "modify"),
            "target_exists": t_exists,
            "target_sha": t_sha,
            "expected_exists": e_exists,
            "expected_sha": e_sha,
            "target_data": t_data,
            "target_blob": None,
        })
    return entries, "", ""


def _live_state(path: Path) -> tuple[bool, str | None]:
    if path.is_symlink():
        return True, None
    try:
        if path.is_file():
            return True, _file_sha256(path)
    except OSError:
        return True, None
    try:
        if path.exists():
            return True, None
    except OSError:
        return True, None
    return False, None


def _collect_external_paths(
    root: Path,
    owned_paths: list[str],
    latest_map: dict[str, Path],
    target_map: dict[str, Path] | None = None,
) -> list[str]:
    owned = set(owned_paths)
    external: set[str] = set()
    try:
        live = dict(iter_workspace_files(root))
        for rel in _changed_paths(latest_map, live):
            if rel not in owned and not rel.startswith(".pedacito/"):
                external.add(rel)
    except (OSError, CheckpointError, ValueError):
        pass
    try:
        for rel in _git_dirty_paths(root):
            if (rel not in owned and not rel.startswith(".pedacito/")
                    and rel != ".git"):
                external.add(rel)
    except Exception:
        pass
    if target_map is not None:
        try:
            for rel in _changed_paths(target_map, latest_map):
                if rel not in owned and not rel.startswith(".pedacito/"):
                    external.add(rel)
        except (OSError, CheckpointError, ValueError):
            pass
    return sorted(external)


def _plan_reversal(
    root: Path,
    entries: list[dict],
    *,
    owned_paths: list[str],
    latest_map: dict[str, Path],
    target_map: dict[str, Path] | None,
    force: bool = False,
) -> dict:
    """Non-mutating planner shared by last-run selective and root-task undo.

    Validates every owned entry (live preimage/postimage, accepted-effect blob
    integrity, git index overlap) and produces the exact operations to apply.
    It never writes, creates a safety checkpoint, moves a head, reconciles an
    effect receipt or deletes/cleans anything.
    """
    store = _recovery_store(root)
    planned: list[dict] = []
    conflicts: list[dict] = []
    already_applied: list[str] = []
    for raw in entries:
        entry = dict(raw)
        rel = str(entry.get("path") or "")
        if entry.get("noop"):
            planned.append(entry)
            continue
        dest = root / rel
        live_exists, live_sha = _live_state(dest)
        target_exists = bool(entry.get("target_exists"))
        target_sha = str(entry.get("target_sha") or "")
        expected_exists = bool(entry.get("expected_exists"))
        expected_sha = str(entry.get("expected_sha") or "")
        entry["live_exists"] = live_exists
        entry["live_sha"] = live_sha or ""
        at_target = ((target_exists and live_exists
                      and live_sha == target_sha)
                     or (not target_exists and not live_exists))
        entry["at_target"] = at_target
        if at_target:
            entry["needs_change"] = False
            if rel not in already_applied:
                already_applied.append(rel)
            planned.append(entry)
            continue
        matches_post = ((expected_exists and live_exists
                         and live_sha == expected_sha)
                        or (not expected_exists and not live_exists))
        if not matches_post and not force:
            conflicts.append({
                "path": rel,
                "code": "overlap_conflict",
                "expected": expected_sha if expected_exists else "",
                "actual": (live_sha or "") if live_exists else "",
                "detail": "working-tree change overlaps reversal",
            })
            continue
        if not force:
            try:
                is_repo, staged, index_sha, _err = (
                    store._git_staged_index_state(root, rel))
            except Exception:
                is_repo, staged, index_sha = False, False, None
            if is_repo and staged:
                want_index = target_sha if target_exists else None
                if index_sha != want_index:
                    conflicts.append({
                        "path": rel,
                        "code": "staged_overlap",
                        "expected": target_sha if target_exists else "",
                        "actual": index_sha or "",
                        "detail": "staged git change overlaps reversal",
                    })
                    continue
        entry["needs_change"] = True
        planned.append(entry)
    external = _collect_external_paths(
        root, owned_paths, latest_map, target_map)
    return {
        "ok": not conflicts,
        "entries": planned,
        "conflicts": conflicts,
        "already_applied": sorted(set(already_applied)),
        "external": external,
        "owned_paths": sorted(set(owned_paths)),
    }


def _plan_refusal(
    plan: dict,
    *,
    code: str,
    detail: str,
    hint: str,
    extra: dict | None = None,
) -> dict:
    out = {
        "ok": False,
        "code": code,
        "clobber": True,
        "conflict": True,
        "recoverable": True,
        "conflicts": list(plan.get("conflicts") or []),
        "conflict_paths": [c.get("path") for c in
                           (plan.get("conflicts") or [])
                           if c.get("path")],
        "detail": detail,
        "hint": hint,
        "preserved_external": list(plan.get("external") or []),
    }
    out.update(extra or {})
    return out


def _apply_reversal_plan(
    root: Path,
    plan: dict,
    *,
    operation_id: str,
    root_task_id: str = "",
    target_id: str,
    latest_id: str,
    head_entry: dict,
    force: bool = False,
    effect_intent: dict | None = None,
) -> dict:
    """Apply an already-validated reversal plan.

    The planner itself never calls this; only a real (non-dry-run) undo does.
    """
    store = _recovery_store(root)
    manifest: dict[str, str | None] = {}
    expected_hashes: dict[str, str] = {}
    entries = list(plan.get("entries") or [])
    with _suppress_effect_capture():
        for entry in entries:
            rel = str(entry.get("path") or "")
            if entry.get("noop"):
                continue
            target_exists = bool(entry.get("target_exists"))
            if target_exists:
                if entry.get("source") == "legacy_snapshot":
                    data = entry.get("target_data")
                    if data is None:
                        raise CheckpointError(
                            f"no pre-image bytes for {rel!r}")
                    digest = store.put(data)
                    entry["target_sha"] = digest
                    entry["target_blob"] = digest
                else:
                    digest = str(entry.get("target_sha") or "")
                    if not store.verify(digest):
                        raise CheckpointError(
                            f"accepted pre-image blob for {rel!r} is missing")
                manifest[rel] = digest
            else:
                manifest[rel] = None
            expected_hashes[rel] = (
                str(entry.get("expected_sha") or "")
                if entry.get("expected_exists") else "")
        live_changed = any(entry.get("needs_change") for entry in entries)
        safety = None
        if live_changed:
            safety = create_checkpoint(
                root,
                (f"Before undoing root task {root_task_id}"
                 if root_task_id else
                 f"Before restoring {head_entry.get('label') or target_id}"),
                mode="restore",
                parent_id=str(_load_index(root).get("head_id") or "") or None,
                require_complete=True,
                metadata={"undo_target_id": target_id,
                          "undo_operation_id": operation_id,
                          **({"undo_root_task_id": root_task_id}
                             if root_task_id else {})})
        try:
            rb = store.selective_rollback(
                root, manifest,
                targets=list(manifest.keys()),
                expected_hashes=(None if force else expected_hashes),
                operation_id=operation_id,
                root_task_id=root_task_id,
                check_git_index=not force,
                effect_intent=effect_intent,
            )
        except recovery_store.RecoveryConflictError as exc:
            payload = exc.to_dict()
            payload.update({
                "clobber": True, "conflict": True,
                "conflict_paths": list(exc.paths),
                "conflicts": [{
                    "path": exc.path, "code": exc.code,
                    "expected": exc.expected, "actual": exc.actual,
                    "detail": str(exc)}],
                **({"root_task_id": root_task_id} if root_task_id else {}),
                "undone_to": target_id, "from": latest_id,
            })
            return payload
        except recovery_store.EffectAmbiguousError as exc:
            payload = exc.to_dict()
            payload.update({
                "clobber": False,
                **({"root_task_id": root_task_id} if root_task_id else {}),
                "undone_to": target_id, "from": latest_id,
            })
            return payload
        except (ValueError, CheckpointError) as exc:
            return {
                "ok": False, "code": "selective_rollback_failed",
                "recoverable": True, "clobber": False,
                **({"root_task_id": root_task_id} if root_task_id else {}),
                "undone_to": target_id, "from": latest_id,
                "detail": str(exc),
                "hint": ("No further files were modified; resolve the "
                         "reported conflict and retry the undo."),
            }
        _set_head(root, target_id)
        result = dict(rb)
        result.update({
            "ok": True,
            "dry_run": False,
            "selective": True,
            "undone_to": target_id,
            "from": latest_id,
            "from_label": str(head_entry.get("label") or ""),
            "preserved_external": list(plan.get("external") or []),
            "conflicts": [],
            "safety": safety,
            "safety_id": str(safety.get("id")) if safety else "",
        })
        _cleanup_workspace_lock_artifacts(root)
        if root_task_id:
            result["root_task_id"] = root_task_id
        result.setdefault("conflicts", [])
        result.setdefault("files", len(result.get("restored") or []))
        return result


def _preview_from_plan(
    plan: dict,
    *,
    mode: str,
    target_id: str,
    latest_id: str,
    head_entry: dict,
    root_task_id: str = "",
    run_ids: list[str] | None = None,
    own_paths: list[str] | None = None,
) -> dict:
    entries = [e for e in plan.get("entries") or [] if not e.get("noop")]
    would_restore = sorted(
        str(e.get("path")) for e in entries
        if e.get("needs_change") and e.get("target_exists"))
    would_delete = sorted(
        str(e.get("path")) for e in entries
        if e.get("needs_change") and not e.get("target_exists"))
    would_change = sorted(
        str(e.get("path")) for e in entries)
    if own_paths is not None:
        would_change = sorted(set(str(p) for p in own_paths))
    out = {
        "ok": True,
        "dry_run": True,
        "selective": True,
        "undone_to": target_id,
        "from": latest_id,
        "from_label": str(head_entry.get("label") or ""),
        "would_restore": would_restore,
        "would_delete": would_delete,
        "would_change": would_change,
        "restored": would_restore,
        "deleted": would_delete,
        "identical": list(plan.get("already_applied") or []),
        "preserved_external": list(plan.get("external") or []),
        "already_applied": list(plan.get("already_applied") or []),
        "files": len(would_restore),
    }
    if root_task_id:
        out["root_task_id"] = root_task_id
        out["runs"] = list(run_ids or [])
    if mode == "root_task":
        out["selective"] = True
    return out


def _plan_error_result(code: str, detail: str, *, root_task_id: str = "",
                       extra: dict | None = None) -> dict:
    out = {
        "ok": False,
        "code": code,
        "clobber": code not in ("ambiguous_effect",),
        "recoverable": True,
        "detail": detail,
        "hint": ("No files were modified; reconcile the stale/ambiguous "
                 "reversal state and retry."),
    }
    if root_task_id:
        out["root_task_id"] = root_task_id
    out.update(extra or {})
    return out


def undo_root_task(root, root_task_id: str, *, force: bool = False,
                   selective: bool = True, dry_run: bool = False,
                   operation_id: str = "") -> dict:
    """Undo every completed run belonging to one durable root task.

    WP00: one non-mutating reversal planner resolves ownership from durable
    accepted-effect records (falling back conservatively to the legacy
    recorded ``files_changed`` lists only when no accepted-effect records
    exist).  Outside edits and Git index contents are preserved byte-for-byte;
    overlapping, staged, stale or ambiguous reversals refuse before any
    side effect.  ``dry_run=True`` traverses the exact same planner and never
    applies files, restores external backups, creates a safety checkpoint,
    advances a head/journal or cleans anything up.
    """
    root = Path(root).resolve()
    rid = str(root_task_id or "").strip()
    if not rid:
        return {"ok": False, "detail": "A root task id is required.",
                "code": "missing_root_task_id"}
    lock_ctx = nullcontext() if dry_run else _ckpt_index_lock(root)
    with lock_ctx:
        data = _load_index(root)
        found = _root_task_runs(root, data, rid)
        runs = found["runs"]
        if not runs:
            return {
                "ok": False,
                "code": "no_root_task_checkpoints",
                "root_task_id": rid,
                "detail": (f"No completed checkpoint runs recorded for root "
                           f"task {rid!r}."),
            }
        target_id = str(found["target_id"] or "")
        latest_id = str(found["latest_id"] or "")
        run_ids = [str(r.get("id") or "") for r in runs]
        head_entry = dict(runs[-1])
        # Verify recorded git HEAD has not moved after the task (DF-005).
        git_warning = _undo_git_head_warning(root, head_entry)
        if git_warning and not force:
            return {
                "ok": False,
                "code": "git_head_moved",
                "clobber": True,
                "git_head_moved": True,
                "root_task_id": rid,
                "runs": run_ids,
                "detail": git_warning,
                "hint": ("re-run with --force to revert anyway, or "
                         "`pedacito checkout` to restore a chosen checkpoint."),
                "recoverable": True,
            }
        # Fail closed on a missing/tampered/stale checkpoint before touching
        # anything on disk.
        needed_ids = []
        for cid in (target_id, latest_id, *run_ids):
            if cid and cid not in needed_ids:
                needed_ids.append(cid)
        for next_run in runs[1:]:
            pre_id = str(next_run.get("parent_id") or "")
            if pre_id and pre_id not in needed_ids:
                needed_ids.append(pre_id)
        for cid in needed_ids:
            ok_snap, reason = _verify_checkpoint_for_undo(root, cid)
            if not ok_snap:
                return {
                    "ok": False,
                    "code": "stale_checkpoint",
                    "stale_checkpoint": cid,
                    "root_task_id": rid,
                    "runs": run_ids,
                    "detail": (f"checkpoint {cid!r} is stale or damaged: "
                               f"{reason}"),
                    "hint": ("The checkpoint snapshot must be intact before "
                             "undo. Nothing was modified; restore or prune "
                             "the checkpoint store, or use `pedacito "
                             "checkout` to inspect another snapshot."),
                    "recoverable": True,
                }
        store = _recovery_store(root)
        per_run: list[tuple[dict, list[dict]]] = []
        any_claimed = False
        for run in runs:
            recs, claimed, err = _checkpoint_effect_records(root, run, store)
            if err:
                return _plan_error_result(
                    "ambiguous_effect", err, root_task_id=rid,
                    extra={"runs": run_ids, "undone_to": target_id,
                           "from": latest_id, "clobber": False})
            if claimed:
                any_claimed = True
            per_run.append((run, recs))
        try:
            latest_map = _checkpoint_snapshot_map(root, latest_id)
            target_map = _checkpoint_snapshot_map(root, target_id)
        except (CheckpointError, OSError, ValueError) as exc:
            return {
                "ok": False, "code": "stale_checkpoint",
                "stale_checkpoint": latest_id or target_id,
                "root_task_id": rid, "runs": run_ids,
                "detail": f"checkpoint snapshot is unreadable: {exc}",
                "hint": "Nothing was modified; repair the checkpoint store.",
                "recoverable": True,
            }

        def _conflict_result(conflicts: list[dict], external: list[str]) -> dict:
            paths = [str(c.get("path") or "") for c in conflicts]
            kinds = sorted({str(c.get("code") or "") for c in conflicts})
            code = "staged_overlap" if kinds == ["staged_overlap"] \
                else "overlap_conflict"
            listed = ", ".join(paths[:5])
            more = f" (+{len(paths) - 5} more)" if len(paths) > 5 else ""
            detail = (
                f"undo of root task {rid!r} refused: outside edit(s) overlap "
                f"the reversal in {listed}{more}.")
            hint = (
                "Preserve the outside edit (commit, stash or unstage staged "
                "changes; reconcile working-tree changes), then retry. No "
                "files were modified.")
            return {
                "ok": False,
                "code": code,
                "clobber": True,
                "conflict": True,
                "conflicts": conflicts,
                "conflict_paths": paths,
                "root_task_id": rid,
                "runs": run_ids,
                "undone_to": target_id,
                "from": latest_id,
                "detail": detail,
                "hint": hint,
                "recoverable": True,
                "preserved_external": external,
            }

        auth_conflicts: list[dict] = []
        entries: list[dict] = []
        if any_claimed:
            entries, auth_conflicts, err_code, err_detail = \
                _collapse_effect_records_to_entries(root, store, per_run)
            if err_code:
                return _plan_error_result(
                    err_code, err_detail, root_task_id=rid,
                    extra={"runs": run_ids, "undone_to": target_id,
                           "from": latest_id})
            own = sorted({
                rel for _run, recs in per_run for rec in recs
                for rel in [str(rec.get("path") or "")]
                if rel
            })
        else:
            own = list(found["files"])
            if not own:
                return {
                    "ok": False,
                    "code": "no_changes",
                    "root_task_id": rid,
                    "runs": run_ids,
                    "detail": "The root task's runs recorded no file changes.",
                }
            # Legacy inter-run drift check (recorded snapshot proof).
            if not force and len(runs) > 1:
                drift_conflicts: list[dict] = []
                drift_paths: set[str] = set()
                snapshot_hashes: dict[str, dict[str, str]] = {}

                def _hashes_for(checkpoint_id: str) -> dict[str, str]:
                    if checkpoint_id not in snapshot_hashes:
                        snapshot_hashes[checkpoint_id] = _snapshot_full_hashes(
                            root, checkpoint_id)
                    return snapshot_hashes[checkpoint_id]

                for prev_run, next_run in zip(runs, runs[1:]):
                    post_id = str(prev_run.get("id") or "")
                    pre_id = str(next_run.get("parent_id") or "")
                    if not post_id or not pre_id:
                        continue
                    post_hashes = _hashes_for(post_id)
                    pre_hashes = _hashes_for(pre_id)
                    for rel in own:
                        if rel in drift_paths:
                            continue
                        post_hash = post_hashes.get(rel, "")
                        pre_hash = pre_hashes.get(rel, "")
                        if post_hash == pre_hash:
                            continue
                        drift_paths.add(rel)
                        drift_conflicts.append({
                            "path": rel,
                            "code": "overlap_conflict",
                            "expected": post_hash,
                            "actual": pre_hash,
                            "detail": (
                                f"working-tree change between runs overlaps "
                                f"reversal ({post_id} -> {pre_id})"),
                        })
                if drift_conflicts:
                    external = _collect_external_paths(
                        root, own, latest_map, target_map)
                    return _conflict_result(drift_conflicts, external)
            entries, err_code, err_detail = _legacy_reversal_entries(
                root, target_map, latest_map, own)
            if err_code:
                return _plan_error_result(
                    err_code, err_detail, root_task_id=rid,
                    extra={"runs": run_ids, "undone_to": target_id,
                           "from": latest_id})

        if auth_conflicts:
            external = _collect_external_paths(
                root, own, latest_map, target_map)
            return _conflict_result(auth_conflicts, external)
        if not entries:
            return {
                "ok": False,
                "code": "no_changes",
                "root_task_id": rid,
                "runs": run_ids,
                "undone_to": target_id,
                "from": latest_id,
                "detail": "The root task's runs recorded no effective "
                          "accepted changes.",
            }

        plan = _plan_reversal(
            root, entries, owned_paths=own,
            latest_map=latest_map, target_map=target_map, force=force)
        if not plan["ok"]:
            return _conflict_result(
                plan.get("conflicts") or [],
                plan.get("external") or [])
        if dry_run:
            preview = _preview_from_plan(
                plan, mode="root_task", target_id=target_id,
                latest_id=latest_id, head_entry=head_entry,
                root_task_id=rid, run_ids=run_ids, own_paths=own)
            return preview

        op_id = str(operation_id or "").strip() or (
            f"root-task-undo:{rid}:{target_id}:{latest_id}")
        result = _apply_reversal_plan(
            root, plan, operation_id=op_id, root_task_id=rid,
            target_id=target_id, latest_id=latest_id,
            head_entry=head_entry, force=force,
            effect_intent={
                "root_task_id": rid,
                "checkpoint_id": target_id,
                "latest_checkpoint_id": latest_id,
                "operation_id": op_id,
            },
        )
        if not result.get("ok"):
            result.setdefault("root_task_id", rid)
            result.setdefault("runs", run_ids)
            result.setdefault("undone_to", target_id)
            result.setdefault("from", latest_id)
            return result
        result["runs"] = run_ids
        result.setdefault("conflicts", [])
        ext = _undo_pending_external_backup(root)
        result["external_restored"] = ext.get("external_restored", [])
        if ext.get("detail") and not ext.get("ok"):
            result["external_note"] = ext.get("detail")
        return result


def undo_last_run(root, force: bool = False, selective: bool = False,
                  *, root_task_id: str = "", dry_run: bool = False) -> dict:
    """Restore the state immediately before the active checkpoint's run.

    The active checkpoint's parent is the pre-run snapshot.  With a single
    checkpoint the checkpoint itself is restored (there is nothing earlier).
    Returns ``ok=False`` when no checkpoints exist, and refuses (with a
    ``clobber`` detail) when reverting would overwrite workspace changes the
    run did not make, unless ``force`` is set.

    WP00: selective last-run undo uses the same non-mutating reversal planner
    as root-task undo and trusts only durable accepted-effect records (legacy
    checkpoints fall back conservatively to their recorded ``files_changed``
    list, never to an inferred whole-tree snapshot diff).  ``dry_run=True``
    runs that planner and returns a preview without writing/deleting files,
    restoring external backups, creating a safety checkpoint, moving a head
    or changing any journal/index/cleanup state.
    """
    if str(root_task_id or "").strip():
        return undo_root_task(root, str(root_task_id).strip(),
                              force=force, selective=True,
                              dry_run=dry_run)
    data = _load_index(root)
    if not data["checkpoints"]:
        # WP-8501: even a workspace with no checkpoints may still have an
        # approved external file edit to revert (a broken host-app config).
        if not dry_run:
            ext = _undo_pending_external_backup(root)
            if ext.get("ok"):
                return _external_only_undo(ext)
        return {"ok": False, "detail": "No checkpoints have been recorded yet."}
    head = _find_entry(data, data.get("head_id") or "")
    if head is None:
        head = data["checkpoints"][-1]
    head_entry = dict(head)
    head_mode = str(head_entry.get("mode") or "")
    # A `cancelled` partial-edit checkpoint, or a pre-run baseline with no post
    # checkpoint, marks an interrupted run. Undo then reverts ONLY that run's
    # partial edits, never the PREVIOUS completed run (WP-9103.6).
    interrupted = head_mode == "cancelled" or bool(head_entry.get("pre_run"))
    git_warning = _undo_git_head_warning(root, head_entry)
    if git_warning and not force:
        # BUG-019: revert a pending external backup even when a moved git HEAD
        # blocks the workspace undo -- the external file sits outside the repo,
        # so restoring its preimage never clobbers git history.
        if not dry_run:
            ext = _undo_pending_external_backup(root)
            if ext.get("ok"):
                return _external_only_undo(
                    ext, note=f"workspace undo skipped: {git_warning}")
        return {
            "ok": False,
            "detail": git_warning,
            "clobber": True,
            "git_head_moved": True,
            "hint": "re-run with --force to revert anyway, or `pedacito "
                    "checkout` to restore a chosen checkpoint.",
        }
    if selective:
        if interrupted:
            target = (str(head_entry.get("parent_id") or head_entry.get("id"))
                      if head_mode == "cancelled"
                      else str(head_entry.get("id")))
        else:
            target = str(head_entry.get("parent_id") or head_entry.get("id"))
        head_id = str(head_entry.get("id") or "")
        if not target:
            target = head_id
        for cid in [c for c in dict.fromkeys((target, head_id)) if c]:
            ok_snap, reason = _verify_checkpoint_for_undo(root, cid)
            if not ok_snap:
                return {
                    "ok": False,
                    "code": "stale_checkpoint",
                    "stale_checkpoint": cid,
                    "detail": (f"checkpoint {cid!r} is stale or damaged: "
                               f"{reason}"),
                    "hint": ("The checkpoint snapshot must be intact before "
                             "undo. Nothing was modified; repair the "
                             "checkpoint store."),
                    "recoverable": True,
                    "clobber": True,
                }
        try:
            head_map = _checkpoint_snapshot_map(root, head_id)
            target_map = _checkpoint_snapshot_map(root, target)
        except (CheckpointError, OSError, ValueError) as exc:
            return {
                "ok": False,
                "code": "stale_checkpoint",
                "stale_checkpoint": head_id or target,
                "detail": f"checkpoint snapshot is unreadable: {exc}",
                "hint": "Nothing was modified; repair the checkpoint store.",
                "recoverable": True,
                "clobber": True,
            }
        store = _recovery_store(root)
        recs, claimed, err = _checkpoint_effect_records(
            root, head_entry, store)
        if err:
            return _plan_error_result(
                "ambiguous_effect", err,
                extra={"undone_to": target, "from": head_id,
                       "from_label": str(head_entry.get("label") or "")})
        auth_conflicts: list[dict] = []
        entries: list[dict] = []
        if claimed:
            entries, auth_conflicts, err_code, err_detail = \
                _collapse_effect_records_to_entries(
                    root, store, [(head_entry, recs)])
            if err_code:
                return _plan_error_result(
                    err_code, err_detail,
                    extra={"undone_to": target, "from": head_id,
                           "from_label": str(head_entry.get("label") or "")})
            own = sorted({
                str(r.get("path") or "") for r in recs
                if str(r.get("path") or "").strip()})
            if not entries and not auth_conflicts:
                return {
                    "ok": False,
                    "code": "no_changes",
                    "detail": ("No accepted run-modified files recorded to "
                               "selectively undo."),
                }
        else:
            recorded = head_entry.get("files_changed")
            if not isinstance(recorded, list):
                return {
                    "ok": False,
                    "code": "unproven_ownership",
                    "clobber": True,
                    "recoverable": True,
                    "detail": ("This legacy checkpoint has no recorded "
                               "ownership proof (files_changed/accepted "
                               "effects), so selective undo cannot justify "
                               "overwriting any file."),
                    "hint": ("Use a full checkpoint restore (`pedacito "
                             "checkout`) to inspect or restore a specific "
                             "state, or reconcile the files manually. "
                             "Nothing was modified."),
                }
            own = _selective_undo_files(root, head_entry, target)
            if not own:
                if not dry_run:
                    ext = _undo_pending_external_backup(root)
                    if ext.get("ok"):
                        return _external_only_undo(ext)
                return {"ok": False,
                        "detail": "No run-modified files recorded to "
                                  "selectively undo."}
            entries, err_code, err_detail = _legacy_reversal_entries(
                root, target_map, head_map, own)
            if err_code:
                return _plan_error_result(
                    err_code, err_detail,
                    extra={"undone_to": target, "from": head_id,
                           "from_label": str(head_entry.get("label") or "")})

        if auth_conflicts:
            external = _collect_external_paths(
                root, own, head_map, target_map)
            plan = {
                "ok": False, "entries": [], "conflicts": auth_conflicts,
                "already_applied": [], "external": external,
                "owned_paths": own,
            }
        else:
            plan = _plan_reversal(
                root, entries, owned_paths=own,
                latest_map=head_map, target_map=target_map, force=force)
        if not plan["ok"]:
            conflicts = list(plan.get("conflicts") or [])
            paths = [str(c.get("path") or "") for c in conflicts]
            kinds = sorted({str(c.get("code") or "") for c in conflicts})
            code = "staged_overlap" if kinds == ["staged_overlap"] \
                else "overlap_conflict"
            listed = ", ".join(paths[:5])
            more = f" (+{len(paths) - 5} more)" if len(paths) > 5 else ""
            detail = (
                f"the working tree changed since that run in file(s) it "
                f"also edited or overlaps the reversal ({listed}{more}) -- "
                "undo would overwrite your manual edits.")
            return {
                "ok": False,
                "code": code,
                "clobber": True,
                "conflict": True,
                "conflicts": conflicts,
                "conflict_paths": paths,
                "detail": detail,
                "hint": ("pass --force to revert anyway, re-run with "
                         "--selective to keep external edits, or `pedacito "
                         "checkout` to restore a chosen checkpoint."),
                "recoverable": True,
                "own_drift": [p for p in paths if p in set(own)],
                "preserved_external": list(plan.get("external") or []),
                "undone_to": target,
                "from": head_id,
            }
        if dry_run:
            return _preview_from_plan(
                plan, mode="selective", target_id=target,
                latest_id=head_id, head_entry=head_entry, own_paths=own)
        op_id = (f"last-run-undo:{head_id}:{target}:"
                 f"{str(head_entry.get('wal_id') or '')}")
        result = _apply_reversal_plan(
            root, plan, operation_id=op_id, root_task_id="",
            target_id=target, latest_id=head_id,
            head_entry=head_entry, force=force)
        if not result.get("ok"):
            return result
        result["selective"] = True
        result["from"] = head_id
        result["from_label"] = str(head_entry.get("label") or "")
        ext = _undo_pending_external_backup(root)
        result["external_restored"] = ext.get("external_restored", [])
        if ext.get("detail") and not ext.get("ok"):
            result["external_note"] = ext.get("detail")
        return result
    if interrupted:
        # Revert the interrupted run's partial edits to its pre-run baseline:
        # a `cancelled` checkpoint's parent IS that baseline, while a pre-run
        # baseline reverts to itself. `--force` must never jump past this to
        # the baseline's parent (the previous completed run).
        target = (str(head_entry.get("parent_id") or head_entry.get("id"))
                  if head_mode == "cancelled"
                  else str(head_entry.get("id")))
    else:
        warning = _undo_clobber_warning(root, head_entry)
        if warning and not force:
            # BUG-019: same as the git-HEAD case -- the external file is outside
            # the repo, so reverting it never clobbers in-repo workspace changes.
            if not dry_run:
                ext = _undo_pending_external_backup(root)
                if ext.get("ok"):
                    return _external_only_undo(
                        ext, note=f"workspace undo skipped: {warning}")
            return {
                "ok": False,
                "detail": warning,
                "clobber": True,
                "hint": "pass --force to revert anyway, re-run with "
                        "--selective to keep external edits, or `pedacito "
                        "checkout` to restore a chosen checkpoint.",
            }
        target = str(head_entry.get("parent_id") or head_entry.get("id"))
    result = restore_checkpoint(root, target, dry_run=dry_run)
    result["undone_to"] = target
    result["from"] = str(head_entry.get("id") or "")
    result["from_label"] = str(head_entry.get("label") or "")
    if dry_run:
        result["dry_run"] = True
        result["preserved_external"] = list(
            result.get("preserved_external") or [])
        return result
    # WP-8501: revert the most recent approved external file edit in the same
    # step, so a broken host-app config is fixed by the one `/undo`.
    ext = _undo_pending_external_backup(root)
    result["external_restored"] = ext.get("external_restored", [])
    if ext.get("detail") and not ext.get("ok"):
        result["external_note"] = ext.get("detail")
    return result


# --- presentation -------------------------------------------------------------

def _render_timestamp(ts) -> str:
    """A checkpoint's stored UTC ISO timestamp, shown in local time with its
    offset (the stored JSON keeps the UTC `Z` form for compatibility)."""
    try:
        dt = datetime.fromisoformat(str(ts or "").replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    except (ValueError, TypeError):
        return str(ts or "")


def _stdout_supports_unicode() -> bool:
    """Whether the active stdout encoding can represent box-drawing glyphs.

    BUG-014 / BUG-010: a Windows `cp1252` console cannot encode ``├──``/``●``;
    emitting them bare raises UnicodeEncodeError (or garbles the tree). The
    tree falls back to pure-ASCII connectors when the encoding cannot carry
    them, so `pedacito checkpoints` stays readable on every console."""
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "\u251c\u2500\u25cf\u25cb\u2502".encode(enc)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def render_list(root, limit: int = 0) -> str:
    """Human-readable checkpoint DAG for the CLI and the TUI.

    BUG-014: a flat list hid the branching parent/child relationships. Render
    a tree (branch forks, active HEAD marker, parent link, mode badge,
    timestamp and file count) with an ASCII fallback for consoles that cannot
    encode box-drawing characters. The ``--json`` schema is untouched."""
    items = list_checkpoints(root)
    if not items:
        return ("No checkpoints yet. One is recorded before and after every "
                "Task, Auto step and New scaffold.")
    if limit and limit > 0:
        items = items[-limit:]
    lines = [f"Checkpoints for {root} (head: {head_id(root) or 'none'})"]
    if _stdout_supports_unicode():
        tee, elbow, pipe, blank = "\u251c\u2500\u2500 ", "\u2514\u2500\u2500 ", "\u2502   ", "    "
        head_mark, rest_mark = "\u25cf", "\u25cb"
    else:
        tee, elbow, pipe, blank = "|-- ", "\\-- ", "|   ", "    "
        head_mark, rest_mark = "*", "o"

    entries = list(items)
    by_id = {str(c.get("id")): c for c in entries}
    children: dict[str, list] = {}
    roots: list = []
    for cp in entries:
        pid = str(cp.get("parent_id") or "")
        if pid and pid in by_id:
            children.setdefault(pid, []).append(cp)
        else:
            roots.append(cp)

    seen: set[str] = set()

    max_visual_depth = 4

    def walk(node, prefix: str, connector: str, depth: int = 0) -> None:
        cid = str(node.get("id"))
        if cid in seen:
            return
        seen.add(cid)
        # A `--limit` window can begin well below the DAG's true root; the
        # sliced entries already normalize that root to depth zero. Keep visual
        # indentation bounded for long linear histories; parent IDs on each
        # entry keep collapsed depth relationships apparent.
        if depth >= max_visual_depth:
            # Cap visual depth at column <= 20 with a single "... " marker while
            # keeping the checkpoint's own label intact on the next line.
            prefix = (blank * (max_visual_depth - 1)) + "... "
        mark = head_mark if node.get("head") else rest_mark
        parent = f" <- {node.get('parent_id')}" if node.get("parent_id") else ""
        n = len(node.get("files_changed") or [])
        lines.append(
            f"{prefix}{connector}{mark} {cid}  [{node.get('mode')}] "
            f"{_render_timestamp(node.get('timestamp'))}  {n} file(s){parent}")
        if connector == elbow:
            ext = blank
        elif connector == tee:
            ext = pipe
        else:
            ext = ""
        sub = (blank * max_visual_depth if depth >= max_visual_depth
               else prefix + ext)
        lines.append(f"{sub}      {node.get('label')}")
        kids = children.get(cid, [])
        for i, kid in enumerate(kids):
            walk(kid, sub, elbow if i == len(kids) - 1 else tee, depth + 1)

    for root_cp in roots:
        walk(root_cp, "", "")
    return "\n".join(lines)


def count_regular_bytes(path: Path) -> int:
    """Sum ``st_size`` of the regular files under ``path``, never following a
    symlink, junction or reparse point.

    The quota GC (§3.7, `checkpoint_gc`) counts snapshot/ratchet/backup bytes
    with this so a hand-placed symlink inside a checkpoint cannot inflate (or
    escape) the store's measured size.
    """
    try:
        if path.is_symlink() or security.is_junction_or_reparse(path):
            return 0
        if path.is_file():
            return path.stat().st_size
    except OSError:
        return 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        d = Path(dirpath)
        keep: list[str] = []
        for name in dirnames:
            child = d / name
            try:
                if child.is_symlink() or security.is_junction_or_reparse(child):
                    continue
            except OSError:
                continue
            keep.append(name)
        dirnames[:] = keep
        for name in filenames:
            p = d / name
            try:
                if p.is_symlink() or security.is_junction_or_reparse(p):
                    continue
                total += p.stat().st_size
            except OSError:
                pass
    return total


# Convenience alias for callers that name the operation explicitly.
undo_root_task_runs = undo_root_task
undo_task_runs = undo_root_task
