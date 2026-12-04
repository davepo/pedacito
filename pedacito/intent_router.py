"""Size-agnostic unified-chat intent routing (WP-8007, plan §3.7).

One deterministic classifier decides whether a prompt is a read-only question
(``ask``), a single-pass edit (``task``), a multi-step loop (``auto``) or a
planning request (``plan``). Explicit user pins always win; in ``auto-route``
the open-ended model bands from :mod:`pedacito.tiers` decide how much autonomy
the classifier is allowed to take:

* ``<=14b`` (``deterministic``) never promotes an ambiguous prompt to
  ``auto``; it needs an explicit multi-file/architecture request.
* ``15b-39b`` (``hybrid``) allows Task/Auto transitions behind the same
  deterministic safety gates.
* ``40b+`` / ``hosted`` (``autonomous``) may route a clear multi-step prompt
  straight to ``auto``.

Regardless of band, hypothetical/interrogative prompts ("what if we
refactored X?", "how does Y work?", "would changing Z break tests?") resolve
to read-only ``ask`` with ``requires_mutation=False``. The permission-mode
escalation guard itself lives in :meth:`pedacito.policy.PolicyEngine.evaluate_escalation`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

UNIFIED_MODES = ("auto-route", "ask", "task", "auto", "plan")
RESOLVED_ROUTES = ("ask", "task", "auto", "plan")

_BADGE_LABELS = {
    "ask": "Read-only Q&A",
    "task": "Single-step Task",
    "auto": "Multi-step Auto",
    "plan": "Plan",
}

# Routes that could touch the workspace or run commands.
_MUTATING_ROUTES = ("task", "auto")

# "what if we refactored X?" and friends are questions, never edits. These
# markers win over any edit verb in the same prompt.
_HYPOTHETICAL_RE = re.compile(
    r"(?<!\w)(?:what\s+if|what\s+would\s+happen\s+if|would\s+it|"
    r"would\s+changing|would\s+adding|would\s+removing|"
    r"how\s+does|how\s+do|how\s+would|why\s+does|why\s+do|why\s+is|"
    r"explain|describe|tell\s+me\s+about|walk\s+me\s+through)(?![\w-])",
    re.IGNORECASE,
)
# "could we" is weaker: an explicit imperative edit after it ("could we add a
# test for X") may proceed, while "could we refactor X?" stays read-only.
_COULD_WE_RE = re.compile(r"(?<!\w)could\s+we(?![\w-])", re.IGNORECASE)
_IMPERATIVE_EDIT_RE = re.compile(
    r"^\s*(?:please\s+)?(?:add|create|implement|fix|update|edit|change|"
    r"write|remove|delete|rename|move|refactor|build|apply|patch|modify|"
    r"replace|wire|integrate|migrate|install)\b",
    re.IGNORECASE,
)
_IMPERATIVE_RUN_RE = re.compile(
    r"^\s*(?:please\s+)?(?:run|execute|start|launch)\b",
    re.IGNORECASE,
)

# Explicit planning asks. Kept narrow so "explain the plan" stays a question.
_PLAN_RE = re.compile(
    r"(?<!\w)(?:multi[-\s]?step\s+plan|(?:make|create|write|draft|produce|"
    r"generate|build)\s+(?:a|an|the)?\s*(?:detailed\s+|short\s+)?plan|"
    r"plan\s+(?:the|a|an|out|for|how)\b|break\s+.{0,40}?\binto\s+"
    r"(?:small\s+)?(?:steps|tasks)\b)(?![\w-])",
    re.IGNORECASE,
)

# Any of these reads as a request to change the workspace.
_EDIT_CMD_RE = re.compile(
    r"(?<!\w)(?:add|create|implement|fix|update|edit|change|write|remove|"
    r"delete|rename|move|refactor|build|apply|patch|modify|replace|wire|"
    r"integrate|migrate|install|scaffold|restyle|tweak|convert|organize|"
    r"improve|enhance|optimize|adjust|enable|disable|support|handle|"
    r"set\s+up|clean\s+up|style)(?![\w-])",
    re.IGNORECASE,
)
# Shell/execution asks mutate runtime state even without an edit verb.
_RUN_CMD_RE = re.compile(
    r"(?<!\w)(?:run|execute|start|launch|pytest|npm\s+test|make\s+test|"
    r"run\s+the\s+tests?)(?![\w-])",
    re.IGNORECASE,
)
_NEGATED_RE = re.compile(
    r"(?<!\w)(?:do\s+not|don't|dont|never|without)\s+(?:change|edit|modify|"
    r"touch|write|delete|remove|run)(?![\w-])",
    re.IGNORECASE,
)
# Explicit multi-step / architecture phrasing.
_MULTI_STEP_RE = re.compile(
    r"(?<!\w)(?:multi[-\s]?step|multi[-\s]?file|across\s+(?:several|multiple|"
    r"many)\s+(?:files|modules)|(?:several|multiple|many)\s+(?:files|"
    r"modules)|step\s+by\s+step|from\s+scratch|end[-\s]to[-\s]end)(?![\w-])",
    re.IGNORECASE,
)
_ARCHITECTURE_RE = re.compile(
    r"(?<!\w)(?:backend|frontend|middleware|database|migration|auth|"
    r"authentication|cli|api|endpoint|service|worker|scheduler|dashboard|"
    r"plugin|microservice|module|architecture|pipeline|whole\s+project|"
    r"entire\s+project)(?![\w-])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class IntentRouteDecision:
    """The resolved route for one unified-chat turn."""

    pinned_mode: str
    resolved_route: str
    badge_label: str
    requires_mutation: bool
    confidence: float
    band: str
    routing_strictness: str
    escalation_required: bool
    reason: str

    @property
    def route_badge(self) -> str:
        """Alias used by the GUI/API contract (`route_badge`)."""
        return self.badge_label

    def to_dict(self) -> dict:
        return {
            "pinned_mode": self.pinned_mode,
            "resolved_route": self.resolved_route,
            "badge_label": self.badge_label,
            "route_badge": self.badge_label,
            "requires_mutation": self.requires_mutation,
            "confidence": self.confidence,
            "band": self.band,
            "routing_strictness": self.routing_strictness,
            "escalation_required": self.escalation_required,
            "reason": self.reason,
        }


def normalize_mode(mode: str) -> str:
    value = str(mode or "").strip().lower()
    return value if value in UNIFIED_MODES else "auto-route"


def _decision(
    *,
    pinned_mode: str,
    resolved_route: str,
    confidence: float,
    band: str,
    strictness: str,
    reason: str,
    previous_route: str,
) -> IntentRouteDecision:
    route = resolved_route if resolved_route in RESOLVED_ROUTES else "ask"
    return IntentRouteDecision(
        pinned_mode=pinned_mode,
        resolved_route=route,
        badge_label=_BADGE_LABELS[route],
        requires_mutation=route in _MUTATING_ROUTES,
        confidence=round(max(0.0, min(1.0, confidence)), 2),
        band=band,
        routing_strictness=strictness,
        escalation_required=(
            str(previous_route or "").strip().lower() == "ask"
            and route in _MUTATING_ROUTES
        ),
        reason=reason,
    )


def _band_profile(cfg):
    """Resolve the model band without letting a bare/missing cfg break help."""
    from . import tiers

    try:
        return tiers.resolve_model_band(cfg)
    except Exception:
        try:
            from .config import Config
            return tiers.resolve_model_band(cfg or Config())
        except Exception:
            return None


def _could_we_with_imperative(low: str) -> bool:
    match = _COULD_WE_RE.search(low)
    if not match:
        return False
    tail = low[match.end():].strip()
    return bool(_IMPERATIVE_EDIT_RE.match(tail))


def _question_only(low: str) -> bool:
    if _HYPOTHETICAL_RE.search(low):
        return True
    # A prompt that ends in "?" and does not START with an imperative
    # edit/run command — or is a question-form planning request — is a
    # question, never a silent mutation or plan write.
    if low.rstrip().endswith("?"):
        if _PLAN_RE.search(low):
            return True
        if not (_IMPERATIVE_EDIT_RE.match(low) or _IMPERATIVE_RUN_RE.match(low)):
            return True
    if _COULD_WE_RE.search(low) and not _could_we_with_imperative(low):
        return True
    return False


def _mentions_files(prompt: str) -> list[str]:
    try:
        from .loop import planner as planner_mod
        return planner_mod._mode_file_mentions(prompt)
    except Exception:
        return []


def _planner_verdict(prompt: str, root: Path | None) -> dict:
    try:
        from .loop import planner as planner_mod
        return planner_mod.evaluate_mode_suitability(prompt, root, "auto")
    except Exception:
        return {"recommended_mode": "auto", "mismatch": False, "reason": ""}


def _complex_scaffold(prompt: str) -> bool:
    try:
        from .loop import planner as planner_mod
        return bool(planner_mod.detect_complex_scaffold(prompt))
    except Exception:
        return False


def route_intent(
    prompt: str,
    root: Path | None,
    cfg,
    *,
    pinned_mode: str = "auto-route",
    previous_route: str = "",
) -> IntentRouteDecision:
    """Resolve one unified-chat prompt into an :class:`IntentRouteDecision`.

    Explicit pins are respected directly. In ``auto-route`` a deterministic,
    zero-LLM classifier combines question detection, edit-verb/file detection
    and :func:`pedacito.loop.planner.evaluate_mode_suitability`, then applies
    the band's routing strictness. Hypothetical/interrogative prompts always
    resolve to read-only ``ask``.
    """
    pinned = normalize_mode(pinned_mode)
    profile = _band_profile(cfg)
    band = str(getattr(profile, "band", "<=14b") or "<=14b")
    strictness = str(getattr(profile, "routing_strictness", "deterministic")
                     or "deterministic")

    if pinned != "auto-route":
        return _decision(
            pinned_mode=pinned,
            resolved_route=pinned,
            confidence=1.0,
            band=band,
            strictness=strictness,
            reason=f"explicit {pinned} mode",
            previous_route=previous_route,
        )

    text = " ".join(str(prompt or "").split())
    if not text:
        return _decision(
            pinned_mode=pinned,
            resolved_route="ask",
            confidence=1.0,
            band=band,
            strictness=strictness,
            reason="empty prompt",
            previous_route=previous_route,
        )
    low = text.lower()

    # 1. Read-only hypothetical/interrogative guard: never mutate or write
    # PLAN.md on a question.
    if _question_only(low):
        reason = "hypothetical/interrogative prompt resolves to read-only Q&A"
        if _COULD_WE_RE.search(low):
            reason = "could-we question without an imperative edit command"
        elif _HYPOTHETICAL_RE.search(low):
            reason = "hypothetical/interrogative prompt"
        return _decision(
            pinned_mode=pinned,
            resolved_route="ask",
            confidence=0.97,
            band=band,
            strictness=strictness,
            reason=reason,
            previous_route=previous_route,
        )

    # 2. Explicit planning asks (non-interrogative) win over edit/auto heuristics.
    if _PLAN_RE.search(low):
        return _decision(
            pinned_mode=pinned,
            resolved_route="plan",
            confidence=0.9,
            band=band,
            strictness=strictness,
            reason="explicit planning request",
            previous_route=previous_route,
        )

    # 3. Explicitly read-only wording ("do not change anything, just ...").
    if _NEGATED_RE.search(low):
        return _decision(
            pinned_mode=pinned,
            resolved_route="ask",
            confidence=0.9,
            band=band,
            strictness=strictness,
            reason="explicitly read-only request",
            previous_route=previous_route,
        )

    files = _mentions_files(text)
    has_edit = bool(_EDIT_CMD_RE.search(low))
    has_run = bool(_RUN_CMD_RE.search(low))
    has_mutation = has_edit or has_run or bool(files)
    if not has_mutation:
        return _decision(
            pinned_mode=pinned,
            resolved_route="ask",
            confidence=0.8,
            band=band,
            strictness=strictness,
            reason="no file/shell mutation intent detected",
            previous_route=previous_route,
        )

    # 4. Deterministic Task-vs-Auto suitability (zero LLM calls).
    verdict = _planner_verdict(text, root)
    single_pass = bool(verdict.get("mismatch"))
    strong_multi = _complex_scaffold(text) or bool(_MULTI_STEP_RE.search(low))
    architecture = strong_multi or (
        has_edit and len(set(_ARCHITECTURE_RE.findall(low))) >= 2)

    if strictness == "deterministic":
        if strong_multi:
            return _decision(
                pinned_mode=pinned,
                resolved_route="auto",
                confidence=0.85,
                band=band,
                strictness=strictness,
                reason="explicit multi-step/architecture request",
                previous_route=previous_route,
            )
        return _decision(
            pinned_mode=pinned,
            resolved_route="task",
            confidence=0.88 if has_edit else 0.72,
            band=band,
            strictness=strictness,
            reason=("clear single-pass edit" if has_edit
                    else "single-step execution request"),
            previous_route=previous_route,
        )

    if strictness == "hybrid":
        if architecture and not single_pass:
            return _decision(
                pinned_mode=pinned,
                resolved_route="auto",
                confidence=0.82,
                band=band,
                strictness=strictness,
                reason="multi-step/architecture prompt with clear edit intent",
                previous_route=previous_route,
            )
        return _decision(
            pinned_mode=pinned,
            resolved_route="task",
            confidence=0.8 if has_edit else 0.7,
            band=band,
            strictness=strictness,
            reason=("localized single-pass edit" if single_pass
                    else "single-step execution request"),
            previous_route=previous_route,
        )

    # 5. Autonomous bands (40b+ / hosted): full routing while preserving the
    # planner's single-pass and read-only guards.
    if single_pass and not architecture:
        return _decision(
            pinned_mode=pinned,
            resolved_route="task",
            confidence=0.82,
            band=band,
            strictness=strictness,
            reason="planner identifies a localized single-pass edit",
            previous_route=previous_route,
        )
    if architecture:
        return _decision(
            pinned_mode=pinned,
            resolved_route="auto",
            confidence=0.85,
            band=band,
            strictness=strictness,
            reason="autonomous multi-step/architecture routing",
            previous_route=previous_route,
        )
    return _decision(
        pinned_mode=pinned,
        resolved_route="task",
        confidence=0.7,
        band=band,
        strictness=strictness,
        reason="single-step mutation request",
        previous_route=previous_route,
    )


__all__ = [
    "IntentRouteDecision",
    "RESOLVED_ROUTES",
    "UNIFIED_MODES",
    "normalize_mode",
    "route_intent",
]
