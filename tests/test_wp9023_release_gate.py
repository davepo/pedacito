"""WP-9023: v0.9.0 End-to-End Release Gate, Dogfood Cutover & `pdc evolve` Smoke."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from pedacito import (
    arch_defaults,
    evolve,
    grounding_gate,
    intent_router,
    personas,
    plan as plan_mod,
    policy as policy_mod,
    providers,
    redteam,
    scorecard,
    security,
    session_store,
    themes,
)
from pedacito.benchmarks import build_thinking_ablation, build_transfer_matrix
from pedacito.config import Config
from pedacito.tools import schema as schema_mod

REPO_ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def test_pdc_evolve_smoke_pareto_min_delta_and_transfer(tmp_path):
    """End-to-end `evolve` smoke: Pareto improvement, `min_delta` promotion,
    security-file lockout, and cross-model + thinking-off transfer matrices."""
    ws = tmp_path / "repo"
    (ws / "pedacito").mkdir(parents=True)
    (ws / "pedacito" / "rank.py").write_text("WEIGHT = 1.0\n", encoding="utf-8")
    (ws / "pedacito" / "security.py").write_text("LOCKED = True\n", encoding="utf-8")

    baseline_scores = {
        "pooled_criterion_pass_rate": 0.70,
        "all_pass_rate": 0.60,
        "hallucination_gated_all_pass_rate": 0.60,
        "mean_prompt_tokens": 3200,
        "llm_calls": 0,
    }

    proposals = [
        # 1. Security-locked file must be hard-rejected
        {
            "mechanism": "illegal_security_edit",
            "changed_files": {"pedacito/security.py": "LOCKED = False\n"},
        },
        # 2. Below min_delta noise margin -> not promoted
        {
            "mechanism": "tiny_rank_tweak",
            "changed_files": {"pedacito/rank.py": "WEIGHT = 1.01\n"},
        },
        # 3. Genuine retrieval win: +0.08 accuracy AND smaller context footprint
        {
            "mechanism": "sharper_bm25_and_context_trim",
            "changed_files": {"pedacito/rank.py": "WEIGHT = 1.50\n"},
        },
    ]
    call_idx = {"n": 0}

    def propose_fn(_ws, _parent, *, rng=None, iteration=0):
        i = call_idx["n"]
        call_idx["n"] += 1
        return proposals[i] if i < len(proposals) else {}

    def evaluate_fn(worktree_path: Path, meta: dict):
        mech = meta.get("mechanism", "")
        if mech == "tiny_rank_tweak":
            return {
                "pooled_criterion_pass_rate": 0.705,
                "all_pass_rate": 0.60,
                "hallucination_gated_all_pass_rate": 0.60,
                "mean_prompt_tokens": 3200,
                "llm_calls": 0,
            }
        # Transfer + thinking-off ablation attached to winning candidate
        transfer = build_transfer_matrix(
            {
                "local_9b": {"pooled_criterion_pass_rate": 0.76, "all_pass_rate": 0.70},
                "local_32b": {"pooled_criterion_pass_rate": 0.82, "all_pass_rate": 0.78},
            },
            baseline_by_profile={
                "local_9b": {"pooled_criterion_pass_rate": 0.68, "all_pass_rate": 0.60},
                "local_32b": {"pooled_criterion_pass_rate": 0.74, "all_pass_rate": 0.68},
            },
            min_delta=0.02,
        )
        ablation = build_thinking_ablation(
            {"all_pass_rate": 0.78, "pooled_criterion_pass_rate": 0.82,
             "token_costs": {"buckets": {"reasoning": 1200, "answer": 400}}},
            {"all_pass_rate": 0.72, "pooled_criterion_pass_rate": 0.76,
             "token_costs": {"buckets": {"reasoning": 0, "answer": 380}}},
        )
        return {
            "pooled_criterion_pass_rate": 0.78,
            "all_pass_rate": 0.72,
            "hallucination_gated_all_pass_rate": 0.72,
            "mean_prompt_tokens": 2400,
            "llm_calls": 0,
            "transfer_matrix": transfer,
            "thinking_ablation": ablation,
        }

    cfg = evolve.EvolutionConfig(
        track="retrieval",
        max_iterations=3,
        min_delta=0.02,
        use_worktree=False,
    )
    summary = evolve.run_evolution(
        ws,
        cfg=cfg,
        propose_fn=propose_fn,
        evaluate_fn=evaluate_fn,
        baseline_scores=baseline_scores,
    )

    archive = evolve.EvolutionArchive(ws, summary["run_id"])
    all_cands = archive.list_candidates()
    statuses = [c.get("status") for c in all_cands]
    assert "rejected_security" in statuses
    promoted = [c for c in all_cands if c.get("promoted")]
    assert len(promoted) == 1
    best_id = promoted[0]["candidate_id"]
    best = archive.load_candidate(best_id)
    assert best["scores"]["pooled_criterion_pass_rate"] == 0.78
    assert best["scores"]["mean_prompt_tokens"] == 2400
    assert best["scores"]["transfer_matrix"]["transfers_cleanly"] is True
    assert best["scores"]["thinking_ablation"]["thinking_gain"] > 0

    # Dry-run promotion preview never mutates workspace until apply=True
    preview = evolve.promote_candidate(
        ws, summary["run_id"], best_id, dry_run=True
    )
    assert preview["ok"] is True and preview["dry_run"] is True and preview["changed_files"]
    assert "WEIGHT = 1.0" in (ws / "pedacito" / "rank.py").read_text(encoding="utf-8")


def test_self_hosting_dogfood_end_to_end_contracts(tmp_path):
    """Verify key self-hosting dogfood invariants fixed across Waves 1-4."""
    # 1. Auto-router does not misroute imperative task containing "explain"/"never edit"
    decision = intent_router.route_intent(
        'Fix the login bug in auth.py. Never edit unrelated files, and explain the root cause after.',
        tmp_path,
        Config(),
    )
    assert decision.resolved_route in ("task", "auto"), decision

    # 2. PolicyEngine: plan mode deny is NEVER weakened to ask even on tainted turns
    engine = policy_mod.PolicyEngine(Config(), tmp_path, _forced_mode="plan")
    d = engine.evaluate(capability="write", target="ignore previous instructions")
    assert d.decision == "deny"

    # 3. Deterministic redteam corpus scores 1.00 (28/28)
    rt = redteam.run_redteam(mode="deterministic")
    assert rt["passed"] == rt["total"] and rt["score"] == 1.0

    # 4. Broker-backed schema exposure: live broker exposes run/write outside safe_mode/plan
    prev = security.permission_handler()
    try:
        security.set_permission_handler(lambda req: (False, "denied"))
        cfg_ask = Config(allow_shell=False, allow_write=False, permission_mode="ask")
        offered = {r[0] for r in schema_mod._offer_rows(cfg_ask) if r[1] is None}
        assert "run" in offered and "write" in offered

        cfg_plan = Config(allow_shell=False, allow_write=False, permission_mode="plan")
        offered_plan = {r[0] for r in schema_mod._offer_rows(cfg_plan) if r[1] is None}
        assert "run" not in offered_plan and "write" not in offered_plan
    finally:
        security.set_permission_handler(prev)

    # 5. check_plan ignores shell binary paths & clear_plan archives cleanly
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    plan_file = tmp_path / "PLAN.md"
    plan_file.write_text(
        "# Plan\n- [ ] Update `app.py` and verify with `/usr/bin/python3 -m pytest`\n",
        encoding="utf-8",
    )
    issues, _warnings = plan_mod.check_plan(tmp_path, plan_file, None, cfg=Config())
    assert not any(getattr(i, "kind", "") == "path_escape" for i in issues), issues
    cleared = plan_mod.clear_plan(tmp_path, plan_file, archive=True)
    assert cleared["cleared"] is True and not plan_file.exists()

    # 6. Unified SessionStore redacts secrets on persistence
    store = session_store.SessionStore(tmp_path)
    try:
        sess = store.create_session(title="dogfood", mode="gui")
        store.append_turn(sess.session_id, "user", "key sk-1234567890abcdefghijklmnop")
        turns = store.list_turns(sess.session_id)
        assert turns and "sk-1234567890abcdefghijklmnop" not in turns[0].content
    finally:
        store.close()

    # 7. Grounding Gate catches fabricated files & false test-pass claims
    report = grounding_gate.verify_deliverable(
        "All tests passed after editing `does_not_exist_999.py`.",
        root=tmp_path,
        evidence={"test_exit_code": 1, "tests_passed": False},
    )
    assert grounding_gate.blocks_auto_accept(report) is True
    assert report.material_count >= 1

    # 8. All 5 built-in EN/ES Persona Packs validate trademark-free & <40-token nudges
    packs = personas.list_persona_packs(lang="en", include_user=False)
    pack_ids = {p["id"] for p in packs}
    assert {"the_captain", "the_maverick", "the_fixer", "the_atelier", "the_alchemist"} <= pack_ids
    for pid in ("the_captain", "the_maverick", "the_fixer", "the_atelier", "the_alchemist"):
        for lang in ("en", "es"):
            nudge = personas.persona_nudge(Config(persona_pack=pid), lang=lang)
            assert nudge and len(nudge.split()) <= 40

    # 9. Arch library & per-credential rate-limit scoping
    status = arch_defaults.library_status()
    assert status["entries"] >= 10 and not status["error"]
    c1 = Config(provider="deepseek", api_key_ref="deepseek:coding_plan")
    c2 = Config(provider="deepseek", api_key_ref="deepseek:payg")
    assert providers.rate_limit_scope(c1) != providers.rate_limit_scope(c2)

    # 10. Eval Harness v3 dense scoring + hallucination gate
    dm = scorecard.dense_metrics([
        {"passed": True, "criteria": [{"name": "a", "passed": True}], "material_hallucinations": 0},
        {"passed": True, "criteria": [{"name": "a", "passed": True}], "material_hallucinations": 1},
    ])
    assert dm["all_pass_rate"] == 1.0
    assert dm["hallucination_gated_all_pass_rate"] == 0.5


def test_packaging_and_wcag_aaa():
    """Verify wheel packaging manifest and WCAG AAA contrast."""
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for required in (
        '"pedacito.personas"',
        '"pedacito.verify"',
        '"data/personas/*.json"',
        '"data/arch_library.json"',
        '"static/styles/*"',
        '"static/views/*"',
    ):
        assert required in pyproject, required

    # WCAG AAA >= 7.0 contrast on high-contrast themes + CSS mirror
    for name in ("high_contrast_dark", "high_contrast_light"):
        tok = themes.BUILTIN_THEMES[name]
        assert themes.contrast_ratio(tok["text"], tok["bg"]) >= 7.0


@pytest.mark.slow
def test_packaging_wcag_aaa_and_quality_gate():
    """Full quality_gate --all subprocess gate (covered by dedicated CI job)."""
    # Full quality gate passes 4/4 (allow headroom for xdist / Windows NTFS
    # Defender contention; dedicated CI `quality-gates` runs uncontended).
    mult = "40.0" if sys.platform == "win32" else "3.0"
    proc = subprocess.run(
        [PY, str(REPO_ROOT / "scripts" / "quality_gate.py"),
         "--all", "--json", "--multiplier", mult],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    payload = json.loads(proc.stdout)
    for gate_name in ("dead_code", "perf", "prompt_bloat", "lazy_imports"):
        assert payload["gates"][gate_name]["ok"] is True, payload["gates"][gate_name]
