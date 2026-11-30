"""WP-5205 stratified multi-language scorecard: schema, aggregation, atomic
persistence, Markdown rendering, the multi-language rubric descriptors, and
the `pdc bench --scorecard` / `pdc scorecard render` CLI.

Hermetic and offline: pure aggregation over synthetic run rows, an injected
runner, a scripted client for the rubric runner, and monkeypatched
user-config/state dirs. No network, no live model server, no language
toolchain (Node/cargo/go).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import benchmarks, scorecard  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito.cli import build_parser, main  # noqa: E402
from pedacito.config import Config  # noqa: E402


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "home" / "config.toml")
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    (tmp_path / "home").mkdir()
    import os
    for key in list(os.environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)
    return tmp_path / "home"


def _run(tier="4b-9b", model="m1", language="python", passed=True, **kw):
    row = {"tier": tier, "model": model, "language": language, "passed": passed}
    row.update(kw)
    return row


# ------------------------------------------------------------- constants/parse

def test_canonical_constants():
    assert scorecard.SCORECARD_TIERS == ("4b-9b", "24b-32b-moe", "hosted-frontier")
    assert scorecard.SCORECARD_LANGUAGES == ("python", "typescript", "rust", "go")
    assert scorecard.SCHEMA_VERSION == 1


def test_parse_selection():
    assert scorecard.parse_selection("", scorecard.SCORECARD_TIERS, "tier") == \
        scorecard.SCORECARD_TIERS
    assert scorecard.parse_selection("go,python", scorecard.SCORECARD_LANGUAGES,
                                     "language") == ("python", "go")
    assert scorecard.parse_selection(["rust"], scorecard.SCORECARD_LANGUAGES,
                                     "language") == ("rust",)
    with pytest.raises(scorecard.ScorecardError):
        scorecard.parse_selection("bogus", scorecard.SCORECARD_TIERS, "tier")


def test_scorecard_tier_mapping():
    for tier, expected in (("tiny", "4b-9b"), ("small", "4b-9b"),
                           ("medium", "24b-32b-moe"), ("large", "24b-32b-moe"),
                           ("local-moe", "24b-32b-moe"),
                           ("hosted", "hosted-frontier")):
        cfg = SimpleNamespace(active_tier=tier, tier="")
        assert scorecard.scorecard_tier(cfg) == expected
    assert scorecard.scorecard_tier(SimpleNamespace(active_tier="", tier="")) == ""


# --------------------------------------------------------------- aggregation

def test_build_aggregation_math():
    runs = [
        _run(passed=True, first_apply_clean=True, tokens=100, seconds=1.0,
             kv_cache_hit_pct=80.0),
        _run(passed=False, first_apply_clean=False, tokens=300, seconds=3.0,
             kv_cache_hit_pct=90.0),
    ]
    card = scorecard.build_scorecard(runs, generated_at="2026-11-29T00:00:00Z")
    assert card["schema_version"] == 1
    e = card["entries"][0]
    assert e["tasks_total"] == 2 and e["tasks_passed"] == 1
    assert e["pass_rate"] == 0.5
    assert e["first_apply_clean_rate"] == 0.5
    assert e["median_tokens"] == 200
    assert e["median_seconds"] == 2.0
    assert e["kv_cache_hit_pct"] == 85.0


def test_build_deterministic_sort():
    runs = [
        _run(tier="hosted-frontier", model="z", language="go"),
        _run(tier="4b-9b", model="b", language="rust"),
        _run(tier="4b-9b", model="a", language="python"),
        _run(tier="24b-32b-moe", model="m", language="typescript"),
    ]
    card = scorecard.build_scorecard(runs)
    order = [(e["tier"], e["language"], e["model"]) for e in card["entries"]]
    assert order == [
        ("4b-9b", "python", "a"), ("4b-9b", "rust", "b"),
        ("24b-32b-moe", "typescript", "m"), ("hosted-frontier", "go", "z")]
    # regenerating with the same runs is byte-identical
    again = scorecard.build_scorecard(runs, generated_at=card["generated_at"])
    assert again == card


def test_build_filters_selection_and_empty():
    runs = [_run(tier="4b-9b", language="python"),
            _run(tier="hosted-frontier", language="go")]
    card = scorecard.build_scorecard(runs, tiers=("4b-9b",),
                                     languages=("python",))
    assert len(card["entries"]) == 1
    assert card["tiers"] == ["4b-9b"] and card["languages"] == ["python"]
    assert scorecard.build_scorecard([])["entries"] == []


def test_build_unknown_stratum_raises():
    with pytest.raises(scorecard.ScorecardError):
        scorecard.build_scorecard([_run(tier="bogus")])
    with pytest.raises(scorecard.ScorecardError):
        scorecard.build_scorecard([_run(language="cobol")])


def test_plan_scorecard_zeroed():
    card = scorecard.plan_scorecard(("4b-9b", "hosted-frontier"),
                                    ("python", "go"), model="m",
                                    active_tier="4b-9b")
    assert len(card["entries"]) == 4
    for e in card["entries"]:
        assert e["tasks_total"] == 0 and e["tasks_passed"] == 0
        assert e["pass_rate"] == 0.0
        assert e["model"] == ("m" if e["tier"] == "4b-9b" else "")


# ------------------------------------------------------------- validate/write

def test_validate_scorecard():
    card = scorecard.build_scorecard([_run()])
    assert scorecard.validate_scorecard(card) == []
    assert scorecard.validate_scorecard([]) != []
    bad = json.loads(json.dumps(card))
    bad["schema_version"] = 2
    assert scorecard.validate_scorecard(bad)
    bad2 = json.loads(json.dumps(card))
    bad2["entries"][0]["tasks_passed"] = 99
    assert scorecard.validate_scorecard(bad2)
    bad3 = json.loads(json.dumps(card))
    del bad3["entries"][0]["pass_rate"]
    assert scorecard.validate_scorecard(bad3)


def test_write_load_roundtrip(tmp_path):
    card = scorecard.build_scorecard([_run()], generated_at="2026-11-29T00:00:00Z")
    out = tmp_path / "scorecard.json"
    assert scorecard.write_scorecard(out, card) == out
    assert out.read_bytes().endswith(b"\n")
    loaded = scorecard.load_scorecard(out)
    assert loaded == card


def test_write_invalid_writes_nothing(tmp_path):
    out = tmp_path / "card.json"
    with pytest.raises(scorecard.ScorecardError):
        scorecard.write_scorecard(out, {"schema_version": 1})
    assert not out.exists()


def test_write_secret_refused(tmp_path):
    card = scorecard.build_scorecard(
        [_run(model="sk-proj-abcdefghijklmnopqrstuvwx")])
    out = tmp_path / "card.json"
    with pytest.raises(scorecard.ScorecardError):
        scorecard.write_scorecard(out, card)
    assert not out.exists()


def test_load_bad_json_and_nan(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(scorecard.ScorecardError):
        scorecard.load_scorecard(p)
    card = scorecard.build_scorecard([_run()])
    text = json.dumps(card).replace('"pass_rate": 1.0', '"pass_rate": NaN')
    p2 = tmp_path / "nan.json"
    p2.write_text(text, encoding="utf-8")
    with pytest.raises(scorecard.ScorecardError):
        scorecard.load_scorecard(p2)
    with pytest.raises(scorecard.ScorecardError):
        scorecard.load_scorecard(tmp_path / "missing.json")


# ------------------------------------------------------------------- render

def test_render_markdown_ascii_and_rows():
    card = scorecard.build_scorecard(
        [_run(passed=True, tokens=4200, seconds=18.4, kv_cache_hit_pct=89.2)],
        generated_at="2026-11-29T00:00:00Z")
    md = scorecard.render_scorecard_markdown(card)
    md.encode("ascii")  # cp1252-console safe: no Unicode glyphs
    assert "| Tier | Model | Language |" in md
    assert "4b-9b" in md and "python" in md and "1/1" in md
    assert "100.0%" in md and "4200" in md and "18.4" in md and "89.2%" in md


def test_render_empty_entries():
    md = scorecard.render_scorecard_markdown(scorecard.build_scorecard([]))
    assert "(no entries yet)" in md


# --------------------------------------------------------- rubric descriptors

def test_rubric_descriptors_cover_four_languages():
    langs = {r.language for r in benchmarks.language_rubrics()}
    assert langs == set(scorecard.SCORECARD_LANGUAGES)
    for r in benchmarks.language_rubrics():
        assert r.checks and r.task and r.fixture and r.expect
    desc = benchmarks.rubric_descriptors()
    assert {d["language"] for d in desc} == set(scorecard.SCORECARD_LANGUAGES)
    assert benchmarks.language_rubrics("cobol") == []


class _EditClient:
    """Scripted gather/answer client: reads the gold file, then emits `reply`."""

    def __init__(self, reply, gold="pricing.py"):
        self.cfg = Config()
        self.reply = reply
        self.gold = gold
        self.actions = 0
        self.calls = 0
        self.site = ""
        self.fewshot = []
        self.chars_per_token = 0.0
        self.truncated_field = ""
        self.stream_truncated = False
        self.step_truncated = False
        self.partial_text = ""
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0, "reasoning_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "seconds": 0.0, "cost": 0.0}

    def check(self, warn=True):
        return ""

    def warmup(self):
        return None

    def loaded_models(self):
        return None

    def cancel(self):
        return None

    def provider_label(self):
        return "stub"

    def estimate_tokens(self, text):
        return max(1, len(text or "") // 4)

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        self.actions += 1
        self._rec()
        if self.actions == 1:
            return {"action": "read", "file": self.gold, "pattern": "",
                    "symbol": "", "start": 1, "end": 200, "content": "",
                    "reasoning": "read"}
        return {"action": "done", "file": "", "pattern": "", "symbol": "",
                "start": 0, "end": 0, "content": "", "reasoning": "done"}

    def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
        self._rec()
        return self.reply

    def _rec(self):
        self.calls += 1
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += 100
        self.stats["completion_tokens"] += 20
        self.stats["total_tokens"] += 120


def test_run_rubric_task_offline_scripted_client():
    rubric = benchmarks.language_rubrics("python")[0]
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.show_telemetry = False
    good = ("--- FILE: pricing.py\n<<<<<<< SEARCH\n    if quantity > 10:\n"
            "=======\n    if quantity >= 10:\n>>>>>>> REPLACE\n")
    row = benchmarks.run_rubric_task(rubric, cfg, _EditClient(good),
                                     files=rubric.fixture)
    assert row["passed"] is True
    assert row["first_apply_clean"] is True
    assert row["error"] == ""
    bad = benchmarks.run_rubric_task(rubric, cfg, _EditClient("No changes."),
                                     files=rubric.fixture)
    assert bad["passed"] is False


def test_run_scorecard_injected_runner():
    cfg = SimpleNamespace(active_tier="small", tier="", model="m1")

    def runner(rubric):
        return {"passed": True, "first_apply_clean": True, "tokens": 10,
                "seconds": 0.5, "kv_cache_hit_pct": 50.0}

    card = scorecard.run_scorecard(cfg, object(), tiers=("4b-9b",),
                                   languages=("python", "go"), runner=runner)
    assert card["tiers"] == ["4b-9b"]
    assert {e["language"] for e in card["entries"]} == {"python", "go"}
    assert all(e["tier"] == "4b-9b" and e["model"] == "m1" for e in card["entries"])
    assert all(e["pass_rate"] == 1.0 for e in card["entries"])


def test_run_scorecard_tier_guards():
    def runner(rubric):
        return {"passed": True}

    no_tier = SimpleNamespace(active_tier="", tier="", model="m")
    with pytest.raises(scorecard.ScorecardError):
        scorecard.run_scorecard(no_tier, object(), runner=runner)
    hosted = SimpleNamespace(active_tier="hosted", tier="", model="m")
    with pytest.raises(scorecard.ScorecardError):
        scorecard.run_scorecard(hosted, object(), tiers=("4b-9b",), runner=runner)


# ---------------------------------------------------------------------- CLI

def test_parser_scorecard_flags():
    ns = build_parser().parse_args(
        ["bench", "--scorecard", "--dry-run", "--json", "--tiers", "4b-9b",
         "--languages", "python,go", "--out", "c.json"])
    assert ns.scorecard and ns.dry_run and ns.json
    assert ns.tiers == "4b-9b" and ns.languages == "python,go" and ns.out == "c.json"
    ns = build_parser().parse_args(["scorecard", "render", "c.json"])
    assert ns.action == "render" and ns.file == "c.json"


def test_cli_bench_scorecard_dry_run_json(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    code = main(["bench", "--scorecard", "--dry-run", "--json",
                 "--tiers", "4b-9b", "--languages", "python,rust"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["tiers"] == ["4b-9b"]
    assert {e["language"] for e in payload["entries"]} == {"python", "rust"}
    assert all(e["tasks_total"] == 0 for e in payload["entries"])
    assert not (tmp_path / "scorecard.json").exists()  # dry-run writes nothing


def test_cli_bench_scorecard_rejects_id_and_bad_selection(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["bench", "rpn_expression_calc", "--scorecard"]) == 2
    assert main(["bench", "--scorecard", "--tiers", "bogus"]) == 2
    assert main(["bench", "--scorecard", "--languages", "cobol"]) == 2


def test_cli_bench_scorecard_run_with_fake(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cfgfile = tmp_path / "config.toml"
    cfgfile.write_text('base_url = "http://127.0.0.1:9/v1"\nmodel = "m"\n'
                       'vram_gb = 8\ntier = "small"\n', encoding="utf-8")
    from pedacito import llm as llm_mod
    monkeypatch.setattr(llm_mod, "LLMClient", lambda cfg: object())
    card = scorecard.build_scorecard([_run(model="m")],
                                     generated_at="2026-11-29T00:00:00Z")
    monkeypatch.setattr(scorecard, "run_scorecard", lambda *a, **k: card)
    out = tmp_path / "card.json"
    code = main(["bench", "--scorecard", "--out", str(out), "--json",
                 "--config", str(cfgfile)])
    assert code == 0
    assert out.is_file()
    assert json.loads(capsys.readouterr().out)["entries"][0]["model"] == "m"


def test_cli_scorecard_render(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    card = scorecard.build_scorecard([_run()], generated_at="2026-11-29T00:00:00Z")
    p = tmp_path / "card.json"
    scorecard.write_scorecard(p, card)
    assert main(["scorecard", "render", str(p)]) == 0
    out = capsys.readouterr().out
    assert "| Tier | Model | Language |" in out and "4b-9b" in out
    assert main(["scorecard", "render", str(tmp_path / "missing.json")]) == 2