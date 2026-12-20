"""WP-9108 scheduler wargames W036-W040.

Covers the five scheduler invariants the v0.9.1 roadmap demands:

* W036: a long run must not block the poller or drop a second project's due
  occurrence (non-blocking, durable-claim dispatch);
* W037: a restart during the same due minute must never launch a second
  billable run (durable occurrence claims, no blind replay);
* W038: useful uncommitted work in a session worktree is retained as a
  recoverable ``.diff`` and linked in the result before the worktree is
  removed;
* W039: fractional-minute deadlines are preserved (``0.5m == 30.0s``) and
  enforced at the parent (subprocess timeout + whole-process-tree kill) and
  forwarded to the child;
* W040: a busy/locked project yields a structured ``busy`` outcome and the
  poller keeps processing unrelated schedules.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import scheduler, workspace
from pedacito.config import Config


@pytest.fixture
def cfg():
    c = Config()
    c.log_events = False
    c.log_sessions = False
    return c


def _noop_lock(monkeypatch):
    monkeypatch.setattr(scheduler.workspace, "acquire_lock",
                        lambda *a, **k: "lock")
    monkeypatch.setattr(scheduler.workspace, "release_lock", lambda *a, **k: None)


def _noop_gate(monkeypatch):
    monkeypatch.setattr(scheduler.sandbox, "enforce_unattended_gate",
                        lambda *a, **k: None)


def _noop_notify(monkeypatch):
    monkeypatch.setattr(scheduler.notify, "dispatch", lambda c, note: {})


# ---------------------------------------------------------------- W036 -- run --
def test_w036_long_run_does_not_block_or_drop_a_second_schedule(
        tmp_path, monkeypatch, cfg):
    """A 02:00 run that takes minutes must not block the 02:03 project."""
    _noop_lock(monkeypatch)
    _noop_gate(monkeypatch)
    _noop_notify(monkeypatch)
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")

    a = scheduler.ScheduleSpec("A", "0 2 * * *", str(tmp_path / "a"), "task-A")
    b = scheduler.ScheduleSpec("B", "3 2 * * *", str(tmp_path / "b"), "task-B")
    monkeypatch.setattr(scheduler, "load_schedules", lambda: [a, b])

    a_started = threading.Event()
    a_finished = threading.Event()
    release_a = threading.Event()
    b_ran = threading.Event()

    def runner(workdir, task, c, **kw):
        if task == "task-A":
            a_started.set()
            assert release_a.wait(timeout=20)
            a_finished.set()
            return {"ok": True, "output": "", "cost_usd": 0.0}
        b_ran.set()
        return {"ok": True, "output": "", "cost_usd": 0.0}

    now = [datetime(2026, 1, 1, 2, 0, 0)]
    lock = threading.Lock()

    def _now():
        with lock:
            return now[0]

    def _sleep(seconds):
        with lock:
            now[0] += timedelta(seconds=seconds)

    def stop():
        with lock:
            return now[0] >= datetime(2026, 1, 1, 2, 5)

    result: dict = {}

    def run_sched():
        result["value"] = scheduler.run_scheduler(
            cfg, poll_seconds=60.0, stop=stop, _now=_now, _sleep=_sleep,
            runner=runner)

    t = threading.Thread(target=run_sched)
    t.start()
    try:
        assert a_started.wait(timeout=10)      # the 02:00 run is in flight
        assert b_ran.wait(timeout=10)          # the 02:03 run fires anyway
        assert not a_finished.is_set()         # ...while the first still runs
    finally:
        release_a.set()
        t.join(timeout=20)

    assert not t.is_alive()
    assert result["value"] == {"ran": 2}
    assert a_finished.is_set()                 # the first run completed cleanly


# ---------------------------------------------------------------- W037 claims --
def test_claim_occurrence_is_atomic_and_durable(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    due = datetime(2026, 1, 1, 2, 0)
    assert scheduler.claim_occurrence("nightly", due) is True
    assert scheduler.claim_occurrence("nightly", due) is False   # already claimed
    # A different minute or schedule id is a distinct occurrence.
    assert scheduler.claim_occurrence("nightly", datetime(2026, 1, 1, 2, 1)) is True
    assert scheduler.claim_occurrence("other", due) is True


def test_record_occurrence_persists_a_structured_outcome(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    due = datetime(2026, 1, 1, 2, 0)
    scheduler.claim_occurrence("s", due)
    scheduler.record_occurrence("s", due, {
        "event": "busy", "ok": False, "cost_usd": 0.0,
        "patch": "/tmp/x.diff", "error": "held"})
    rec = json.loads(scheduler._occurrence_path("s", due).read_text(encoding="utf-8"))
    assert rec["event"] == "busy"
    assert rec["state"] == "busy"
    assert rec["patch"] == "/tmp/x.diff"


def test_w037_restart_during_same_minute_no_duplicate_billable_run(
        tmp_path, monkeypatch, cfg):
    """A scheduler restart in the same due minute must not fire the run twice."""
    _noop_lock(monkeypatch)
    _noop_gate(monkeypatch)
    _noop_notify(monkeypatch)
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")

    spec = scheduler.ScheduleSpec("nightly", "* * * * *", str(tmp_path / "p"),
                                  "task")
    monkeypatch.setattr(scheduler, "load_schedules", lambda: [spec])

    billable: list[int] = []

    def runner(workdir, task, c, **kw):
        billable.append(1)
        return {"ok": True, "output": "", "cost_usd": 0.0}

    due = datetime(2026, 1, 1, 0, 0)

    def make_stop():
        calls = {"n": 0}

        def stop():
            calls["n"] += 1
            return calls["n"] > 1
        return stop

    # First "process": claims and runs the occurrence exactly once.
    r1 = scheduler.run_scheduler(cfg, poll_seconds=0.0, stop=make_stop(),
                                 _now=lambda: due, _sleep=lambda s: None,
                                 runner=runner)
    assert r1 == {"ran": 1}
    assert len(billable) == 1

    # Restart during the SAME due minute: the durable claim blocks a rerun.
    r2 = scheduler.run_scheduler(cfg, poll_seconds=0.0, stop=make_stop(),
                                 _now=lambda: due, _sleep=lambda s: None,
                                 runner=runner)
    assert r2 == {"ran": 0}
    assert len(billable) == 1            # zero duplicate billable runs


# ---------------------------------------------------------------- W038 -- patch --
def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)


def test_w038_saves_recoverable_patch_before_worktree_cleanup(
        tmp_path, monkeypatch, cfg):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    _init_git_repo(tmp_path)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True)

    _noop_lock(monkeypatch)
    _noop_gate(monkeypatch)
    _noop_notify(monkeypatch)
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")

    def runner(workdir, task, c, **kw):
        wd = Path(workdir)
        (wd / "a.txt").write_text("two\n", encoding="utf-8")          # tracked edit
        (wd / "new.py").write_text("print('hi')\n", encoding="utf-8")  # new file
        return {"ok": True, "output": "", "cost_usd": 0.0}

    out = scheduler.run_task_guarded(cfg, tmp_path, "task", runner=runner,
                                     session_id="w038")
    assert out["ok"] is True
    # The worktree was removed after the patch was retained.
    assert not Path(out["worktree"]).exists()
    patch = out.get("patch")
    assert patch is not None
    patch_path = Path(patch)
    assert patch_path.exists() and patch_path.suffix == ".diff"
    content = patch_path.read_text(encoding="utf-8")
    assert "new.py" in content
    assert "print('hi')" in content
    assert "two" in content


def test_w038_no_patch_when_the_worktree_has_no_changes(
        tmp_path, monkeypatch, cfg):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    _init_git_repo(tmp_path)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True)

    _noop_lock(monkeypatch)
    _noop_gate(monkeypatch)
    _noop_notify(monkeypatch)
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")

    def runner(workdir, task, c, **kw):
        return {"ok": True, "output": "", "cost_usd": 0.0}

    out = scheduler.run_task_guarded(cfg, tmp_path, "task", runner=runner,
                                     session_id="w038b")
    assert out["patch"] is None
    assert not Path(out["worktree"]).exists()


# ---------------------------------------------------------------- W039 -- deadline --
def test_w039_fractional_minutes_preserved():
    assert scheduler._deadline_seconds(0.5) == 30.0
    assert scheduler._deadline_seconds(10.0) == 600.0
    assert scheduler._deadline_seconds(2.5) == 150.0


def test_w039_default_runner_forwards_exact_fractional_minutes_and_timeout(
        tmp_path, monkeypatch):
    captured: dict = {}

    def fake_run(argv, *, timeout=None, cwd=None, env=None):
        captured["argv"] = argv
        captured["timeout"] = timeout
        captured["env"] = env
        return {"returncode": 0, "stdout": '{"cost_usd": 0.01}', "stderr": "",
                "timed_out": False, "spawn_error": False}

    monkeypatch.setattr(scheduler, "run_command", fake_run)
    lineage = {"PEDACITO_USAGE_ROOT_TASK_ID": "task_root",
               "PEDACITO_USAGE_ACTOR": "scheduler"}
    out = scheduler.default_runner(tmp_path, "task", None, max_cost_usd=1.0,
                                   max_minutes=0.5, lineage_env=lineage)
    argv = captured["argv"]
    idx = argv.index("--max-minutes")
    assert argv[idx + 1] == "0.5"          # exact fractional minutes preserved
    assert captured["timeout"] == 30.0     # exact 30-second wall-clock deadline
    env = captured["env"]
    assert isinstance(env, dict)
    for key, value in lineage.items():
        assert env[key] == value           # WP-9619 lineage env forwarded
    assert out["ok"] is True
    assert out["cost_usd"] == 0.01


def test_w039_ask_cli_accepts_fractional_max_minutes_and_rejects_invalid(
        tmp_path, monkeypatch):
    from pedacito import cli, index as index_mod
    from pedacito.cli.parser import build_parser

    parsed = build_parser().parse_args(["ask", ".", "-t", "t", "--max-minutes", "0.5"])
    assert parsed.max_minutes == pytest.approx(0.5)

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    user_cfg = tmp_path / "user.toml"
    user_cfg.write_text(
        "vram_gb = 8\nrefresh_summaries = 0\nlog_sessions = false\n"
        "show_telemetry = false\nauto_micro_calibrate = false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_cfg)

    cfg = Config()
    cfg.model = "stub"
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.auto_micro_calibrate = False
    cfg.show_telemetry = False
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False, root=proj)

    class _StubClient:
        def __init__(self, c):
            self.cfg = c
            self.stats = {
                "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "total_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0,
                "cache_write_tokens": 0, "seconds": 0.0, "cost": 0.0,
            }

        def check(self, warn=True):
            return ""

        def warmup(self):
            return None

        def cancel(self):
            return None

    seen: list[int] = []

    def fake_run_task(root, run_cfg, client, agent, run_idx, task, **kw):
        seen.append(run_cfg.max_task_seconds)
        return type("Res", (), {
            "reply": "ok", "applied": False, "results": [], "steps": [],
            "stats": {}, "tests_ok": None, "ok": True, "idx": run_idx,
        })()

    monkeypatch.setattr(cli, "LLMClient", _StubClient)
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    monkeypatch.setattr(cli.loop, "run_task", fake_run_task)

    rc = cli.main([
        "ask", str(proj), "-t", "check cap", "--max-minutes", "0.5",
        "--config", str(user_cfg), "--model", "stub",
        "--url", "http://127.0.0.1:9/v1", "--no-plan",
    ])
    assert rc == 0
    assert seen == [30]

    rc_zero = cli.main([
        "ask", str(proj), "-t", "no limit", "--max-minutes", "0",
        "--config", str(user_cfg), "--model", "stub",
        "--url", "http://127.0.0.1:9/v1", "--no-plan",
    ])
    assert rc_zero == 0
    assert seen == [30, 0]

    for bad in ("-0.5", "nan", "inf"):
        rc_bad = cli.main([
            "ask", str(proj), "-t", "bad cap", "--max-minutes", bad,
            "--config", str(user_cfg), "--model", "stub",
            "--url", "http://127.0.0.1:9/v1", "--no-plan",
        ])
        assert rc_bad == 2
        assert len(seen) == 2


def test_w039_run_command_kills_a_stalled_process(tmp_path):
    start = time.monotonic()
    res = scheduler.run_command(
        [sys.executable, "-c", "import time; time.sleep(60)"], timeout=1.0)
    elapsed = time.monotonic() - start
    assert res["timed_out"] is True
    assert res["returncode"] is None
    assert elapsed < 10.0                   # killed at ~1s, not 60s


def test_w039_run_command_kills_the_whole_process_tree(tmp_path):
    if os.name == "nt":
        pytest.skip("process-group tree kill is POSIX-specific here")
    code = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; "
        "time.sleep(60)'])\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    res = scheduler.run_command([sys.executable, "-c", code], timeout=1.0)
    assert res["timed_out"] is True
    pid = int(res["stdout"].strip().splitlines()[0])
    dead = False
    for _ in range(40):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            dead = True
            break
        time.sleep(0.05)
    assert dead, "the grandchild survived the deadline kill"


# ---------------------------------------------------------------- W040 -- busy --
def test_w040_busy_project_returns_a_structured_busy_outcome(
        tmp_path, monkeypatch, cfg):
    _noop_gate(monkeypatch)
    _noop_notify(monkeypatch)
    monkeypatch.setattr(
        scheduler.workspace, "acquire_lock",
        lambda *a, **k: (_ for _ in ()).throw(
            workspace.ProjectBusy("another pedacito run holds this project")))
    monkeypatch.setattr(scheduler.workspace, "release_lock", lambda *a, **k: None)

    ran: list[int] = []

    def runner(workdir, task, c, **kw):
        ran.append(1)
        return {"ok": True, "output": "", "cost_usd": 0.0}

    out = scheduler.run_task_guarded(cfg, tmp_path, "task", runner=runner,
                                     session_id="b")
    assert out["ok"] is False
    assert out["event"] == "busy"
    assert ran == []                        # the runner never ran
    json.dumps(out)                         # structured and JSON-safe


def test_w040_scheduler_continues_past_a_busy_schedule(
        tmp_path, monkeypatch, cfg):
    _noop_gate(monkeypatch)
    _noop_notify(monkeypatch)
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")

    busy_root = (tmp_path / "busy").resolve()
    ok_root = (tmp_path / "ok").resolve()
    for d in (busy_root, ok_root):
        d.mkdir(parents=True, exist_ok=True)

    def acquire(root, **k):
        if Path(root).resolve() == busy_root:
            raise workspace.ProjectBusy("held by another run")
        return "lock"

    monkeypatch.setattr(scheduler.workspace, "acquire_lock", acquire)
    monkeypatch.setattr(scheduler.workspace, "release_lock", lambda *a, **k: None)

    busy_spec = scheduler.ScheduleSpec("busy", "* * * * *", str(busy_root), "t")
    ok_spec = scheduler.ScheduleSpec("ok", "* * * * *", str(ok_root), "t")
    monkeypatch.setattr(scheduler, "load_schedules",
                        lambda: [busy_spec, ok_spec])

    ran: list[str] = []

    def runner(workdir, task, c, **kw):
        ran.append(str(workdir))
        return {"ok": True, "output": "", "cost_usd": 0.0}

    due = datetime(2026, 1, 1, 0, 0)
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        return calls["n"] > 1

    result = scheduler.run_scheduler(cfg, poll_seconds=0.0, stop=stop,
                                     _now=lambda: due, _sleep=lambda s: None,
                                     runner=runner)
    assert result == {"ran": 2}            # both occurrences dispatched
    assert ran == [str(ok_root)]           # only the free project actually ran

    records: dict[str, dict] = {}
    for f in scheduler.occurrence_store_dir().glob("*.json"):
        rec = json.loads(f.read_text(encoding="utf-8"))
        records[rec["spec_id"]] = rec
    assert records["busy"]["event"] == "busy"
    assert records["ok"]["event"] == "done"
