"""Three-tier hybrid intent & specialty routing wiring (WP-8302).

This module is the single seam that consults the optional CPU semantic router
(:mod:`pedacito.semantic_router`, WP-8301) and decides, per call, whether its
verdict is authoritative or whether the caller should fall back to its own
deterministic/heuristic classifier.

It is deliberately import-light: ``model2vec`` and ``numpy`` are never imported
here, and :mod:`pedacito.semantic_router` is imported lazily inside the two
consult helpers. ``import pedacito.hybrid_routing`` therefore leaves
``sys.modules`` untouched, matching the WP-8301 lazy-loading invariant.

Every helper returns ``(advice, telemetry)``:

* ``advice`` is ``None`` when the caller must fall back to its own classifier.
* ``telemetry`` is a dict carrying the backwards-compatible routing fields that
  WP-8303 will display in Trace Inspector, ``prompt_inspect.py`` and the TUI
  ``/status`` view.

Telemetry field semantics (kept uniform across every caller):

``router_backend``
    ``"deterministic"`` -- a hard Tier-1 rule made the call.
    ``"model2vec"`` (or another registered backend) -- the semantic router won.
    ``"heuristic"`` -- the caller's keyword/heuristic classifier won.

``router_confidence``
    ``1.0`` for deterministic rules, the semantic model's confidence when the
    semantic router answered, and ``0.0`` when the semantic router did not
    authoritatively route (disabled, not installed, or error). A
    ``below_threshold`` fallback carries the model's REAL top confidence
    (BUG-001), so the TUI ``/status`` view and Trace Inspector show the actual
    score next to ``fallback: below_threshold`` instead of a misleading 0.00.

``router_fallback_reason``
    ``""`` for deterministic/semantic wins, else ``"disabled"``,
    ``"not_installed"``, ``"below_threshold"`` or ``"error"``.

The semantic router is strictly ADVISORY. These helpers never override
``auto_route_allow_hosted``, permission modes, or :meth:`PolicyEngine.
evaluate_escalation`; those invariants are enforced by the callers.
"""

from __future__ import annotations

# Canonical chat-type routes the semantic router can emit. ``how`` is handled
# as a read-only side channel by callers (it is not a resolved route).
SEMANTIC_CHAT_ROUTES: tuple[str, ...] = ("ask", "task", "auto", "plan", "how")

DEFAULT_ROUTER_MODEL = "minishlab/potion-multilingual-128M"
DEFAULT_ROUTER_THRESHOLD = 0.65


def _semantic_router_module():
    """The semantic router module, imported lazily so ``model2vec``/``numpy``
    never enter ``sys.modules`` on a cold import."""
    from . import semantic_router

    return semantic_router


def resolve_semantic_config(cfg, *, enabled=None, model=None, threshold=None):
    """Resolve the effective semantic-router settings from kwargs, then config.

    Returns ``(enabled, model, threshold)``. Explicit keyword arguments win over
    the config object, which wins over the defaults. Every read is ``getattr``
    based with a safe default, so a config object with no semantic-router fields
    (WP-8302, before WP-8303 adds them) still works.
    """
    if enabled is None:
        enabled = bool(getattr(cfg, "semantic_router_enabled", False))
    else:
        enabled = bool(enabled)
    if model is None:
        model = str(getattr(cfg, "semantic_router_model", "") or DEFAULT_ROUTER_MODEL)
    else:
        model = str(model or DEFAULT_ROUTER_MODEL)
    if threshold is None:
        try:
            threshold = float(
                getattr(cfg, "semantic_router_threshold", DEFAULT_ROUTER_THRESHOLD)
                or DEFAULT_ROUTER_THRESHOLD)
        except (TypeError, ValueError):
            threshold = DEFAULT_ROUTER_THRESHOLD
    else:
        try:
            threshold = float(threshold)
        except (TypeError, ValueError):
            threshold = DEFAULT_ROUTER_THRESHOLD
    return enabled, model, threshold


def _telemetry(*, backend, model, confidence, latency_ms, reason):
    return {
        "router_backend": backend,
        "router_model": model,
        "router_confidence": confidence,
        "router_latency_ms": latency_ms,
        "router_fallback_reason": reason,
    }


def _fallback_telemetry(model, reason, *, latency_ms=0.0, confidence=0.0):
    """Heuristic-fallback telemetry. ``confidence`` defaults to 0.0 (disabled,
    not installed, error); a ``below_threshold`` fallback passes the model's
    real top confidence so telemetry shows the actual score (BUG-001)."""
    return _telemetry(backend="heuristic", model=model, confidence=confidence,
                      latency_ms=latency_ms, reason=reason)


def _map_backend_fallback(reason: str) -> str:
    low = (reason or "").lower()
    if "not installed" in low:
        return "not_installed"
    return "error"


def routing_snapshot(telemetry=None, *, route: str = "") -> dict:
    """A bounded, plain routing record for the status line, prompt reports and
    the execution trace. ``telemetry`` may carry the ``router_*`` keys (as an
    :class:`IntentRouteDecision` ``to_dict()`` or a ``semantic_*`` result does)
    and an optional ``specialty``. Never raises; missing fields read as empty."""
    t = telemetry if isinstance(telemetry, dict) else {}
    try:
        confidence = round(float(t.get("router_confidence") or 0.0), 4)
    except (TypeError, ValueError):
        confidence = 0.0
    try:
        latency_ms = round(float(t.get("router_latency_ms") or 0.0), 3)
    except (TypeError, ValueError):
        latency_ms = 0.0
    snap = {
        "route": str(route or t.get("resolved_route") or "")[:40],
        "specialty": str(t.get("specialty") or "")[:40],
        "backend": str(t.get("router_backend") or "")[:40],
        "model": str(t.get("router_model") or "")[:160],
        "confidence": confidence,
        "latency_ms": latency_ms,
        "fallback_reason": str(t.get("router_fallback_reason") or "")[:80],
    }
    tp = t.get("thinking_policy")
    if isinstance(tp, dict) and tp:
        snap["thinking_policy"] = {
            "requested_level": str(tp.get("requested_level") or "")[:24],
            "effective_level": str(tp.get("effective_level") or "")[:24],
            "clamped": bool(tp.get("clamped")),
            "reason": str(tp.get("reason") or "")[:200],
            "directive": str(tp.get("directive") or "")[:200],
            "allow_override": bool(tp.get("allow_override", True)),
        }
    return snap


def last_routing(cfg) -> dict:
    """The most recent routing record on ``cfg`` ({} when none has run yet).

    ``cfg._last_router_telemetry`` is the unified-chat route with its router
    telemetry; ``cfg._semantic_specialty_telemetry`` adds the specialty tag the
    specialty router recommended for the current task.
    """
    snap = dict(getattr(cfg, "_last_router_telemetry", None) or {})
    spec = getattr(cfg, "_semantic_specialty_telemetry", None)
    if isinstance(spec, dict) and spec.get("specialty"):
        if not snap:
            snap = routing_snapshot(spec)
        snap["specialty"] = str(spec.get("specialty"))[:40]
    tp = getattr(cfg, "_last_thinking_telemetry", None)
    if isinstance(tp, dict) and tp and "thinking_policy" not in snap:
        snap["thinking_policy"] = dict(tp)
    return snap


def semantic_chat_route(prompt, cfg, *, enabled=None, model=None, threshold=None):
    """Consult the semantic router for one chat-type route.

    Returns ``(route, telemetry)``. ``route`` is one of
    :data:`SEMANTIC_CHAT_ROUTES` when the semantic router answered confidently,
    else ``None`` (fall back to the caller's deterministic/heuristic classifier).
    Never raises: a missing package, an unknown backend, a load failure, a bad
    route, or a low-confidence answer all degrade into a structured fallback.
    """
    enabled, model, threshold = resolve_semantic_config(
        cfg, enabled=enabled, model=model, threshold=threshold)
    if not enabled:
        return None, _fallback_telemetry(model, "disabled")
    sem = _semantic_router_module()
    try:
        router = sem.get_semantic_router(model_name=model)
        result = router.route_chat(prompt)
    except Exception:
        return None, _fallback_telemetry(model, "error")
    backend = str(getattr(result, "backend", "") or "model2vec")
    confidence = float(getattr(result, "confidence", 0.0) or 0.0)
    latency_ms = float(getattr(result, "latency_ms", 0.0) or 0.0)
    route = str(getattr(result, "route", "") or "")
    reason = str(getattr(result, "fallback_reason", "") or "")
    if reason:
        # The backend itself declined (missing deps, load failure, ...).
        return None, _fallback_telemetry(
            model, _map_backend_fallback(reason), latency_ms=latency_ms)
    if route not in SEMANTIC_CHAT_ROUTES:
        return None, _fallback_telemetry(model, "error", latency_ms=latency_ms)
    if confidence < threshold:
        # BUG-001: keep the REAL top confidence alongside the fallback reason
        # so /status and Trace Inspector never display a misleading 0.00.
        return None, _fallback_telemetry(
            model, "below_threshold", latency_ms=latency_ms,
            confidence=confidence)
    return route, _telemetry(backend=backend, model=model, confidence=confidence,
                             latency_ms=latency_ms, reason="")


def semantic_specialty_route(prompt, cfg, *, enabled=None, model=None,
                             threshold=None):
    """Consult the semantic router for a specialty + complexity recommendation.

    Returns ``((specialty, complexity), telemetry)`` on a confident answer, or
    ``(None, telemetry)`` on fallback. ``specialty`` is a canonical tag (or
    ``""``), ``complexity`` is ``"simple"`` / ``"multi_file"`` / ``""``. The
    telemetry dict additionally carries ``specialty`` and ``complexity`` on a
    confident answer so callers can attach them to a routing decision.
    """
    enabled, model, threshold = resolve_semantic_config(
        cfg, enabled=enabled, model=model, threshold=threshold)
    if not enabled:
        return None, _fallback_telemetry(model, "disabled")
    sem = _semantic_router_module()
    try:
        router = sem.get_semantic_router(model_name=model)
        result = router.route_specialty(prompt)
    except Exception:
        return None, _fallback_telemetry(model, "error")
    backend = str(getattr(result, "backend", "") or "model2vec")
    confidence = float(getattr(result, "confidence", 0.0) or 0.0)
    latency_ms = float(getattr(result, "latency_ms", 0.0) or 0.0)
    specialty = str(getattr(result, "specialty", "") or "")
    complexity = str(getattr(result, "complexity", "") or "")
    reason = str(getattr(result, "fallback_reason", "") or "")
    if reason:
        return None, _fallback_telemetry(
            model, _map_backend_fallback(reason), latency_ms=latency_ms)
    if not specialty:
        return None, _fallback_telemetry(model, "error", latency_ms=latency_ms)
    if confidence < threshold:
        # BUG-001: keep the REAL top confidence alongside the fallback reason
        # so /status and Trace Inspector never display a misleading 0.00.
        return None, _fallback_telemetry(
            model, "below_threshold", latency_ms=latency_ms,
            confidence=confidence)
    telemetry = _telemetry(backend=backend, model=model, confidence=confidence,
                           latency_ms=latency_ms, reason="")
    telemetry["specialty"] = specialty
    telemetry["complexity"] = complexity
    return (specialty, complexity), telemetry


__all__ = [
    "DEFAULT_ROUTER_MODEL",
    "DEFAULT_ROUTER_THRESHOLD",
    "SEMANTIC_CHAT_ROUTES",
    "resolve_semantic_config",
    "semantic_chat_route",
    "semantic_specialty_route",
    "routing_snapshot",
    "last_routing",
]
