"""WP-5205 model adaptation: trace insights, the eval-gated prompt/skill
optimizer, capability-tier skills, and the `pdc tune` CLI.

Hermetic and offline: synthetic trajectory JSON, tmp project roots,
monkeypatched user-config/state dirs, scripted clients and injected eval
functions. No network and no live model server. The security contract under
test: zero runtime code mutation (only .md/.txt under .pedacito/skills/ or
.pedacito/prompts/), dry-run by default, --apply consent, and the statistical
dev/holdout gate.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import adaptation, skills  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito.cli import main  # noqa: E402
from pedacito.config import Config  # noqa: E402


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "home" / "config.toml")
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    (tmp_path / "home").mkdir()
    for key in list(__import__("os").environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)
    return tmp_path / "home"


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    return root


def _trace(root, stamp, messages, started=None):
    d = root / ".pedacito" / "trajectories"
    d.mkdir(parents=True, exist_ok=True)
    payload = {"metadata": {"started_at": started or f"2026-01-{stamp}T00:00:00+00:00"},
               "messages": messages}
    p = d / f"202601{stamp}T000000Z_{stamp}.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def _insight(category="edit_mismatch", count=2, files=("app.py",)):
    return adaptation.TraceInsight(category, count, tuple(files),
                                   adaptation._RULES[category])


# ----------------------------------------------------------- analyze_traces

def test_analyze_missing_dir_and_zero_cap(proj):
    assert adaptation.analyze_traces(proj) == []
    _trace(proj, "01", [{"role": "tool", "content": "SyntaxError: invalid syntax"}])
    assert adaptation.analyze_traces(proj, max_traces=0) == []


def test_analyze_categories_counts_and_samples(proj):
    msgs = [
        {"role": "user", "content": "fix app.py"},
        {"role": "tool", "content": "app.py: search block not found -- it must match"},
        {"role": "tool", "content": "ModuleNotFoundError: No module named x (app.py)"},
        {"role": "tool", "content": "SyntaxError: invalid syntax (app.py, line 3)"},
        {"role": "tool", "content": "command timed out after 120s"},
    ]
    _trace(proj, "01", msgs)
    insights = adaptation.analyze_traces(proj)
    cats = {i.category for i in insights}
    assert {"edit_mismatch", "import_error", "syntax_error", "timeout"} <= cats
    by = {i.category: i for i in insights}
    assert by["edit_mismatch"].count == 1
    assert "app.py" in by["edit_mismatch"].sample_files
    assert by["edit_mismatch"].suggested_rule
    # descending count, then category name
    keys = [(-i.count, i.category) for i in insights]
    assert keys == sorted(keys)


def test_analyze_tool_loop_needs_three_repeats(proj):
    step = json.dumps({"action": "read", "file": "app.py"})
    two = [{"role": "assistant", "content": step}] * 2
    three = [{"role": "assistant", "content": step}] * 3
    _trace(proj, "01", two)
    assert all(i.category != "tool_loop" for i in adaptation.analyze_traces(proj))
    _trace(proj, "02", three)
    loops = [i for i in adaptation.analyze_traces(proj) if i.category == "tool_loop"]
    assert loops and loops[0].count >= 1


def test_analyze_newest_max_traces_and_invalid_skipped(proj):
    _trace(proj, "01", [{"role": "tool", "content": "SyntaxError: invalid syntax"}])
    _trace(proj, "02", [{"role": "tool", "content": "ImportError: cannot import name"}])
    bad = proj / ".pedacito" / "trajectories" / "20260103T000000Z_bad.json"
    bad.write_text("{not json", encoding="utf-8")
    newest = adaptation.analyze_traces(proj, max_traces=1)
    assert [i.category for i in newest] == ["import_error"]
    both = adaptation.analyze_traces(proj, max_traces=50)
    assert {i.category for i in both} == {"syntax_error", "import_error"}


# --------------------------------------------------------- propose_skill_diff

def test_propose_md_and_txt_targets(proj):
    ins = [_insight()]
    for target in (".pedacito/skills/tier_small.md", ".pedacito/prompts/answer.txt"):
        cand = adaptation.propose_skill_diff(ins, target, "", root=proj)
        assert cand.target_path == target
        assert cand.unified_diff.startswith(f"--- {target}")
        assert f"+++ {target}" in cand.unified_diff
        assert "@@" in cand.unified_diff
        assert cand.candidate_id.startswith("tune_")
        assert cand.rationale


@pytest.mark.parametrize("bad", [
    ".pedacito/skills/evil.py",
    ".pedacito/skills/evil.js",
    ".pedacito/skills/noext",
    "outside.md",
    "docs/notes.md",
    "../escape.md",
    ".pedacito/skills/../../escape.md",
    ".pedacito/skills/id_rsa.md",
    ".pedacito/skills/CON.md",
    "",
])
def test_propose_refuses_unsafe_targets(proj, bad):
    with pytest.raises((ValueError, Exception)):
        adaptation.propose_skill_diff([_insight()], bad, "", root=proj)


def test_propose_refuses_absolute_escape(proj):
    with pytest.raises((ValueError, Exception)):
        adaptation.propose_skill_diff([_insight()], "/etc/passwd.md", "", root=proj)


def test_propose_empty_insights_empty_diff(proj):
    cand = adaptation.propose_skill_diff([], ".pedacito/skills/x.md", "", root=proj)
    assert cand.unified_diff == ""


def test_propose_tier_frontmatter_and_append(proj):
    cand = adaptation.propose_skill_diff([_insight()], ".pedacito/skills/tier_small.md",
                                         "", root=proj, tier="small")
    assert "+tiers: small" in cand.unified_diff
    existing = "# My skill\n\nSome prose.\n"
    cand2 = adaptation.propose_skill_diff([_insight()], ".pedacito/skills/x.md",
                                          existing, root=proj)
    assert "+## Tuning rules (pdc tune)" in cand2.unified_diff
    assert " Some prose." in cand2.unified_diff  # context preserved


def test_propose_idempotent_section_replace(proj):
    target = ".pedacito/skills/x.md"
    cand = adaptation.propose_skill_diff([_insight()], target, "", root=proj)
    path = adaptation.apply_candidate(cand, proj)
    first = path.read_text(encoding="utf-8")
    cand2 = adaptation.propose_skill_diff([_insight()], target, first, root=proj)
    # same rules already present -> no change proposed
    assert cand2.unified_diff == ""


# ----------------------------------------------------------- apply_candidate

def test_apply_roundtrip_atomic(proj):
    cand = adaptation.propose_skill_diff([_insight()], ".pedacito/skills/x.md",
                                         "", root=proj)
    path = adaptation.apply_candidate(cand, proj)
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "## Tuning rules (pdc tune)" in text
    assert path.as_posix().endswith(".pedacito/skills/x.md")


def test_apply_refuses_stale_context(proj):
    target = ".pedacito/skills/x.md"
    cand = adaptation.propose_skill_diff([_insight()], target, "original\n", root=proj)
    p = proj / target
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("changed since proposal\n", encoding="utf-8")
    with pytest.raises(ValueError):
        adaptation.apply_candidate(cand, proj)


def test_apply_masks_secret(proj):
    secret = "sk-proj-abcdefghijklmnopqrstuvwx"
    existing = f'API_KEY = "{secret}"\n'
    target = ".pedacito/skills/x.md"
    p = proj / target
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(existing, encoding="utf-8")
    cand = adaptation.propose_skill_diff([_insight()], target, existing, root=proj)
    path = adaptation.apply_candidate(cand, proj)
    assert secret not in path.read_text(encoding="utf-8")


def test_apply_refuses_py_and_empty_diff(proj):
    py = adaptation.PromptCandidate("id", ".pedacito/skills/x.py", "@@ -0,0 +1 @@\n+x\n", "r")
    with pytest.raises((ValueError, Exception)):
        adaptation.apply_candidate(py, proj)
    empty = adaptation.PromptCandidate("id", ".pedacito/skills/x.md", "", "r")
    with pytest.raises(ValueError):
        adaptation.apply_candidate(empty, proj)


# ------------------------------------------------------- symlink/junction guard

def _make_symlink(link, target):
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")


def test_validate_target_refuses_symlink_to_py(proj):
    # A symlink `.pedacito/skills/tune.md -> ../../app.py` stays inside the
    # project but resolves to a `.py` file: the optimizer must refuse it.
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    skills = proj / ".pedacito" / "skills"
    skills.mkdir(parents=True)
    _make_symlink(skills / "tune.md", "../../app.py")
    with pytest.raises((ValueError, Exception)):
        adaptation.propose_skill_diff([_insight()], ".pedacito/skills/tune.md",
                                      "", root=proj)
    with pytest.raises((ValueError, Exception)):
        adaptation._validate_target(".pedacito/skills/tune.md", root=proj)


def test_validate_target_refuses_intermediate_symlink(proj):
    # `.pedacito/skills` itself is a symlink: every component under .pedacito/
    # must be rejected, not just the final file.
    outside = proj.parent / "outside_skills"
    outside.mkdir(exist_ok=True)
    (outside / "tune.md").write_text("# ok\n", encoding="utf-8")
    ped = proj / ".pedacito"
    ped.mkdir(parents=True, exist_ok=True)
    _make_symlink(ped / "skills", outside)
    with pytest.raises((ValueError, Exception)):
        adaptation._validate_target(".pedacito/skills/tune.md", root=proj)


# --------------------------------------------------------- evaluate_candidate

def _cand():
    return adaptation.PromptCandidate("id", ".pedacito/skills/x.md", "diff", "r")


def test_gate_accepts_dev_improvement_holdout_flat():
    dev = lambda v: [True] * 8 if v == "candidate" else [True] * 5 + [False] * 3
    hold = lambda v: [True] * 4
    res = adaptation.evaluate_candidate(_cand(), dev, hold, min_delta=0.05)
    assert res.accepted
    assert res.candidate_pass_rate > res.baseline_pass_rate
    assert res.holdout_pass_rate == 1.0
    assert 0.0 <= res.p_value_or_margin <= 1.0


def test_gate_rejects_dev_below_delta():
    dev = lambda v: 0.60 if v == "candidate" else 0.58
    hold = lambda v: 0.9
    res = adaptation.evaluate_candidate(_cand(), dev, hold, min_delta=0.05)
    assert not res.accepted
    assert "below min_delta" in res.reason


def test_gate_rejects_holdout_regression():
    dev = lambda v: 1.0 if v == "candidate" else 0.5
    hold = lambda v: 0.7 if v == "candidate" else 0.9
    res = adaptation.evaluate_candidate(_cand(), dev, hold)
    assert not res.accepted
    assert "holdout" in res.reason


def test_gate_min_delta_boundary_and_float_rates():
    dev = lambda v: 0.65 if v == "candidate" else 0.60
    hold = lambda v: 0.8
    res = adaptation.evaluate_candidate(_cand(), dev, hold, min_delta=0.05)
    assert res.accepted  # 0.05 delta meets the default exactly (float epsilon)


def test_gate_mcnemar_margin():
    # all discordant pairs improve -> small p; symmetric -> p == 1.0
    dev_imp = lambda v: [True] * 6 if v == "candidate" else [False] * 6
    res = adaptation.evaluate_candidate(_cand(), dev_imp, lambda v: [True])
    assert res.p_value_or_margin < 0.05
    dev_sym = lambda v: [True, False] if v == "candidate" else [False, True]
    res2 = adaptation.evaluate_candidate(_cand(), dev_sym, lambda v: [True],
                                         min_delta=0.0)
    assert res2.p_value_or_margin == pytest.approx(1.0)


def test_gate_eval_error_fails_closed():
    def boom(v):
        raise RuntimeError("server down")
    res = adaptation.evaluate_candidate(_cand(), boom, lambda v: [True])
    assert not res.accepted
    assert "evaluation failed" in res.reason


@pytest.mark.parametrize("bad", [-0.1, float("nan"), float("inf"), "x"])
def test_gate_bad_min_delta_raises(bad):
    with pytest.raises(ValueError):
        adaptation.evaluate_candidate(_cand(), lambda v: 1.0, lambda v: 1.0,
                                      min_delta=bad)


# ------------------------------------------------------- make_eval_functions

def test_make_eval_functions_split_and_variant(proj, monkeypatch):
    from pedacito import benchmarks, evalrun
    calls = []

    def fake_run(task, cfg, client, *, files, extra_skill_text=None, workdir=None):
        calls.append((task.id, extra_skill_text))
        return {"passed": extra_skill_text is not None}

    monkeypatch.setattr(benchmarks, "run_rubric_task", fake_run)
    cand = adaptation.PromptCandidate("id", ".pedacito/skills/x.md",
                                      "@@ -0,0 +1 @@\n+rule one\n", "r")
    dev, hold = adaptation.make_eval_functions(Config(), object(), cand)
    assert all(x is False for x in dev("baseline"))
    calls.clear()
    dev_cand = dev("candidate")
    hold_cand = hold("candidate")
    assert all(x is True for x in dev_cand)
    assert all(x is True for x in hold_cand)
    ids = [c[0] for c in calls]
    assert len(ids) == len(set(ids))  # dev + holdout partition the corpus once
    assert set(ids) == {t.id for t in evalrun.TASKS}


# --------------------------------------------------------- capability tiers

def test_parse_tiers_formats():
    assert skills._parse_tiers("[tiny, small]") == ("tiny", "small")
    assert skills._parse_tiers("tiny, small") == ("tiny", "small")
    assert skills._parse_tiers("hosted") == ("hosted",)
    assert skills._parse_tiers("") == ()
    assert skills._parse_tiers("[bogus, tiny]") == ("tiny",)


def _skill(root, name, tiers, trigger="deploy"):
    d = root / ".pedacito" / "skills"
    d.mkdir(parents=True, exist_ok=True)
    tier_line = f"tiers: {tiers}\n" if tiers else ""
    (d / f"{name}.md").write_text(
        f"---\nname: {name}\ndescription: d\ntriggers: {trigger}\n{tier_line}---\n\n1. step\n",
        encoding="utf-8")


def test_select_skills_tier_filter(proj):
    _skill(proj, "small-only", "tiny, small")
    _skill(proj, "hosted-only", "hosted")
    _skill(proj, "universal", "")
    small = SimpleNamespace(use_skills=True, active_tier="small", tier="")
    names = {s["name"] for s in skills.select_skills(proj, "deploy now", small, limit=10)}
    assert names == {"small-only", "universal"}
    hosted = SimpleNamespace(use_skills=True, active_tier="hosted", tier="")
    names = {s["name"] for s in skills.select_skills(proj, "deploy now", hosted, limit=10)}
    assert names == {"hosted-only", "universal"}
    # no tier set -> everything applies
    names = {s["name"] for s in skills.select_skills(proj, "deploy now", None, limit=10)}
    assert names == {"small-only", "hosted-only", "universal"}
    # explicit override
    names = {s["name"] for s in skills.select_skills(proj, "deploy now", None, limit=10, tier="hosted")}
    assert names == {"hosted-only", "universal"}


def test_catalog_tier_filter(proj):
    _skill(proj, "small-only", "tiny, small")
    _skill(proj, "hosted-only", "hosted")
    small = SimpleNamespace(use_skills=True, active_tier="small", tier="")
    block = skills.catalog(proj, small, limit=10000)
    assert "small-only" in block and "hosted-only" not in block


def test_save_skill_with_tiers_and_load_ignores_tier(proj):
    p = skills.save_skill(proj, name="tiered", description="d",
                          triggers=["deploy"], body="1. step", tiers=["small"])
    assert "tiers: small" in p.read_text(encoding="utf-8")
    hosted = SimpleNamespace(use_skills=True, active_tier="hosted", tier="")
    assert skills.select_skills(proj, "deploy", hosted) == []
    # explicit load works regardless of tier
    text, info = skills.load(proj, hosted, "tiered")
    assert info is not None and text.startswith("SKILL tiered")
    with pytest.raises(ValueError):
        skills.save_skill(proj, name="bad", description="d", triggers=["x"],
                          body="1. s", tiers=["bogus"])


# ------------------------------------------------------------------ CLI tune

def _cli_proj(proj, monkeypatch):
    monkeypatch.chdir(proj)
    _trace(proj, "01", [{"role": "tool", "content": "app.py: search block not found"}])
    return proj


def test_cli_tune_dry_run_no_write(proj, monkeypatch, capsys):
    _cli_proj(proj, monkeypatch)
    assert main(["tune", ".", "--from-traces"]) == 0
    out = capsys.readouterr().out
    assert "edit_mismatch" in out and "--- .pedacito/skills/tune_rules.md" in out
    assert not (proj / ".pedacito" / "skills" / "tune_rules.md").exists()


def test_cli_tune_apply_writes(proj, monkeypatch, capsys):
    _cli_proj(proj, monkeypatch)
    assert main(["tune", ".", "--from-traces", "--apply", "--tier", "small"]) == 0
    assert (proj / ".pedacito" / "skills" / "tier_small.md").is_file()
    assert "Wrote tuned skill" in capsys.readouterr().out


def test_cli_tune_json(proj, monkeypatch, capsys):
    _cli_proj(proj, monkeypatch)
    assert main(["tune", ".", "--from-traces", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["insights"][0]["category"] == "edit_mismatch"
    assert payload["candidate"]["target_path"] == ".pedacito/skills/tune_rules.md"
    assert payload["applied"] is False


def test_cli_tune_needs_from_traces_and_bad_tier(proj, monkeypatch, capsys):
    monkeypatch.chdir(proj)
    assert main(["tune", "."]) == 2
    assert main(["tune", ".", "--from-traces", "--tier", "bogus"]) == 2
    assert "Unknown tier" in capsys.readouterr().err


def test_cli_tune_no_traces_message(proj, monkeypatch, capsys):
    monkeypatch.chdir(proj)
    assert main(["tune", ".", "--from-traces"]) == 0
    assert "No trajectory insights" in capsys.readouterr().out


def _opt_cfg(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('base_url = "http://127.0.0.1:9/v1"\nmodel = "m"\nvram_gb = 8\n',
                 encoding="utf-8")
    return p


def test_cli_tune_optimize_rejected_no_write(proj, monkeypatch, capsys, tmp_path):
    _cli_proj(proj, monkeypatch)
    monkeypatch.setattr(adaptation, "make_eval_functions",
                        lambda *a, **k: (lambda v: 0.5, lambda v: 0.5))
    from pedacito import llm as llm_mod
    monkeypatch.setattr(llm_mod, "LLMClient", lambda cfg: object())
    cfgfile = _opt_cfg(tmp_path)
    code = main(["tune", ".", "--from-traces", "--optimize", "--apply",
                 "--config", str(cfgfile)])
    assert code == 1
    assert not (proj / ".pedacito" / "skills" / "tune_rules.md").exists()
    assert "rejected" in capsys.readouterr().out.lower()


def test_cli_tune_optimize_accepted_apply(proj, monkeypatch, capsys, tmp_path):
    _cli_proj(proj, monkeypatch)
    monkeypatch.setattr(adaptation, "make_eval_functions",
                        lambda *a, **k: (lambda v: 1.0 if v == "candidate" else 0.5,
                                         lambda v: 0.9))
    from pedacito import llm as llm_mod
    monkeypatch.setattr(llm_mod, "LLMClient", lambda cfg: object())
    cfgfile = _opt_cfg(tmp_path)
    code = main(["tune", ".", "--from-traces", "--optimize", "--apply",
                 "--config", str(cfgfile), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["evaluation"]["accepted"] is True
    assert payload["applied"] is True
    assert (proj / ".pedacito" / "skills" / "tune_rules.md").is_file()