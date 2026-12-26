"""WP-9701 Slice 1B: pre-dispatch failure classification + honest telemetry.

A request that is blocked BEFORE any network dispatch (a model-policy refusal,
a missing credential/API key, a spend-cap/budget refusal, a bad endpoint or
config) must never reach the user as an info-level "No files were changed."
result. Every surface (GUI/TUI/CLI) classifies the failure with the helpers
here, renders it with error severity, and attaches the same zeroed telemetry
line -- "Blocked before network dispatch · 0 calls · $0.00" -- so no stale or
success-looking usage story survives a refused run.

Text classification is deliberately conservative: a marker list that only
matches refusals raised before a wire call (ModelPolicyError texts, budget
refusal banners, missing-credential wording). Network failures (timeouts,
connection resets, HTTP errors) never match, because those happen AFTER
dispatch and must keep their real telemetry.
"""
from __future__ import annotations

import re
from typing import Any

# i18n keys (en/es + the five community catalogs) for the shared banner text.
TELEMETRY_KEY = "wp9701.predispatch.telemetry"
HINT_KEY = "wp9701.predispatch.hint"

# Refusal texts raised before any wire call. Matching is lowercase.
_PREDISPATCH_TEXT_MARKERS = (
    "modelpolicyerror:",
    "model policy error",
    "model policy denied dispatch",
    "model policy route endpoint",
    "does not match bound client endpoint",
    "unknown policy mode",
    "model policy changed",
    "missing request policy binding",
    "request credentials or endpoint changed",
    "endpoint refused the configured",
    "explicit profile refused",
    "strict budget ceiling refused",
    "strict cost cap",
    "cost budget exhausted",
    "cost budget spent",
    "token budget spent",
    "budget ceiling",
    "budget refused",
    "worst-case bound cannot be reserved",
    "output token bound",
)

# A missing credential/API key refusal names the credential AND a
# missing/invalid qualifier in close proximity (same short phrase), so an
# HTTP 401 from a live endpoint or a long normal reply that happens to mention
# "credential" in one paragraph and "no "/"invalid" in another never matches.
_CREDENTIAL_NOUN_RE = (
    r"(?:api[_ ]?key|credentials?|auth[_ ]?token|access[_ ]?token)"
)
_CREDENTIAL_QUAL_BEFORE_RE = (
    r"(?:missing|no|invalid|unknown|expired|revoked|unconfigured|empty)"
)
_CREDENTIAL_QUAL_AFTER_RE = (
    r"(?:missing|not\s+set|not\s+configured|required|invalid|unknown|"
    r"not\s+found|expired|revoked)"
)
_CREDENTIAL_REFUSAL_BEFORE = re.compile(
    rf"\b{_CREDENTIAL_QUAL_BEFORE_RE}\s+(?:(?:valid|configured|active)\s+)?"
    rf"{_CREDENTIAL_NOUN_RE}\b",
    re.IGNORECASE,
)
_CREDENTIAL_REFUSAL_AFTER = re.compile(
    rf"\b{_CREDENTIAL_NOUN_RE}\b"
    rf"(?:\s+(?:is|are|was|were|has|have|not|for\s+['\"\w./:-]+)){{0,4}}\s+"
    rf"{_CREDENTIAL_QUAL_AFTER_RE}\b",
    re.IGNORECASE,
)

# Pre-dispatch refusal messages are short error strings (or the interleaved
# engine's "No files were changed.\n\n[...]" adapted tail), never multi-KB
# normal assistant prose.
_MAX_PREDISPATCH_TEXT_CHARS = 1200


def _credential_refusal(text: str) -> bool:
    low = str(text or "").lower()
    if not low:
        return False
    return bool(_CREDENTIAL_REFUSAL_BEFORE.search(low)
                or _CREDENTIAL_REFUSAL_AFTER.search(low))


def _matches_predispatch_phrase(low: str) -> bool:
    if any(marker in low for marker in _PREDISPATCH_TEXT_MARKERS):
        return True
    return _credential_refusal(low)


def is_predispatch_text(text: Any) -> bool:
    """True when `text` describes a refusal that blocked before dispatch."""
    raw = str(text or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if len(low) > _MAX_PREDISPATCH_TEXT_CHARS:
        # Never classify a long multi-paragraph prose document as a
        # pre-dispatch refusal unless it is the interleaved engine's adapted
        # "No files were changed.\n\n[...]" refusal wrapper.
        if not low.startswith("no files were changed."):
            return False
        tail = low.split("\n\n")[-1].strip()
        if not (tail.startswith("[") and tail.endswith("]")):
            return False
        return _matches_predispatch_phrase(tail)
    return _matches_predispatch_phrase(low)


def result_has_dispatch_activity(tr: Any) -> bool:
    """True when a TaskResult-like object already made at least one model call.

    A run that already dispatched LLM calls/tokens/turns cannot have been
    blocked BEFORE network dispatch."""
    if tr is None:
        return False
    stats = (tr.get("stats") if isinstance(tr, dict)
             else getattr(tr, "stats", None))
    if isinstance(stats, dict):
        for key in ("calls", "tokens_in", "tokens_out",
                    "prompt_tokens", "completion_tokens"):
            try:
                if int(stats.get(key) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                pass
    for attr in ("turns", "tool_calls"):
        val = (tr.get(attr) if isinstance(tr, dict)
               else getattr(tr, attr, None))
        try:
            if int(val or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def is_predispatch_failure(exc: BaseException | None = None, *,
                           text: str = "") -> bool:
    """Classify one failure as blocked-before-dispatch.

    Accepts the exception (its type name plus message are checked, so a
    ``ModelPolicyError`` or ``BudgetExceeded`` matches even when the message
    alone would not) and/or the surface text it was rendered as.
    """
    if exc is not None:
        name = type(exc).__name__.lower()
        if "modelpolicy" in name or "budget" in name:
            return True
        if is_predispatch_text(str(exc)):
            return True
    return is_predispatch_text(text)


def zeroed_stats() -> dict:
    """Zeroed per-run telemetry for a blocked-before-dispatch refusal.

    Attached to error banners/cards so no surface ever shows stale or
    success-looking usage after a refused run."""
    return {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost": 0.0,
            "seconds": 0.0, "predispatch": True}


def telemetry_text(lang: str | None = None) -> str:
    """The localized telemetry line, English default:
    "Blocked before network dispatch · 0 calls · $0.00"."""
    from . import i18n
    return i18n.t(TELEMETRY_KEY, lang=lang)


def hint_text(lang: str | None = None) -> str:
    """The localized actionable hint (which control to open next)."""
    from . import i18n
    return i18n.t(HINT_KEY, lang=lang)


def banner_fields(lang: str | None = None) -> dict:
    """Extra fields to attach to an error message/card for this failure.

    Surfaces merge this into their error emission so the UI can render the
    telemetry pill and the Settings → Model policy link without re-classifying
    the text."""
    return {"predispatch": True, "predispatch_telemetry": telemetry_text(lang),
            "predispatch_hint": hint_text(lang), "stats": zeroed_stats()}
