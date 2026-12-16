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
# key (provider, credential_id) -> {"reset_at": float, "wakes": int,
#                                   "tickets": set[int]}
# A ticket identifies one call's own registration so cancelling/stopping that
# call forgets only its cooldown (and never an unrelated credential slot or a
# sibling request that still has an active ticket on the same slot).
_entries: dict[tuple[str, str], dict] = {}
_next_ticket = 0


def _key(provider, credential_id) -> tuple[str, str]:
    return (str(provider or ""), str(credential_id or ""))


def _purge_locked(now: float) -> None:
    stale = [k for k, e in _entries.items() if now >= float(e["reset_at"])]
    for k in stale:
        _entries.pop(k, None)


def register_ex(provider, credential_id, reset_at) -> tuple[float, int]:
    """Record a cooldown and return ``(wake_time, ticket)``.

    ``ticket`` may be passed to :func:`forget` when the call that registered
    this cooldown is cancelled/Stopped, removing the slot only when no other
    registration still owns an active cooldown on it."""
    global _next_ticket
    key = _key(provider, credential_id)
    with _lock:
        _purge_locked(time.time())
        entry = _entries.get(key)
        if entry is None:
            entry = {"reset_at": float(reset_at), "wakes": 0, "tickets": set()}
            _entries[key] = entry
        else:
            entry["reset_at"] = max(entry["reset_at"], float(reset_at))
            tickets = entry.get("tickets")
            if not isinstance(tickets, set):
                tickets = set()
                entry["tickets"] = tickets
        _next_ticket += 1
        ticket = _next_ticket
        entry["tickets"].add(ticket)
        wake = entry["reset_at"] + entry["wakes"] * _STAGGER_STEP
        entry["wakes"] += 1
        return wake, ticket


def register(provider, credential_id, reset_at) -> float:
    """Record (and never shorten) an active cooldown for a credential slot.

    Returns this waiter's staggered wake time (``reset_at + n * _STAGGER_STEP``)
    so the registering worker and any later sibling wake at distinct times.
    """
    wake, _ticket = register_ex(provider, credential_id, reset_at)
    return wake


def join_info(provider, credential_id, now=None) -> dict | None:
    """If the slot is cooling down, become a waiter and return
    ``{"wake": ..., "reset_at": ..., "retry_after_s": ...}``; else None."""
    key = _key(provider, credential_id)
    with _lock:
        now = now if now is not None else time.time()
        _purge_locked(now)
        entry = _entries.get(key)
        if entry is None or now >= float(entry["reset_at"]):
            return None
        reset_at = float(entry["reset_at"])
        wake = reset_at + entry["wakes"] * _STAGGER_STEP
        entry["wakes"] += 1
        return {
            "wake": wake,
            "reset_at": reset_at,
            "retry_after_s": max(0.0, reset_at - now),
        }


def join(provider, credential_id, now=None) -> float | None:
    """If the slot is cooling down, become a waiter and return this waiter's
    staggered wake time; else return None (the slot is free)."""
    info = join_info(provider, credential_id, now=now)
    return float(info["wake"]) if info is not None else None


def forget(provider, credential_id, ticket=None) -> bool:
    """Remove a cancelled/Stopped registration, preserving unrelated slots.

    With a ``ticket`` (from :func:`register_ex`), only that registration is
    removed; the slot stays active while another registration still owns it.
    Without a ticket the whole credential slot is removed (only for callers
    that explicitly intend to clear it)."""
    key = _key(provider, credential_id)
    with _lock:
        entry = _entries.get(key)
        if entry is None:
            return False
        if ticket is not None:
            tickets = entry.get("tickets")
            if isinstance(tickets, set) and tickets:
                tickets.discard(ticket)
                if tickets:
                    return False
        _entries.pop(key, None)
        return True
