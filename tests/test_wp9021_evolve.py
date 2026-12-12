"""WP-9021: automated code-level harness evolution (`pedacito/evolve.py`).

These tests exercise the pure-stdlib, offline-safe evolution framework:

* the non-overridable security lockouts (`LOCKED_SECURITY_PATHS`,
  `is_evolution_allowed_path`) and the retrieval/harness track allow-lists;
* the filesystem-backed experience archive (`EvolutionArchive`) and its
  atomic, redacted, directly-inspectable layout;
* the exact Pareto frontier (accuracy vs. context/token footprint);
* the one-mechanism copy-and-adapt loop, promotion via
  `scorecard.compare_scorecards`, and the security/track/max-files rejections;
* the zero-extra-call retrieval evaluator;
* explicit promotion into the live root with re-verification;
* the `pdc evolve` CLI surface and handler registration.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import evolve as ev
from pedacito import scorecard


def _fixture_root(tmp_path: Path) -> Path:
    """A minimal non-git fixture with a couple of track files present."""
    (tmp_path / "pedacito").mkdir(parents=True, exist_ok=True)
    (tmp_path / "pedacito" / "select.py").write_text(
        "def select(candidates):\n    return candidates\n", encoding="utf-8")
    (tmp_path / "pedacito" / "rank.py").write_text(
        "def rank(items):\n    return items\n", encoding="utf-8")
    return tmp_path


def _scores(pooled: float, *, prompt_tokens: int = 240, n_tasks: int = 4) -> dict:
    rows = [
        {"id": f"t{i}", "criteria": [{"name": "c", "passed": True, "weight": 1.0}],
         "passed": True, "prompt_tokens": prompt_tokens // n_tasks,
         "completion_tokens": 20}
        for i in range(n_tasks)
    ]
    dense = scorecard.dense_metrics(rows)
    dense["pooled_criterion_pass_rate"] = pooled
    return {
        "pooled_criterion_pass_rate": pooled,
        "all_pass_rate": dense["all_pass_rate"],
        "hallucination_gated_all_pass_rate": dense["hallucination_gated_all_pass_rate"],
        "token_costs": scorecard.aggregate_token_costs(rows),
    }


# ---------------------------------------------------------------------------
# Security-invariant lockouts
# ---------------------------------------------------------------------------

def test_locked_security_paths_are_hard_blocked():
    for path in ev.LOCKED_SECURITY_PATHS:
        ok, reason = ev.is_evolution_allowed_path(path)
        assert not ok, path
        assert reason


def test_globbed_and_git_paths_are_blocked():
    for path in ("pedacito/sandbox.py", "pedacito/sandbox_linux.py",
                 "pedacito/sandbox_win.py", "pedacito/recovery.py",
                 "pedacito/recovery_store.py", "pedacito/permissions.py",
                 "pedacito/permissions_win.py", ".git/config",
                 ".git/objects/aa", ".github/workflows/ci.yml",
                 "pedacito/evolve.py", "pedacito/config/schema.py",
                 "pedacito/gui/server.py", "pedacito/tools/execution.py"):
        ok, _reason = ev.is_evolution_allowed_path(path)
        assert not ok, path


def test_escaping_paths_are_blocked():
    for path in ("../etc/passwd", "/etc/passwd", "a/../../b", "..", "",
                 "pedacito/../../security.py", "C:/windows/system32"):
        ok, _reason = ev.is_evolution_allowed_path(path)
        assert not ok, path


def test_retrieval_track_files_are_allowed():
    for path in ("pedacito/select.py", "pedacito/rank.py",
                 "pedacito/context_manager.py", "pedacito/fold.py"):
        ok, _reason = ev.is_evolution_allowed_path(path)
        assert ok, path


def test_track_allow_lists():
    for rel in ("select.py", "rank.py", "context_manager.py", "fold.py"):
        ok, _reason = ev.is_track_path("retrieval", f"pedacito/{rel}")
        assert ok, rel
    assert not ev.is_track_path("retrieval", "pedacito/verify.py")[0]
    assert not ev.is_track_path("retrieval", "pedacito/prompts.py")[0]
    assert not ev.is_track_path("retrieval", "pedacito/loop/planner.py")[0]
    for rel in ("pedacito/verify.py", "pedacito/prompts.py",
                "pedacito/tools/schema.py", "pedacito/loop/planner.py"):
        assert ev.is_track_path("harness", rel)[0], rel
    assert not ev.is_track_path("harness", "pedacito/security.py")[0]
    assert not ev.is_track_path("harness", "pedacito/gitops.py")[0]
    assert not ev.is_track_path("bogus", "pedacito/select.py")[0]


# ---------------------------------------------------------------------------
# Archive layout
# ---------------------------------------------------------------------------

def test_archive_layout_is_filesystem_backed_and_inspectable(tmp_path):
    root = _fixture_root(tmp_path)
    archive = ev.EvolutionArchive(root)
    run_id = archive.init_run("retrieval", _scores(0.5))
    assert archive.run_id == run_id
    archive.record_candidate(
        "cand-test", parent_id="baseline", mechanism="threshold-tuning",
        changed_files=["pedacito/select.py"],
        diff_text="--- a/pedacito/select.py\n+++ b/pedacito/select.py\n",
        file_snapshots={"pedacito/select.py": "def select(x):\n    return x\n"},
        scores=_scores(0.6), status="evaluated")

    run_dir = root / ".pedacito" / "evolve" / run_id
    assert (run_dir / "manifest.json").is_file()
    assert (run_dir / "frontier.json").is_file()
    cand = run_dir / "candidates" / "cand-test"
    for name in ("meta.json", "diff.patch", "scores.json"):
        assert (cand / name).is_file(), name
    assert (cand / "code" / "pedacito" / "select.py").is_file()

    meta = json.loads((cand / "meta.json").read_text(encoding="utf-8"))
    assert meta["candidate_id"] == "cand-test"
    assert meta["parent_id"] == "baseline"
    assert meta["mechanism"] == "threshold-tuning"
    assert meta["changed_files"] == ["pedacito/select.py"]
    assert meta["status"] == "evaluated"
    assert meta["promoted"] is False

    # raw code snapshot is directly readable (no lossy compression)
    assert (cand / "code" / "pedacito" / "select.py").read_text(
        encoding="utf-8") == "def select(x):\n    return x\n"


def test_archive_scrubs_trace_secrets(tmp_path):
    root = _fixture_root(tmp_path)
    archive = ev.EvolutionArchive(root)
    archive.init_run("retrieval", _scores(0.5))
    archive.record_candidate(
        "cand-secret", parent_id="baseline", mechanism="prompt-wording",
        changed_files=[], diff_text="", file_snapshots={}, scores=_scores(0.5),
        traces={"out.txt": "api_key = sk-abcdef1234567890abcdef1234567890"})
    trace = (root / ".pedacito" / "evolve" / archive.run_id / "candidates"
             / "cand-secret" / "traces" / "out.txt").read_text(encoding="utf-8")
    assert "sk-abcdef1234567890abcdef1234567890" not in trace
    assert "REDACTED" in trace


def test_archive_frontier_and_inspect(tmp_path):
    root = _fixture_root(tmp_path)
    archive = ev.EvolutionArchive(root)
    archive.init_run("retrieval", _scores(0.5))
    # baseline is the sole frontier member
    frontier = archive.frontier()
    assert [c["candidate_id"] for c in frontier] == ["baseline"]
    summary = archive.inspect_summary("baseline")
    assert summary["candidate_id"] == "baseline"
    assert summary["mechanism"] == "baseline"


def test_cumulative_snapshots_walk_the_ancestor_chain(tmp_path):
    root = _fixture_root(tmp_path)
    archive = ev.EvolutionArchive(root)
    archive.init_run("retrieval", _scores(0.5))
    archive.record_candidate(
        "cand-a", parent_id="baseline", mechanism="m1",
        changed_files=["pedacito/select.py"], diff_text="",
        file_snapshots={"pedacito/select.py": "A"}, scores=_scores(0.6))
    archive.record_candidate(
        "cand-b", parent_id="cand-a", mechanism="m2",
        changed_files=["pedacito/rank.py"], diff_text="",
        file_snapshots={"pedacito/rank.py": "B"}, scores=_scores(0.7))
    snap = archive.cumulative_snapshots("cand-b")
    assert snap["pedacito/select.py"] == "A"
    assert snap["pedacito/rank.py"] == "B"


# ---------------------------------------------------------------------------
# Pareto frontier
# ---------------------------------------------------------------------------

def _pareto_cand(cid, acc, cost):
    return {"candidate_id": cid,
            "scores": {"pooled_criterion_pass_rate": acc,
                       "mean_prompt_tokens": cost}}


def test_compute_pareto_frontier_keeps_smaller_context_wins():
    cands = [
        _pareto_cand("A", 0.8, 100),
        _pareto_cand("B", 0.8, 80),    # dominates A (same acc, cheaper)
        _pareto_cand("C", 0.9, 120),   # highest accuracy
        _pareto_cand("D", 0.7, 50),    # cheapest, kept despite lowest acc
    ]
    frontier = ev.compute_pareto_frontier(cands)
    ids = {c["candidate_id"] for c in frontier}
    assert ids == {"B", "C", "D"}


def test_compute_pareto_frontier_empty_and_missing_metrics():
    assert ev.compute_pareto_frontier([]) == []
    assert ev.compute_pareto_frontier(None) == []
    frontier = ev.compute_pareto_frontier([{"candidate_id": "x", "scores": {}}])
    assert [c["candidate_id"] for c in frontier] == ["x"]


# ---------------------------------------------------------------------------
# propose_and_evaluate: rejections and promotion
# ---------------------------------------------------------------------------

def _proposer(changed_files):
    def propose(ws, parent, *, rng, iteration):
        return {"mechanism": "test", "changed_files": dict(changed_files)}
    return propose


def test_propose_rejects_security_locked_mutation(tmp_path):
    root = _fixture_root(tmp_path)
    archive = ev.EvolutionArchive(root)
    archive.init_run("retrieval", _scores(0.5))
    cfg = ev.EvolutionConfig(track="retrieval", use_worktree=False)
    parent = archive.load_candidate("baseline")

    result = ev.propose_and_evaluate(
        root, parent, cfg, archive,
        propose_fn=_proposer({"pedacito/security.py": "x = 1"}),
        iteration=0)
    assert result is None
    statuses = [m["status"] for m in archive.list_candidates()]
    assert "rejected_security" in statuses
    # the root is never mutated during evaluation
    assert not (root / "pedacito" / "security.py").exists()


def test_propose_rejects_off_track_mutation(tmp_path):
    root = _fixture_root(tmp_path)
    archive = ev.EvolutionArchive(root)
    archive.init_run("retrieval", _scores(0.5))
    cfg = ev.EvolutionConfig(track="retrieval", use_worktree=False)
    parent = archive.load_candidate("baseline")
    result = ev.propose_and_evaluate(
        root, parent, cfg, archive,
        propose_fn=_proposer({"pedacito/verify.py": "x = 1"}), iteration=0)
    assert result is None
    assert "rejected_track" in [m["status"] for m in archive.list_candidates()]


def test_propose_rejects_too_many_files(tmp_path):
    root = _fixture_root(tmp_path)
    archive = ev.EvolutionArchive(root)
    archive.init_run("retrieval", _scores(0.5))
    cfg = ev.EvolutionConfig(track="retrieval", use_worktree=False, max_files=1)
    parent = archive.load_candidate("baseline")
    result = ev.propose_and_evaluate(
        root, parent, cfg, archive,
        propose_fn=_proposer({"pedacito/select.py": "a", "pedacito/rank.py": "b"}),
        iteration=0)
    assert result is None
    assert "rejected_mechanism" in [m["status"] for m in archive.list_candidates()]


def test_propose_promotes_on_min_delta(tmp_path):
    root = _fixture_root(tmp_path)
    archive = ev.EvolutionArchive(root)
    archive.init_run("retrieval", _scores(0.5))
    cfg = ev.EvolutionConfig(track="retrieval", use_worktree=False,
                             min_delta=0.02)
    parent = archive.load_candidate("baseline")

    def better_evaluator(ws, meta):
        return _scores(1.0)

    result = ev.propose_and_evaluate(
        root, parent, cfg, archive,
        propose_fn=_proposer({"pedacito/select.py": "def select(x):\n    return x[:3]\n"}),
        evaluate_fn=better_evaluator, iteration=0)
    assert result is not None
    assert result["meta"]["status"] == "promoted"
    assert result["meta"]["promoted"] is True
    assert result["comparison"]["delta"] >= cfg.min_delta
    assert "pedacito/select.py" in result["meta"]["changed_files"]
    # the root file is unchanged; the candidate lives only in the archive
    assert (root / "pedacito" / "select.py").read_text(
        encoding="utf-8") == "def select(candidates):\n    return candidates\n"


# ---------------------------------------------------------------------------
# run_evolution end-to-end
# ---------------------------------------------------------------------------

def test_run_evolution_end_to_end(tmp_path):
    root = _fixture_root(tmp_path)
    cfg = ev.EvolutionConfig(track="retrieval", max_iterations=3,
                             population_size=2, use_worktree=False, seed=5)

    def propose(ws, parent, *, rng, iteration):
        rel = "pedacito/select.py" if iteration % 2 == 0 else "pedacito/rank.py"
        path = ws / rel
        old = path.read_text(encoding="utf-8") if path.is_file() else ""
        return {"mechanism": f"m{iteration}",
                "changed_files": {rel: old + f"\n# iter {iteration}\n"}}

    def evaluate(ws, meta):
        n = len(meta.get("changed_files") or {})
        return _scores(0.5 + 0.1 * n)

    result = ev.run_evolution(root, cfg=cfg, propose_fn=propose,
                              evaluate_fn=evaluate)
    assert result["run_id"].startswith("ev_")
    assert result["track"] == "retrieval"
    assert "baseline" in result["candidates"]
    archive = ev.EvolutionArchive(root, run_id=result["run_id"])
    # every candidate is archived on disk
    for cid in archive.list_candidates():
        cand_dir = root / ".pedacito" / "evolve" / result["run_id"] / \
            "candidates" / cid["candidate_id"]
        assert (cand_dir / "meta.json").is_file()
    assert result["frontier"]


def test_run_evolution_dry_run_does_not_persist(tmp_path):
    root = _fixture_root(tmp_path)
    cfg = ev.EvolutionConfig(track="retrieval", max_iterations=1,
                             use_worktree=False)
    result = ev.run_evolution(root, cfg=cfg, dry_run=True)
    # the dry-run archive is a temp dir, not under the project's .pedacito/
    assert not str(result["archive_root"]).startswith(str(root))
    assert not (root / ".pedacito" / "evolve").exists()


# ---------------------------------------------------------------------------
# zero-extra-call retrieval evaluator
# ---------------------------------------------------------------------------

def test_retrieval_evaluator_makes_zero_llm_calls(tmp_path):
    root = _fixture_root(tmp_path)
    scores = ev.retrieval_evaluator(root, {"mechanism": "test",
                                           "changed_files": {}})
    assert scores["llm_calls"] == 0
    assert scores["zero_extra_calls"] is True
    assert "pooled_criterion_pass_rate" in scores
    assert "all_pass_rate" in scores
    assert "hallucination_gated_all_pass_rate" in scores
    assert "token_costs" in scores
    assert "transfer_matrix" in scores


def test_offline_evaluator_flags_syntax_errors(tmp_path):
    root = _fixture_root(tmp_path)
    scores = ev.retrieval_evaluator(
        root, {"mechanism": "broken",
               "changed_files": {"pedacito/select.py": "def ("}})
    assert scores["syntax_errors"], scores["syntax_errors"]
    assert scores["pooled_criterion_pass_rate"] == 0.0


# ---------------------------------------------------------------------------
# promote_candidate
# ---------------------------------------------------------------------------

def test_promote_candidate_dry_run_then_apply(tmp_path):
    root = _fixture_root(tmp_path)
    archive = ev.EvolutionArchive(root)
    archive.init_run("retrieval", _scores(0.5))
    new_content = "def select(candidates):\n    return candidates[:1]\n"
    archive.record_candidate(
        "cand-good", parent_id="baseline", mechanism="retrieval-order",
        changed_files=["pedacito/select.py"],
        diff_text="", file_snapshots={"pedacito/select.py": new_content},
        scores=_scores(1.0), status="promoted", promoted=True)

    dry = ev.promote_candidate(root, archive.run_id, "cand-good", dry_run=True)
    assert dry["ok"] is True and dry["dry_run"] is True
    assert "pedacito/select.py" in dry["changed_files"]
    assert "return candidates[:1]" in dry["diff"]
    # dry run does not write
    assert (root / "pedacito" / "select.py").read_text(
        encoding="utf-8") == "def select(candidates):\n    return candidates\n"

    applied = ev.promote_candidate(root, archive.run_id, "cand-good",
                                   dry_run=False)
    assert applied["ok"] is True and applied["dry_run"] is False
    assert (root / "pedacito" / "select.py").read_text(
        encoding="utf-8") == new_content


def test_promote_reverifies_security_lock(tmp_path):
    root = _fixture_root(tmp_path)
    archive = ev.EvolutionArchive(root)
    archive.init_run("retrieval", _scores(0.5))
    # A candidate that (tampered) carries a locked path must refuse on promote.
    archive.record_candidate(
        "cand-evil", parent_id="baseline", mechanism="evil",
        changed_files=["pedacito/security.py"], diff_text="",
        file_snapshots={"pedacito/security.py": "x = 1"},
        scores=_scores(1.0), status="promoted", promoted=True)
    result = ev.promote_candidate(root, archive.run_id, "cand-evil",
                                  dry_run=False)
    assert result["ok"] is False
    assert "locked" in result["reason"] or "security" in result["reason"]
    assert not (root / "pedacito" / "security.py").exists()


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------

def test_evolve_cli_parses_all_subcommands():
    from pedacito.cli.parser import build_parser
    parser = build_parser(lang="en")
    args = parser.parse_args(["evolve", "run", "--track", "harness",
                              "--iterations", "3", "--population", "2",
                              "--min-delta", "0.05", "--json"])
    assert args.evolve_action == "run"
    assert args.track == "harness"
    assert args.iterations == 3
    assert args.population == 2
    assert args.min_delta == 0.05
    assert parser.parse_args(["evolve", "status"]).evolve_action == "status"
    assert parser.parse_args(["evolve", "frontier"]).evolve_action == "frontier"
    assert parser.parse_args(
        ["evolve", "inspect", "baseline"]).candidate_id == "baseline"
    assert parser.parse_args(
        ["evolve", "promote", "c", "--apply"]).apply is True


def test_evolve_is_registered_and_dispatches_offline(tmp_path, monkeypatch):
    from pedacito.cli import registry
    assert registry.COMMAND_HANDLERS["evolve"] == ("cmd_tools", "_cmd_evolve")
    assert "evolve" in registry.LIGHT_COMMANDS

    from pedacito.cli import dispatch
    monkeypatch.chdir(tmp_path)
    # No run yet: status exits 1 cleanly (offline, no config/model).
    assert dispatch.main(["evolve", "status"]) == 1
    # inspect of a missing run also fails cleanly
    assert dispatch.main(["evolve", "inspect", "baseline"]) == 1


def test_evolve_min_delta_rejects_nonfinite():
    from pedacito.cli.parser import build_parser
    parser = build_parser()
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["evolve", "run", "--min-delta", "nan"])
    assert exc.value.code == 2
