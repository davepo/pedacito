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
    semantic router answered, and ``0.0`` whenever the semantic router did not
    authoritatively route (disabled, not installed, below threshold, or error).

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


def _fallback_telemetry(model, reason, *, latency_ms=0.0):
    return _telemetry(backend="heuristic", model=model, confidence=0.0,
                      latency_ms=latency_ms, reason=reason)


def _map_backend_fallback(reason: str) -> str:
    low = (reason or "").lower()
    if "not installed" in low:
        return "not_installed"
    return "error"


def _result_fields(result, names):
    """Read the dataclass-ish routing result's fields defensively."""
    return {name: getattr(result, name, "") for name in names}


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
        return None, _fallback_telemetry(
            model, "below_threshold", latency_ms=latency_ms)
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
        return None, _fallback_telemetry(
            model, "below_threshold", latency_ms=latency_ms)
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
]
