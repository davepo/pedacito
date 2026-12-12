"""Persistent prefix KV-cache save/restore for self-hosted servers (WP-7003).

A llama.cpp server can dump one slot's KV cache to a file on the server's
``--slot-save-path`` and reload it later (``POST /slots/{id}?action=save`` and
``POST /slots/{id}?action=restore`` with a ``{"filename": ...}`` body). Saved
under the stable prompt-prefix hash, that file lets a project warm-start: the
next run restores the ``messages[:2]`` prefix cache instead of re-prefilling
the map and task preamble.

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
import re
import time
from dataclasses import dataclass

from ._lazy import LazyModule

# `requests` is deferred to first use so importing this module never loads it.
requests = LazyModule("requests")

SLOT_TIMEOUT = 5.0
_HEX_RE = re.compile(r"[^0-9a-f]")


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


def _filename_for(prefix_sha: str, model_id: str = "") -> str:
    """The safe ``<sha256[:16]>.bin`` filename for a prefix hash.

    With a non-empty ``model_id`` the digest is model-scoped first so two
    models sharing a prefix never collide on disk. Callers that already pass
    a model-scoped sha (see ``model_scoped_prefix_sha``) omit ``model_id``.
    """
    sha = (model_scoped_prefix_sha(prefix_sha, model_id) if model_id
           else _normalise_sha(prefix_sha))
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


def _slot_url(base_url: str, slot_id: int, action: str) -> str:
    root = _server_root(base_url)
    return f"{root}/slots/{int(slot_id)}?action={action}"


def _timeout(value: float) -> float:
    """Clamp the slot request timeout into (0, 5.0] -- best-effort and fast."""
    try:
        return min(max(0.05, float(value or SLOT_TIMEOUT)), SLOT_TIMEOUT)
    except (TypeError, ValueError):
        return SLOT_TIMEOUT


def _post(base_url: str, action: str, *, prefix_sha: str, slot_id: int,
          headers: dict | None, timeout: float):
    """One best-effort slot POST; returns the response or None on any error."""
    try:
        return requests.post(
            _slot_url(base_url, slot_id, action),
            headers=dict(headers or {}),
            json={"filename": _filename_for(prefix_sha)},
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


def save_slot_cache(base_url: str, *, backend: str, model_id: str,
                    prefix_sha: str, slot_id: int = 0,
                    headers: dict | None = None,
                    timeout: float = SLOT_TIMEOUT) -> SlotCacheMeta | None:
    """Ask a local server to save one slot's KV cache, best-effort.

    Returns a :class:`SlotCacheMeta` on a 2xx acknowledgement, or ``None`` when
    the server does not answer, does not support the slot API, or the request
    times out. Never raises.
    """
    resp = _post(base_url, "save", prefix_sha=prefix_sha, slot_id=slot_id,
                 headers=headers, timeout=timeout)
    try:
        if resp is None or not _ok(resp):
            return None
        sha = _normalise_sha(prefix_sha)
        filename = _filename_for(prefix_sha)
        return SlotCacheMeta(
            cache_key=f"{str(backend or '')}:{str(model_id or '')}:{sha[:16]}",
            backend=str(backend or ""),
            model_id=str(model_id or ""),
            prefix_sha256=sha,
            slot_id=int(slot_id),
            filename=filename,
            saved_at=time.time(),
        )
    finally:
        _close_resp(resp)


def restore_slot_cache(base_url: str, *, backend: str, model_id: str,
                       prefix_sha: str, slot_id: int = 0,
                       headers: dict | None = None,
                       timeout: float = SLOT_TIMEOUT) -> bool:
    """Ask a local server to restore one slot's KV cache, best-effort.

    Returns ``True`` when the server acknowledged the restore, ``False`` when
    it does not support slots, has no such cache, or did not answer in time.
    Never raises.
    """
    resp = _post(base_url, "restore", prefix_sha=prefix_sha, slot_id=slot_id,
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
    "SlotCacheMeta", "prefix_hash", "model_scoped_prefix_sha",
    "save_slot_cache", "restore_slot_cache",
    "prefix_is_safe_filename", "endpoint_url",
]
