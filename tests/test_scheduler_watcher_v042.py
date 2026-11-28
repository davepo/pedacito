"""WP-4202C: the local cron scheduler (`pdc schedule`) and the debounced file
watcher (`pdc watch`).

Covers the exact interface contracts:

* the 5-field cron matcher (`*`, ``*/n``, ranges, lists, step ranges, and the
  classic day-of-month/day-of-week OR rule), ``next_run`` and ``validate_cron``;
* the ``ScheduleSpec`` / ``WatchRule`` dataclasses and the atomic per-user
  ``schedules.json`` store;
* the shared execution guard ``run_task_guarded`` (project lock, D14 sandbox
  gate, worktree isolation, ``RunBudget`` cap, ``safety.redact``, notify);
* the ``os.scandir`` snapshotter (ignored dirs, sensitive files, symlinks) and
  the debounced ``watch_once`` / ``run_watcher`` loops.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import scheduler, watcher
from pedacito.config import Config


@pytest.fixture
def cfg():
    c = Config()
    c.log_events = False
    c.log_sessions = False
    return c


# ---------------------------------------------------------------- cron match --
def test_cron_star_matches_every_minute():
    dt = datetime(2026, 1, 1, 12, 34)
    assert scheduler.cron_matches("* * * * *", dt)


def test_cron_step_and_range_and_list():
    assert scheduler.cron_matches("*/15 * * * *", datetime(2026, 1, 1, 0, 0))
    assert scheduler.cron_matches("*/15 * * * *", datetime(2026, 1, 1, 0, 30))
    assert not scheduler.cron_matches("*/15 * * * *", datetime(2026, 1, 1, 0, 7))
    assert scheduler.cron_matches("0 9-17 * * *", datetime(2026, 1, 1, 12, 0))
    assert not scheduler.cron_matches("0 9-17 * * *", datetime(2026, 1, 1, 18, 0))
    assert scheduler.cron_matches("0 0 1,15 * *", datetime(2026, 1, 15, 0, 0))
    assert not scheduler.cron_matches("0 0 1,15 * *", datetime(2026, 1, 10, 0, 0))
    # step range a-b/n
    assert scheduler.cron_matches("*/10 0 * * *", datetime(2026, 1, 1, 0, 20))
    assert not scheduler.cron_matches("*/10 0 * * *", datetime(2026, 1, 1, 0, 25))
    assert scheduler.cron_matches("5-45/10 * * * *", datetime(2026, 1, 1, 0, 15))


def test_cron_day_of_week_and_dom_or_rule():
    # Sunday = 0 or 7.
    # 2026-01-04 is a Sunday.
    sunday = datetime(2026, 1, 4, 9, 0)
    assert scheduler.cron_matches("0 9 * * 0", sunday)
    assert scheduler.cron_matches("0 9 * * 7", sunday)
    assert not scheduler.cron_matches("0 9 * * 1", sunday)
    # Both DOM and DOW restricted -> OR (classic cron).
    # 2026-01-01 is a Thursday (dow 4); dom=1 matches even though dow says 1.
    assert scheduler.cron_matches("0 0 1 * 1", datetime(2026, 1, 1, 0, 0))


def test_cron_rejects_bad_expressions():
    assert scheduler.validate_cron("* * * *") is not None
    assert scheduler.validate_cron("60 * * * *") is not None
    assert scheduler.validate_cron("*/0 * * * *") is not None
    assert scheduler.validate_cron("0 0 0 * *") is not None
    assert scheduler.validate_cron("0 9 * * 1-5") is None


def test_next_run_moves_to_the_next_matching_minute():
    # After 09:00 on a Monday..Friday cron, the next 09:00 run is the next day.
    start = datetime(2026, 1, 1, 9, 0, 30)   # Thursday
    nxt = scheduler.next_run("0 9 * * 1-5", start)
    assert nxt == datetime(2026, 1, 2, 9, 0)   # Friday
    # A bare '*' advances exactly one minute.
    assert scheduler.next_run("* * * * *", datetime(2026, 1, 1, 0, 0)) == \
        datetime(2026, 1, 1, 0, 1)
    # The result is always strictly after the argument (same minute excluded).
    assert scheduler.next_run("* * * * *", datetime(2026, 1, 1, 0, 0, 0)) == \
        datetime(2026, 1, 1, 0, 1)


def test_next_run_raises_on_impossible_expression():
    with pytest.raises(ValueError):
        scheduler.next_run("0 0 31 2 *", datetime(2026, 1, 1))


# --------------------------------------------------------------------- store --
def test_store_round_trip_and_posix_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    spec = scheduler.ScheduleSpec(
        id="nightly", cron="0 3 * * *", project="src/proj",
        task="run the nightly tests")
    assert scheduler.add_schedule(spec) is True
    assert scheduler.add_schedule(spec) is False        # duplicate id refused
    loaded = scheduler.load_schedules()
    assert [s.id for s in loaded] == ["nightly"]
    assert loaded[0].project == "src/proj"
    assert loaded[0].max_cost_usd == 0.50
    assert loaded[0].max_minutes == 10.0
    assert loaded[0].enabled is True
    # The store is JSON with a POSIX project path (Path.as_posix()).
    raw = (tmp_path / "state" / "schedules.json").read_text(encoding="utf-8")
    assert '"project": "src/proj"' in raw
    assert scheduler.remove_schedule("nightly") is True
    assert scheduler.remove_schedule("nightly") is False
    assert scheduler.load_schedules() == []


def test_load_schedules_tolerates_missing_and_corrupt_store(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    assert scheduler.load_schedules() == []
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "schedules.json").write_text("{not json", encoding="utf-8")
    assert scheduler.load_schedules() == []


def test_spec_to_dict_round_trips():
    spec = scheduler.ScheduleSpec("x", "0 0 * * *", "p", "t")
    data = scheduler.spec_to_dict(spec)
    json.dumps(data)
    assert data["id"] == "x" and data["project"] == "p"
    assert data["enabled"] is True


# ------------------------------------------------------------ execution guard --
def _noop_lock(monkeypatch):
    monkeypatch.setattr(scheduler.workspace, "acquire_lock", lambda *a, **k: "lock")
    monkeypatch.setattr(scheduler.workspace, "release_lock", lambda *a, **k: None)


def _noop_gate(monkeypatch):
    monkeypatch.setattr(scheduler.sandbox, "enforce_unattended_gate",
                        lambda *a, **k: None)


def _noop_notify(monkeypatch, recorder):
    monkeypatch.setattr(scheduler.notify, "dispatch",
                        lambda c, note: recorder.append(note) or {})


def test_guard_runs_in_place_for_non_git_project(tmp_path, monkeypatch, cfg):
    _noop_lock(monkeypatch)
    _noop_gate(monkeypatch)
    notes = []
    _noop_notify(monkeypatch, notes)
    seen = {}

    def runner(workdir, task, c, **kw):
        seen["workdir"] = str(workdir)
        seen["task"] = task
        return {"ok": True, "output": "all good", "cost_usd": 0.02}

    out = scheduler.run_task_guarded(cfg, tmp_path, "do the thing",
                                     max_cost_usd=1.0, max_minutes=5.0,
                                     runner=runner)
    assert out["ok"] is True and out["event"] == "done"
    assert seen["workdir"] == str(tmp_path.resolve())    # no git -> in place
    assert seen["task"] == "do the thing"
    assert out["worktree"] is None
    assert out["cost_usd"] == 0.02
    assert notes and notes[0].event == "done"


def test_guard_enforces_the_sandbox_gate_fail_closed(tmp_path, monkeypatch, cfg):
    _noop_lock(monkeypatch)
    calls = []

    def refuse(*a, **k):
        calls.append(1)
        raise scheduler.sandbox.SandboxRefused("no backend")

    monkeypatch.setattr(scheduler.sandbox, "enforce_unattended_gate", refuse)
    ran = []

    def runner(workdir, task, c, **kw):
        ran.append(1)
        return {"ok": True, "output": "", "cost_usd": 0.0}

    with pytest.raises(scheduler.sandbox.SandboxRefused):
        scheduler.run_task_guarded(cfg, tmp_path, "task", runner=runner)
    assert calls == [1] and ran == []      # fail-closed: runner never ran


def test_guard_uses_a_session_worktree_for_git_repos(tmp_path, monkeypatch, cfg):
    import shutil
    import subprocess
    if not shutil.which("git"):
        pytest.skip("git not installed")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True)

    _noop_lock(monkeypatch)
    _noop_gate(monkeypatch)
    _noop_notify(monkeypatch, [])
    seen = {}

    def runner(workdir, task, c, **kw):
        seen["workdir"] = Path(workdir)
        return {"ok": True, "output": "", "cost_usd": 0.0}

    out = scheduler.run_task_guarded(cfg, tmp_path, "task", runner=runner)
    assert out["worktree"] is not None
    assert str(seen["workdir"]) != str(tmp_path.resolve())
    assert str(seen["workdir"]).startswith(str(tmp_path.resolve()))
    # The worktree is cleaned up after the run.
    assert not Path(out["worktree"]).exists()


def test_guard_records_a_budget_event_when_the_deadline_passes(
        tmp_path, monkeypatch, cfg):
    _noop_lock(monkeypatch)
    _noop_gate(monkeypatch)
    _noop_notify(monkeypatch, [])
    clock = [1000.0]

    def monotonic():
        return clock[0]

    monkeypatch.setattr("pedacito.scheduler.time.monotonic", monotonic)
    monkeypatch.setattr("pedacito.session_ctx.time.monotonic", monotonic)

    def runner(workdir, task, c, **kw):
        clock[0] += 100.0                     # run past the deadline
        return {"ok": True, "output": "", "cost_usd": 0.0}

    out = scheduler.run_task_guarded(cfg, tmp_path, "task",
                                     max_minutes=0.001, runner=runner)
    assert out["event"] == "budget"
    assert out["ok"] is False


def test_guard_redacts_runner_output(tmp_path, monkeypatch, cfg):
    _noop_lock(monkeypatch)
    _noop_gate(monkeypatch)
    notes = []
    _noop_notify(monkeypatch, notes)

    def runner(workdir, task, c, **kw):
        return {"ok": False, "output": "failed with sk-abcdefghijklmnopqrstuvwxyz012345",
                "cost_usd": 0.0}

    out = scheduler.run_task_guarded(cfg, tmp_path, "task", runner=runner)
    assert out["event"] == "failed"
    assert "sk-abcdefghijklmnopqrstuvwxyz012345" not in out["error"]
    assert "sk-abcdefghijklmnopqrstuvwxyz012345" not in notes[0].body


def test_guard_returns_json_safe_and_notifies_on_failure(tmp_path, monkeypatch, cfg):
    _noop_lock(monkeypatch)
    _noop_gate(monkeypatch)
    notes = []
    _noop_notify(monkeypatch, notes)

    def runner(workdir, task, c, **kw):
        return {"ok": False, "output": "boom", "cost_usd": 0.0}

    out = scheduler.run_task_guarded(cfg, tmp_path, "task", runner=runner)
    json.dumps(out)                              # JSON-safe
    assert notes and notes[0].event == "failed"


# ---------------------------------------------------------------- cron run --
def test_run_scheduler_fires_due_schedules_once_per_minute(tmp_path, monkeypatch, cfg):
    spec = scheduler.ScheduleSpec("s", "* * * * *", str(tmp_path), "t")
    monkeypatch.setattr(scheduler, "load_schedules", lambda: [spec])
    ran = []
    monkeypatch.setattr(scheduler, "run_due",
                        lambda s, c, now, **k: ran.append(now) or {})
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        return calls["n"] > 2

    now = [datetime(2026, 1, 1, 0, 0)]
    result = scheduler.run_scheduler(
        cfg, poll_seconds=0.0, stop=stop,
        _now=lambda: now[0], _sleep=lambda s: None)
    # Two loop iterations at the same minute fire exactly once.
    assert len(ran) == 1
    assert result == {"ran": 1}


# ---------------------------------------------------------------- watcher ----
def test_snapshot_ignores_dirs_sensitive_files_and_nonmatching(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "b.py").write_text("y = 2\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# hi\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("ignored\n", encoding="utf-8")
    (tmp_path / ".pedacito").mkdir()
    (tmp_path / ".pedacito" / "x.py").write_text("ignored\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.py").write_text("ignored\n", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "x.py").write_text("ignored\n", encoding="utf-8")

    snap = watcher.snapshot(tmp_path, patterns=("*.py",))
    assert sorted(snap) == ["a.py", "nested/b.py"]


def test_snapshot_never_follows_symlinks(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "escaped.py").write_text("secret = 1\n", encoding="utf-8")
    try:
        (proj / "link.py").symlink_to(outside / "escaped.py")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available here")
    snap = watcher.snapshot(proj, patterns=("*.py",))
    assert "link.py" not in snap
    assert "escaped.py" not in snap
    assert sorted(snap) == ["a.py"]


def test_changes_between_detects_add_remove_modify(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    before = watcher.snapshot(tmp_path, patterns=("*.py",))
    # Change byte length so modification is detected even within one NTFS mtime tick.
    (tmp_path / "a.py").write_text("x = 222\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("y = 1\n", encoding="utf-8")
    after = watcher.snapshot(tmp_path, patterns=("*.py",))
    assert watcher.changes_between(before, after) == ["a.py", "b.py"]


def test_watch_once_fires_when_files_changed(tmp_path, monkeypatch, cfg):
    rule = watcher.WatchRule("w", str(tmp_path), ("*.py",), (), "task")
    monkeypatch.setattr(watcher, "run_task_guarded",
                        lambda *a, **k: {"ok": True, "event": "done"})
    seq = iter([
        {"a.py": (1, 1)},            # before
        {"a.py": (2, 1), "b.py": (1, 1)},   # after (changed + added)
    ])
    out = watcher.watch_once(rule, cfg, _sleep=lambda s: None,
                             _snapshot=lambda *a, **k: next(seq))
    assert out["fired"] is True
    assert out["changed"] == ["a.py", "b.py"]
    assert out["outcome"]["ok"] is True


def test_watch_once_does_not_fire_without_changes(tmp_path, monkeypatch, cfg):
    rule = watcher.WatchRule("w", str(tmp_path), ("*.py",), (), "task")
    monkeypatch.setattr(watcher, "run_task_guarded",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    seq = iter([
        {"a.py": (1, 1)},            # before
        {"a.py": (1, 1)},            # unchanged
    ])
    out = watcher.watch_once(rule, cfg, _sleep=lambda s: None,
                             _snapshot=lambda *a, **k: next(seq))
    assert out == {"fired": False, "changed": [], "waited": False}


def test_run_watcher_triggers_then_resets_the_baseline(tmp_path, monkeypatch, cfg):
    rule = watcher.WatchRule("w", str(tmp_path), ("*.py",), (), "task")
    fired = []
    monkeypatch.setattr(watcher, "run_task_guarded",
                        lambda *a, **k: fired.append(1) or {})
    snaps = iter([
        {"a.py": (1, 1)},            # initial
        {"a.py": (2, 1)},            # changed -> fire once
        {"a.py": (2, 1)},            # stable -> no fire
    ])
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        return calls["n"] > 2

    out = watcher.run_watcher(rule, cfg, stop=stop, _sleep=lambda s: None,
                              _snapshot=lambda *a, **k: next(snaps))
    assert fired == [1]
    assert out == {"fired": 1}
