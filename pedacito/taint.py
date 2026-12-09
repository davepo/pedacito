"""Taint / quarantine policy for untrusted external observations.

Whenever a turn reads content from outside the repository's own source text --
a web search, an external fetch, or an untrusted MCP server -- that observation
is recorded on the active :class:`~pedacito.session_ctx.SessionContext` via its
:class:`TaintTracker`. Under ``taint_mode = "strict"`` (or ``"warn"`` with a
detected injection) the turn is then *quarantined*: subsequent mutating
capabilities (``shell``, ``write``, network exfiltration, destructive MCP
tools) may no longer be auto-approved by ``auto-safe`` / ``auto-classified``.
They must go through explicit human permission-broker approval, or fail closed
in headless/unattended mode with a ``taint_quarantined`` event.

This is a defense-in-depth layer on top of :func:`pedacito.safety.frame`: it
does not re-scan for secrets (that is ``safety.redact`` /
``security.scan_text_for_secrets``), it only *remembers* that a turn observed
untrusted data so the policy engine can stop treating it as a clean slate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

TAINT_MODES = ("off", "warn", "strict")

# Capabilities whose effect mutates state or executes something. Mirrored from
# policy._MUTATING_CAPABILITIES so this module stays dependency-light.
# `external_write` (WP-8501) writes outside the project root, and
# `local_service` (WP-8502b) reaches a local admin CLI / loopback service, so
# both are mutating capabilities too: a quarantined turn must never
# auto-approve them.
_MUTATING_CAPABILITIES = frozenset({
    "write", "delete", "run", "hook", "mcp", "network", "subagent",
    "sensitive_write", "external_write", "local_service",
})


def _current_mode(cfg: Any = None) -> str:
    """The effective ``taint_mode`` for the active session (default "warn")."""
    if cfg is not None:
        mode = str(getattr(cfg, "taint_mode", "") or "").strip().lower()
        if mode in TAINT_MODES:
            return mode
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
        if sess is not None:
            mode = str(getattr(sess.cfg, "taint_mode", "") or "").strip().lower()
            if mode in TAINT_MODES:
                return mode
    except Exception:
        pass
    return "warn"


def taint_mode(cfg: Any = None) -> str:
    """``"off"``, ``"warn"`` or ``"strict"`` for `cfg` (or the active session)."""
    return _current_mode(cfg)


@dataclass
class TaintTracker:
    """Tracks untrusted external observations within the active SessionContext.

    Attached by :class:`pedacito.session_ctx.SessionContext` and reset per task
    (the tracker lives on the session, and the loop hands each task a fresh
    session or resets the tracker at task boundaries).
    """

    tainted_sources: list[dict[str, Any]] = field(default_factory=list)
    quarantined: bool = False

    def mark_tainted(self, source_kind: str, origin: str, *,
                     injection_detected: bool = False) -> None:
        """Record one untrusted observation and (under ``strict``, or ``warn``
        with an injection) quarantine the turn."""
        self.tainted_sources.append({
            "kind": str(source_kind or ""),
            "origin": str(origin or "")[:400],
            "injection_detected": bool(injection_detected),
        })
        mode = _current_mode()
        if mode == "strict":
            self.quarantined = True
        elif mode == "warn" and injection_detected:
            self.quarantined = True

    def requires_approval(self, capability: str, target: str) -> tuple[bool, str]:
        """``(needs_explicit_approval, reason)`` for a capability in this turn.

        A quarantined turn may no longer auto-approve mutating capabilities:
        the caller must route them through the human permission broker."""
        if not self.quarantined:
            return False, ""
        cap = str(capability or "")
        if cap in _MUTATING_CAPABILITIES:
            return True, (
                "taint quarantine: this turn read untrusted external content, "
                f"so the mutating capability {cap!r} on {str(target)!r} needs "
                "explicit human approval")
        return False, ""

    def snapshot(self) -> dict[str, Any]:
        """A JSON-safe summary for events and diagnostics."""
        return {
            "quarantined": bool(self.quarantined),
            "tainted_sources": [dict(s) for s in self.tainted_sources],
        }


def current_tracker() -> TaintTracker | None:
    """The active session's :class:`TaintTracker`, or None when unbound."""
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
        if sess is not None:
            return getattr(sess, "taint", None)
    except Exception:
        pass
    return None


def mark_tainted(source_kind: str, origin: str, *,
                 injection_detected: bool = False) -> None:
    """Record an untrusted observation on the active session (no-op when none)."""
    tracker = current_tracker()
    if tracker is not None:
        tracker.mark_tainted(source_kind, origin,
                             injection_detected=injection_detected)


def mark_from_text(source_kind: str, origin: str, text: str) -> bool:
    """Record an observation, detecting injection wording in `text` first.

    Returns True when the detection flagged `text` (the caller may surface
    the injection note from :func:`pedacito.safety.frame` independently)."""
    injection = False
    try:
        from . import safety
        injection = bool(safety.looks_like_injection(text or ""))
    except Exception:
        pass
    mark_tainted(source_kind, origin, injection_detected=injection)
    return injection


def quarantine_gate(capability: str, target: str) -> tuple[bool, str]:
    """Policy-engine hook: ``(needs_explicit_approval, reason)``.

    A quarantined turn refuses to auto-approve mutating capabilities so the
    decision always reaches the human broker (or fails closed unattended)."""
    tracker = current_tracker()
    if tracker is None:
        return False, ""
    return tracker.requires_approval(capability, target)
