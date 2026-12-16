"""WP-9208-B1 real-boundary tests for CLI/SDK/RPC strict budget wiring.

Exercises the real ``pdc``/CLI argparse + subprocess boundary, the real
loopback HTTP provider harness (``LoopbackMultiProviderServer``), real
filesystem receipts, and the real Python SDK over the stdio RPC process.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import i18n, index as index_mod  # noqa: E402
from pedacito.config import load  # noqa: E402
from pedacito.sdk import PedacitoClient  # noqa: E402
from tests.helpers.v092_harnesses import (  # noqa: E402
    LoopbackMultiProviderServer,
    isolated_xdg_env,
)


def _run_env(tmp_path: Path) -> dict[str, str]:
    env = isolated_xdg_env(tmp_path / "xdg")
    root = str(Path(__file__).resolve().parents[1])
    old = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = root if not old else root + os.pathsep + old
    return env


def _make_repo(tmp_path: Path, *,
               base_url: str,
               model: str = "gpt-mock",
               prices: bool = True,
               billing_mode: str | None = None,
               hosted: bool = True,
               extra: str = "") -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_text(
        "LIMIT = 10\n\n\ndef check(n):\n    return n < LIMIT\n",
        encoding="utf-8")
    cfg_path = tmp_path / "user.toml"
    lines = [
        "vram_gb = 8",
        "refresh_summaries = 0",
        "log_sessions = false",
        "log_events = false",
        "auto_micro_calibrate = false",
    ]
    if extra:
        lines.append(extra)
    lines += [
        "[profiles.mock]",
        f'base_url = "{base_url}"',
        f'model = "{model}"',
        'provider = "openai"',
        "api_key = \"sk-mock-wp9208b1-000000000000\"",
    ]
    if hosted:
        lines.append('tier = "hosted"')
    else:
        lines.append('tier = "tiny"')
    if prices:
        lines += [
            "price_input_per_mtok = 10.0",
            "price_output_per_mtok = 30.0",
        ]
    if billing_mode:
        lines.append(f'billing_mode = "{billing_mode}"')
    cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return repo, cfg_path, tmp_path


def _prepare(tmp_path: Path, srv: LoopbackMultiProviderServer, **kwargs):
    repo, cfg_path, root = _make_repo(
        tmp_path, base_url=srv.openai_base_url, **kwargs)
    cfg = load(root=repo, explicit=cfg_path, profile="mock")
    index_mod.build([str(repo)], cfg, client=None, summarise=False,
                    root=repo, verbose=False)
    return repo, cfg_path, root


def _cli(repo: Path, env: dict[str, str], *args: str,
         timeout: int = 90) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pedacito", *args],
        cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=timeout)


# --------------------------------------------------------------- required (a)


def test_cli_ask_strict_tiny_cap_refuses_before_wire_and_nonzero(tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "text": "Reply with OK only.",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
    }) as srv:
        repo, cfg_path, _ = _prepare(tmp_path, srv)
        env = _run_env(tmp_path)
        proc = _cli(
            repo, env, "ask", str(repo), "--profile", "mock",
            "--config", str(cfg_path), "-t", "Reply with OK only.",
            "--print", "--no-review", "--steps", "1",
            "--max-cost", "0.0001", "--strict-cost")
        assert proc.returncode != 0
        assert srv.requests_for("openai") == []
        assert srv.requests == []
        combined = (proc.stdout + proc.stderr).lower()
        assert "strict" in combined and "refus" in combined
        receipts = list((repo / ".pedacito" / "receipts").glob("*.json"))
        assert receipts, "strict refusal must still persist a receipt"
        receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
        assert receipt["root_task_id"]
        assert {"metered_api_usd", "flat_rate_quota_calls",
                "local_gpu_calls"} <= set(receipt["totals"])


# --------------------------------------------------------------- required (b)


def test_cli_auto_strict_tiny_cap_never_ticks_task_or_prints_complete(
        tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "text": "No files were changed.",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
    }) as srv:
        repo, cfg_path, _ = _prepare(tmp_path, srv)
        plan = repo / "PLAN.md"
        plan.write_text("- [ ] Fix app.py\n", encoding="utf-8")
        env = _run_env(tmp_path)
        proc = _cli(
            repo, env, "auto", str(repo), "--plan", "PLAN.md", "--apply",
            "--profile", "mock", "--config", str(cfg_path),
            "--max-cost", "0.0001", "--strict-cost")
        assert proc.returncode != 0
        assert "- [x]" not in plan.read_text(encoding="utf-8")
        assert "- [ ] Fix app.py" in plan.read_text(encoding="utf-8")
        assert "All tasks complete." not in proc.stdout
        assert "All tasks complete." not in proc.stderr
        assert srv.requests_for("openai") == []
        assert srv.requests == []
        receipts = list((repo / ".pedacito" / "receipts").glob("*.json"))
        assert receipts
        json.loads(receipts[0].read_text(encoding="utf-8"))


# --------------------------------------------------------------- required (c)


def test_cli_ask_strict_unknown_pricing_refuses_before_wire(tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "text": "should never be dispatched",
    }) as srv:
        repo, cfg_path, _ = _prepare(
            tmp_path, srv, model="mystery-unpriced-model-v092", prices=False)
        env = _run_env(tmp_path)
        proc = _cli(
            repo, env, "ask", str(repo), "--profile", "mock",
            "--config", str(cfg_path), "-t", "Reply with OK only.",
            "--print", "--no-review", "--steps", "1", "--strict-cost")
        assert proc.returncode != 0
        assert srv.requests == []
        combined = (proc.stdout + proc.stderr).lower()
        assert "unknown" in combined or "desconoc" in combined


# --------------------------------------------------------------- required (d)


def test_cli_run_within_cap_exports_receipt_and_budget_metadata(tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "text": "No changes needed.",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
    }) as srv:
        repo, cfg_path, _ = _prepare(tmp_path, srv)
        env = _run_env(tmp_path)
        receipt_path = tmp_path / "explicit_receipt.json"
        proc = _cli(
            repo, env, "ask", str(repo), "--profile", "mock",
            "--config", str(cfg_path), "-t", "Reply with OK only.",
            "--json", "--steps", "1", "--max-cost", "5.0",
            "--strict-cost", "--receipt", str(receipt_path))
        assert proc.returncode == 0, proc.stderr
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        assert len(lines) == 1
        payload = json.loads(lines[0])
        assert payload["ok"] is True
        assert payload["budget_mode"] == "strict"
        assert payload["receipt_path"] == str(receipt_path)
        totals = payload["cost_totals"]
        assert totals["metered_api_usd"] > 0.0
        assert "flat_rate_quota_calls" in totals
        assert "local_gpu_calls" in totals
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["root_task_id"]
        assert receipt["budget_mode"] == "strict"
        assert receipt["totals"]["metered_api_usd"] > 0.0
        assert receipt["totals"]["flat_rate_quota_calls"] == 0
        assert receipt["totals"]["local_gpu_calls"] == 0
        assert "metered API" in proc.stderr
        assert "strict ceiling" in proc.stderr.lower()


def test_cli_advisory_vs_strict_labels_and_default_receipt_path(tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "text": "No changes needed.",
        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
    }) as srv:
        repo, cfg_path, _ = _prepare(tmp_path, srv)
        env = _run_env(tmp_path)
        proc = _cli(
            repo, env, "ask", str(repo), "--profile", "mock",
            "--config", str(cfg_path), "-t", "Reply with OK only.",
            "--json", "--steps", "1", "--max-cost", "5.0")
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(
            [ln for ln in proc.stdout.splitlines() if ln.strip()][-1])
        assert payload["budget_mode"] == "advisory"
        assert "advisory estimate" in proc.stderr.lower()
        receipts = list((repo / ".pedacito" / "receipts").glob("*.json"))
        assert receipts
        receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
        assert receipt["root_task_id"] == receipts[0].stem
        assert receipt["budget_mode"] == "advisory"
        assert receipt["totals"]["metered_api_usd"] > 0.0


def test_cli_receipt_separates_flat_rate_and_local_gpu_modes(tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "text": "No changes needed.",
        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
    }) as srv:
        repo, cfg_path, _ = _prepare(
            tmp_path / "flat", srv, billing_mode="token_plan")
        env = _run_env(tmp_path / "flat")
        receipt_path = tmp_path / "flat_receipt.json"
        proc = _cli(
            repo, env, "ask", str(repo), "--profile", "mock",
            "--config", str(cfg_path), "-t", "Reply with OK only.",
            "--print", "--no-review", "--steps", "1",
            "--max-cost", "5.0", "--strict-cost",
            "--receipt", str(receipt_path))
        assert proc.returncode == 0, proc.stderr
        flat = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert flat["totals"]["flat_rate_quota_calls"] >= 1
        assert flat["totals"]["metered_api_usd"] == 0.0
        assert flat["totals"]["local_gpu_calls"] == 0

    with LoopbackMultiProviderServer(default_scenario={
        "text": "No changes needed.",
        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
    }) as srv:
        repo, cfg_path, _ = _prepare(
            tmp_path / "local", srv, hosted=False, prices=False)
        env = _run_env(tmp_path / "local")
        receipt_path = tmp_path / "local_receipt.json"
        proc = _cli(
            repo, env, "ask", str(repo), "--profile", "mock",
            "--config", str(cfg_path), "-t", "Reply with OK only.",
            "--print", "--no-review", "--steps", "1",
            "--max-cost", "5.0", "--strict-cost",
            "--receipt", str(receipt_path))
        assert proc.returncode == 0, proc.stderr
        local = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert local["totals"]["local_gpu_calls"] >= 1
        assert local["totals"]["metered_api_usd"] == 0.0
        assert local["totals"]["flat_rate_quota_calls"] == 0


# ---------------------------------------------------- SDK / RPC strict wiring


def test_sdk_rpc_binds_ledger_and_surfaces_receipt_cost_metadata(tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "text": "No changes needed.",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
    }) as srv:
        repo, cfg_path, _ = _prepare(tmp_path, srv)
        env = _run_env(tmp_path)
        client = PedacitoClient(
            repo, profile="mock", config_path=cfg_path,
            python_exe=sys.executable, timeout_s=45.0, env=env)
        try:
            client.start()
            refused = client.ask(
                "Reply with OK only.", events=False,
                strict_cost=True, max_cost=0.0001)
            assert srv.requests_for("openai") == []
            assert refused.cost["budget_mode"] == "strict"
            assert refused.cost.get("budget_refused") is True
            receipt_path = Path(refused.cost["receipt_path"])
            assert receipt_path.is_file()
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            assert receipt["budget_mode"] == "strict"

            srv.clear_requests()
            explicit = tmp_path / "rpc_receipt.json"
            ok = client.ask(
                "Reply with OK only.", events=False,
                strict_cost=True, max_cost=5.0, receipt=explicit)
            assert ok.cost["budget_mode"] == "strict"
            assert ok.cost["metered_api_usd"] > 0.0
            assert ok.cost["receipt_path"] == str(explicit)
            assert getattr(ok, "receipt_path", None) == str(explicit)
            assert explicit.is_file()
            assert json.loads(explicit.read_text(encoding="utf-8"))[
                "totals"]["metered_api_usd"] > 0.0
        finally:
            client.close()


def test_budget_labels_exist_in_all_seven_locales():
    keys = (
        "cli.opt.receipt",
        "cli.budget.label.strict",
        "cli.budget.label.advisory",
        "cli.budget.label.uncapped",
        "cli.budget.refusal.strict",
        "cli.budget.refusal.advisory",
        "cli.budget.receipt",
        "cli.budget.totals",
        "cli.budget.receipt_export_failed",
    )
    for lang in i18n.SUPPORTED_LANGUAGES:
        catalog = i18n.load_catalog(lang)
        assert all(key in catalog and str(catalog[key]).strip()
                   for key in keys), lang
        strict = i18n.t("cli.budget.label.strict", lang=lang, cap="1")
        advisory = i18n.t("cli.budget.label.advisory", lang=lang, cap="1")
        assert strict != advisory
