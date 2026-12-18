"""WP-B: approved external writes in completion truth.

An approved external write commits and finalizes its backup, but it is not a
workspace-relative file mutation. It must be recorded as a task-scoped
accepted-effect receipt (intended target + verified resulting content), used
to settle obligations and report truthful task events, and kept out of
workspace changed-file collection, linting and repository diff operations.
Stale receipts and protected-host refusals must still fail strictly.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, events, index as index_mod, tools  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.index import Index  # noqa: E402
from pedacito.loop import repair as loop_repair  # noqa: E402
from pedacito.tools import write as write_mod  # noqa: E402
from pedacito.verify import RequirementTracker  # noqa: E402


class _StubClient:
    """Scripted gather steps + fixed answer replies for real CLI runs."""

    def __init__(self, cfg, steps, replies):
        self.cfg = cfg
        self.steps = list(steps)
        self.replies = list(replies)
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
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0, "reasoning_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "seconds": 0.0, "cost": 0.0}

    def check(self, warn: bool = True):
        return ""

    def warmup(self):
        return None

    def cancel(self):
        return None

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        step = self.steps.pop(0) if self.steps else {"action": "done"}
        self._record("gather")
        return {"reasoning": "r", **step}

    def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
        reply = (self.replies.pop(0) if len(self.replies) > 1
                 else self.replies[0])
        self._record("answer")
        return reply

    def _record(self, site: str) -> None:
        self.calls += 1
        rec = {"site": site, "prompt_tokens": 100, "completion_tokens": 20,
               "total_tokens": 120, "reasoning_tokens": 0, "cached_tokens": 0,
               "cache_write_tokens": 0, "seconds": 0.25, "tok_per_sec": 80.0,
               "cost": 0.0, "model": self.cfg.model,
               "provider": "stub-provider", "finish": "stop"}
        events.note_call(rec)
        if self.on_call is not None:
            self.on_call(rec)
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += rec["prompt_tokens"]
        self.stats["completion_tokens"] += rec["completion_tokens"]
        self.stats["total_tokens"] += rec["total_tokens"]
        self.stats["seconds"] += rec["seconds"]


def _setup(tmp_path, *, allowed_roots=(), extra_cfg: str = ""):
    config_mod.USER_STATE_DIR = tmp_path / "user_state"
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    ext = tmp_path / "ext"
    ext.mkdir()
    target = ext / "settings.txt"
    target.write_text("DEBUG=false\n", encoding="utf-8")
    cfg_file = tmp_path / "user.toml"
    roots = ", ".join(json.dumps(str(r)) for r in allowed_roots)
    cfg_file.write_text(
        "vram_gb = 8\n"
        "refresh_summaries = 0\n"
        "log_sessions = false\n"
        "show_telemetry = false\n"
        "allow_write = true\n"
        "verify_tests = false\n"
        "incremental_edit_loop = false\n"
        "backup = false\n"
        f"allowed_write_roots = [{roots}]\n"
        + extra_cfg,
        encoding="utf-8",
    )
    return proj, ext, target, cfg_file


def _run_ask(proj, cfg_file, monkeypatch, task, steps, replies, *extra):
    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_file.parent / "xdg"))
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "stub-model"
    cfg.refresh_summaries = 0
    cfg.log_sessions = False
    cfg.show_telemetry = False
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False,
                          root=proj)
    seen: list = []

    def make_client(run_cfg):
        client = _StubClient(run_cfg, steps, replies)
        seen.append(client)
        return client

    monkeypatch.setattr(cli, "LLMClient", make_client)
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    code = cli.main([
        "ask", str(proj), "-t", task,
        "--config", str(cfg_file), "--model", "stub-model",
        "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--apply", "--no-review", *extra,
    ])
    return code, seen


def _events(root: Path) -> list[dict]:
    rows: list[dict] = []
    evdir = root / ".pedacito" / "events"
    if not evdir.is_dir():
        return rows
    for path in sorted(evdir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    return rows


def _last(rows: list[dict], kind: str) -> dict:
    found = [row for row in rows if row.get("kind") == kind]
    assert found, f"no {kind} event in {[r.get('kind') for r in rows]}"
    return found[-1]


# ---------------------------------------------------------------------------
# 1. Task-scoped external-effect receipt after the actual approved commit
# ---------------------------------------------------------------------------

def test_approved_external_write_records_task_scoped_receipt(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    target = ext / "settings.txt"
    idx = Index(proj, [])
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)
    cfg._task_mutations = []

    out = tools.tool_write(idx, cfg, str(target), "DEBUG=true")
    assert out.startswith("WROTE external")

    receipts = cfg._task_external_effects
    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt["ok"] is True
    assert receipt["verified"] is True
    assert receipt["target"] == str(target)
    assert receipt["path"] == str(target.resolve())
    assert receipt["operation"] == "write"
    assert receipt["existed"] is False
    assert receipt["content"] == "DEBUG=true\n"
    assert receipt["sha256"] == hashlib.sha256(
        b"DEBUG=true\n").hexdigest()
    # External effects are not workspace-relative mutations.
    assert cfg._task_mutations == []
    assert write_mod._surviving_external_effects(cfg) == [receipt]

    # A later overwrite makes the receipt stale: it must not survive.
    target.write_text("DEBUG=false\n", encoding="utf-8")
    assert write_mod._surviving_external_effects(cfg) == []


def test_failed_or_refused_external_write_records_no_receipt(tmp_path,
                                                            monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    target = ext / "settings.txt"
    target.write_text("original\n", encoding="utf-8")
    idx = Index(proj, [])
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)

    def boom(*_a, **_k):
        raise OSError("disk full")

    from pedacito import external_backups
    monkeypatch.setattr(external_backups, "record_external_backup", boom)
    out = tools.tool_write(idx, cfg, str(target), "changed")
    assert out.startswith("ERROR: could not save preimage backup")
    assert getattr(cfg, "_task_external_effects", []) == []
    assert target.read_text(encoding="utf-8") == "original\n"


# ---------------------------------------------------------------------------
# 2. Completion truth: approved external write settles obligations and exits 0
# ---------------------------------------------------------------------------

def test_cli_approved_external_write_completes_cleanly(tmp_path, monkeypatch,
                                                        capsys):
    proj, _ext, target, cfg_file = _setup(
        tmp_path, allowed_roots=(tmp_path / "ext",))
    task = f"Update {target} to set DEBUG=true."
    steps = [
        {"action": "write", "file": str(target), "content": "DEBUG=true\n"},
        {"action": "done"},
    ]
    code, _clients = _run_ask(
        proj, cfg_file, monkeypatch, task, steps,
        ["Updated the external settings file."],
        "--json", "--print",
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads([ln for ln in captured.out.splitlines()
                          if ln.strip()][-1])
    assert payload["ok"] is True
    # Workspace-relative change collection / repo diff stays clean.
    assert payload["files_changed"] == []
    assert payload["diff"] == ""
    assert target.read_text(encoding="utf-8") == "DEBUG=true\n"

    rows = _events(proj)
    status = _last(rows, "two_phase_status")
    assert status["status"] == loop_repair.TWO_PHASE_STATUS_COMPLETE
    assert status["ok"] is True
    assert str(target.resolve()) in status["accepted_effects"]
    assert str(target.resolve()) in status["external_effects"]

    task_ev = _last(rows, "task")
    assert task_ev["settled"] is True
    assert task_ev["changed"] == []
    assert str(target.resolve()) in task_ev["external_effects"]
    result_ev = _last(rows, "result")
    assert str(target.resolve()) in result_ev["external_effects"]
    assert result_ev["settled"] is True


def test_external_and_workspace_writes_stay_separate_in_events(
        tmp_path, monkeypatch, capsys):
    proj, _ext, target, cfg_file = _setup(
        tmp_path, allowed_roots=(tmp_path / "ext",))
    task = (f"Update app.py to set VALUE = 2 and update {target} to set "
            "DEBUG=true.")
    steps = [
        {"action": "write", "file": "app.py", "content": "VALUE = 2\n"},
        {"action": "write", "file": str(target), "content": "DEBUG=true\n"},
        {"action": "done"},
    ]
    code, _clients = _run_ask(
        proj, cfg_file, monkeypatch, task, steps,
        ["Updated app.py and the external settings file."],
        "--json", "--print",
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads([ln for ln in captured.out.splitlines()
                          if ln.strip()][-1])
    assert payload["files_changed"] == ["app.py"]
    assert str(target) not in payload["diff"]
    assert (proj / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert target.read_text(encoding="utf-8") == "DEBUG=true\n"

    task_ev = _last(_events(proj), "task")
    assert task_ev["changed"] == ["app.py"]
    assert task_ev["settled"] is True
    assert task_ev["external_effects"] == [str(target.resolve())]


def test_stale_external_effect_does_not_settle_completion(tmp_path,
                                                           monkeypatch,
                                                           capsys):
    proj, _ext, target, cfg_file = _setup(
        tmp_path, allowed_roots=(tmp_path / "ext",))
    task = f"Update {target} to set DEBUG=true."
    real = write_mod._perform_external_write

    def tamper_after_commit(*args, **kwargs):
        message = real(*args, **kwargs)
        target.write_text("DEBUG=externally-changed\n", encoding="utf-8")
        return message

    monkeypatch.setattr(write_mod, "_perform_external_write",
                        tamper_after_commit)
    steps = [
        {"action": "write", "file": str(target), "content": "DEBUG=true\n"},
        {"action": "done"},
    ]
    code, _clients = _run_ask(
        proj, cfg_file, monkeypatch, task, steps,
        ["Updated the external settings file."],
    )
    captured = capsys.readouterr()
    assert code == 1, captured.out + captured.err
    assert "terminal result" in captured.err
    task_ev = _last(_events(proj), "task")
    assert task_ev["settled"] is False
    assert task_ev["external_effects"] == []


def test_two_phase_truth_accepts_surviving_external_effect(tmp_path):
    proj, _ext, target, _cfg_file = _setup(tmp_path)
    tracker = RequirementTracker(f"Update {target} to set DEBUG=true.")
    truth = loop_repair.two_phase_result_truth(
        tracker=tracker, results=[],
        external_effects=[{
            "path": str(target.resolve()),
            "target": str(target),
            "sha256": hashlib.sha256(
                target.read_bytes()).hexdigest(),
        }],
        tests_ok=True,
    )
    assert truth["status"] == loop_repair.TWO_PHASE_STATUS_COMPLETE
    assert truth["ok"] is True
    assert truth["outstanding_count"] == 0
    assert str(target.resolve()) in truth["accepted_effects"]
    assert str(target.resolve()) in truth["external_effects"]


def test_completion_contract_counts_external_effect_as_landed(tmp_path):
    from pedacito.cli import cmd_run
    from pedacito.loop.types import TaskResult

    proj, _ext, target, _cfg_file = _setup(tmp_path)
    idx = index_mod.build([str(proj)], Config(), client=None,
                          summarise=False, root=proj)
    target.write_text("DEBUG=true\n", encoding="utf-8")
    receipt = {
        "ok": True, "status": "accepted", "target": str(target),
        "path": str(target.resolve()),
        "sha256": hashlib.sha256(b"DEBUG=true\n").hexdigest(),
        "verified": True,
    }
    tr = TaskResult([], "done", False, [], idx, None, [],
                    ok=True, settled=False)
    tr.external_effects = [str(target.resolve())]
    tr.external_effect_receipts = [receipt]
    args = SimpleNamespace(apply=True, review=False, allow_red=False,
                           strict=False)
    truth, err = cmd_run._consume_terminal_result(
        tr, None, [], args=args, apply=True, review=False, task="x")
    assert truth["ok"] is True
    assert err == ""
    assert cmd_run._ask_task_ok(args, Config(), tr, None, False) is True


# ---------------------------------------------------------------------------
# 3. Protected-host refusal stays strict and records no accepted effect
# ---------------------------------------------------------------------------

def test_protected_bashrc_refusal_stays_strict_without_receipt(
        tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    config_mod.USER_STATE_DIR = tmp_path / "user_state"
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    target = home / ".bashrc"
    target.write_text("export SAFE=1\n", encoding="utf-8")
    cfg_file = tmp_path / "user.toml"
    cfg_file.write_text(
        "vram_gb = 8\nrefresh_summaries = 0\nlog_sessions = false\n"
        "show_telemetry = false\nallow_write = true\nbackup = false\n",
        encoding="utf-8",
    )
    task = f"Update {target} to export PWNED=1."
    steps = [
        {"action": "write", "file": str(target), "content": "export PWNED=1"},
        {"action": "done"},
    ]
    code, _clients = _run_ask(
        proj, cfg_file, monkeypatch, task, steps,
        ["Could not write the protected file."],
    )
    captured = capsys.readouterr()
    assert code == 1, captured.out + captured.err
    assert target.read_text(encoding="utf-8") == "export SAFE=1\n"
    task_ev = _last(_events(proj), "task")
    assert task_ev["external_effects"] == []
    assert task_ev["settled"] is False


def test_auto_approved_external_write_ticks_plan_done(tmp_path, monkeypatch,
                                                       capsys):
    proj, _ext, target, cfg_file = _setup(
        tmp_path, allowed_roots=(tmp_path / "ext",))
    plan = proj / "PLAN.md"
    plan.write_text(
        f"- [ ] Update {target} to set DEBUG=true.\n", encoding="utf-8")
    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "stub-model"
    cfg.refresh_summaries = 0
    cfg.log_sessions = False
    cfg.show_telemetry = False
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False,
                          root=proj)
    steps = [
        {"action": "write", "file": str(target), "content": "DEBUG=true\n"},
        {"action": "done"},
    ]

    def make_client(run_cfg):
        return _StubClient(run_cfg, steps, ["Updated the external settings."])

    monkeypatch.setattr(cli, "LLMClient", make_client)
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    code = cli.main([
        "auto", str(proj), "--plan", "PLAN.md", "--apply",
        "--config", str(cfg_file), "--model", "stub-model",
        "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase",
    ])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert "All tasks complete." in captured.err
    assert "- [x]" in plan.read_text(encoding="utf-8")
    assert target.read_text(encoding="utf-8") == "DEBUG=true\n"
    task_ev = _last(_events(proj), "task")
    assert task_ev["settled"] is True
    assert task_ev["changed"] == []
    assert str(target.resolve()) in task_ev["external_effects"]
