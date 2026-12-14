"""Persistent prefix KV-cache save/restore for self-hosted servers (WP-7003 / LH3).

A llama.cpp server can dump one slot's KV cache to a file on the server's
``--slot-save-path`` and reload it later (``POST /slots/{id}?action=save`` and
``POST /slots/{id}?action=restore`` with a ``{"filename": ...}`` body). Saved
under the stable prompt-prefix hash, that file lets a project warm-start: the
next run restores the ``messages[:2]`` prefix cache instead of re-prefilling
the map and task preamble.

LH3 verified slot ownership & compatibility:
- Never blindly default to slot ``0`` for live client calls. Callers pass
  ``require_verified_slot=True`` together with the live ``slot_id`` returned
  by the server, the current ``server_generation``, a compatibility
  ``fingerprint_sig`` (runtime, model, resolved alias, quantization, tokenizer,
  template, context), and the authorized ``session_id``.
- If slot identity cannot be verified, or if ``server_generation``, model
  fingerprint, or ``session_id`` does not match, save/restore refuses to touch
  any slot and the caller cold-prefills cleanly.
- Persisted KV files on disk are bounded by count (``DEFAULT_MAX_FILES``) and
  total size (``DEFAULT_MAX_BYTES``) via :func:`enforce_retention`.
- To clear persisted KV files and in-memory slot ownership records, call
  :func:`clear_persisted_kv` (passing the server's ``--slot-save-path``
  directory, or setting ``PEDACITO_SLOT_SAVE_DIR``), or remove the ``*.bin``
  files in the server's ``--slot-save-path`` directory directly.

Everything here is *best-effort* and *opt-in* (``kv_cache_persist`` defaults to
false). A server that does not speak the slot API, a sleeping server, or a
timeout never raises and never fails a task.

Security: the filename handed to the server is always ``<sha256[:16]>.bin`` --
pure hexadecimal plus the ``.bin`` extension, with zero path separators and
zero ``..`` segments -- so a hostile prefix hash can never escape the server's
slot directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from ._lazy import LazyModule

# `requests` is deferred to first use so importing this module never loads it.
requests = LazyModule("requests")

SLOT_TIMEOUT = 5.0
DEFAULT_MAX_FILES = 64
DEFAULT_MAX_BYTES = 512 * 1024 * 1024  # 512 MiB
_HEX_RE = re.compile(r"[^0-9a-f]")

_REGISTRY_LOCK = threading.Lock()
_SLOT_REGISTRY: dict[tuple[str, str, str], "SlotOwnershipRecord"] = {}


@dataclass(frozen=True)
class SlotCacheMeta:
    """Metadata for one saved llama.cpp slot KV cache."""

    cache_key: str
    backend: str
    model_id: str
    prefix_sha256: str
    slot_id: int
    filename: str
    saved_at: float
    server_generation: str = ""
    session_id: str = ""
    fingerprint_sha256: str = ""


@dataclass(frozen=True)
class SlotOwnershipRecord:
    """Verified live slot assignment scoped to generation, fingerprint & session."""

    endpoint: str
    model_id: str
    session_id: str
    prefix_sha: str
    slot_id: int
    filename: str
    server_generation: str
    fingerprint_sig: str
    saved_at: float
    last_used_at: float


def prefix_hash(messages: list[dict]) -> str:
    """SHA-256 over the canonical JSON of the stable prefix ``messages[:2]``.

    The first two messages (system + task, or task + first user turn) are the
    byte-identical prompt prefix Pedacito never rewrites mid-gather, so hashing
    exactly that span names a cache file that stays valid across restarts.
    Delegates to the one canonical implementation in ``context_manager`` so
    compaction, folding and KV persistence correlate on the same digest.
    """
    from .context_manager import prefix_hash as _canonical
    return _canonical(messages)


def model_scoped_prefix_sha(prefix_sha: str, model_id: str) -> str:
    """Namespace a canonical prefix hash per model (pure hex out).

    Two models served with the same ``messages[:2]`` prefix must never restore
    each other's KV files. Mixing the model id into the digest keeps the
    ``<hex>.bin`` filename contract while making the cache model-scoped.
    """
    sha = _normalise_sha(prefix_sha)
    mid = str(model_id or "").strip()
    if not mid:
        return sha
    return hashlib.sha256(f"{sha}:{mid}".encode("utf-8")).hexdigest()


def _normalise_sha(prefix_sha: str) -> str:
    """A full, lowercase sha256 hex string from whatever the caller passed.

    A non-hex or short input is hashed again so the result is always 64 hex
    characters and the derived filename stays in a known shape."""
    raw = str(prefix_sha or "").strip().lower()
    hexed = _HEX_RE.sub("", raw)
    if len(hexed) < 16:
        hexed = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return hexed


def _filename_for(
    prefix_sha: str,
    model_id: str = "",
    *,
    session_id: str = "",
    fingerprint_sig: str = "",
) -> str:
    """The safe ``<sha256[:16]>.bin`` filename for a prefix hash.

    With a non-empty ``model_id`` the digest is model-scoped first so two
    models sharing a prefix never collide on disk. When ``session_id`` or
    ``fingerprint_sig`` is provided (LH3 verified slot persistence), those are
    mixed into the digest as well so concurrent sessions or incompatible
    quantizations/templates/contexts never collide on disk while keeping the
    strict ``<16-hex>.bin`` filename contract.
    """
    sha = (model_scoped_prefix_sha(prefix_sha, model_id) if model_id
           else _normalise_sha(prefix_sha))
    sid = str(session_id or "").strip()
    fp = str(fingerprint_sig or "").strip()
    if sid or fp:
        sha = hashlib.sha256(f"{sha}|s:{sid}|f:{fp}".encode("utf-8")).hexdigest()
    return f"{sha[:16]}.bin"


def _server_root(base_url: str) -> str:
    """The server root with any ``/v1`` / ``/api/v1`` suffix removed."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    for suffix in ("/api/v1", "/v1"):
        if base.endswith(suffix):
            return base[: -len(suffix)].rstrip("/")
    return base


def _canonical_endpoint(base_url: str) -> str:
    """Canonical endpoint key matching ``llm.transports.local._canonical_endpoint``."""
    raw = str(base_url or "").strip().rstrip("/")
    if not raw or raw == "*":
        return raw
    try:
        parts = urlparse(raw)
        scheme = (parts.scheme or "http").lower()
        host = (parts.hostname or "").lower()
        if host == "localhost":
            host = "127.0.0.1"
        port = f":{parts.port}" if parts.port else ""
        path = parts.path.rstrip("/")
        for suffix in ("/api/v1", "/v1"):
            if path.endswith(suffix):
                path = path[: -len(suffix)].rstrip("/")
                break
        return f"{scheme}://{host}{port}{path}"
    except Exception:
        return _server_root(raw).lower()


def _slot_url(base_url: str, slot_id: int, action: str) -> str:
    root = _server_root(base_url)
    return f"{root}/slots/{int(slot_id)}?action={action}"


def _valid_slot_id(value) -> int | None:
    """Return non-negative integer slot_id, or None when absent/invalid."""
    if value is None or isinstance(value, bool):
        return None
    try:
        sid = int(value)
    except (TypeError, ValueError):
        return None
    return sid if sid >= 0 else None


def extract_slot_id(
    payload=None,
    headers=None,
    timings=None,
) -> int | None:
    """Extract a verified non-negative llama.cpp slot ID from response metadata.

    Checks top-level ``id_slot`` / ``slot_id`` in JSON responses or SSE chunks,
    ``timings.id_slot`` / ``timings.slot_id``, and ``X-Llama-Slot-Id`` /
    ``X-Slot-Id`` HTTP headers. Returns ``None`` if no valid slot ID was
    reported (never guesses slot ``0``).
    """
    if isinstance(payload, dict):
        for key in ("id_slot", "slot_id"):
            sid = _valid_slot_id(payload.get(key))
            if sid is not None:
                return sid
        ptimings = payload.get("timings")
        if isinstance(ptimings, dict):
            for key in ("id_slot", "slot_id"):
                sid = _valid_slot_id(ptimings.get(key))
                if sid is not None:
                    return sid
    if isinstance(timings, dict):
        for key in ("id_slot", "slot_id"):
            sid = _valid_slot_id(timings.get(key))
            if sid is not None:
                return sid
    if headers:
        for hkey in ("X-Llama-Slot-Id", "x-llama-slot-id", "X-Slot-Id", "x-slot-id"):
            val = headers.get(hkey)
            sid = _valid_slot_id(val)
            if sid is not None:
                return sid
    return None


def fingerprint_signature(
    info: dict | None = None,
    *,
    runtime: str = "",
    model_id: str = "",
    resolved_model: str = "",
    quantization: str = "",
    tokenizer: str = "",
    template: str = "",
    context_length: int = 0,
    size_bytes: int = 0,
    model_digest: str = "",
) -> str:
    """Deterministic compatibility digest for KV slot reuse (LH3 / A3).

    Captures runtime, model/resolved alias, quantization, digest, size,
    tokenizer, template, and context length so any drift invalidates KV reuse.
    """
    src = info if isinstance(info, dict) else {}
    canonical = {
        "runtime": str(runtime or src.get("runtime") or src.get("server_kind") or "").strip().lower(),
        "model_id": str(model_id or src.get("model_id") or "").strip().lower(),
        "resolved_model": str(resolved_model or src.get("resolved_model") or "").strip().lower(),
        "quantization": str(quantization or src.get("quantization") or src.get("quant") or "").strip().lower(),
        "tokenizer": str(tokenizer or src.get("tokenizer") or "").strip(),
        "template": str(template or src.get("template") or src.get("chat_template") or "").strip(),
        "context_length": int(context_length or src.get("context_length") or 0),
        "size_bytes": int(size_bytes or src.get("size_bytes") or 0),
        "model_digest": str(model_digest or src.get("model_digest") or src.get("digest") or "").strip().lower(),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _prune_registry_locked(max_entries: int = DEFAULT_MAX_FILES) -> None:
    cap = max(1, int(max_entries or DEFAULT_MAX_FILES))
    if len(_SLOT_REGISTRY) <= cap:
        return
    ordered = sorted(
        _SLOT_REGISTRY.items(),
        key=lambda kv: (kv[1].last_used_at, kv[1].saved_at),
    )
    to_drop = len(_SLOT_REGISTRY) - cap
    for key, _rec in ordered[:to_drop]:
        _SLOT_REGISTRY.pop(key, None)


def register_slot_ownership(
    base_url: str,
    *,
    model_id: str,
    prefix_sha: str,
    slot_id: int,
    session_id: str,
    server_generation: str = "",
    fingerprint_sig: str = "",
    filename: str = "",
    max_entries: int = DEFAULT_MAX_FILES,
) -> SlotOwnershipRecord | None:
    """Record a verified live slot assignment in the process registry."""
    sid = _valid_slot_id(slot_id)
    sess = str(session_id or "").strip()
    if sid is None or not sess:
        return None
    endpoint = _canonical_endpoint(base_url)
    sha = _normalise_sha(prefix_sha)
    now = time.time()
    fn = filename or _filename_for(sha, session_id=sess, fingerprint_sig=fingerprint_sig)
    rec = SlotOwnershipRecord(
        endpoint=endpoint,
        model_id=str(model_id or "").strip(),
        session_id=sess,
        prefix_sha=sha,
        slot_id=sid,
        filename=fn,
        server_generation=str(server_generation or "").strip(),
        fingerprint_sig=str(fingerprint_sig or "").strip(),
        saved_at=now,
        last_used_at=now,
    )
    with _REGISTRY_LOCK:
        _SLOT_REGISTRY[(endpoint, sha, sess)] = rec
        _prune_registry_locked(max_entries=max_entries)
    return rec


def lookup_slot_ownership(
    base_url: str,
    *,
    model_id: str,
    prefix_sha: str,
    session_id: str,
    server_generation: str = "",
    fingerprint_sig: str = "",
) -> SlotOwnershipRecord | None:
    """Look up a verified slot ownership record if generation, fingerprint,
    model, and authorized session all match. Returns ``None`` on any mismatch."""
    sess = str(session_id or "").strip()
    if not sess:
        return None
    endpoint = _canonical_endpoint(base_url)
    sha = _normalise_sha(prefix_sha)
    want_model = str(model_id or "").strip().lower()
    want_gen = str(server_generation or "").strip()
    want_fp = str(fingerprint_sig or "").strip()
    with _REGISTRY_LOCK:
        rec = _SLOT_REGISTRY.get((endpoint, sha, sess))
        if rec is None:
            return None
        if rec.slot_id < 0 or rec.session_id != sess:
            return None
        if want_model and rec.model_id.lower() != want_model:
            return None
        if rec.server_generation != want_gen:
            return None
        if rec.fingerprint_sig != want_fp:
            return None
        return rec


def invalidate_slot_ownership(
    base_url: str,
    model_id: str | None = None,
    *,
    session_id: str | None = None,
    reason: str = "",
) -> int:
    """Purge verified slot ownership records on server restart, drift, or clear.

    - ``base_url == "*"`` clears all records.
    - ``model_id is None`` clears all records for ``base_url``.
    - ``model_id`` given clears matching model records for ``base_url``.
    - ``session_id`` (optional) narrows removal to that session.
    """
    _ = reason
    endpoint = "*" if str(base_url or "").strip() == "*" else _canonical_endpoint(base_url)
    want_model = str(model_id or "").strip().lower()
    want_sess = str(session_id or "").strip() if session_id is not None else ""
    removed = 0
    with _REGISTRY_LOCK:
        if endpoint == "*" and not want_model and not want_sess:
            removed = len(_SLOT_REGISTRY)
            _SLOT_REGISTRY.clear()
            return removed
        for key, rec in list(_SLOT_REGISTRY.items()):
            if endpoint != "*" and rec.endpoint != endpoint:
                continue
            if want_model and rec.model_id.lower() != want_model:
                continue
            if want_sess and rec.session_id != want_sess:
                continue
            _SLOT_REGISTRY.pop(key, None)
            removed += 1
    return removed


def has_slot_ownership(
    base_url: str,
    *,
    prefix_sha: str,
    session_id: str,
) -> bool:
    """True when any ownership record exists for ``(endpoint, prefix_sha, session_id)``."""
    sess = str(session_id or "").strip()
    if not sess:
        return False
    endpoint = _canonical_endpoint(base_url)
    sha = _normalise_sha(prefix_sha)
    with _REGISTRY_LOCK:
        return (endpoint, sha, sess) in _SLOT_REGISTRY


def purge_incompatible_slots(
    base_url: str,
    *,
    model_id: str = "",
    server_generation: str = "",
    fingerprint_sig: str = "",
) -> int:
    """Purge slot ownership records at ``base_url`` whose generation or
    fingerprint no longer matches live server identity."""
    endpoint = _canonical_endpoint(base_url)
    want_model = str(model_id or "").strip().lower()
    want_gen = str(server_generation or "").strip()
    want_fp = str(fingerprint_sig or "").strip()
    removed = 0
    with _REGISTRY_LOCK:
        for key, rec in list(_SLOT_REGISTRY.items()):
            if rec.endpoint != endpoint:
                continue
            if want_gen and rec.server_generation != want_gen:
                _SLOT_REGISTRY.pop(key, None)
                removed += 1
                continue
            if want_model and rec.model_id.lower() == want_model:
                if want_fp and rec.fingerprint_sig and rec.fingerprint_sig != want_fp:
                    _SLOT_REGISTRY.pop(key, None)
                    removed += 1
    return removed


def get_slot_ownership_snapshot() -> list[dict]:
    """Return a read-only snapshot of active verified slot ownership records."""
    with _REGISTRY_LOCK:
        return [
            {
                "endpoint": rec.endpoint,
                "model_id": rec.model_id,
                "session_id": rec.session_id,
                "prefix_sha": rec.prefix_sha,
                "slot_id": rec.slot_id,
                "filename": rec.filename,
                "server_generation": rec.server_generation,
                "fingerprint_sig": rec.fingerprint_sig,
                "saved_at": rec.saved_at,
                "last_used_at": rec.last_used_at,
            }
            for rec in _SLOT_REGISTRY.values()
        ]


def enforce_retention(
    slot_dir: str | Path,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    protect_filenames: set[str] | None = None,
) -> dict:
    """Enforce bounded count and byte retention on persisted ``<hex>.bin`` files.

    Evicts oldest unprotected slot cache files first (by mtime, then filename).
    Never deletes non-slot files or subdirectories. Best-effort; never raises.
    """
    protected = set(protect_filenames or ())
    evicted_files: list[str] = []
    evicted_bytes = 0
    try:
        root = Path(slot_dir)
        if not root.is_dir():
            return {
                "evicted_files": [],
                "evicted_bytes": 0,
                "remaining_files": 0,
                "remaining_bytes": 0,
            }
        entries: list[tuple[float, str, int, Path]] = []
        for item in root.iterdir():
            if not item.is_file() or not prefix_is_safe_filename(item.name):
                continue
            try:
                st = item.stat()
                entries.append((float(st.st_mtime), item.name, int(st.st_size), item))
            except OSError:
                continue
        entries.sort(key=lambda t: (t[0], t[1]))
        total_files = len(entries)
        total_bytes = sum(t[2] for t in entries)
        cap_files = max(0, int(max_files))
        cap_bytes = max(0, int(max_bytes))

        for _mtime, name, size, path in entries:
            if total_files <= cap_files and total_bytes <= cap_bytes:
                break
            if name in protected:
                continue
            try:
                path.unlink()
                evicted_files.append(name)
                evicted_bytes += size
                total_files -= 1
                total_bytes -= size
            except OSError:
                continue
        return {
            "evicted_files": evicted_files,
            "evicted_bytes": evicted_bytes,
            "remaining_files": max(0, total_files),
            "remaining_bytes": max(0, total_bytes),
        }
    except Exception:
        return {
            "evicted_files": evicted_files,
            "evicted_bytes": evicted_bytes,
            "remaining_files": 0,
            "remaining_bytes": 0,
        }


def clear_persisted_kv(
    slot_dir: str | Path | None = None,
    *,
    base_url: str = "*",
    model_id: str | None = None,
    session_id: str | None = None,
) -> dict:
    """Clear persisted KV slot files on disk and in-memory slot ownership records.

    If ``slot_dir`` is omitted, checks the ``PEDACITO_SLOT_SAVE_DIR``
    environment variable. Only deletes files matching the strict
    ``<hex>.bin`` slot cache filename contract. Never raises.
    """
    cleared_records = invalidate_slot_ownership(
        base_url, model_id, session_id=session_id, reason="clear_persisted_kv",
    )
    resolved_dir = slot_dir
    if resolved_dir is None:
        env_dir = os.environ.get("PEDACITO_SLOT_SAVE_DIR", "").strip()
        resolved_dir = env_dir or None
    deleted_files: list[str] = []
    deleted_bytes = 0
    if resolved_dir is not None:
        try:
            root = Path(resolved_dir)
            if root.is_dir():
                for item in sorted(root.iterdir(), key=lambda p: p.name):
                    if not item.is_file() or not prefix_is_safe_filename(item.name):
                        continue
                    try:
                        size = int(item.stat().st_size)
                        item.unlink()
                        deleted_files.append(item.name)
                        deleted_bytes += size
                    except OSError:
                        continue
        except Exception:
            pass
    return {
        "deleted_files": deleted_files,
        "deleted_bytes": deleted_bytes,
        "cleared_records": cleared_records,
        "slot_dir": str(resolved_dir or ""),
    }


def _timeout(value: float) -> float:
    """Clamp the slot request timeout into (0, 5.0] -- best-effort and fast."""
    try:
        return min(max(0.05, float(value or SLOT_TIMEOUT)), SLOT_TIMEOUT)
    except (TypeError, ValueError):
        return SLOT_TIMEOUT


def _post(base_url: str, action: str, *, filename: str, slot_id: int,
          headers: dict | None, timeout: float):
    """One best-effort slot POST; returns the response or None on any error."""
    try:
        return requests.post(
            _slot_url(base_url, slot_id, action),
            headers=dict(headers or {}),
            json={"filename": filename},
            timeout=_timeout(timeout))
    except Exception:
        return None


def _ok(resp) -> bool:
    status = int(getattr(resp, "status_code", 0) or 0)
    return 200 <= status < 300


def _close_resp(resp) -> None:
    """Release the HTTP connection back to the pool; best-effort, never raises."""
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def save_slot_cache(
    base_url: str,
    *,
    backend: str,
    model_id: str,
    prefix_sha: str,
    slot_id: int | None = 0,
    headers: dict | None = None,
    timeout: float = SLOT_TIMEOUT,
    server_generation: str = "",
    session_id: str = "",
    fingerprint_sig: str = "",
    require_verified_slot: bool = False,
    slot_save_dir: str | Path | None = None,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> SlotCacheMeta | None:
    """Ask a local server to save one slot's KV cache, best-effort.

    When ``require_verified_slot=True`` (the LH3 client path), ``slot_id``
    MUST be a verified non-negative integer and ``session_id`` MUST be
    non-empty; otherwise this function refuses to touch any slot and returns
    ``None`` with zero HTTP calls. Also refuses whenever ``slot_id`` is
    ``None`` or negative.

    Returns a :class:`SlotCacheMeta` on a 2xx acknowledgement, or ``None`` when
    the server does not answer, does not support the slot API, or the request
    times out. Never raises.
    """
    sid = _valid_slot_id(slot_id)
    if sid is None:
        return None
    sess = str(session_id or "").strip()
    if require_verified_slot and not sess:
        return None
    sha = _normalise_sha(prefix_sha)
    filename = _filename_for(sha, session_id=sess, fingerprint_sig=fingerprint_sig)
    resp = _post(base_url, "save", filename=filename, slot_id=sid,
                 headers=headers, timeout=timeout)
    try:
        if resp is None or not _ok(resp):
            return None
        if sess:
            register_slot_ownership(
                base_url,
                model_id=str(model_id or ""),
                prefix_sha=sha,
                slot_id=sid,
                session_id=sess,
                server_generation=server_generation,
                fingerprint_sig=fingerprint_sig,
                filename=filename,
                max_entries=max_files,
            )
        save_dir = slot_save_dir
        if save_dir is None:
            env_dir = os.environ.get("PEDACITO_SLOT_SAVE_DIR", "").strip()
            save_dir = env_dir or None
        if save_dir is not None:
            enforce_retention(
                save_dir,
                max_files=max_files,
                max_bytes=max_bytes,
                protect_filenames={filename},
            )
        return SlotCacheMeta(
            cache_key=f"{str(backend or '')}:{str(model_id or '')}:{sha[:16]}",
            backend=str(backend or ""),
            model_id=str(model_id or ""),
            prefix_sha256=sha,
            slot_id=sid,
            filename=filename,
            saved_at=time.time(),
            server_generation=str(server_generation or "").strip(),
            session_id=sess,
            fingerprint_sha256=str(fingerprint_sig or "").strip(),
        )
    finally:
        _close_resp(resp)


def restore_slot_cache(
    base_url: str,
    *,
    backend: str,
    model_id: str,
    prefix_sha: str,
    slot_id: int | None = 0,
    headers: dict | None = None,
    timeout: float = SLOT_TIMEOUT,
    server_generation: str = "",
    session_id: str = "",
    fingerprint_sig: str = "",
    require_verified_slot: bool = False,
) -> bool:
    """Ask a local server to restore one slot's KV cache, best-effort.

    When ``require_verified_slot=True`` (the LH3 client path), ``slot_id``
    MUST match a verified :class:`SlotOwnershipRecord` scoped to the current
    ``server_generation``, compatible ``fingerprint_sig``, ``model_id``, and
    authorized ``session_id``; otherwise this function refuses to touch any
    slot and returns ``False`` with zero HTTP calls. Also refuses whenever
    ``slot_id`` is ``None`` or negative.

    Returns ``True`` when the server acknowledged the restore, ``False`` when
    it does not support slots, has no such cache, or did not answer in time.
    Never raises.
    """
    sid = _valid_slot_id(slot_id)
    if sid is None:
        return False
    sess = str(session_id or "").strip()
    sha = _normalise_sha(prefix_sha)
    if require_verified_slot:
        record = lookup_slot_ownership(
            base_url,
            model_id=str(model_id or ""),
            prefix_sha=sha,
            session_id=sess,
            server_generation=server_generation,
            fingerprint_sig=fingerprint_sig,
        )
        if record is None or record.slot_id != sid:
            return False
        filename = record.filename
    else:
        filename = _filename_for(sha, session_id=sess, fingerprint_sig=fingerprint_sig)
    resp = _post(base_url, "restore", filename=filename, slot_id=sid,
                 headers=headers, timeout=timeout)
    try:
        return resp is not None and _ok(resp)
    finally:
        _close_resp(resp)


def prefix_is_safe_filename(value: str) -> bool:
    """True when `value` is a bare hex/alphanumeric ``<hex>.bin`` filename.

    Exposed for tests and callers that want to assert the safety contract: no
    path separators, no ``..`` segments, nothing but ``[0-9a-f]`` plus the
    single ``.bin`` suffix.
    """
    text = str(value or "")
    if not text.endswith(".bin"):
        return False
    stem = text[: -len(".bin")]
    if not stem or not _HEX_RE.sub("", stem) == stem:
        return False
    if any(sep in text for sep in ("/", "\\", "..")):
        return False
    return True


def endpoint_url(base_url: str, slot_id: int, action: str) -> str:
    """The slot endpoint this module posts to (for tests and diagnostics)."""
    return _slot_url(base_url, slot_id, action)


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_FILES",
    "SLOT_TIMEOUT",
    "SlotCacheMeta",
    "SlotOwnershipRecord",
    "clear_persisted_kv",
    "endpoint_url",
    "enforce_retention",
    "extract_slot_id",
    "fingerprint_signature",
    "get_slot_ownership_snapshot",
    "has_slot_ownership",
    "invalidate_slot_ownership",
    "lookup_slot_ownership",
    "model_scoped_prefix_sha",
    "prefix_hash",
    "prefix_is_safe_filename",
    "purge_incompatible_slots",
    "register_slot_ownership",
    "restore_slot_cache",
    "save_slot_cache",
]
