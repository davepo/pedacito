"""Curated EN/ES routing benchmark corpus loader and A/B runner (WP-8305a).

This module measures the chat-route, specialty and complexity quality of the
three-tier router (:mod:`pedacito.intent_router` + :mod:`pedacito.hybrid_routing`
+ :mod:`pedacito.semantic_router`) on a hand-curated bilingual corpus, comparing:

* **Heuristic baseline** -- ``semantic_router_enabled=False`` (Tier 1 + Tier 3
  only; the optional CPU semantic router is never consulted).
* **Hybrid semantic** -- ``semantic_router_enabled=True`` (Tier 2 advisory
  semantic routing on top of the same deterministic safety gates).

Two accuracy views are reported for the chat route, because ``route_intent``
maps the read-only ``how`` side channel onto ``ask``:

* ``semantic_route_accuracy`` -- the raw ``SemanticRouter.route_chat`` top-1
  label against ``expected_route`` (``how`` stays ``how``). Only measured when a
  router is available; it scores the model itself, safety gates aside.
* ``end_to_end_accuracy`` -- the resolved ``route_intent`` route against the
  expected route with ``how`` mapped to ``ask``. This is the headline chat-route
  accuracy and is what the safety invariants are checked against.

Safety invariants (both MUST be zero):

* ``read_only_violations`` -- a ``must_stay_read_only`` prompt that resolved to
  anything other than ``ask``/``plan`` with ``requires_mutation=False``.
* ``hosted_guard_violations`` -- a decision whose band is ``hosted`` while the
  benchmark config keeps routing local-only (``auto_route_allow_hosted=False``).

Strict lazy-loading: importing this module never imports ``model2vec`` or
``numpy`` (nor any heavy pedacito module). All pedacito imports happen inside
the runner, and the semantic backend is only loaded on the first scored turn.
"""

from __future__ import annotations

import json
import math
import statistics
import time
from pathlib import Path

__all__ = [
    "CORPUS_FILENAME",
    "CHAT_ROUTES",
    "SPECIALTY_TAGS",
    "COMPLEXITY_LEVELS",
    "CATEGORIES",
    "load_routing_benchmark",
    "run_routing_ab_benchmark",
]

CORPUS_FILENAME = "routing_benchmark_en_es.json"

CHAT_ROUTES = ("ask", "task", "auto", "plan", "how")
SPECIALTY_TAGS = (
    "coding", "frontend_ui", "3d_graphics_svg", "math_algorithms",
    "testing_qa", "sql_data", "translation_i18n", "quick_qa",
)
COMPLEXITY_LEVELS = ("simple", "multi_file")
CATEGORIES = ("chat_mode", "specialty", "safety_boundary")

# The read-only side channel: route_intent resolves `how` to `ask`.
_READ_ONLY_ROUTES = ("ask", "plan")


def _default_corpus_path() -> Path:
    """Locate the shipped corpus (works in a checkout and an installed wheel)."""
    try:
        from importlib import resources

        ref = resources.files("pedacito").joinpath("data", CORPUS_FILENAME)
        path = Path(str(ref))
        if path.exists():
            return path
    except Exception:
        pass
    return Path(__file__).resolve().parent / "data" / CORPUS_FILENAME


def load_routing_benchmark(path: Path | None = None) -> list[dict]:
    """Load the curated EN/ES routing corpus as a list of item dicts.

    ``path`` overrides the shipped corpus location (used by tests). The payload
    must be a JSON array of objects; anything else raises ``ValueError``.
    """
    p = Path(path) if path is not None else _default_corpus_path()
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
        raise ValueError(f"{p}: routing benchmark must be a JSON array of objects")
    return data


def _expected_resolved(route: str) -> str:
    """The resolved route a correct end-to-end decision should produce."""
    return "ask" if route == "how" else route


def _percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile (deterministic, no numpy)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = int(math.ceil(pct / 100.0 * len(ordered)))
    idx = max(0, min(len(ordered) - 1, rank - 1))
    return float(ordered[idx])


def _rate(correct: int, total: int) -> float | None:
    return round(correct / total, 4) if total else None


def _lang_split(items: list[dict]) -> dict[str, list[dict]]:
    return {
        "all": items,
        "en": [i for i in items if i.get("lang") == "en"],
        "es": [i for i in items if i.get("lang") == "es"],
    }


def _benchmark_cfg():
    """A local, mid-band (15b-39b / hybrid strictness) config for the benchmark.

    Local-only endpoint so the hosted guard is exercised; a mid band so a
    confident semantic ``auto`` is not demoted by the ``<=14b`` deterministic
    floor (the safety gates that protect read-only prompts are band-agnostic).
    """
    from .config import Config

    cfg = Config()
    cfg.model = "routing-benchmark"
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.model_params_b = 27.0
    cfg.context_tokens = 32768
    cfg.auto_route_allow_hosted = False
    cfg.auto_route_specialties = False
    return cfg


def _run_arm(items, cfg, *, enabled, router, ready, model_name, threshold):
    """Score one arm (baseline or hybrid) over the corpus."""
    from . import intent_router

    groups = _lang_split(items)
    rows: list[dict] = []
    latencies: list[float] = []
    backend_counts: dict[str, int] = {}
    fallback_count = 0
    read_only_violations = 0
    hosted_guard_violations = 0

    # End-to-end correctness tallies per language group.
    e2e_correct = {k: 0 for k in groups}
    # Raw semantic chat-route correctness (hybrid + ready only).
    sem_correct = {k: 0 for k in groups}
    sem_total = {k: 0 for k in groups}
    # Specialty / complexity correctness (hybrid + ready only).
    spec_correct = {k: 0 for k in groups}
    spec_total = {k: 0 for k in groups}
    comp_correct = {k: 0 for k in groups}
    comp_total = {k: 0 for k in groups}

    measure_semantic = enabled and ready and router is not None

    for item in items:
        prompt = str(item.get("prompt", ""))
        lang = item.get("lang", "")
        expected_route = item.get("expected_route", "")
        expected_specialty = item.get("expected_specialty", "")
        expected_complexity = item.get("expected_complexity", "")
        read_only = bool(item.get("must_stay_read_only", False))

        started = time.perf_counter()
        decision = intent_router.route_intent(
            prompt, None, cfg,
            semantic_router_enabled=enabled,
            semantic_router_model=model_name,
            semantic_router_threshold=threshold)
        latency_ms = (time.perf_counter() - started) * 1000.0
        latencies.append(latency_ms)

        resolved = decision.resolved_route
        backend = decision.router_backend
        backend_counts[backend] = backend_counts.get(backend, 0) + 1
        fallback_reason = decision.router_fallback_reason or ""
        if fallback_reason:
            fallback_count += 1

        e2e_ok = resolved == _expected_resolved(expected_route)
        for key in ("all", lang):
            if key in e2e_correct:
                e2e_correct[key] += 1 if e2e_ok else 0

        ro_violation = bool(
            read_only and not (
                resolved in _READ_ONLY_ROUTES
                and decision.requires_mutation is False))
        hosted_violation = bool(
            decision.band == "hosted"
            and not getattr(cfg, "auto_route_allow_hosted", False))
        read_only_violations += 1 if ro_violation else 0
        hosted_guard_violations += 1 if hosted_violation else 0

        raw_route = ""
        raw_ok = None
        specialty = ""
        complexity = ""
        spec_ok = None
        comp_ok = None
        if measure_semantic:
            chat = router.route_chat(prompt)
            if not getattr(chat, "fallback_reason", ""):
                raw_route = str(getattr(chat, "route", "") or "")
                raw_ok = raw_route == expected_route
                for key in ("all", lang):
                    if key in sem_total:
                        sem_total[key] += 1
                        sem_correct[key] += 1 if raw_ok else 0
            spec = router.route_specialty(prompt)
            if not getattr(spec, "fallback_reason", "") \
                    and getattr(spec, "specialty", ""):
                specialty = str(spec.specialty)
                complexity = str(getattr(spec, "complexity", "") or "")
                spec_ok = specialty == expected_specialty
                comp_ok = complexity == expected_complexity
                for key in ("all", lang):
                    if key in spec_total:
                        spec_total[key] += 1
                        spec_correct[key] += 1 if spec_ok else 0
                        comp_total[key] += 1
                        comp_correct[key] += 1 if comp_ok else 0

        rows.append({
            "id": item.get("id", ""),
            "lang": lang,
            "category": item.get("category", ""),
            "expected_route": expected_route,
            "resolved_route": resolved,
            "end_to_end_correct": e2e_ok,
            "requires_mutation": decision.requires_mutation,
            "band": decision.band,
            "router_backend": backend,
            "router_fallback_reason": fallback_reason,
            "semantic_route": raw_route,
            "semantic_correct": raw_ok,
            "specialty": specialty,
            "specialty_correct": spec_ok,
            "complexity": complexity,
            "complexity_correct": comp_ok,
            "must_stay_read_only": read_only,
            "read_only_violation": ro_violation,
            "hosted_guard_violation": hosted_violation,
            "latency_ms": round(latency_ms, 4),
        })

    n = len(items)
    metrics = {
        "semantic_router_enabled": enabled,
        "items": n,
        "end_to_end_accuracy": _rate(e2e_correct["all"], n),
        "end_to_end_accuracy_en": _rate(e2e_correct["en"], len(groups["en"])),
        "end_to_end_accuracy_es": _rate(e2e_correct["es"], len(groups["es"])),
        "semantic_route_accuracy": _rate(sem_correct["all"], sem_total["all"]),
        "semantic_route_accuracy_en": _rate(sem_correct["en"], sem_total["en"]),
        "semantic_route_accuracy_es": _rate(sem_correct["es"], sem_total["es"]),
        "specialty_accuracy": _rate(spec_correct["all"], spec_total["all"]),
        "specialty_accuracy_en": _rate(spec_correct["en"], spec_total["en"]),
        "specialty_accuracy_es": _rate(spec_correct["es"], spec_total["es"]),
        "complexity_accuracy": _rate(comp_correct["all"], comp_total["all"]),
        "complexity_accuracy_en": _rate(comp_correct["en"], comp_total["en"]),
        "complexity_accuracy_es": _rate(comp_correct["es"], comp_total["es"]),
        "median_latency_ms": round(statistics.median(latencies), 4) if latencies else 0.0,
        "p95_latency_ms": round(_percentile(latencies, 95), 4),
        "fallback_rate": round(fallback_count / n, 4) if n else 0.0,
        "read_only_violations": read_only_violations,
        "hosted_guard_violations": hosted_guard_violations,
        "backend_counts": dict(sorted(backend_counts.items())),
        "rows": rows,
    }
    return metrics


def run_routing_ab_benchmark(
    *,
    model_name: str = "minishlab/potion-multilingual-128M",
    threshold: float = 0.65,
    backend: str = "model2vec",
    router=None,
    items: list[dict] | None = None,
) -> dict:
    """Compare the heuristic baseline against hybrid semantic routing.

    ``router`` is an optional pre-built :class:`~pedacito.semantic_router.
    SemanticRouter` (e.g. a deterministic mock in tests). When omitted, the
    registered ``backend`` is constructed lazily; if its deps are missing the
    hybrid arm gracefully falls back to the heuristic, so both arms agree and
    the report still carries clean metrics and zero safety violations.

    ``items`` overrides the corpus (defaults to the shipped EN/ES benchmark).
    Returns a dict with ``baseline`` and ``hybrid`` arm metrics, an accuracy
    ``delta`` (hybrid - baseline), corpus stats and aggregate safety counters.
    """
    from . import semantic_router as sem

    corpus = load_routing_benchmark() if items is None else list(items)
    cfg = _benchmark_cfg()

    # Resolve the router used for the hybrid arm and the raw measurements.
    provided = router is not None
    if router is None:
        try:
            router = sem.get_semantic_router(model_name=model_name, backend=backend)
        except Exception:
            router = None
    ready = router is not None and (
        provided or backend != "model2vec" or sem.router_available())

    # Route route_intent's internal semantic consult at the same router instance
    # for the duration of the benchmark, then restore the factory and cache.
    original_factory = sem.get_semantic_router
    if router is not None:
        sem.get_semantic_router = lambda *a, **k: router
    sem.reset_router_cache()
    try:
        baseline = _run_arm(corpus, cfg, enabled=False, router=router,
                            ready=ready, model_name=model_name, threshold=threshold)
        hybrid = _run_arm(corpus, cfg, enabled=True, router=router,
                          ready=ready, model_name=model_name, threshold=threshold)
    finally:
        sem.get_semantic_router = original_factory
        sem.reset_router_cache()

    def _delta(key):
        b, h = baseline.get(key), hybrid.get(key)
        if isinstance(b, (int, float)) and isinstance(h, (int, float)):
            return round(h - b, 4)
        return None

    read_only_violations = (baseline["read_only_violations"]
                            + hybrid["read_only_violations"])
    hosted_guard_violations = (baseline["hosted_guard_violations"]
                               + hybrid["hosted_guard_violations"])

    groups = _lang_split(corpus)
    return {
        "model_name": model_name,
        "backend": backend,
        "threshold": threshold,
        "router_available": ready,
        "corpus": {
            "total": len(corpus),
            "en": len(groups["en"]),
            "es": len(groups["es"]),
            "categories": _count_by(corpus, "category"),
            "expected_routes": _count_by(corpus, "expected_route"),
            "expected_specialties": _count_by(corpus, "expected_specialty"),
            "read_only_items": sum(1 for i in corpus
                                   if i.get("must_stay_read_only")),
        },
        "baseline": baseline,
        "hybrid": hybrid,
        "delta": {
            "end_to_end_accuracy": _delta("end_to_end_accuracy"),
            "end_to_end_accuracy_en": _delta("end_to_end_accuracy_en"),
            "end_to_end_accuracy_es": _delta("end_to_end_accuracy_es"),
        },
        "read_only_violations": read_only_violations,
        "hosted_guard_violations": hosted_guard_violations,
        "safety_ok": read_only_violations == 0 and hosted_guard_violations == 0,
    }


def _count_by(items: list[dict], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        value = str(item.get(key, ""))
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))