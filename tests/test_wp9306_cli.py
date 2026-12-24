"""WP-9306 workstream B: offline CLI surface (plan §5/§7 matrix).

Covers the `pdc bench economy` entry through cli/cmd_tools.py:_cmd_bench,
cli/specs.py and cli/dispatch.py: it must exit through a model-free path
BEFORE normal bench execution (no config load, no model client, no live
benchmark run), produce the readable/full-precision report and write its
exports. Also covers the genuinely offline `models show --offline`
explanation path and the mandatory economy on/off semantics (the opt-in
reductions never change existing CLI behaviour).

Offline only: no network, no paid probes, no model calls.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import economy_benchmark as eb


# ---------------------------------------------------------------------------
# Parser surface (cli/specs.py)
# ---------------------------------------------------------------------------

def test_parser_accepts_bench_economy():
    import argparse
    from pedacito.cli import build_parser
    parser = build_parser()
    args = parser.parse_args(["bench", "economy"])
    assert args.cmd == "bench"
    assert args.benchmark == "economy"
    # The bench subcommand help documents the offline comparator.
    sub = next(a for a in parser._actions
               if isinstance(a, argparse._SubParsersAction))
    bench_help = sub.choices["bench"].format_help()
    assert "economy" in bench_help


def test_parser_models_offline_flag():
    from pedacito.cli import build_parser
    parser = build_parser()
    args = parser.parse_args(["models", "show", "--offline"])
    assert args.action == "show"
    assert args.offline is True


# ---------------------------------------------------------------------------
# `bench economy` exits model-free before normal bench execution
# ---------------------------------------------------------------------------

def _no_model(monkeypatch):
    """Every path that would load a config, build a client or run a live
    benchmark raises; the economy path must never touch them."""

    def _boom(*a, **k):
        raise AssertionError("model-free path violated: unexpected "
                             "config/model/live-benchmark access")

    import pedacito.benchmarks as benchmarks_mod
    import pedacito.llm as llm_mod
    monkeypatch.setattr(benchmarks_mod, "run_benchmark", _boom)
    monkeypatch.setattr(llm_mod.LLMClient, "__init__", _boom)
    from pedacito.cli import cmd_tools
    monkeypatch.setattr(cmd_tools, "_config", _boom, raising=False)
    monkeypatch.setattr(cmd_tools, "_light_config", _boom, raising=False)


def test_bench_economy_dispatch_model_free(monkeypatch, capsys):
    _no_model(monkeypatch)
    from pedacito.cli import dispatch
    rc = dispatch.main(["bench", "economy", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["manifest"]["schema"] == eb.MANIFEST_SCHEMA
    assert payload["report"]["schema"] == eb.REPORT_SCHEMA
    assert payload["report"]["adoption"]["adoption_eligible"] is False
    assert payload["schedule_entries"] >= 30 * 3 * 7


def test_bench_economy_readable_output(monkeypatch, capsys):
    _no_model(monkeypatch)
    from pedacito.cli import dispatch
    rc = dispatch.main(["bench", "economy"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "WP-9306 economy benchmark report" in captured.out
    assert eb.REPORT_SCHEMA in captured.out
    assert "UNAVAILABLE HISTORICAL EXECUTION" in captured.out
    assert "Offline readiness only" in captured.err


def test_bench_economy_writes_exports(monkeypatch, tmp_path, capsys):
    _no_model(monkeypatch)
    from pedacito.cli import dispatch
    out_dir = tmp_path / "econ"
    rc = dispatch.main(["bench", "economy", "--dir", str(out_dir)])
    assert rc == 0
    assert (out_dir / "wp9306_economy_report.json").is_file()
    assert (out_dir / "wp9306_economy_report.txt").is_file()
    assert (out_dir / "wp9306_economy_manifest.json").is_file()
    payload = json.loads(
        (out_dir / "wp9306_economy_report.json").read_text(encoding="utf-8"))
    assert payload["report"]["schema"] == eb.REPORT_SCHEMA
    # Full precision survives the JSON export.
    capsys.readouterr()
    json_rc = dispatch.main(["bench", "economy", "--json",
                             "--dir", str(out_dir)])
    assert json_rc == 0
    stdout = capsys.readouterr().out
    assert json.loads(stdout)["report"]["conditions"][
        eb.CONDITION_ECONOMY_ON]["spend_usd"] is not None


def test_bench_economy_never_reaches_normal_bench(monkeypatch):
    """The normal bench execution path is poisoned: reaching it fails the
    test, so rc==0 proves `bench economy` exited before it."""
    reached = []

    def _run_benchmark(**kw):
        reached.append(kw)
        raise AssertionError("normal bench execution reached")

    import pedacito.benchmarks as benchmarks_mod
    monkeypatch.setattr(benchmarks_mod, "run_benchmark", _run_benchmark)
    from pedacito.cli import cmd_tools
    args = SimpleNamespace(benchmark="economy", list=False, recent=False,
                           json=True, out_dir=None, scorecard=False,
                           bench_args=[], strict=False, profile="")
    rc = cmd_tools._cmd_bench(args)
    assert rc == 0
    assert reached == []


# ---------------------------------------------------------------------------
# Existing bench behaviour is unchanged (economy on/off semantics)
# ---------------------------------------------------------------------------

def test_unknown_benchmark_still_uses_normal_path(monkeypatch):
    """A non-economy benchmark id still routes to the normal path (which we
    poison here): the economy branch must not swallow other ids."""
    import pedacito.benchmarks as benchmarks_mod

    class _Stop(Exception):
        pass

    def _run_benchmark(**kw):
        raise _Stop()

    monkeypatch.setattr(benchmarks_mod, "run_benchmark", _run_benchmark)
    monkeypatch.setattr(
        benchmarks_mod, "default_benchmarks_root",
        lambda cfg, current_root=None: Path("/tmp/wp9306-bench"))
    from pedacito.cli import cmd_tools
    from pedacito.config import Config
    cfg = Config()
    monkeypatch.setattr(cmd_tools, "_config", lambda args: cfg)
    monkeypatch.setattr(cmd_tools, "_bench_current_root",
                        lambda args: None, raising=False)
    args = SimpleNamespace(benchmark="nonexistent-id", list=False,
                           recent=False, json=False, out_dir=None,
                           scorecard=False, bench_args=[], strict=False,
                           profile="", model_timeout=10,
                           holdout_timeout=10)
    with pytest.raises(_Stop):
        cmd_tools._cmd_bench(args)


# ---------------------------------------------------------------------------
# Offline models explanation path (cli/cmd_models.py)
# ---------------------------------------------------------------------------

def test_economy_offline_view_economy_mode():
    from pedacito.cli.cmd_models import _economy_offline_view
    from pedacito.config import Config
    cfg = Config()
    cfg.model_policy_mode = "economy"
    cfg.cost_optimization = "auto"
    view = _economy_offline_view(cfg)
    assert view["policy_mode"] == "economy"
    assert view["savings_claimed"] is False
    assert view["counters_are_observations"] is True
    assert any("economy mode ranks" in n for n in view["notes"])
    assert any("conservatively retains" in n for n in view["notes"])


def test_economy_offline_view_opt_in_and_off():
    from pedacito.cli.cmd_models import _economy_offline_view
    from pedacito.config import Config
    cfg = Config()
    view = _economy_offline_view(cfg)
    assert view["policy_mode"] == ""
    assert any("opt-in" in n for n in view["notes"])
    cfg.model_policy_mode = "economy"
    cfg.cost_optimization = "off"
    view2 = _economy_offline_view(cfg)
    assert any("cost_optimization=off" in n for n in view2["notes"])


def test_models_show_offline_skips_metadata_fetch(monkeypatch, capsys):
    from pedacito.cli import cmd_models
    from pedacito.config import Config
    captured = {}

    def _build_report(cfg, **kw):
        captured["fetch_metadata"] = kw.get("fetch_metadata")
        return {"model": "m", "profiles": {}}

    monkeypatch.setattr(cmd_models, "_light_config",
                        lambda args: Config())
    monkeypatch.setattr("pedacito.profiler.build_report", _build_report)
    args = SimpleNamespace(offline=True, json=True, model=None,
                           profile="")
    rc = cmd_models._cmd_models_show(args)
    assert rc == 0
    assert captured["fetch_metadata"] is False
    payload = json.loads(capsys.readouterr().out)
    assert "economy" in payload
    assert payload["economy"]["savings_claimed"] is False