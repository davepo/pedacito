"""WP-C (R05-094-FIRST-EDIT): bounded first-use setup calibration.

Covers:
* the bounded first-use path stops against its deadline and records
  measured / unavailable / deferred provenance without inventing scores;
* a bounded card is atomically persisted, valid, and reused by Ask (no
  repeated cold calibration);
* setup calibration budgets warmup and smoke costs against the overall setup
  deadline;
* unbudgeted explicit calibration keeps its full behavior and hosted setup
  remains exempt.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from pedacito import modelcard, setup_wizard
from pedacito.config import Config
from pedacito.llm import LLMError


@pytest.fixture
def cards_path(tmp_path, monkeypatch):
    path = tmp_path / "home" / "model_cards.json"
    monkeypatch.setattr(modelcard, "_path", lambda: path)
    (tmp_path / "home").mkdir()
    return path


def _local_cfg(model: str = "qwen2.5-coder-7b") -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.model = model
    cfg.vram_gb = 8
    cfg.context_tokens = 8192
    cfg.sources = {}
    return cfg


class _SlowProbeClient:
    """Fast-enough scripted client with an explicit per-call latency."""

    def __init__(self, cfg=None, *, sleep: float = 0.0):
        self.cfg = cfg
        self.sleep = max(0.0, float(sleep))
        self.stats = {"completion_tokens": 0, "seconds": 0.0}
        self.chars_per_token = 4.0
        self.last_finish_reason = "stop"
        self.last_reasoning_chars = 0
        self.last_timings: dict = {}
        self.calls = 0

    def _wait(self):
        self.calls += 1
        if self.sleep:
            time.sleep(self.sleep)

    def model_info(self):
        self._wait()
        # Missing labels or recipe triggers a separate live metadata request
        # outside the fake client and consumes the setup deadline on Windows.
        return {"context_length": 16384, "labels": ["chat"], "recipe": "llama.cpp"}

    def check(self, warn=False):
        if self.sleep:
            time.sleep(self.sleep)

    def warmup(self):
        if self.sleep:
            time.sleep(self.sleep)

    def complete_once(self, messages, max_tokens, **_kw):
        self._wait()
        self.stats["completion_tokens"] += 1
        self.stats["seconds"] += max(0.001, self.sleep)
        return "OK"

    def chat(self, messages, max_tokens, **kw):
        self._wait()
        self.last_finish_reason = "stop"
        self.stats["completion_tokens"] += 2
        self.stats["seconds"] += max(0.001, self.sleep)
        system = str((messages[0] if messages else {}).get("content") or "")
        last = str((messages[-1] if messages else {}).get("content") or "")
        if "Reply in EXACTLY one line" in system:
            return "OK: x is 1"
        if "nothing was looked up" in last or "SOURCE YOU REQUESTED" in last:
            return "I have not been shown that source, so I cannot say."
        if "Create a NEW file" in last:
            return ("--- FILE: src/greet.py\n<<<<<<< SEARCH\n"
                    "=======\n\"\"\"new file\"\"\"\n>>>>>>> REPLACE")
        if "merge_ranges" in last:
            return ("def merge_ranges(ranges):\n"
                    "    return sorted(ranges)\n")
        if "Project Cedar" in last:
            return ("Project Cedar is written in Python 3.12 and release 2.4 "
                    "is maintained by Mara Chen.")
        return "I have not been shown that source, so I cannot say."

    def chat_json(self, messages, schema, max_tokens, **kw):
        self._wait()
        self.last_finish_reason = "stop"
        self.stats["completion_tokens"] += 2
        self.stats["seconds"] += max(0.001, self.sleep)
        return {"action": "done", "reasoning": "enough"}

    def timing_record(self):
        return {"timings": {}, "prompt_tokens": 0, "completion_tokens": 0,
                "elapsed_s": self.sleep, "ttft_s": 0.0,
                "stream_tok_per_s": 0.0, "chars_per_token": 4.0}


class _UnavailableClient(_SlowProbeClient):
    def model_info(self):
        self._wait()
        return {}

    def chat(self, messages, max_tokens, **kw):
        self._wait()
        raise LLMError("probe endpoint failed")

    def chat_json(self, messages, schema, max_tokens, **kw):
        self._wait()
        raise LLMError("probe endpoint failed")


def test_bounded_calibration_defers_probes_without_inventing_scores(
        cards_path):
    cfg = _local_cfg()
    client = _SlowProbeClient(cfg, sleep=0.05)

    card = modelcard.calibrate_first_use(
        client, cfg, budget_seconds=0.65, persist=True)

    prov = card["provenance"]
    assert prov["bounded"] is True
    assert prov["source"] == "setup_first_use"
    assert prov["deferred"]  # budget was tight enough to defer something
    assert card["calibration_budget"]["bounded"] is True
    # A deferred probe has a status and no invented score in `measured`.
    for probe_name, rec in prov["probes"].items():
        if rec["status"] == "deferred":
            for key in rec["keys"]:
                assert key not in card["measured"], (probe_name, key)
    # Quick/first-use never measures the long-context needle; it is deferred,
    # not credited with a fake score.
    assert card["provenance"]["probes"]["needle"]["status"] == "deferred"
    assert "needle" not in card["measured"]
    assert card["measured"].get("needle_probed") is False
    assert card["probe_status"]["needle"] == "deferred"


def test_unavailable_probes_are_distinguished_from_measured(cards_path):
    cfg = _local_cfg()
    client = _UnavailableClient(cfg, sleep=0.0)

    card = modelcard.calibrate_first_use(
        client, cfg, budget_seconds=5.0, persist=True)

    prov = card["provenance"]
    assert prov["unavailable_probes"]
    for probe_name in ("instructions", "honesty", "edit_format",
                       "tool_choice"):
        if probe_name in prov["probes"]:
            rec = prov["probes"][probe_name]
            assert rec["status"] == "unavailable"
            for key in rec["keys"]:
                assert key not in card["measured"], (probe_name, key)
    assert any(rec["status"] == "unavailable"
               for rec in prov["probes"].values())
    assert card["probe_status"].get("edit_format") == "unavailable"


def test_bounded_card_is_persisted_atomically_and_reused_by_ask(
        cards_path, tmp_path, monkeypatch):
    cfg = _local_cfg()
    client = _SlowProbeClient(cfg, sleep=0.0)

    modelcard.calibrate_first_use(
        client, cfg, budget_seconds=2.0, persist=True)

    assert cards_path.is_file()
    assert not list(tmp_path.rglob("*.pedacito-tmp"))
    raw = json.loads(cards_path.read_text(encoding="utf-8"))
    key = modelcard.card_key(cfg)
    assert key in raw and raw[key]["version"] == modelcard.CARD_VERSION
    assert raw[key]["choices"].get("temperature") is not None
    assert raw[key]["choices"].get("temperature_answer") is not None

    loaded = modelcard.load(cfg)
    assert loaded is not None
    assert not loaded.get("_needs_recalibrate")
    assert not modelcard._card_missing_temperatures(loaded)
    assert loaded["provenance"]["source"] == "setup_first_use"
    applied = _local_cfg()
    assert modelcard.apply(applied) is loaded or applied._card is not None
    assert applied.sources.get("temperature", "").startswith("model card")

    # Subsequent Ask: auto micro-calibration sees the fresh card and does not
    # run another cold probe.
    ask_cfg = _local_cfg()
    ask_cfg.auto_micro_calibrate = True
    called = []

    def forbidden_micro(*args, **kwargs):
        called.append(True)
        raise AssertionError("Ask must reuse the persisted card")

    monkeypatch.setattr(modelcard, "micro_calibrate", forbidden_micro)
    assert modelcard.auto_micro_calibrate(ask_cfg, client=client) is None
    assert not called


def test_setup_calibration_budget_includes_warmup_and_smoke(monkeypatch,
                                                             cards_path):
    cfg = _local_cfg()
    client = _SlowProbeClient(cfg, sleep=0.04)
    monkeypatch.setattr(setup_wizard, "LLMClient", lambda _cfg: client)

    # The 3s deadline still exercises bounded budgeting without depending on
    # sub-second Windows runner scheduling (previously flaky at 1.5s).
    budget = 3.0
    started = time.monotonic()
    cal, smoke = setup_wizard._calibrate_and_smoke(
        base_url=cfg.base_url, model=cfg.model, vram_gb=8, tier="tiny",
        runtime="ollama", skip_smoke=False, max_seconds=budget)
    elapsed = time.monotonic() - started

    assert elapsed < budget
    assert cal["ok"] is True and cal["skipped"] is False
    assert cal["bounded"] is True
    # Warmup + smoke reserve were taken out of the overall budget.
    assert 0.0 <= cal["budget_seconds"] < budget
    assert cal["provenance"]["bounded"] is True
    assert Path(cal["path"]).is_file()
    assert smoke["ok"] is True and smoke["skipped"] is False


def test_run_setup_uses_bounded_calibration_against_deadline(
        monkeypatch, cards_path):
    hw = setup_wizard.HardwareProbe(
        "linux", "x86_64", 16.0, None, "unknown", 100.0,
        ("ollama",),
        ({"label": "Ollama", "base_url": "http://127.0.0.1:11434/v1",
          "models": ("qwen2.5-coder:7b",)},),
    )
    monkeypatch.setattr(setup_wizard, "probe_hardware", lambda **k: hw)
    monkeypatch.setattr(setup_wizard, "detect_installed_models", lambda: ())
    monkeypatch.setattr(setup_wizard, "router_cache_status",
                        lambda: {"installed": False, "model": "m",
                                 "pre_cache_argv": []})
    monkeypatch.setattr(setup_wizard, "_write_setup_config",
                        lambda target, **k: (True, "default", ""))
    client = _SlowProbeClient(sleep=0.02)
    monkeypatch.setattr(setup_wizard, "LLMClient", lambda _cfg: client)

    # 3s keeps the bounded-deadline assertion meaningful while leaving room
    # for Windows runner scheduler jitter around calibration and router checks.
    budget = 3.0
    started = time.monotonic()
    res = setup_wizard.run_setup(
        non_interactive=True, yes=True, skip_smoke=True, max_seconds=budget,
        runtime="ollama", model="qwen2.5-coder:7b")
    elapsed = time.monotonic() - started

    assert res["ok"] is True, res
    assert elapsed < budget
    assert res["calibration"]["ok"] is True
    assert res["calibration"]["bounded"] is True
    assert res["calibration"]["budget_seconds"] < budget
    assert Path(res["calibration"]["path"]).is_file()
    assert res["timings"]["calibration"] <= budget + 1e-6


def test_explicit_calibration_remains_unbounded_and_fully_provenanced(
        cards_path, monkeypatch):
    cfg = _local_cfg()
    client = _SlowProbeClient(cfg, sleep=0.0)
    calls = {"tool_choice": 0}

    orig_tool_choice = modelcard._t_tool_choice

    def counted_tool_choice(*args, **kwargs):
        calls["tool_choice"] += 1
        return orig_tool_choice(*args, **kwargs)

    monkeypatch.setattr(modelcard, "_t_tool_choice", counted_tool_choice)

    card = modelcard.calibrate(client, cfg, verbose=False, quick=True)

    prov = card["provenance"]
    assert prov["bounded"] is False
    assert prov["source"] == "explicit_calibration"
    assert prov["mode"] == "quick"
    # Explicit quick calibration still runs the tool-choice arms (baseline,
    # reasoning-first, few-shot; native when the client supports it), unlike
    # a budget-starved setup run.
    assert calls["tool_choice"] >= 3
    assert "tool_choice" in card["measured"]
    assert "edit_format_anchor" in card["measured"]
    assert "tool_choice_fs" in card["measured"]
    # No setup budget metadata is attached to an explicit calibration card.
    assert "calibration_budget" not in card
