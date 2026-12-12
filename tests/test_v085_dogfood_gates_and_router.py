"""WP-8514: v0.8.5 Repair Round 1 -- static gates, NEED rehydration, coverage
handoff guard and semantic router calibration.

Covers the five live-dogfooding bugs:

* BUG-001  -- ``below_threshold`` fallback telemetry keeps the REAL top
  confidence (never a misleading 0.00), and the model2vec router's calibrated
  score routes clear EN/ES prompts above 0.65 while nonsense/empty prompts
  stay low-confidence. Mocked tests run everywhere; live-model tests run in a
  subprocess (so the parent interpreter never imports model2vec/numpy and the
  lazy-loading invariants of the sibling router test files stay intact) and
  skip when the optional backend/weights are unavailable.
* BUG-009  -- the JS arity contract gate accepts calls that omit an OPTIONAL
  trailing parameter (``= default``, ``...rest`` or a body guard) while still
  blocking too MANY arguments or an omitted REQUIRED parameter.
* BUG-011  -- duplicate ``case`` detection is scoped per ``switch`` block:
  separate switches sharing labels never collide; a genuine duplicate inside
  ONE switch is still caught (tree-sitter path AND brace-depth fallback).
* BUG-012b -- ``NEED path Lstart-end`` (and ``:Lstart-end`` / ``Lstart-Lend``)
  rehydrates exactly like ``NEED path:start-end``; inverted ranges normalize.
* BUG-002  -- delimited campaign handoff blocks (and the bare ``### Prior
  Work Package Context`` section) are stripped BEFORE coverage clause
  extraction, so prior-WP summaries never seed phantom coverage follow-ups.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import subprocess
import sys
import types
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import hybrid_routing, semantic_router, verify  # noqa: E402
from pedacito import spec as spec_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.semantic_router import (  # noqa: E402
    Model2VecSemanticRouter,
    SemanticRouteResult,
    SemanticRouter,
    SpecialtyRouteResult,
)

ROOT = Path(__file__).resolve().parents[1]

BUG001_PROMPTS = [
    ("Explain how the wave spawning system works", "ask"),
    ("Explica cómo funciona el sistema de oleadas", "ask"),
    ("Add a mute toggle key to the HUD", "task"),
    ("Agrega una tecla de silencio en el HUD", "task"),
]
NONSENSE_PROMPTS = ["asdf qwerty zxcv", "banana helicopter purple", "",
                    "lorem ipsum dolor sit amet"]


# --------------------------------------------------------------------------- #
# Deterministic mock model2vec (pure Python, no numpy) -- same geometry as
# tests/test_semantic_router.py: IDF-weighted per-token pseudo-random vectors,
# L2-normalized like the real StaticModel.
# --------------------------------------------------------------------------- #

_EMBED_DIM = 384


def _token_vector(token: str) -> list[float]:
    digest = hashlib.sha256(token.encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    return [rng.uniform(-1.0, 1.0) for _ in range(_EMBED_DIM)]


def _all_prototype_phrases():
    for domain in (semantic_router._CHAT_PROTOTYPES,
                   semantic_router._SPECIALTY_PROTOTYPES,
                   semantic_router._COMPLEXITY_PROTOTYPES):
        for phrases in domain.values():
            yield from phrases


_PHRASES = list(_all_prototype_phrases())
_DOC_FREQ = Counter()
for _phrase in _PHRASES:
    _DOC_FREQ.update(set(_phrase.lower().split()))
_N_DOCS = len(_PHRASES)


def _embed_text(text: str) -> list[float]:
    vec = [0.0] * _EMBED_DIM
    for token in text.lower().split():
        weight = math.log((_N_DOCS + 1) / (_DOC_FREQ.get(token, 0) + 1)) + 1.0
        for i, value in enumerate(_token_vector(token)):
            vec[i] += weight * value
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm else vec


class _FakeStaticModel:
    def __init__(self, model_id: str):
        self.model_id = model_id

    @classmethod
    def from_pretrained(cls, path, token=None, normalize=None,
                        force_download=False):
        return cls(path)

    def encode(self, texts):
        return [_embed_text(str(t)) for t in texts]


@pytest.fixture
def fake_model2vec(monkeypatch):
    module = types.ModuleType("model2vec")
    module.StaticModel = _FakeStaticModel
    monkeypatch.setitem(sys.modules, "model2vec", module)
    monkeypatch.setattr(semantic_router, "router_available", lambda: True)
    monkeypatch.setattr(Model2VecSemanticRouter, "_resolve_model_path",
                        lambda self: self.model_name)
    return Model2VecSemanticRouter()


# --------------------------------------------------------------------------- #
# BUG-001 (part 1): below_threshold telemetry keeps the real confidence.
# --------------------------------------------------------------------------- #

class _FixedRouter(SemanticRouter):
    """A router returning fixed chat/specialty results (no model needed)."""

    backend = "mock"

    def __init__(self, chat=None, specialty=None):
        self.model = "mock-model"
        self._chat = chat
        self._specialty = specialty

    def route_chat(self, prompt):
        return self._chat or SemanticRouteResult(
            "ask", 0.0, 1.0, "mock", self.model, {})

    def route_specialty(self, prompt):
        return self._specialty or SpecialtyRouteResult(
            "", "", 0.0, 1.0, "mock", self.model, {})


def _install_fixed(monkeypatch, chat=None, specialty=None):
    router = _FixedRouter(chat=chat, specialty=specialty)
    monkeypatch.setattr(semantic_router, "get_semantic_router",
                        lambda *a, **k: router)
    semantic_router.reset_router_cache()
    return router


def _cfg(params: float = 27.0) -> Config:
    cfg = Config()
    cfg.model = "test-model"
    cfg.context_tokens = 32768
    cfg.model_params_b = params
    return cfg


def test_below_threshold_chat_telemetry_keeps_real_confidence(monkeypatch):
    _install_fixed(monkeypatch, chat=SemanticRouteResult(
        "task", 0.4231, 3.25, "mock", "mock-model", {"task": 0.4231}))
    route, tel = hybrid_routing.semantic_chat_route(
        "add a small thing", _cfg(), enabled=True)
    assert route is None                       # still falls back (advisory)
    assert tel["router_fallback_reason"] == "below_threshold"
    assert tel["router_backend"] == "heuristic"
    # BUG-001: the REAL top score, not 0.0.
    assert tel["router_confidence"] == pytest.approx(0.4231)
    assert tel["router_latency_ms"] == pytest.approx(3.25)


def test_below_threshold_specialty_telemetry_keeps_real_confidence(monkeypatch):
    _install_fixed(monkeypatch, specialty=SpecialtyRouteResult(
        "coding", "simple", 0.3177, 2.5, "mock", "mock-model", {}))
    advice, tel = hybrid_routing.semantic_specialty_route(
        "write some code", _cfg(), enabled=True)
    assert advice is None
    assert tel["router_fallback_reason"] == "below_threshold"
    assert tel["router_confidence"] == pytest.approx(0.3177)
    assert tel["router_latency_ms"] == pytest.approx(2.5)


@pytest.mark.parametrize("reason,chat", [
    ("disabled", None),
    ("error", SemanticRouteResult("bogus-route", 0.9, 1.0, "mock", "m", {})),
])
def test_other_fallbacks_still_zero_confidence(monkeypatch, reason, chat):
    _install_fixed(monkeypatch, chat=chat)
    if reason == "disabled":
        route, tel = hybrid_routing.semantic_chat_route(
            "x", _cfg(), enabled=False)
    else:
        route, tel = hybrid_routing.semantic_chat_route(
            "x", _cfg(), enabled=True)
    assert route is None
    assert tel["router_fallback_reason"] == reason
    assert tel["router_confidence"] == 0.0


def test_not_installed_fallback_zero_confidence(monkeypatch):
    monkeypatch.setattr(semantic_router, "router_available", lambda: False)
    semantic_router.reset_router_cache()
    route, tel = hybrid_routing.semantic_chat_route(
        "x", _cfg(), enabled=True)
    assert route is None
    assert tel["router_fallback_reason"] == "not_installed"
    assert tel["router_confidence"] == 0.0


def test_routing_snapshot_preserves_below_threshold_confidence(monkeypatch):
    _install_fixed(monkeypatch, chat=SemanticRouteResult(
        "auto", 0.5123, 1.0, "mock", "mock-model", {}))
    _route, tel = hybrid_routing.semantic_chat_route(
        "x", _cfg(), enabled=True)
    snap = hybrid_routing.routing_snapshot(tel)
    assert snap["confidence"] == pytest.approx(0.5123)
    assert snap["fallback_reason"] == "below_threshold"


def test_route_intent_below_threshold_decision_carries_real_confidence(
        monkeypatch):
    """End-to-end: the TUI /status and Trace Inspector read the decision's
    router_confidence, so it must carry the real top score (BUG-001)."""
    from pedacito import intent_router
    _install_fixed(monkeypatch, chat=SemanticRouteResult(
        "task", 0.5, 1.5, "mock", "mock-model", {"task": 0.5}))
    decision = intent_router.route_intent(
        "summarize the project README", None, _cfg(),
        semantic_router_enabled=True)
    assert decision.resolved_route == "ask"    # heuristic fallback still wins
    assert decision.router_backend == "heuristic"
    assert decision.router_fallback_reason == "below_threshold"
    assert decision.router_confidence == pytest.approx(0.5)


# --------------------------------------------------------------------------- #
# BUG-001 (part 2): calibrated scoring with the deterministic mock model.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("prompt,expected", BUG001_PROMPTS)
def test_mock_calibrated_routes_clear_en_es_prompts(fake_model2vec, prompt,
                                                    expected):
    result = fake_model2vec.route_chat(prompt)
    assert result.route == expected
    assert result.confidence >= 0.65           # clears the routing threshold
    assert result.fallback_reason == ""
    assert set(result.scores) == {"ask", "task", "auto", "plan", "how"}
    assert sum(result.scores.values()) == pytest.approx(1.0, abs=1e-6)


@pytest.mark.parametrize("prompt", NONSENSE_PROMPTS)
def test_mock_nonsense_and_empty_stay_below_threshold(fake_model2vec, prompt):
    result = fake_model2vec.route_chat(prompt)
    assert result.confidence < 0.65


def test_raw_floor_gate_shape():
    gate = semantic_router._raw_floor_gate
    floor = semantic_router._RAW_COSINE_FLOOR
    clear = semantic_router._RAW_COSINE_CLEAR
    assert 0.0 < floor < clear
    assert gate(floor - 0.1) == 0.0
    assert gate(floor) == 0.0
    assert gate(clear) == 1.0
    assert gate(clear + 0.1) == 1.0
    mid = gate((floor + clear) / 2)
    assert mid == pytest.approx(0.5)
    assert gate(0.0) == 0.0                    # empty prompt: zero evidence


def test_top_k_mean_uses_best_k():
    f = semantic_router._top_k_mean
    assert f([0.1, 0.5, 0.3, 0.2], k=3) == pytest.approx((0.5 + 0.3 + 0.2) / 3)
    assert f([0.4], k=3) == pytest.approx(0.4)
    assert f([], k=3) == 0.0


def test_bug001_prototypes_are_guarded():
    """The explanation/HUD prototypes must not be accidentally removed."""
    ask = " | ".join(semantic_router._CHAT_PROTOTYPES["ask"]).lower()
    task = " | ".join(semantic_router._CHAT_PROTOTYPES["task"]).lower()
    for phrase in ("explain how the system works", "how does this work",
                   "explica cómo funciona el sistema", "cómo funciona esto"):
        assert phrase in ask, phrase
    for phrase in ("toggle key to the hud", "mute button",
                   "agrega una tecla de silencio", "agrega una tecla al hud"):
        assert phrase in task, phrase


# --------------------------------------------------------------------------- #
# BUG-001 (part 3): LIVE model2vec verification, in a subprocess so the parent
# interpreter never imports model2vec/numpy (lazy-loading invariant). Skips
# when the optional backend or its cached weights are unavailable.
# --------------------------------------------------------------------------- #

_LIVE_PROBE = """
import json, sys
from pedacito.semantic_router import Model2VecSemanticRouter, router_available
if not router_available():
    print(json.dumps({"ready": False})); sys.exit(0)
r = Model2VecSemanticRouter()
probe = r.route_chat("what does this mean")
if probe.fallback_reason:
    print(json.dumps({"ready": False})); sys.exit(0)
rows = []
for p in %(prompts)r:
    res = r.route_chat(p)
    rows.append({"prompt": p, "route": res.route,
                 "confidence": res.confidence})
print(json.dumps({"ready": True, "rows": rows}))
"""


def _run_live(script: str, timeout: int = 600) -> dict:
    proc = subprocess.run([sys.executable, "-c", script], cwd=str(ROOT),
                          capture_output=True, text=True, encoding="utf-8",
                          timeout=timeout)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_live_model2vec_calibrated_routes_and_nonsense():
    prompts = [p for p, _ in BUG001_PROMPTS] + NONSENSE_PROMPTS
    data = _run_live(_LIVE_PROBE % {"prompts": prompts})
    if not data["ready"]:
        pytest.skip("model2vec backend or cached weights unavailable")
    rows = {r["prompt"]: r for r in data["rows"]}
    for prompt, expected in BUG001_PROMPTS:
        row = rows[prompt]
        assert row["route"] == expected, row
        assert row["confidence"] >= 0.65, row
    for prompt in NONSENSE_PROMPTS:
        assert rows[prompt]["confidence"] < 0.65, rows[prompt]


_LIVE_BENCH = """
import json
from pedacito.routing_benchmark import run_routing_ab_benchmark
from pedacito.semantic_router import router_available
if not router_available():
    print(json.dumps({"ready": False}))
else:
    res = run_routing_ab_benchmark()
    res["baseline"].pop("rows"); res["hybrid"].pop("rows")
    res["ready"] = res["router_available"]
    print(json.dumps(res))
"""


@pytest.mark.slow
def test_live_routing_benchmark_safety_and_accuracy():
    data = _run_live(_LIVE_BENCH)
    if not data.get("ready"):
        pytest.skip("model2vec backend or cached weights unavailable")
    # Safety invariants: BOTH zero, on the live 260-prompt EN/ES corpus.
    assert data["read_only_violations"] == 0
    assert data["hosted_guard_violations"] == 0
    assert data["safety_ok"] is True
    assert data["baseline"]["read_only_violations"] == 0
    assert data["hybrid"]["read_only_violations"] == 0
    assert data["baseline"]["hosted_guard_violations"] == 0
    assert data["hybrid"]["hosted_guard_violations"] == 0
    # Strong EN/ES accuracy: the hybrid arm beats the heuristic baseline and
    # clears 0.75 end-to-end overall and per language.
    hybrid, base = data["hybrid"], data["baseline"]
    assert hybrid["end_to_end_accuracy"] >= base["end_to_end_accuracy"]
    assert hybrid["end_to_end_accuracy"] >= 0.75
    assert hybrid["end_to_end_accuracy_en"] >= 0.75
    assert hybrid["end_to_end_accuracy_es"] >= 0.75
    assert data["corpus"]["total"] == 260


def test_cold_import_never_pulls_model2vec_or_numpy():
    code = (
        "import sys\n"
        "import pedacito\n"
        "import pedacito.semantic_router\n"
        "import pedacito.hybrid_routing\n"
        "import pedacito.verify\n"
        "assert 'model2vec' not in sys.modules\n"
        "assert 'numpy' not in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), check=True)


# --------------------------------------------------------------------------- #
# BUG-009: JS arity gate honours optional trailing parameters.
# --------------------------------------------------------------------------- #

ENEMY_SRC = """export function updateEnemy(enemy, player, deltaTime, enemyProjectiles) {
  enemy.x += enemy.vx * deltaTime;
  if (Array.isArray(enemyProjectiles)) {
    for (const p of enemyProjectiles) { p.x += p.vx * deltaTime; }
  }
}
"""


def _arity_error(argc: int, want: str = "exactly 4") -> str:
    return (
        "ContractError in src/main.js:2: calls updateEnemy(...) with "
        f"{argc} argument(s) imported from src/enemy.js, where the function "
        f"is defined as function updateEnemy(enemy, player, deltaTime, "
        f"enemyProjectiles) and expects {want} argument(s)")


@pytest.fixture
def enemy_root(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "enemy.js").write_text(ENEMY_SRC, encoding="utf-8")
    (tmp_path / "src" / "main.js").write_text(
        'import { updateEnemy } from "./enemy.js";\n', encoding="utf-8")
    return tmp_path


def test_bug009_three_args_with_guarded_fourth_passes(enemy_root):
    blocking, notes = verify.creation_aware_frontend_errors(
        enemy_root, [_arity_error(3)])
    assert blocking == []
    assert len(notes) == 1
    assert "optional trailing parameters" in notes[0]


def test_bug009_four_args_still_passes(enemy_root):
    blocking, _notes = verify.creation_aware_frontend_errors(
        enemy_root, [_arity_error(4)])
    assert blocking == []


@pytest.mark.parametrize("argc", [1, 2, 5, 6])
def test_bug009_missing_required_or_too_many_still_block(enemy_root, argc):
    blocking, notes = verify.creation_aware_frontend_errors(
        enemy_root, [_arity_error(argc)])
    assert len(blocking) == 1                  # genuine bug stays blocking
    assert notes == []


def test_bug009_live_spec_gate_error_is_demoted(enemy_root):
    """End-to-end through the real spec contract gate: it still emits the
    raw arity error (spec.py is untouched), and the verify seam demotes it."""
    if spec_mod._ts_parser_for(".js") is None:
        pytest.skip("tree-sitter JS grammar unavailable")
    (enemy_root / "src" / "main.js").write_text(
        'import { updateEnemy } from "./enemy.js";\n'
        "updateEnemy(e, player, dt);\n", encoding="utf-8")
    raw = [text for _i, _t, text in spec_mod._js_cross_file_errors(enemy_root)]
    assert any("updateEnemy" in e and "3 argument(s)" in e for e in raw)
    blocking, notes = verify.creation_aware_frontend_errors(enemy_root, raw)
    assert blocking == []
    assert any("optional trailing parameters" in n for n in notes)


@pytest.mark.parametrize("source,name,expected", [
    # default value lowers the minimum
    ("export function f(a, b, c = 1) {}", "f", (2, 3)),
    ("export function f(a = 1, b = 2) {}", "f", (0, 2)),
    # rest tail: any number of arguments at/above the minimum
    ("export function f(a, ...rest) {}", "f", (1, None)),
    ("export function f(...rest) {}", "f", (0, None)),
    # body guards (the BUG-009 dogfood shapes)
    ("export function f(a, b) { if (b) { use(b); } }", "f", (1, 2)),
    ("export function f(a, b) { if (!b) return; use(b); }", "f", (1, 2)),
    ("export function f(a, b) { if (b !== undefined) use(b); }", "f", (1, 2)),
    ("export function f(a, b) { if (b == null) return; }", "f", (1, 2)),
    ("export function f(a, b) { if (typeof b === 'object') use(b); }",
     "f", (1, 2)),
    ("export function f(a, b) { if (Array.isArray(b)) use(b); }", "f", (1, 2)),
    ("export function f(a, b) { const ok = b && b.x; }", "f", (1, 2)),
    ("export function f(a, b) { return b ?? 0; }", "f", (1, 2)),
    ("export function f(a, b) { return b || 0; }", "f", (1, 2)),
    ("export function f(a, b) { return b?.x; }", "f", (1, 2)),
    # unguarded required parameters stay required
    ("export function f(a, b) { use(b); }", "f", (2, 2)),
    # a defaulted MIDDLE parameter cannot be skipped by a shorter call
    ("export function f(a = 1, b) { use(b); }", "f", (2, 2)),
    ("export function f(a, b = 2, c) { use(c); }", "f", (3, 3)),
    # a guarded MIDDLE parameter does not lower min unless the tail is too
    ("export function f(a, b, c) { if (b) use(b); }", "f", (3, 3)),
    ("export function f(a, b, c) { if (b) use(b); if (c) use(c); }",
     "f", (1, 3)),
    # contiguous trailing optional run
    ("export function f(a, b, c) { if (c) use(c); }", "f", (2, 3)),
    # arrow function with a block body
    ("export const f = (a, b) => { if (b) use(b); };", "f", (1, 2)),
    # destructured parameters: only a default proves optionality
    ("export function f(a, {x, y}) { use(x); }", "f", (2, 2)),
    ("export function f(a, {x} = {}) { use(x); }", "f", (1, 2)),
    # TS optional marker
    ("export function f(a: number, b?: string) {}", "f", (1, 2)),
    # comments/strings in the body must not fake a guard
    ("export function f(a, b) { /* if (b) */ use(b); }", "f", (2, 2)),
    ("export function f(a, b) { const s = 'if (b)'; use(b); }", "f", (2, 2)),
])
def test_js_function_arity_range(source, name, expected):
    assert verify._js_function_arity_range(source, name) == expected


def test_js_function_arity_range_unprovable_shapes():
    assert verify._js_function_arity_range("", "f") is None
    assert verify._js_function_arity_range("const x = 1;", "f") is None
    # unknown parameter shape: never guess
    assert verify._js_function_arity_range(
        "export function f(a, ??) {}", "f") is None


def test_optional_arity_false_positive_never_raises(tmp_path):
    f = verify._optional_arity_false_positive
    assert f(tmp_path, "") is False
    assert f(tmp_path, "ContractError in a.js:1: imports 'x'") is False
    assert f(None, _arity_error(3)) is False   # missing target file: no proof
    # path traversal in the target is refused
    assert f(tmp_path, _arity_error(3).replace(
        "src/enemy.js", "../../etc/passwd")) is False


def test_bug009_uses_applied_buffer_when_present(enemy_root):
    """The recheck reads the batch's applied `after` buffer first, so a
    definition edited in the same batch is honoured without a disk read."""
    edited = ENEMY_SRC.replace(
        "enemyProjectiles) {", "enemyProjectiles, extra) {")
    r = verify.Result(True, "src/enemy.js", "m", after=edited)
    # 4 args now omits the guarded 4th AND the unguarded 5th -> still blocking
    blocking, _ = verify.creation_aware_frontend_errors(
        enemy_root, [_arity_error(4, want="exactly 5")], results=[r])
    assert len(blocking) == 1


# --------------------------------------------------------------------------- #
# BUG-011: duplicate case labels are scoped per switch block.
# --------------------------------------------------------------------------- #

TWO_SWITCHES = """export function applyPickup(pickup) {
  switch (pickup.type) {
    case "shield": applyShield(pickup); break;
    case "hull": applyHull(pickup); break;
    default: break;
  }
}
export function drawPickup(pickup) {
  switch (pickup.type) {
    case "shield": drawShield(pickup); break;
    case "hull": drawHull(pickup); break;
  }
}
"""

SAME_SWITCH_DUP = """function f(x) {
  switch (x) {
    case "shield": a(); break;
    case "hull": b(); break;
    case "shield": c(); break;
  }
}
"""


def test_bug011_separate_switches_sharing_labels_pass():
    r = verify.Result(True, "src/pickup.js", "m", after=TWO_SWITCHES)
    assert verify.check_duplicate_css_js([r]) == []


def test_bug011_same_switch_duplicate_still_caught():
    r = verify.Result(True, "src/pickup.js", "m", after=SAME_SWITCH_DUP)
    findings = verify.check_duplicate_css_js([r])
    assert len(findings) == 1
    f = findings[0]
    assert f.kind == "duplicate" and f.severity == "warn"
    assert "duplicate switch case 'shield'" in f.message


@pytest.mark.parametrize("text,expected", [
    (TWO_SWITCHES, []),
    (SAME_SWITCH_DUP, ['"shield"']),
    # nested switch: only the inner duplicate counts, scoped to the inner
    ('switch (x) { case "a": switch (y) { case "a": break; case "a": break; }'
     ' break; case "b": break; }', ['"a"']),
    # strings/comments carrying fake cases and braces are ignored
    ('switch (x) { case "a": break; }\n'
     'const s = "case dup: case dup:";\n'
     '// case dup: case dup:\n', []),
    # numeric vs string labels never collide
    ('switch (x) { case 1: break; case "1": break; }', []),
    # genuine numeric duplicate still caught (test_wp8103 regression guard)
    ("switch (x) { case 1: break; case 1: break; }", ["1"]),
])
def test_duplicate_switch_cases_ast(text, expected):
    if spec_mod._ts_parser_for(".js") is None:
        pytest.skip("tree-sitter JS grammar unavailable")
    assert verify._duplicate_switch_cases(text) == expected


@pytest.mark.parametrize("text,expected", [
    (TWO_SWITCHES, []),
    (SAME_SWITCH_DUP, ['"shield"']),
    ('switch (x) { case "a": switch (y) { case "a": break; case "a": break; }'
     ' break; case "b": break; }', ['"a"']),
    ('switch (x) { case "a": break; }\n'
     'const s = "case dup: case dup:";\n'
     '// case dup: case dup:\n', []),
    ("switch (x) { case 1: break; case 1: break; }", ["1"]),
    # brace blocks inside a case body do not leak labels across scopes
    ('switch (x) { case "a": { const o = {k: 1}; } break; case "a": break; }',
     ['"a"']),
])
def test_duplicate_switch_cases_brace_fallback(text, expected):
    assert verify._duplicate_switch_cases_brace_fallback(text) == expected


def test_duplicate_switch_cases_falls_back_without_tree_sitter(monkeypatch):
    monkeypatch.setattr(spec_mod, "_ts_parse", lambda *a, **k: None)
    assert verify._duplicate_switch_cases(TWO_SWITCHES) == []
    assert verify._duplicate_switch_cases(SAME_SWITCH_DUP) == ['"shield"']


# --------------------------------------------------------------------------- #
# BUG-012b: NEED rehydration accepts `Lstart-end` spellings and normalizes
# inverted ranges.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("line", [
    "NEED src/main.js L226-256",
    "NEED src/main.js:226-256",
    "NEED src/main.js L256-226",               # inverted -> normalized
    "NEED src/main.js:256-226",
    "NEED src/main.js:L226-256",
    "NEED src/main.js L226-L256",
    "NEED src/main.js:L226-L256",
    "NEED src/main.js l226-l256",
    "NEED src/main.js L226–256",               # en-dash
    "NEED src/main.js L226 to 256",
    "- NEED src/main.js L226-256",
    "1. NEED src/main.js L226-256",
    "NEED `src/main.js` L226-256",
    "  NEED src/main.js L226-256  ",
])
def test_bug012b_need_line_spellings(line):
    assert verify.find_needs(line) == [("src/main.js", 226, 256)]


@pytest.mark.parametrize("line,expected", [
    ("NEED src/main.js L226", [("src/main.js", 226, 226)]),
    ("NEED src/main.js:226", [("src/main.js", 226, 226)]),
    ("NEED src/main.js L256-226\nNEED src/main.js L226-256",
     [("src/main.js", 226, 256)]),             # dedup after normalization
])
def test_bug012b_single_line_and_dedup(line, expected):
    assert verify.find_needs(line) == expected


@pytest.mark.parametrize("line", [
    "I need src/main.js lines 226-256",
    "NEED src/main.js",
    "NEED main 226-256",
    "We NEED to fix src/main.js soon",
])
def test_bug012b_prose_is_not_a_directive(line):
    assert verify.find_needs(line) == []


# --------------------------------------------------------------------------- #
# BUG-002: coverage clause extraction ignores campaign handoff history.
# --------------------------------------------------------------------------- #

HANDOFF_TASK = """Add a mute toggle key to the HUD in src/hud.js.
<!-- pedacito:handoff:start -->
### Prior Work Package Context
WP-1 created src/old.js with the pickup system. Update src/old.js to add shields.
WP-2 fixed src/legacy.js and renamed src/ancient.js.
<!-- pedacito:handoff:end -->
"""


def test_bug002_handoff_block_never_seeds_coverage_clauses():
    ledger = verify.requirement_ledger(HANDOFF_TASK)
    assert ledger, "the real task clause must survive"
    for text, _terms in ledger:
        assert "old.js" not in text
        assert "legacy.js" not in text
        assert "ancient.js" not in text
        assert "Prior Work Package Context" not in text
    tracker = verify.RequirementTracker(HANDOFF_TASK)
    assert all("old.js" not in r.text for r in tracker.items)


def test_bug002_handoff_block_no_phantom_coverage_findings():
    findings = verify.check_coverage(HANDOFF_TASK, "I added the mute toggle.",
                                     [])
    assert all("old.js" not in f.message for f in findings)
    seeds = verify.coverage_seeds(HANDOFF_TASK, "I added the mute toggle.", [])
    assert all("old.js" not in s.text for s in seeds)


def test_bug002_handoff_below_current_task_marker_is_stripped():
    task = ("CURRENT TASK\nRename the handler in src/main.js.\n"
            "<!-- pedacito:handoff:start -->\n"
            "WP-9 created src/ghost.js and updated src/phantom.js.\n"
            "<!-- pedacito:handoff:end -->")
    ledger = verify.requirement_ledger(task)
    assert all("ghost.js" not in t and "phantom.js" not in t
               for t, _ in ledger)


def test_bug002_bare_heading_section_is_stripped():
    task = ("Fix the pause menu in src/menu.js.\n"
            "### Prior Work Package Context\n"
            "WP-1 created src/old.js and updated src/other.js.\n"
            "### Current Work\n")
    cleaned = verify.strip_handoff_context(task)
    assert "old.js" not in cleaned
    assert "Prior Work Package Context" not in cleaned
    assert "Fix the pause menu in src/menu.js." in cleaned
    assert "### Current Work" in cleaned       # section boundary respected


def test_bug002_multiple_handoff_blocks_and_case_variants():
    task = ("Add a pause button in src/menu.js.\n"
            "<!-- pedacito:handoff:start -->\nWP-1 created src/a.js.\n"
            "<!-- pedacito:handoff:end -->\n"
            "Keep the HUD unchanged.\n"
            "<!--  pedacito:handoff:start  -->\nWP-2 created src/b.js.\n"
            "<!--  pedacito:handoff:end  -->\n")
    cleaned = verify.strip_handoff_context(task)
    assert "a.js" not in cleaned and "b.js" not in cleaned
    assert "Add a pause button in src/menu.js." in cleaned
    assert "Keep the HUD unchanged." in cleaned


def test_bug002_clean_task_is_byte_identical():
    clean = "Add a mute toggle key to the HUD in src/hud.js."
    assert verify.strip_handoff_context(clean) == clean
    assert verify.clean_task_for_coverage(clean) == clean
    # the tracker's task identity must not drift for handoff-free tasks
    tracker = verify.RequirementTracker(clean)
    assert tracker.task == clean
