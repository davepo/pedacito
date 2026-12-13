"""Shared in-memory rate-limit cooldown registry (WP-9105).

Concurrent tabs / parallel subagents that share a 429'd credential slot wait
out the *shared* cooldown (with staggered wakeups so they never re-hammer the
API key in lockstep), while an unaffected credential slot proceeds immediately
(W019). The registry is keyed by ``(provider, credential_id)`` and is
thread-safe; it holds nothing but an in-memory ``reset_at`` timestamp, never a
secret value.

The value is wall-clock seconds (``time.time()``), matching the
``RateLimitPausedError.reset_at`` convention and the ``rate_limit`` event's
``reset_at`` field. A waiter that registered the cooldown (the worker whose
request was 429'd) wakes at ``reset_at``; every sibling that joins the same
slot afterwards wakes at ``reset_at + n * _STAGGER_STEP``, so a herd never
lands on the key at once.
"""
from __future__ import annotations

import threading
import time

# Seconds between sibling wakeups for one shared slot (the thundering-herd
# stagger). Small enough not to matter to a user, large enough to spread a
# burst of parallel subagents across distinct request times.
_STAGGER_STEP = 0.25

_lock = threading.Lock()
# key (provider, credential_id) -> {"reset_at": float, "wakes": int}
_entries: dict[tuple[str, str], dict] = {}


def _key(provider, credential_id) -> tuple[str, str]:
    return (str(provider or ""), str(credential_id or ""))


def _purge_locked(now: float) -> None:
    stale = [k for k, e in _entries.items() if now >= float(e["reset_at"])]
    for k in stale:
        _entries.pop(k, None)


def register(provider, credential_id, reset_at) -> float:
    """Record (and never shorten) an active cooldown for a credential slot.

    Returns this waiter's staggered wake time (``reset_at + n * _STAGGER_STEP``)
    so the registering worker and any later sibling wake at distinct times.
    """
    key = _key(provider, credential_id)
    with _lock:
        _purge_locked(time.time())
        entry = _entries.get(key)
        if entry is None:
            entry = {"reset_at": float(reset_at), "wakes": 0}
            _entries[key] = entry
        else:
            entry["reset_at"] = max(entry["reset_at"], float(reset_at))
        wake = entry["reset_at"] + entry["wakes"] * _STAGGER_STEP
        entry["wakes"] += 1
        return wake


def join(provider, credential_id, now=None) -> float | None:
    """If the slot is cooling down, become a waiter and return this waiter's
    staggered wake time; else return None (the slot is free)."""
    key = _key(provider, credential_id)
    with _lock:
        now = now if now is not None else time.time()
        _purge_locked(now)
        entry = _entries.get(key)
        if entry is None or now >= float(entry["reset_at"]):
            return None
        wake = float(entry["reset_at"]) + entry["wakes"] * _STAGGER_STEP
        entry["wakes"] += 1
        return wake


def peek(provider, credential_id) -> float | None:
    """The active ``reset_at`` for a slot (no side effects), or None."""
    entry = _entries.get(_key(provider, credential_id))
    if entry is None:
        return None
    return float(entry["reset_at"])


def remaining(provider, credential_id, now=None) -> float:
    """Seconds until the slot's cooldown expires (0 when free or expired)."""
    reset_at = peek(provider, credential_id)
    if reset_at is None:
        return 0.0
    now = now if now is not None else time.time()
    return max(0.0, reset_at - now)


def clear_all() -> None:
    """Forget every cooldown (tests / teardown)."""
    with _lock:
        _entries.clear()
