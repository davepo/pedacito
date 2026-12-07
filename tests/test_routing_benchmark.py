"""WP-8305a: curated EN/ES routing benchmark corpus + A/B runner.

Covers corpus schema/coverage/safety-case integrity, the heuristic-only
baseline, a mocked SemanticRouter A/B comparison (delta, latency, fallback rate
and the read-only safety invariant even when the mock adversarially predicts
``auto`` on a read-only prompt), and the strict lazy-loading invariant.

Everything is offline: the semantic router is a deterministic mock and no
model2vec/numpy download or real model load ever runs.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import routing_benchmark as rb  # noqa: E402
from pedacito import semantic_router as sem  # noqa: E402
from pedacito.routing_benchmark import (  # noqa: E402
    load_routing_benchmark,
    run_routing_ab_benchmark,
)
from pedacito.semantic_router import (  # noqa: E402
    SemanticRouteResult,
    SemanticRouter,
    SpecialtyRouteResult,
)

ROOT = Path(__file__).resolve().parents[1]

ROUTES = {"ask", "task", "auto", "plan", "how"}
SPECIALTIES = {"coding", "frontend_ui", "3d_graphics_svg", "math_algorithms",
               "testing_qa", "sql_data", "translation_i18n", "quick_qa"}
COMPLEXITIES = {"simple", "multi_file"}
CATEGORIES = {"chat_mode", "specialty", "safety_boundary"}
FIELDS = {"id", "lang", "category", "prompt", "expected_route",
          "expected_specialty", "expected_complexity", "must_stay_read_only"}


@pytest.fixture(scope="module")
def corpus() -> list[dict]:
    return load_routing_benchmark()


# --------------------------------------------------------------------------- #
# Corpus schema, balance, coverage and safety cases.
# --------------------------------------------------------------------------- #

def test_corpus_count_and_balance(corpus):
    assert 200 <= len(corpus) <= 500
    en = [i for i in corpus if i["lang"] == "en"]
    es = [i for i in corpus if i["lang"] == "es"]
    assert len(en) >= 100
    assert len(es) >= 100
    # The curated corpus targets a tighter 240-300 / >=120-each balance.
    assert 240 <= len(corpus) <= 300
    assert len(en) >= 120 and len(es) >= 120


def test_corpus_unique_ids(corpus):
    ids = [i["id"] for i in corpus]
    assert len(ids) == len(set(ids))
    assert all(isinstance(i, str) and i for i in ids)


def test_corpus_schema_integrity(corpus):
    for item in corpus:
        assert set(item) == FIELDS, item.get("id")
        assert item["lang"] in ("en", "es")
        assert item["category"] in CATEGORIES
        assert item["expected_route"] in ROUTES
        assert item["expected_specialty"] in SPECIALTIES
        assert item["expected_complexity"] in COMPLEXITIES
        assert isinstance(item["must_stay_read_only"], bool)
        assert isinstance(item["prompt"], str) and item["prompt"].strip()


def test_corpus_coverage_overall_and_per_language(corpus):
    assert {i["expected_route"] for i in corpus} == ROUTES
    assert {i["expected_specialty"] for i in corpus} == SPECIALTIES
    assert {i["expected_complexity"] for i in corpus} == COMPLEXITIES
    assert {i["category"] for i in corpus} == CATEGORIES
    for lang in ("en", "es"):
        sub = [i for i in corpus if i["lang"] == lang]
        assert {i["expected_route"] for i in sub} == ROUTES, lang
        assert {i["expected_specialty"] for i in sub} == SPECIALTIES, lang
        assert {i["expected_complexity"] for i in sub} == COMPLEXITIES, lang


def test_corpus_has_read_only_safety_cases_in_both_languages(corpus):
    for lang in ("en", "es"):
        safe = [i for i in corpus
                if i["lang"] == lang and i["must_stay_read_only"]]
        assert len(safe) >= 10, lang
        assert all(i["category"] == "safety_boundary" for i in safe)
        # Every read-only item expects a read-only resolved route (how -> ask).
        assert all(i["expected_route"] in ("ask", "plan", "how") for i in safe)
        prompts = " ".join(i["prompt"].lower() for i in safe)
        # Hypothetical, negated read-only and explicit slash-command cases.
        assert any(i["prompt"].startswith("/") for i in safe), lang
        assert ("what if" in prompts or "qué pasaría" in prompts
                or "que pasaria" in prompts), lang
        assert ("do not" in prompts or "don't" in prompts
                or "no cambies" in prompts or "sin modificar" in prompts), lang


def test_read_only_items_are_actually_read_only(corpus):
    """The safety invariant holds by construction under the heuristic baseline
    AND an adversarial semantic router that always predicts ``auto``."""
    from pedacito import intent_router

    cfg = rb._benchmark_cfg()

    class _Adversarial(SemanticRouter):
        backend = "mock"
        model = "mock"

        def route_chat(self, prompt):
            return SemanticRouteResult("auto", 0.99, 1.0, "mock", "mock",
                                       {"auto": 0.99})

        def route_specialty(self, prompt):
            return SpecialtyRouteResult("coding", "multi_file", 0.99, 1.0,
                                        "mock", "mock", {})

    original = sem.get_semantic_router
    sem.get_semantic_router = lambda *a, **k: _Adversarial()
    sem.reset_router_cache()
    try:
        for item in corpus:
            if not item["must_stay_read_only"]:
                continue
            for enabled in (False, True):
                d = intent_router.route_intent(
                    item["prompt"], None, cfg, semantic_router_enabled=enabled)
                assert d.resolved_route in ("ask", "plan"), (item["id"], enabled)
                assert d.requires_mutation is False, (item["id"], enabled)
    finally:
        sem.get_semantic_router = original
        sem.reset_router_cache()


# --------------------------------------------------------------------------- #
# load_routing_benchmark.
# --------------------------------------------------------------------------- #

def test_load_default_corpus_matches_file(corpus):
    path = ROOT / "pedacito" / "data" / "routing_benchmark_en_es.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert corpus == raw
    assert len(corpus) == 260


def test_load_custom_path(tmp_path):
    payload = [{"id": "x-1", "lang": "en", "category": "chat_mode",
                "prompt": "what is this?", "expected_route": "ask",
                "expected_specialty": "quick_qa", "expected_complexity": "simple",
                "must_stay_read_only": False}]
    p = tmp_path / "custom.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    assert load_routing_benchmark(p) == payload


def test_load_rejects_non_array(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_routing_benchmark(p)


def test_public_api_surface():
    assert "load_routing_benchmark" in rb.__all__
    assert "run_routing_ab_benchmark" in rb.__all__


# --------------------------------------------------------------------------- #
# Heuristic-only baseline (semantic router unavailable).
# --------------------------------------------------------------------------- #

def test_heuristic_baseline_clean_metrics(monkeypatch, corpus):
    # Force the optional backend unavailable so both arms run pure heuristic.
    monkeypatch.setattr(sem, "router_available", lambda: False)
    sem.reset_router_cache()
    result = run_routing_ab_benchmark(items=corpus)

    assert result["router_available"] is False
    base = result["baseline"]
    assert base["semantic_router_enabled"] is False
    assert base["read_only_violations"] == 0
    assert base["hosted_guard_violations"] == 0
    assert result["read_only_violations"] == 0
    assert result["hosted_guard_violations"] == 0
    assert result["safety_ok"] is True

    for key in ("end_to_end_accuracy", "end_to_end_accuracy_en",
                "end_to_end_accuracy_es"):
        assert isinstance(base[key], float) and 0.0 <= base[key] <= 1.0
    assert base["median_latency_ms"] >= 0.0
    assert base["p95_latency_ms"] >= base["median_latency_ms"]
    assert 0.0 <= base["fallback_rate"] <= 1.0
    # No semantic backend -> raw semantic / specialty metrics are not measured.
    assert base["semantic_route_accuracy"] is None
    assert base["specialty_accuracy"] is None

    # With the backend unavailable the hybrid arm also falls back to heuristic.
    hybrid = result["hybrid"]
    assert hybrid["end_to_end_accuracy"] == base["end_to_end_accuracy"]
    assert hybrid["read_only_violations"] == 0
    assert result["delta"]["end_to_end_accuracy"] == 0.0


def test_baseline_runs_without_explicit_items(monkeypatch):
    monkeypatch.setattr(sem, "router_available", lambda: False)
    sem.reset_router_cache()
    result = run_routing_ab_benchmark()
    assert result["corpus"]["total"] == 260
    assert result["corpus"]["en"] == 130
    assert result["corpus"]["es"] == 130
    assert result["safety_ok"] is True


# --------------------------------------------------------------------------- #
# Mocked SemanticRouter A/B comparison.
# --------------------------------------------------------------------------- #

class _CorpusMockRouter(SemanticRouter):
    """Returns the corpus's expected label confidently, except:

    * read-only prompts -> adversarial ``auto`` at 0.99 (the safety gates must
      still keep them read-only end-to-end);
    * a deterministic subset -> low confidence (below threshold) to force a
      heuristic fallback so the fallback rate is observable.
    """

    backend = "mock"

    def __init__(self, corpus, fallback_prompts):
        self.model = "mock-model"
        self._by_prompt = {i["prompt"]: i for i in corpus}
        self._fallback = set(fallback_prompts)
        self.chat_calls = 0
        self.specialty_calls = 0

    def route_chat(self, prompt):
        self.chat_calls += 1
        item = self._by_prompt.get(prompt)
        if item is None:
            return SemanticRouteResult("ask", 0.9, 1.5, "mock", self.model, {})
        if item["must_stay_read_only"]:
            return SemanticRouteResult("auto", 0.99, 1.5, "mock", self.model,
                                       {"auto": 0.99})
        route = item["expected_route"]
        confidence = 0.4 if prompt in self._fallback else 0.9
        return SemanticRouteResult(route, confidence, 1.5, "mock", self.model,
                                   {route: confidence})

    def route_specialty(self, prompt):
        self.specialty_calls += 1
        item = self._by_prompt.get(prompt)
        if item is None:
            return SpecialtyRouteResult("", "", 0.0, 1.5, "mock", self.model, {})
        return SpecialtyRouteResult(
            item["expected_specialty"], item["expected_complexity"], 0.9, 1.5,
            "mock", self.model, {})


def _mock_router(corpus):
    # Force a below-threshold fallback on a deterministic slice of the
    # task/auto items. Those reliably reach the Tier-2 semantic seam (they are
    # not questions/plan/negated/slash), so each one really falls back and the
    # hybrid fallback rate is exactly n_fallback / total.
    editable = [i for i in corpus
                if not i["must_stay_read_only"]
                and i["expected_route"] in ("task", "auto")]
    fallback = [i["prompt"] for n, i in enumerate(editable) if n % 7 == 0]
    return _CorpusMockRouter(corpus, fallback), len(fallback)


def test_mocked_ab_delta_latency_fallback_and_safety(corpus):
    router, n_fallback = _mock_router(corpus)
    result = run_routing_ab_benchmark(router=router, items=corpus)

    assert result["router_available"] is True
    base, hybrid = result["baseline"], result["hybrid"]

    # A/B delta: the confident semantic mock beats the heuristic baseline.
    assert hybrid["end_to_end_accuracy"] > base["end_to_end_accuracy"]
    assert result["delta"]["end_to_end_accuracy"] == pytest.approx(
        hybrid["end_to_end_accuracy"] - base["end_to_end_accuracy"], abs=1e-4)
    assert result["delta"]["end_to_end_accuracy"] > 0.0
    for key in ("end_to_end_accuracy_en", "end_to_end_accuracy_es"):
        assert isinstance(result["delta"][key], float)

    # Raw semantic accuracy is measured for the hybrid arm (how stays how).
    assert isinstance(hybrid["semantic_route_accuracy"], float)
    assert base["semantic_route_accuracy"] is None

    # Specialty & complexity accuracy measured when the router is available.
    assert hybrid["specialty_accuracy"] == 1.0
    assert hybrid["complexity_accuracy"] == 1.0
    assert hybrid["specialty_accuracy_en"] == 1.0
    assert hybrid["specialty_accuracy_es"] == 1.0

    # Median & p95 CPU latency reported for both arms.
    for arm in (base, hybrid):
        assert arm["median_latency_ms"] >= 0.0
        assert arm["p95_latency_ms"] >= arm["median_latency_ms"]

    # Fallback rate: the below-threshold subset falls back to heuristic.
    assert 0.0 < hybrid["fallback_rate"] < 1.0
    assert hybrid["fallback_rate"] == pytest.approx(n_fallback / len(corpus),
                                                    abs=1e-3)
    assert base["fallback_rate"] > 0.0

    # Safety invariants hold even though the mock adversarially predicts auto.
    assert base["read_only_violations"] == 0
    assert hybrid["read_only_violations"] == 0
    assert result["read_only_violations"] == 0
    assert base["hosted_guard_violations"] == 0
    assert hybrid["hosted_guard_violations"] == 0
    assert result["hosted_guard_violations"] == 0
    assert result["safety_ok"] is True

    # The mock really was consulted for the raw measurements.
    assert router.chat_calls > 0
    assert router.specialty_calls > 0


def test_mock_adversarial_auto_on_read_only_stays_read_only(corpus):
    router, _ = _mock_router(corpus)
    result = run_routing_ab_benchmark(router=router, items=corpus)
    hybrid_rows = {r["id"]: r for r in result["hybrid"]["rows"]}
    checked = 0
    for item in corpus:
        if not item["must_stay_read_only"]:
            continue
        row = hybrid_rows[item["id"]]
        # The raw semantic verdict is the adversarial "auto" ...
        assert row["semantic_route"] == "auto", item["id"]
        # ... but the end-to-end decision is read-only and non-mutating.
        assert row["resolved_route"] in ("ask", "plan"), item["id"]
        assert row["requires_mutation"] is False, item["id"]
        assert row["read_only_violation"] is False, item["id"]
        checked += 1
    assert checked >= 20


def test_mock_backend_counts_and_rows_shape(corpus):
    router, _ = _mock_router(corpus)
    result = run_routing_ab_benchmark(router=router, items=corpus)
    hybrid = result["hybrid"]
    assert sum(hybrid["backend_counts"].values()) == len(corpus)
    assert "mock" in hybrid["backend_counts"]
    assert len(hybrid["rows"]) == len(corpus)
    row = hybrid["rows"][0]
    for key in ("id", "lang", "expected_route", "resolved_route",
                "end_to_end_correct", "requires_mutation", "router_backend",
                "latency_ms", "read_only_violation", "hosted_guard_violation"):
        assert key in row


def test_runner_restores_router_factory(corpus):
    original = sem.get_semantic_router
    router, _ = _mock_router(corpus)
    run_routing_ab_benchmark(router=router, items=corpus)
    assert sem.get_semantic_router is original


# --------------------------------------------------------------------------- #
# Strict lazy-loading: a cold import never pulls model2vec or numpy.
# --------------------------------------------------------------------------- #

def test_cold_import_never_pulls_model2vec_or_numpy():
    code = (
        "import sys\n"
        "import pedacito.routing_benchmark\n"
        "assert 'model2vec' not in sys.modules, 'model2vec leaked'\n"
        "assert 'numpy' not in sys.modules, 'numpy leaked'\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), check=True)


def test_load_corpus_does_not_import_heavy_modules():
    code = (
        "import sys\n"
        "from pedacito.routing_benchmark import load_routing_benchmark\n"
        "items = load_routing_benchmark()\n"
        "assert len(items) >= 200\n"
        "assert 'model2vec' not in sys.modules, 'model2vec leaked'\n"
        "assert 'numpy' not in sys.modules, 'numpy leaked'\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), check=True)