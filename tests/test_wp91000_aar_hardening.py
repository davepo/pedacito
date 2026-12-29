"""WP-91000: v0.9.9 AAR hardening regression pins (Slice 1C).

One targeted test per Plan-01 checklist item:

* ``pdc setup --dry-run`` never recommends 30B+ by default without fit
  filtering/warning; the default pick is the largest fitting <=20B entry.
* Honest RAM-vs-VRAM fit labels in ``setup_wizard._annotate_fit_and_install``
  and ``discovery.model_fit_classification`` (a RAM budget never says
  "Fits VRAM").
* ``pdc models scan --yes`` skips ``too_large`` models (selection, default,
  calibration) instead of loading them onto VRAM/RAM.
* A failed 4B edit is never printed as ``[ok] ... reconciled``; internal
  jargon ("no-progress lease", "coverage clause") is gone from user copy.
* Calibration progress is surfaced; the KV-cache spill warning carries
  concrete actionable remediation.
* Coverage follow-up guard: newly created files (``pre_bytes is None``) roll
  back by unlink, the ``atomic_edits`` WAL is recovered, symbol renames get
  conservative handling, and ``_refresh_followup_gathered`` has a direct
  unit test.
* ``strict_cost_budget`` reasoning: OpenAI-compat ``reasoning_effort``
  profiles bill reasoning inside ``max_tokens`` (``out_cap`` is the bound,
  no false ``reasoning:budget_unknown``), while separate-thinking-budget
  providers stay conservative.
* The ``--protect-config`` Landlock browser fallback never calls
  ``webbrowser.open`` from the confined process; it prints a clickable URL.
* 7-locale parity for the new WP-91000 keys.
* GUI/TUI fit-badge labels distinguish RAM basis from VRAM basis.
* Docs mention the ``.pedacito/`` and ``.git/info/exclude`` side effects.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    billing, discovery, index as index_mod, isolation, journal, modelcard,
    setup_wizard,
)
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Result  # noqa: E402
from pedacito.setup_wizard import (  # noqa: E402
    HardwareProbe,
    ModelRecommendation,
    recommend_models,
    run_setup,
)

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
LOCALE_NAMES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")


def _cfg(**kw) -> Config:
    c = Config()
    c.log_sessions = False
    c.log_events = False
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _agent_at(tmp_path: Path, tree: dict[str, str]):
    """Hermetic Agent over a tiny tree (same shape as the hunt sweeps)."""
    for rel, text in tree.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = _cfg(backup=False)
    idx = index_mod.build([str(tmp_path)], cfg, root=tmp_path,
                          summarise=False, verbose=False)
    return Agent(idx, None, cfg), cfg, idx


def _hw(*, ram: float = 16.0, vram=None, vram_source: str = "unknown",
        runtimes=("ollama",)) -> HardwareProbe:
    return HardwareProbe("linux", "x86_64", ram, vram, vram_source, 200.0,
                         tuple(runtimes), ())


# ===========================================================================
# Onboarding: setup --dry-run fit filtering (Plan-01 item 1)
# ===========================================================================

def test_recommend_models_never_offers_30b_plus_on_small_ram():
    # 16 GB RAM, no VRAM: the large tier (27B/30B, min 32 GB RAM) must be
    # filtered out by the coarse minimum AND the real weight fit check.
    recs = recommend_models(_hw(ram=16.0, vram=None))
    assert recs, "a fitting recommendation must exist on 16 GB RAM"
    for rec in recs:
        info = setup_wizard.model_fit_info(
            rec.model_id, vram_gb=0, ram_gb=16.0)
        total = float(info.get("total_params_b") or 0.0)
        assert total <= 20.0, f"{rec.model_id} is a {total:.0f}B model"
        assert info.get("fits") is not False


def test_default_recommendation_prefers_largest_fitting_small_model():
    recs = recommend_models(_hw(ram=16.0, vram=None))
    default = setup_wizard._default_recommendation(
        recs, vram_gb=None, ram_gb=16.0)
    assert default is not None
    info = setup_wizard.model_fit_info(default.model_id, vram_gb=0,
                                       ram_gb=16.0)
    assert float(info.get("total_params_b") or 0.0) <= 20.0
    assert info.get("fits") is not False
    # The synthetic catalog case: even when a large tier is present, the
    # default never lands on a 30B+ entry while a fitting small one exists.
    large = ModelRecommendation(
        tier="large", model_id="qwen2.5-coder:32b-instruct-q4_K_M",
        runtime="ollama", quant="Q4_K_M", context_tokens=32768,
        license="Apache-2.0", expected_tok_s="2-8 tok/s",
        min_vram_gb=18.0, min_ram_gb=32.0, reason="large")
    small = next(r for r in recs if r.tier == "small")
    picked = setup_wizard._default_recommendation(
        (small, large), vram_gb=None, ram_gb=16.0)
    assert picked is small


def test_recommend_configuration_exposes_warnings_and_fitting_default():
    cfg_payload = setup_wizard.recommend_configuration(
        _hw(ram=16.0, vram=None), runtime="ollama")
    assert isinstance(cfg_payload.get("warnings"), list)
    recommended = cfg_payload["recommended"]
    info = recommended.get("fit_info") or {}
    assert float(info.get("total_params_b") or 0.0) <= 20.0
    assert recommended.get("fits") is not False
    for warning in cfg_payload["warnings"]:
        assert str(warning).lower().startswith("warning")


def _isolate_probe(monkeypatch, *, ram: float, vram=None,
                   runtimes=("ollama",)):
    from pedacito import profiler
    monkeypatch.setattr(profiler, "snapshot",
                        lambda *a, **k: {
                            "platform": "linux", "os_name": "linux",
                            "ram_gb": ram, "vram_gb": vram,
                            "vram_source": "unknown",
                            "disk_free_gb": 200.0,
                        })
    monkeypatch.setattr(discovery, "discover_servers",
                        lambda *a, **k: [])

    def fake_which(name):
        return f"/usr/bin/{name}" if name in runtimes else None

    import shutil as _shutil
    monkeypatch.setattr(_shutil, "which", fake_which)
    monkeypatch.setattr(setup_wizard, "detect_installed_models",
                        lambda **k: ())
    monkeypatch.setattr(setup_wizard, "_find_running_server",
                        lambda hw, rt, model="": {})


def test_setup_dry_run_reports_fitting_recommendation_and_warnings(
        monkeypatch, tmp_path):
    _isolate_probe(monkeypatch, ram=8.0, vram=None)
    res = run_setup(dry_run=True, config_path=tmp_path / "config.toml",
                    root=tmp_path, practice=False, skip_smoke=True)
    assert res["ok"] is True and res["dry_run"] is True
    assert res["config"]["written"] is False
    rec = res.get("recommendation") or {}
    chosen = str(rec.get("model") or res.get("selected", {}).get("model")
                   or "")
    if chosen:
        info = setup_wizard.model_fit_info(chosen, vram_gb=0, ram_gb=8.0)
        assert float(info.get("total_params_b") or 0.0) <= 20.0
    assert isinstance(res.get("warnings"), list)


# ===========================================================================
# Honest RAM vs VRAM fit labels (Plan-01 item 1)
# ===========================================================================

def test_model_fit_classification_ram_basis_never_claims_vram():
    small = discovery.model_fit_classification(
        model_id="qwen2.5-coder:3b", size_gb=2.0, vram_gb=0, ram_gb=16)
    assert small["fit_basis"] == "ram"
    assert small["fit_label"] == "Fits RAM"
    tight = discovery.model_fit_classification(
        model_id="qwen2.5-coder:14b", size_gb=6.8, vram_gb=0, ram_gb=16)
    assert tight["fit_basis"] == "ram"
    assert tight["classification"] == "tight"
    assert tight["fit_label"] == "Tight in RAM"
    overflow = discovery.model_fit_classification(
        model_id="qwen2.5-coder:32b-instruct-q4_K_M", size_gb=20.0,
        vram_gb=0, ram_gb=16)
    assert overflow["classification"] == "too_large"
    assert overflow["fit_label"] == "Too large for RAM"
    vram = discovery.model_fit_classification(
        model_id="qwen2.5-coder:3b", size_gb=2.0, vram_gb=8, ram_gb=16)
    assert vram["fit_basis"] == "vram"
    assert vram["fit_label"] == "Fits VRAM"


def test_annotate_model_record_ram_basis_labels_are_honest():
    rec = discovery.annotate_model_record(
        {"id": "qwen2.5-coder:3b", "size_gb": 2.0}, installed=False,
        vram_gb=0, ram_gb=16)
    assert rec["fit_basis"] == "ram"
    assert rec["fit_label"] == "Fits RAM"
    assert rec["fit_info"]["fit_label"] == "Fits RAM"


def test_annotate_fit_and_install_ram_basis_is_honest():
    # A RAM-only budget must badge "Fits RAM" / "Tight in RAM", never
    # "Fits VRAM" (WP-91000 P1: honest RAM vs VRAM labels).
    rec = {"model_id": "qwen2.5-coder:3b", "size_gb": 2.0}
    out = setup_wizard._annotate_fit_and_install(
        dict(rec), _hw(ram=16.0, vram=None), installed=False)
    assert out["fit_basis"] == "ram"
    assert out["fit_label"] == "Fits RAM"
    assert "VRAM" not in out["fit_label"]
    big = {"model_id": "qwen2.5-coder:32b-instruct-q4_K_M", "size_gb": 20.0}
    out_big = setup_wizard._annotate_fit_and_install(
        dict(big), _hw(ram=16.0, vram=None), installed=False)
    assert out_big["fit_class"] == "too_large"
    assert out_big["fit_basis"] == "ram"
    # 1A's RAM-honest overflow label: never "Too large for VRAM" on a
    # RAM-only budget.
    assert out_big["fit_label"] == "Too large for RAM"


# ===========================================================================
# models scan --yes skips too_large (Plan-01 item 1)
# ===========================================================================

def _too_large_model(mid: str = "some-27b-model") -> dict:
    return {"id": mid, "base_url": "http://127.0.0.1:11434/v1",
            "fit_class": "too_large", "fits": False}


def test_filter_too_large_splits_safe_and_skipped(capsys):
    from pedacito.cli import cmd_models
    safe = {"id": "qwen2.5-coder:3b", "fit_class": "fits"}
    big = _too_large_model()
    kept, skipped = cmd_models._filter_too_large(
        [safe, big], context="Ollama")
    assert kept == [safe]
    assert skipped == [big]
    err = capsys.readouterr().err
    assert "some-27b-model" in err
    assert "too large" in err.lower()


def test_scan_calibrate_never_loads_too_large_models(monkeypatch, capsys):
    from pedacito.cli import cmd_models
    loaded = []
    monkeypatch.setattr(modelcard, "load",
                        lambda cfg: loaded.append(cfg.model) or None)
    cmd_models._scan_calibrate([_too_large_model()], quick=True)
    assert loaded == []          # too_large never reaches card/calibration
    out = capsys.readouterr()
    assert "Skipping calibration/load" in out.err
    assert "too-large" in out.out or "too large" in out.out.lower()


def test_honest_fit_label_ram_basis():
    from pedacito.cli import cmd_models
    ram_row = {"fit_class": "fits", "fit_label": "Fits VRAM",
               "fit_basis": "ram"}
    assert cmd_models._honest_fit_label(ram_row) == "Fits RAM"
    tight_row = {"fit_class": "tight", "fit_label": "Tight",
                 "fit_info": {"fit_basis": "ram"}}
    assert cmd_models._honest_fit_label(tight_row) == "Tight in RAM"
    big_row = {"fit_class": "too_large", "fit_label": "Too large for VRAM",
               "fit_basis": "ram"}
    assert cmd_models._honest_fit_label(big_row) == "Too large for RAM"
    vram_row = {"fit_class": "fits", "fit_label": "Fits VRAM",
                "fit_basis": "vram"}
    assert cmd_models._honest_fit_label(vram_row) == "Fits VRAM"


# ===========================================================================
# 4B first-edit UX: never "[ok] ... reconciled", no jargon (Plan-01 item 1)
# ===========================================================================

def test_report_never_prints_ok_or_reconciled_for_failed_blocks(capsys):
    from pedacito.loop.phases import execute_step
    ok = Result(True, "m.py", "applied", after="x")
    bad = Result(False, "m.py", "anchor not found", after="")
    execute_step._report([ok, bad], dry_run=False)
    err = capsys.readouterr().err
    assert "[FAIL]" in err
    assert "[ok " not in err
    assert "reconciled" not in err.lower()
    assert "failed 1 of 2 block(s)" in err


def test_report_single_failed_block_is_fail(capsys):
    from pedacito.loop.phases import execute_step
    execute_step._report([Result(False, "m.py", "verification failed")],
                         dry_run=False)
    err = capsys.readouterr().err
    assert "[FAIL] m.py: verification failed" in err
    assert "[ok " not in err
    assert "reconciled" not in err.lower()


def test_no_internal_jargon_in_user_copy():
    # "no-progress lease" and "coverage clause" are internal jargon; plain
    # user copy replaces them (WP-91000 P1). None may surface in locales or
    # in the edited surfaces' user-facing strings.
    for name in LOCALE_NAMES:
        cat = json.loads((LOCALES / f"{name}.json").read_text(
            encoding="utf-8"))
        for key, value in cat.items():
            text = str(value).lower()
            assert "no-progress lease" not in text, (name, key)
            assert "coverage clause" not in text, (name, key)
            assert "reconciled" not in text, (name, key)
    answer_src = (ROOT / "pedacito" / "loop" / "answer.py").read_text(
        encoding="utf-8")
    assert "unaddressed task clauses" not in answer_src
    assert "unmet task requirements" in answer_src
    gather_src = (ROOT / "pedacito" / "loop" / "gather.py").read_text(
        encoding="utf-8")
    assert "no-progress lease ran out" not in gather_src


# ===========================================================================
# Calibration progress + KV-cache spill remediation (Plan-01 item 1)
# ===========================================================================

def test_cli_calibration_progress_prints_visible_updates(capsys):
    from pedacito.cli import cmd_models
    cb = cmd_models._cli_calibration_progress("demo-model")
    cb({"phase": "warmup", "message": "loading weights", "step": 1,
        "total": 3, "percent": 33.3})
    cb({"phase": "probe", "message": "measuring", "step": 2, "total": 3,
        "percent": 66.6})
    out = capsys.readouterr().out
    assert "[demo-model]" in out or "demo-model" in out
    assert "1/3" in out and "2/3" in out
    assert "warmup" in out and "probe" in out


def test_kv_spill_warning_has_actionable_remediation():
    from pedacito.config import budgets
    cfg = _cfg()
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.vram_gb = 8
    cfg.model_size_bytes = int(4 * 1024 ** 3)
    cfg.context_tokens = 200_000
    cfg.sources["context_tokens"] = "user pin"
    cfg.auto_clamp_context = False
    warning = budgets._context_pin_vram_warning(cfg)
    assert warning, "an oversized context pin must warn about KV spill"
    assert "spill" in warning.lower()
    # Concrete actionable steps, not just a warning.
    assert "config.toml" in warning
    assert "auto_clamp_context" in warning
    assert "pdc setup" in warning


def test_calibration_memory_pressure_offers_remediation():
    from pedacito import calibration
    cfg = _cfg()
    cfg.vram_gb = 8
    cfg.model_size_bytes = int(7 * 1024 ** 3)   # ~7 GB weights on an 8 GB card
    cfg.context_tokens = 65_536
    cfg.sources["vram_gb"] = "explicit"
    hardware = {"vram_total_gb": 8.0, "vram_free_gb": 8.0}
    domain = calibration._memory_pressure_domain(
        cfg, {}, {}, hardware, {})
    value = domain.get("value") or {}
    assert value.get("level") in ("high", "moderate"), value
    # KV-cache pressure never ships without concrete remediation copy.
    remediation = str(value.get("remediation") or "")
    assert remediation
    assert "context_tokens" in remediation
    assert "smaller model" in remediation or "hosted" in remediation


# ===========================================================================
# Coverage follow-up guard (Plan-01 item 2, answer.py)
# ===========================================================================

def test_refresh_followup_gathered_appends_and_replaces_disk_state(
        tmp_path):
    from pedacito.loop import answer
    agent, cfg, idx = _agent_at(tmp_path, {"m.py": "def alpha():\n    return 1\n"})
    # The primary batch mutated m.py on disk after `gathered` was snapshotted.
    (tmp_path / "m.py").write_text(
        "def alpha():\n    return 99\n", encoding="utf-8")
    results = [Result(True, "m.py", "applied")]
    gathered = "OLD SNAPSHOT: def alpha():\n    return 1\n"
    refreshed = answer._refresh_followup_gathered(agent, gathered, results)
    marker = "[CURRENT ON-DISK STATE (refreshed for coverage follow-up)]"
    assert marker in refreshed
    assert "return 99" in refreshed          # fresh on-disk text
    assert gathered in refreshed             # original snapshot preserved
    # A second refresh replaces the previous block instead of duplicating it.
    again = answer._refresh_followup_gathered(agent, refreshed, results)
    assert again.count(marker) == 1
    assert again.count("return 99") == 1
    # No files / no index -> unchanged gathered (best-effort contract).
    stub = SimpleNamespace(index=None)
    assert answer._refresh_followup_gathered(stub, "x", []) == "x"
    assert answer._refresh_followup_gathered(
        agent, "x", [Result(False, "m.py", "rejected")]) == "x"


def test_rollback_followup_write_unlinks_newly_created_file(tmp_path):
    from pedacito.loop import answer
    agent, cfg, idx = _agent_at(tmp_path, {"m.py": "keep\n"})
    created = tmp_path / "new.py"
    created.write_text("bad follow-up bytes\n", encoding="utf-8")
    agent._task_created_keys = set()
    answer._rollback_followup_write(agent, "new.py", created, None,
                                    existed_before=False)
    assert not created.exists()               # clean unlink
    assert not list(tmp_path.glob("new.py"))


def test_rollback_followup_write_restores_pre_bytes(tmp_path):
    from pedacito.loop import answer
    agent, cfg, idx = _agent_at(tmp_path, {"m.py": "original\n"})
    target = tmp_path / "m.py"
    target.write_text("clobbered by follow-up\n", encoding="utf-8")
    answer._rollback_followup_write(agent, "m.py", target, b"original\n",
                                    existed_before=True)
    assert target.read_text(encoding="utf-8") == "original\n"


def test_rollback_followup_write_recovers_atomic_edits_wal(tmp_path):
    from pedacito.loop import answer
    agent, cfg, idx = _agent_at(tmp_path, {"m.py": "original\n"})
    target = tmp_path / "m.py"
    created = tmp_path / "new.py"
    # A prepared atomic_edits transaction from the rejected follow-up batch.
    txn = journal.begin_atomic(tmp_path, {"m.py": b"original\n"},
                               created=["new.py"])
    target.write_text("clobbered\n", encoding="utf-8")
    created.write_text("bad\n", encoding="utf-8")
    answer._rollback_followup_write(agent, "new.py", created, None,
                                    existed_before=False)
    # The WAL recovery inside the rollback restored the preimage and removed
    # the created file; nothing "prepared" is left to replay later.
    assert target.read_text(encoding="utf-8") == "original\n"
    assert not created.exists()
    assert journal.recover_atomic(tmp_path) == []
    stored = journal._read_txn(journal._atomic_txn_path(tmp_path, txn.tx_id))
    assert stored is None or stored.status != journal.ATOMIC_STATUS_PREPARED


def test_symbol_rename_followup_is_conservatively_accepted(tmp_path):
    from pedacito.loop import answer
    agent, cfg, idx = _agent_at(tmp_path, {"m.py": "def alpha():\n    return 1\n"})
    primary_after = ("def alpha():\n    return 1\n\n"
                     "def foo():\n    return 2\n")
    guard = answer._build_followup_guard(agent, [
        Result(True, "m.py", "applied",
               before="def alpha():\n    return 1\n",
               after=primary_after),
    ])
    # A legitimate rename of the primary-added symbol keeps the body.
    renamed = Result(True, "m.py", "renamed", before=primary_after,
                     after="def alpha():\n    return 1\n\n"
                           "def bar():\n    return 2\n")
    assert answer._followup_regression_reason(agent, guard, [renamed]) == ""
    # Deleting the definition and adding an unrelated one is still rejected.
    deleted = Result(True, "m.py", "replaced", before=primary_after,
                     after="def alpha():\n    return 1\n\n"
                           "def unrelated():\n    return 3\n")
    reason = answer._followup_regression_reason(agent, guard, [deleted])
    assert reason and "remove" in reason
    # A full revert to the pre-primary content is rejected.
    reverted = Result(True, "m.py", "revert", before=primary_after,
                      after="def alpha():\n    return 1\n")
    assert answer._followup_regression_reason(agent, guard, [reverted])


def test_followup_symbol_renames_only_matches_identical_bodies():
    from pedacito.loop import answer
    before = "def alpha():\n    return 1\n"
    after = "def alpha():\n    return 1\n\ndef foo():\n    return 2\n"
    same_body = "def alpha():\n    return 1\n\ndef bar():\n    return 2\n"
    mapping = answer._followup_symbol_renames(before, after, same_body)
    assert mapping == {"foo": "bar"}
    different_body = "def alpha():\n    return 1\n\ndef bar():\n    return 99\n"
    assert answer._followup_symbol_renames(
        before, after, different_body) == {}


# ===========================================================================
# strict_cost_budget reasoning bound (Plan-01 launch blocker 2)
# ===========================================================================

def _billing_cfg(model: str, provider: str = "openai") -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.provider = provider
    cfg.model = model
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "p"
    cfg.api_key = "sk-mock-wp91000-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 10.0
    cfg.price_output_per_mtok = 30.0
    cfg.sources["price_input_per_mtok"] = "profile 'p' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'p' (explicit)"
    return cfg


def test_openai_compat_reasoning_effort_uses_out_cap_as_bound(tmp_path):
    for model in ("deepseek-flash", "glm-5.3-flash", "qwen4-35b-a3b"):
        cfg = _billing_cfg(model)
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "think hard"}],
            "max_tokens": 1000,
            "reasoning_effort": "high",
        }
        q = billing.quote_attempt(cfg, payload=payload, max_tokens=1000)
        assert "reasoning:budget_unknown" not in q.unknown_components, model
        assert q.count_confidence != billing.COUNT_UNKNOWN, model
        # out_cap is the upper bound: reasoning is NOT added on top.
        assert q.max_output_tokens == 1000, model
        led = billing.BillingLedger(
            tmp_path / f"b-{model}.json", root_task_id="r",
            max_cost_usd=5.0, strict=True)
        led.reserve(q)   # never refuses with unbounded_reasoning


def test_separate_thinking_budget_providers_stay_conservative(tmp_path):
    # Gemini-style thinkingConfig bills reasoning OUTSIDE max_tokens: the
    # conservative refusal must survive (WP-91000 keeps this behavior).
    cfg = _billing_cfg("gemini-2.5-pro")
    payload = {
        "model": "gemini-2.5-pro",
        "messages": [{"role": "user", "content": "think"}],
        "max_tokens": 1000,
        "generationConfig": {"thinkingConfig": {"thinkingBudget": None}},
    }
    q = billing.quote_attempt(cfg, payload=payload, max_tokens=1000)
    assert "reasoning:budget_unknown" in q.unknown_components
    assert q.count_confidence == billing.COUNT_UNKNOWN
    led = billing.BillingLedger(
        tmp_path / "gem.json", root_task_id="r", max_cost_usd=5.0,
        strict=True)
    with pytest.raises(billing.StrictBudgetRefusal):
        led.reserve(q)


def test_non_reasoning_family_effort_still_conservative():
    # An unknown/generic model with reasoning_effort and no numeric budget
    # keeps the conservative unknown bound (pre-WP-91000 contract).
    cfg = _billing_cfg("gpt-mock")
    payload = {
        "model": "gpt-mock",
        "messages": [{"role": "user", "content": "think"}],
        "max_tokens": 100,
        "reasoning_effort": "high",
    }
    q = billing.quote_attempt(cfg, payload=payload, max_tokens=100)
    assert "reasoning:budget_unknown" in q.unknown_components


# ===========================================================================
# Landlock --protect-config browser fallback (Plan-01 launch blocker 1)
# ===========================================================================

def test_launch_desktop_under_protect_config_skips_auto_open(monkeypatch):
    from pedacito.gui import desktop as desktop_mod
    opened = []
    monkeypatch.setattr(desktop_mod.webbrowser, "open",
                        lambda url: opened.append(url) or True)
    monkeypatch.setattr(isolation, "protected_config_paths",
                        lambda: (Path("/ro/config.toml"),))
    result = desktop_mod.launch_desktop(
        SimpleNamespace(server_address=("127.0.0.1", 1)),
        "http://127.0.0.1:1/")
    assert result["tier"] == 2
    assert result["opened"] is False
    assert result.get("skip_auto_open") is True
    assert "Landlock" in result.get("reason", "") or \
        "protect-config" in result.get("reason", "")
    assert opened == []


def test_run_under_protect_config_prints_url_without_webbrowser(
        monkeypatch, capsys):
    """The confined process never spawns a browser; it prints the URL."""
    from pedacito.gui import server as server_mod
    opened = []
    monkeypatch.setattr(server_mod.webbrowser, "open",
                        lambda url: opened.append(url) or True)
    monkeypatch.setattr(isolation, "protected_config_paths",
                        lambda: (Path("/ro/config.toml"),))

    class FakeServer:
        server_address = ("127.0.0.1", 8765)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(server_mod, "create_server", lambda port=0: FakeServer())
    monkeypatch.setattr(server_mod, "install_tee", lambda: object())
    monkeypatch.setattr(server_mod, "uninstall_tee", lambda originals: None)
    monkeypatch.setattr(server_mod, "install_runner", lambda: None)
    monkeypatch.setattr(server_mod, "uninstall_runner", lambda: None)
    monkeypatch.setattr(server_mod, "install_permission_broker", lambda: None)
    monkeypatch.setattr(server_mod, "uninstall_permission_broker",
                        lambda: None)
    monkeypatch.setattr(server_mod.update_mod, "check_for_update_async",
                        lambda **k: None)
    monkeypatch.setattr(server_mod, "STATE", SimpleNamespace(
        bus=SimpleNamespace(close=lambda: None),
        user_language=lambda: "en",
        set_root=lambda path: None,
        note_startup_update=lambda note: None,
    ))
    server_mod.run(port=8765, open_browser=True)
    captured = capsys.readouterr()
    assert opened == [], "confined process must not call webbrowser.open"
    assert "http://127.0.0.1:8765" in captured.out
    assert "http://127.0.0.1:8765" in captured.err
    combined = (captured.out + captured.err).lower()
    assert "protect-config" in combined or "landlock" in combined


# ===========================================================================
# Default-config GUI project open (WP-91000 launch blocker follow-up, 1A)
# ===========================================================================

def _fresh_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-fresh"))
    monkeypatch.delenv("PEDACITO_OFFLINE", raising=False)


def test_fresh_default_config_project_open_never_raises_vram_gb(
        tmp_path, monkeypatch, capsys):
    """A brand-new default config on a GPU-less host must not block launch.

    WP-91000 follow-up: opening a project from the GUI with default settings
    used to die with ``ConfigError: vram_gb is mandatory for local model
    servers``. The loader now auto-detects VRAM or downgrades to a warning
    with safe fallback budgets.
    """
    from pedacito.config import loader as config_loader
    project = tmp_path / "proj"
    project.mkdir()
    _fresh_xdg(monkeypatch, tmp_path)
    monkeypatch.setattr(discovery, "detected_hardware_memory",
                        lambda: {"vram_gb": 0.0, "ram_gb": 16.0})
    cfg = config_loader.load(root=project)      # require_hardware defaults on
    assert cfg is not None
    source = str(cfg.sources.get("vram_gb") or "")
    assert "not detected" in source or "fallback" in source
    assert "config warning" in capsys.readouterr().err


def test_fresh_default_config_autodetects_vram_when_gpu_known(
        tmp_path, monkeypatch):
    from pedacito.config import loader as config_loader
    project = tmp_path / "proj"
    project.mkdir()
    _fresh_xdg(monkeypatch, tmp_path)
    monkeypatch.setattr(discovery, "detected_hardware_memory",
                        lambda: {"vram_gb": 24.0, "ram_gb": 64.0})
    cfg = config_loader.load(root=project)
    assert int(cfg.vram_gb or 0) == 24
    assert str(cfg.sources.get("vram_gb") or "").startswith(
        "auto-detected hardware")


def test_explicit_local_server_still_requires_vram_gb(tmp_path, monkeypatch):
    """The tolerance is default-config-only: a user-configured local server
    keeps the strict-hardware ConfigError (conservative behavior preserved)."""
    from pedacito.config import budgets as budgets_mod
    from pedacito.config import loader as config_loader
    from pedacito.config.schema import ConfigError
    project = tmp_path / "proj"
    project.mkdir()
    _fresh_xdg(monkeypatch, tmp_path)
    monkeypatch.setattr(budgets_mod, "_is_builtin_default_local_config",
                        lambda cfg: False)
    monkeypatch.setattr(discovery, "detected_hardware_memory",
                        lambda: {"vram_gb": 0.0, "ram_gb": 16.0})
    with pytest.raises(ConfigError) as exc:
        config_loader.load(root=project)
    assert "vram_gb is mandatory" in str(exc.value)


def test_gui_project_open_config_path_succeeds_on_default_config(
        tmp_path, monkeypatch):
    """The exact CLI config load `gui.jobs.open_project` runs must succeed on
    a fresh default config without a GPU."""
    from pedacito import cli as cli_mod
    project = tmp_path / "proj"
    project.mkdir()
    _fresh_xdg(monkeypatch, tmp_path)
    monkeypatch.setattr(discovery, "detected_hardware_memory",
                        lambda: {"vram_gb": 0.0, "ram_gb": 16.0})
    args = SimpleNamespace(cmd="run", config=None, profile=None,
                           root=str(project))
    cfg = cli_mod._config(args)
    assert cfg is not None


# ===========================================================================
# 7-locale parity for the new WP-91000 keys (Plan-01 item 4)
# ===========================================================================

WP91000_NEW_KEYS = (
    "settings.fit.fits_ram",
    "settings.fit.tight_vram",
    "settings.fit.tight_ram",
    "settings.fit.too_large_vram",
    "settings.fit.too_large_ram",
    "tui.fit.fits_vram",
    "tui.fit.fits_ram",
    "tui.fit.tight_vram",
    "tui.fit.tight_ram",
    "tui.fit.too_large_vram",
    "tui.fit.too_large_ram",
    "gui.protect_config.open_in_browser",
    "gui.calibration.step_of",
    "settings.wizard.side_effects",
)


def test_all_seven_locales_ship_the_wp91000_keys():
    catalogs = {}
    for name in LOCALE_NAMES:
        path = LOCALES / f"{name}.json"
        assert path.is_file(), name
        catalogs[name] = json.loads(path.read_text(encoding="utf-8"))
    reference = set(catalogs["en"])
    for name, cat in catalogs.items():
        missing = sorted(reference - set(cat))
        extra = sorted(set(cat) - reference)
        assert not missing and not extra, (name, missing, extra)
        for key in WP91000_NEW_KEYS:
            assert key in cat, (name, key)
            assert str(cat[key]).strip(), (name, key)
    # The browser-fallback copy keeps its {url} placeholder in every locale.
    for name, cat in catalogs.items():
        placeholders = set(re.findall(
            r"\{(\w+)\}", cat["gui.protect_config.open_in_browser"]))
        assert placeholders == {"url"}, (name, placeholders)


# ===========================================================================
# GUI / TUI fit-badge labels (Plan-01 item 1)
# ===========================================================================

def test_gui_badge_distinguishes_ram_from_vram_basis():
    js = (ROOT / "pedacito" / "gui" / "static" / "views"
          / "settings_providers.js").read_text(encoding="utf-8")
    # The badge consumes the backend basis and renders RAM-honest keys.
    assert "_fitBasisOf" in js
    assert "fit_basis" in js
    for key in ("fits_ram", "tight_ram", "too_large_ram",
                "tight_vram", "too_large_vram"):
        assert key in js, key
    assert "settings.fit.fits_ram" in js


def test_tui_honest_fit_label_never_claims_vram_on_ram():
    # Lazy import: a broken tui module fails only this test.
    from pedacito.tui.commands import _honest_fit_label
    assert _honest_fit_label({
        "classification": "fits", "fit_basis": "ram",
        "fit_label": "Fits VRAM"}) == "Fits RAM"
    assert _honest_fit_label({
        "classification": "fits", "fit_basis": "ram",
        "fit_label": "Fits RAM"}) == "Fits RAM"
    assert _honest_fit_label({
        "classification": "tight", "fit_basis": "ram",
        "fit_label": "Tight"}) == "Tight in RAM"
    assert _honest_fit_label({
        "classification": "fits", "fit_basis": "vram",
        "fit_label": "Fits VRAM"}) == "Fits VRAM"
    assert _honest_fit_label({
        "classification": "too_large", "fit_basis": "ram",
        "fit_label": "Too large for VRAM"}) == "Too large for RAM"
    assert _honest_fit_label({"classification": "unknown"}) == ""
    assert _honest_fit_label(None) == ""


# ===========================================================================
# Docs: workspace side effects (Plan-01 item 1)
# ===========================================================================

@pytest.mark.parametrize("doc", ["README.md", "README.es.md"])
def test_docs_document_workspace_side_effects(doc):
    text = (ROOT / doc).read_text(encoding="utf-8")
    assert ".pedacito/" in text
    assert ".git/info/exclude" in text


def test_cli_help_documents_workspace_side_effects():
    # The setup/gui/init command descriptions name both side effects.
    text = (ROOT / "pedacito" / "cli" / "specs.py").read_text(
        encoding="utf-8")
    assert ".pedacito/" in text
    assert ".git/info/exclude" in text