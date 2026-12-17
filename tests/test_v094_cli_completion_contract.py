"""WP05 (P1): explicit receipt export and CLI completion reporting.

Covers the v0.9.4 dogfooding P1 repairs:

* R07 -- an explicitly requested ``--receipt`` export must fail the command
  when the write fails, never print a successful ``Cost receipt:`` location
  for a missing/invalid artifact, and preserve billing evidence and the
  underlying task failure when both fail.
* R05 -- ``ask``/``auto`` completion consumes WP06's authoritative terminal
  result instead of trusting a reply's own no-op/complete claim.
* R10 -- resumed prior context is passed separately from the actionable task
  text, never concatenated into the emitted task/coverage input.
* R09 -- the parsed ``--attach-daemon`` flag reaches both TUI startup paths.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoint, cli, events, index as index_mod  # noqa: E402
from pedacito.cli import cmd_run  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Result  # noqa: E402
from pedacito.loop.types import TaskResult  # noqa: E402
from pedacito.verify import RequirementTracker  # noqa: E402


class StubClient:
    """Minimal scripted client for CLI runs that stub loop.run_task."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.on_call = None
        self.on_start = None
        self.site = ""
        self.fewshot: list = []
        self.chars_per_token = 0.0
        self.truncated_field = ""
        self.stream_truncated = False
        self.step_truncated = False
        self.partial_text = ""
        self.actions = 0
        self.calls = 0
        self.stats = {"calls": 0, "prompt_tokens": 0,
                      "completion_tokens": 0, "total_tokens": 0,
                      "reasoning_tokens": 0, "cached_tokens": 0,
                      "cache_write_tokens": 0, "seconds": 0.0,
                      "cost": 0.0}

    def check(self, warn: bool = True):
        return ""

    def warmup(self):
        return None

    def cancel(self):
        return None

    def telemetry(self):
        return {
            "context_utilization_pct": 0,
            "last_prompt_tokens": 0,
            "context_tokens": 8192,
            "last_tok_per_s": 0.0,
            "avg_tok_per_s": 0.0,
            "last_completion_tokens": 0,
            "cache_hit_pct": 0.0,
        }


def _setup_project(tmp_path: Path, files: dict[str, str] | None = None,
                   extra_cfg: str = ""):
    proj = tmp_path / "proj"
    proj.mkdir()
    for rel, text in (files or {"app.py": "VALUE = 1\n"}).items():
        p = proj / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg_file = tmp_path / "user.toml"
    cfg_file.write_text(
        "vram_gb = 8\n"
        "refresh_summaries = 0\n"
        "log_sessions = false\n"
        "show_telemetry = false\n"
        "backup = false\n"
        + extra_cfg,
        encoding="utf-8",
    )
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "stub-model"
    cfg.refresh_summaries = 0
    cfg.log_sessions = False
    cfg.show_telemetry = False
    cfg.log_events = True
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False,
                          root=proj)
    return proj, cfg_file, idx


def _install_stub_runtime(monkeypatch, idx, *, run_task=None):
    def make_client(run_cfg):
        return StubClient(run_cfg)

    monkeypatch.setattr(cli, "LLMClient", make_client)
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    if run_task is not None:
        monkeypatch.setattr(cli.loop, "run_task", run_task)


def _ask_args(proj, cfg_file, *extra):
    return [
        "ask", str(proj), "-t", "Update app.py to set VALUE = 2",
        "--config", str(cfg_file), "--model", "stub-model",
        "--url", "http://127.0.0.1:9/v1", *extra,
    ]


def _tr(idx, *, reply="", results=None, applied=False, changed=None,
        ok=None, settled=None, tests_ok=None, no_change_needed=False):
    return TaskResult(
        list(results or []), reply, bool(applied), list(changed or []),
        idx, None, [], ok=ok, settled=settled, tests_ok=tests_ok,
        no_change_needed=bool(no_change_needed),
    )


# ---------------------------------------------------------------------------
# R07 -- explicit receipt export failure / honest receipt reporting
# ---------------------------------------------------------------------------

class _FakeLedger:
    def snapshot(self):
        return {
            "strict": False, "budget_mode": "uncapped", "max_cost_usd": 0.0,
            "spent_usd": 1.25, "reserved_usd": 0.0, "committed_usd": 1.25,
            "remaining_usd": None, "poisoned": False,
        }


class _WriteFailBilling:
    """Builds a receipt in memory, fails only the artifact write."""

    def __init__(self):
        self.write_attempts = 0

    def export_receipt(self, _ledger, output_path=None):
        if output_path is not None:
            self.write_attempts += 1
            raise OSError("disk full")
        return {
            "root_task_id": "task_wp05_receipt",
            "totals": {
                "metered_api_usd": 1.25,
                "flat_rate_quota_calls": 0,
                "flat_rate_quota_tokens": 0,
                "local_gpu_calls": 0,
                "local_gpu_seconds": 0.0,
                "electricity_usd_est": 0.0,
                "refused_attempts": 0,
            },
        }


def _scope_for(tmp_path: Path, receipt_path: Path, *, explicit: bool = True):
    cfg = Config()
    cfg.max_cost = 5.0
    args = SimpleNamespace(receipt=str(receipt_path) if explicit else None)
    scope = cmd_run._BudgetScope(args, cfg, tmp_path, "ask")
    scope.ledger = _FakeLedger()
    scope.billing = _WriteFailBilling()
    scope.receipt_path = receipt_path
    scope.receipt_explicit = explicit
    scope.root_task_id = "task_wp05_receipt"
    return scope


def test_explicit_receipt_write_failure_fails_and_hides_missing_location(
        tmp_path, capsys):
    target = tmp_path / "out" / "receipt.json"
    scope = _scope_for(tmp_path, target, explicit=True)
    meta = scope.meta()
    assert meta["totals"]["metered_api_usd"] == 1.25
    assert meta["receipt_path"] == ""
    assert "disk full" in meta["receipt_export_error"]
    assert meta["receipt_export_failed"] is True

    scope.close()
    err = capsys.readouterr().err
    assert scope.explicit_export_failed is True
    assert "could not write cost receipt" in err.lower()
    assert f"Cost receipt: {target}" not in err
    # Billing evidence survives the failed write.
    assert "Cost totals:" in err and "$1.2500" in err


def test_implicit_receipt_write_failure_warns_without_claiming_location(
        tmp_path, capsys):
    target = tmp_path / "out" / "default.json"
    scope = _scope_for(tmp_path, target, explicit=False)
    scope.close()
    err = capsys.readouterr().err
    assert scope.explicit_export_failed is False
    assert "could not write cost receipt" in err.lower()
    assert f"Cost receipt: {target}" not in err
    assert "Cost totals:" in err


def test_cost_receipt_line_requires_existing_valid_json(tmp_path, capsys):
    target = tmp_path / "bad.json"
    target.write_text("not json", encoding="utf-8")
    assert cmd_run._receipt_file_valid(target) is False
    valid = tmp_path / "good.json"
    valid.write_text(json.dumps({
        "root_task_id": "task_x",
        "totals": {"metered_api_usd": 0.0},
    }), encoding="utf-8")
    assert cmd_run._receipt_file_valid(valid) is True

    scope = _scope_for(tmp_path, valid, explicit=True)
    scope.ledger = _FakeLedger()
    # A successful export writes a valid artifact and prints its location.
    class _GoodBilling:
        def export_receipt(self, ledger, output_path=None):
            receipt = {
                "root_task_id": "task_wp05_receipt",
                "totals": {"metered_api_usd": 1.25},
            }
            if output_path is not None:
                Path(output_path).write_text(
                    json.dumps(receipt), encoding="utf-8")
            return receipt

    scope.billing = _GoodBilling()
    scope.close()
    err = capsys.readouterr().err
    assert f"Cost receipt: {valid}" in err
    assert "could not write cost receipt" not in err.lower()


def test_cli_explicit_receipt_failure_exits_nonzero_without_cost_receipt_line(
        tmp_path, monkeypatch, capsys):
    proj, cfg_file, idx = _setup_project(tmp_path)
    blocker = tmp_path / "receipt_not_a_dir"
    blocker.write_text("blocker", encoding="utf-8")
    bad = blocker / "ask_receipt.json"

    def fake_run(root, cfg, client, agent, idx_, task, **kw):
        return _tr(idx_, reply="done", ok=True)

    _install_stub_runtime(monkeypatch, idx, run_task=fake_run)
    code = cli.main(_ask_args(
        proj, cfg_file, "--print", "--no-review", "--receipt", str(bad)))
    captured = capsys.readouterr()
    assert code == 1
    assert not bad.exists()
    assert "could not write cost receipt" in captured.err.lower()
    assert f"Cost receipt: {bad}" not in captured.err
    assert "Cost totals:" in captured.err


def test_cli_explicit_receipt_failure_json_preserves_billing_evidence(
        tmp_path, monkeypatch, capsys):
    proj, cfg_file, idx = _setup_project(tmp_path)
    blocker = tmp_path / "receipt_not_a_dir"
    blocker.write_text("blocker", encoding="utf-8")
    bad = blocker / "ask_receipt.json"

    def fake_run(root, cfg, client, agent, idx_, task, **kw):
        agent.requirements = RequirementTracker(task)
        result = Result(True, "app.py", "applied", before="VALUE = 1\n",
                        after="VALUE = 2\n")
        (proj / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        return _tr(idx_, reply="done", results=[result], applied=True,
                   changed=["app.py"], ok=True, settled=True)

    _install_stub_runtime(monkeypatch, idx, run_task=fake_run)
    code = cli.main(_ask_args(
        proj, cfg_file, "--apply", "--json", "--receipt", str(bad)))
    captured = capsys.readouterr()
    assert code == 1
    payload = json.loads([ln for ln in captured.out.splitlines()
                          if ln.strip()][-1])
    assert payload["ok"] is False
    assert "cost receipt export failed" in payload["error"].lower()
    assert payload["receipt_path"] == ""
    assert payload["receipt_export_failed"] is True
    assert "cost_totals" in payload
    assert f"Cost receipt: {bad}" not in captured.err


def test_failed_task_and_failed_export_preserve_both_failures(
        tmp_path, monkeypatch, capsys):
    proj, cfg_file, idx = _setup_project(tmp_path)
    blocker = tmp_path / "receipt_not_a_dir"
    blocker.write_text("blocker", encoding="utf-8")
    bad = blocker / "ask_receipt.json"

    def fake_run(root, cfg, client, agent, idx_, task, **kw):
        agent.requirements = RequirementTracker(task)
        return _tr(idx_, reply="No changes needed.", ok=True, settled=False,
                   no_change_needed=True)

    _install_stub_runtime(monkeypatch, idx, run_task=fake_run)
    code = cli.main(_ask_args(
        proj, cfg_file, "--apply", "--print", "--no-review",
        "--receipt", str(bad)))
    captured = capsys.readouterr()
    assert code == 1
    assert "terminal result 'outstanding'" in captured.err
    assert "could not write cost receipt" in captured.err.lower()
    assert "Cost totals:" in captured.err
    assert f"Cost receipt: {bad}" not in captured.err
    assert not bad.exists()


# ---------------------------------------------------------------------------
# R05 -- ask/auto completion consumes WP06's authoritative terminal result
# ---------------------------------------------------------------------------

def test_ask_two_phase_zero_edit_noop_is_not_complete(
        tmp_path, monkeypatch, capsys):
    proj, cfg_file, idx = _setup_project(tmp_path)

    def fake_run(root, cfg, client, agent, idx_, task, **kw):
        agent.requirements = RequirementTracker(task)
        return _tr(idx_, reply="No changes needed.", ok=True, settled=False,
                   no_change_needed=True)

    _install_stub_runtime(monkeypatch, idx, run_task=fake_run)
    code = cli.main(_ask_args(
        proj, cfg_file, "--apply", "--json", "--no-review",
        "--execution-mode", "two_phase"))
    captured = capsys.readouterr()
    assert code == 1
    payload = json.loads([ln for ln in captured.out.splitlines()
                          if ln.strip()][-1])
    assert payload["ok"] is False
    assert "outstanding" in payload["error"]


def test_ask_consumes_emitted_noop_after_completion_as_success(
        tmp_path, monkeypatch, capsys):
    proj, cfg_file, idx = _setup_project(tmp_path)

    def fake_run(root, cfg, client, agent, idx_, task, **kw):
        events.get(root, cfg).emit(
            "two_phase_status", status="no_op_after_completion", ok=True,
            reason="every obligation is already accepted and verified")
        return _tr(idx_, reply="No changes needed.", ok=True, settled=False,
                   no_change_needed=True)

    _install_stub_runtime(monkeypatch, idx, run_task=fake_run)
    code = cli.main(_ask_args(
        proj, cfg_file, "--apply", "--json", "--no-review",
        "--execution-mode", "two_phase"))
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads([ln for ln in captured.out.splitlines()
                          if ln.strip()][-1])
    assert payload["ok"] is True


def test_ask_consumes_emitted_terminal_failure_event(
        tmp_path, monkeypatch, capsys):
    proj, cfg_file, idx = _setup_project(tmp_path)

    def fake_run(root, cfg, client, agent, idx_, task, **kw):
        events.get(root, cfg).emit(
            "repair_status", status="repair_failed", ok=False,
            reason="necessary repair failed: 1 obligation(s) remain")
        return _tr(idx_, reply="No changes needed.", ok=True, settled=False,
                   no_change_needed=True)

    _install_stub_runtime(monkeypatch, idx, run_task=fake_run)
    code = cli.main(_ask_args(
        proj, cfg_file, "--apply", "--print", "--no-review",
        "--execution-mode", "two_phase"))
    captured = capsys.readouterr()
    assert code == 1
    assert "repair_failed" in captured.err
    assert "necessary repair failed" in captured.err


def test_auto_completion_does_not_tick_an_authoritative_failure_done(
        tmp_path, monkeypatch, capsys):
    proj, cfg_file, idx = _setup_project(tmp_path)
    plan = proj / "PLAN.md"
    plan.write_text("- [ ] Update app.py to set VALUE = 2\n", encoding="utf-8")
    calls = {"n": 0}

    def fake_run(root, cfg, client, agent, idx_, task, **kw):
        calls["n"] += 1
        agent.requirements = RequirementTracker(task)
        return _tr(idx_, reply="No changes needed.", ok=True, settled=False,
                   no_change_needed=True)

    _install_stub_runtime(monkeypatch, idx, run_task=fake_run)
    code = cli.main([
        "auto", str(proj), "--plan", "PLAN.md", "--apply",
        "--config", str(cfg_file), "--model", "stub-model",
        "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase",
    ])
    captured = capsys.readouterr()
    assert code == 1
    assert calls["n"] >= 1
    assert "All tasks complete." not in captured.err
    assert "All tasks complete." not in captured.out
    assert "Unable to complete" in captured.err or \
        "task declared itself incomplete" in captured.err or \
        "terminal result" in captured.err
    assert "- [ ]" in plan.read_text(encoding="utf-8")


def test_auto_successful_edit_still_reports_completion(
        tmp_path, monkeypatch, capsys):
    proj, cfg_file, idx = _setup_project(tmp_path)
    plan = proj / "PLAN.md"
    plan.write_text("- [ ] Update app.py to set VALUE = 2\n", encoding="utf-8")

    def fake_run(root, cfg, client, agent, idx_, task, **kw):
        agent.requirements = RequirementTracker(task)
        result = Result(True, "app.py", "applied", before="VALUE = 1\n",
                        after="VALUE = 2\n")
        (proj / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        return _tr(idx_, reply="done", results=[result], applied=True,
                   changed=["app.py"], ok=True, settled=True)

    _install_stub_runtime(monkeypatch, idx, run_task=fake_run)
    code = cli.main([
        "auto", str(proj), "--plan", "PLAN.md", "--apply",
        "--config", str(cfg_file), "--model", "stub-model",
        "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase",
    ])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert "All tasks complete." in captured.err
    assert "- [x] Update app.py to set VALUE = 2" in plan.read_text(
        encoding="utf-8")


# ---------------------------------------------------------------------------
# R10 -- prior context is separate from actionable task text
# ---------------------------------------------------------------------------

def test_ask_continue_passes_prior_context_separately_from_task(
        tmp_path, monkeypatch, capsys):
    proj, cfg_file, idx = _setup_project(tmp_path)
    cfg = Config()
    cfg.log_sessions = True
    checkpoint.save(
        proj, "ask", "Wire the contact form in form.py",
        [{"role": "user", "content": "wire the form"}],
        "I wired the form.", cfg)
    seen: dict = {}

    def fake_run(root, cfg_obj, client, agent, idx_, task, **kw):
        seen["task"] = task
        seen["prior"] = str(
            getattr(cfg_obj, "_conversation_context", "") or "")
        return _tr(idx_, reply="done", ok=True)

    _install_stub_runtime(monkeypatch, idx, run_task=fake_run)
    new_task = "Remove the stale banner from header.py"
    code = cli.main([
        "ask", str(proj), "-t", new_task, "--continue",
        "--config", str(cfg_file), "--model", "stub-model",
        "--url", "http://127.0.0.1:9/v1", "--print", "--no-review",
    ])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert seen["task"] == new_task
    assert "PRIOR CONVERSATION" not in seen["task"]
    assert "NEW TASK" not in seen["task"]
    assert "Wire the contact form in form.py" in seen["prior"]
    assert new_task not in seen["prior"]


# ---------------------------------------------------------------------------
# R09 -- --attach-daemon reaches both TUI startup paths
# ---------------------------------------------------------------------------

def _tui_cfg_file(tmp_path):
    cfg_file = tmp_path / "tui.toml"
    cfg_file.write_text(
        "vram_gb = 8\nrefresh_summaries = 0\nlog_sessions = false\n"
        "show_telemetry = false\n",
        encoding="utf-8",
    )
    return cfg_file


def test_tui_attach_daemon_reaches_session_startup_path(
        tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg_file = _tui_cfg_file(tmp_path)
    from pedacito import tui as tui_mod
    seen: dict = {}

    class FakeTuiSession:
        def __init__(self, root, cfg, **kw):
            seen.update(kw)
            seen["root"] = root
            self.resume_context = ""
            self._resume_ctx_from_store = False

        def run(self):
            return 0

    monkeypatch.setattr(tui_mod, "TuiSession", FakeTuiSession)
    rc = cli.main([
        "tui", str(proj), "--config", str(cfg_file), "--no-apply",
        "--width", "80", "--height", "24", "--attach-daemon",
    ])
    assert rc == 0
    assert seen.get("attach_daemon") is True


def test_tui_attach_daemon_reaches_run_tui_startup_path(
        tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg_file = _tui_cfg_file(tmp_path)
    from pedacito import tui as tui_mod
    seen: dict = {}

    def fake_run_tui(root, cfg, **kw):
        seen.update(kw)
        seen["root"] = root
        return 0

    monkeypatch.setattr(tui_mod, "run_tui", fake_run_tui)
    rc = cli.main([
        "tui", str(proj), "--config", str(cfg_file), "--no-apply",
        "--attach-daemon",
    ])
    assert rc == 0
    assert seen.get("attach_daemon") is True
