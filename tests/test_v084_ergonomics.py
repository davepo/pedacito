"""WP-8415: v0.8.4 ergonomics regressions from the second overnight dogfood.

TUI-03 -- a plain task-mode run that answered in prose ("I replaced ...") with
          zero edit blocks fell straight through to "no changes". One bounded
          retry now spells out the SEARCH/REPLACE protocol first.
TUI-05 -- `/auto! <new goal>` reused a stale PLAN.md from an earlier goal.
TUI-06 -- a SIGTERM'd headless `pdc tui` skipped `close()` and left
          `.pedacito/run.lock` naming a dead pid, so the next run exited 2.
CLI-13 -- a bullet/numbered checklist in a single-file `pdc ask --task-file`
          brief was auto-split into N sequential plan tasks.
CFG-02 -- opt-in clamp for a context pin > 2x the local VRAM estimate
          (in memory only: config.toml is never rewritten).
CFG-03 -- the plaintext inline `api_key` lint flagged built-in local
          placeholders ("lm-studio", "ollama", ...).
CFG-04 -- a scan's model weight size is persisted as `model_size_bytes` so a
          non-`*B*` model (Inkling-2-Mini) resolves its tier before calibration.

Hermetic: no network, no real model server.
"""
from __future__ import annotations

import io
import signal
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import config_editor, loop, plan
from pedacito import profiles as profiles_mod
from pedacito import workspace
from pedacito.config import Config
from pedacito.tui import TuiSession
from pedacito.tui.session import _TuiSignalExit

LOCAL = "http://127.0.0.1:11434/v1"


def _cfg(model: str = "m", **kw) -> Config:
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = model
    cfg.log_sessions = False
    cfg.sources = {}
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# --------------------------------------------------------------------------- #
# TUI-03: a prose-only answer earns one spoken-protocol repair pass.
# --------------------------------------------------------------------------- #

def _edit_ok(file: str = "notes.txt"):
    return types.SimpleNamespace(ok=True, file=file, message="1 block applied")


def test_prose_edit_intent_requires_a_verb_and_a_file():
    from pedacito.loop.coordinator import _prose_edit_intent

    assert _prose_edit_intent("Replace the greeting in notes.txt")
    assert _prose_edit_intent("Create app/main.py with the entry point")
    # an edit verb with no concrete file target keeps the old verdict
    assert not _prose_edit_intent("Fix the bug")
    # a question with a file but no edit verb is not an edit ask
    assert not _prose_edit_intent("Explain what notes.txt does")


def test_prose_only_task_is_retried_once_with_the_edit_protocol(tmp_path,
                                                                monkeypatch):
    (tmp_path / "notes.txt").write_text("hello\n", encoding="utf-8")
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "greet", ["Replace the greeting in notes.txt"])
    idx = types.SimpleNamespace(root=tmp_path)
    calls: list[str] = []

    def fake_run_task(root, cfg, client, agent, idx_, task, apply=True,
                      review=False, answer_system=None, is_repair=False):
        calls.append(task)
        if len(calls) == 1:
            return loop.TaskResult(
                [], "I replaced the greeting in notes.txt with a friendly "
                    "hello.", False, [], idx_)
        return loop.TaskResult([_edit_ok()], "edit applied", True,
                               ["notes.txt"], idx_)

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    code = loop.run_loop(tmp_path, _cfg(), None, idx, plan_path, apply=True)

    assert code == 0
    assert len(calls) == 2
    assert "SEARCH/REPLACE" in calls[1]
    assert "described changes in prose" in calls[1]
    assert "- [x] Replace the greeting in notes.txt" \
        in plan_path.read_text(encoding="utf-8")


def test_file_less_task_still_fails_without_the_prose_retry(tmp_path,
                                                           monkeypatch):
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["Fix the bug"])
    idx = types.SimpleNamespace(root=tmp_path)
    calls: list[str] = []

    def fake_run_task(root, cfg, client, agent, idx_, task, apply=True,
                      review=False, answer_system=None, is_repair=False):
        calls.append(task)
        return loop.TaskResult([], "It is probably the cache.", False, [],
                               idx_)

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    code = loop.run_loop(tmp_path, _cfg(), None, idx, plan_path, apply=True)

    assert code == 1
    assert len(calls) == 1


def test_declared_no_change_reply_is_not_nudged(tmp_path, monkeypatch):
    (tmp_path / "notes.txt").write_text("hello\n", encoding="utf-8")
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["Update the header in notes.txt"])
    idx = types.SimpleNamespace(root=tmp_path)
    calls: list[str] = []

    def fake_run_task(root, cfg, client, agent, idx_, task, apply=True,
                      review=False, answer_system=None, is_repair=False):
        calls.append(task)
        return loop.TaskResult(
            [], "No changes: notes.txt already has the requested header.",
            False, [], idx_, no_change_needed=True)

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    code = loop.run_loop(tmp_path, _cfg(), None, idx, plan_path, apply=True)

    assert code == 0
    assert len(calls) == 1


# --------------------------------------------------------------------------- #
# TUI-05: `/auto! <new goal>` must not resume the previous goal's plan.
# --------------------------------------------------------------------------- #

def _tui(root: Path, script: str = "") -> TuiSession:
    cfg = _cfg("fake-model")
    return TuiSession(root, cfg, client=None, headless=True,
                      stdin=io.StringIO(script), stdout=io.StringIO(),
                      width=100, height=24)


def _stub_auto(session, tmp_path, monkeypatch, generated, ran):
    monkeypatch.setattr(session, "_evict_servers", lambda: None)
    monkeypatch.setattr(session, "_ensure_backend", lambda: (
        object(), object(), types.SimpleNamespace(root=tmp_path)))
    monkeypatch.setattr(session, "_sync_pins", lambda: None)
    monkeypatch.setattr(session, "_refresh_warmup", lambda client: None)
    monkeypatch.setattr(session, "_run_in_worker", lambda work: {
        "result": work(), "error": None, "telemetry": {}})
    monkeypatch.setattr(
        loop, "generate_tasks",
        lambda goal, client, cfg, root=None: generated.append(goal)
        or ["Write the README"])
    monkeypatch.setattr(
        loop, "run_loop",
        lambda *a, **k: ran.append(k.get("goal")) or 0)


def test_plan_goal_matching_normalizes_the_same_ask(tmp_path):
    path = tmp_path / "PLAN.md"
    loop.write_plan(path, "Build a weather dashboard.", ["Add the chart"])
    assert loop.plan_matches_goal(path, "build a WEATHER dashboard")
    assert not loop.plan_matches_goal(path, "Build a recipe manager")


def test_plan_matching_handles_a_legacy_plan_without_a_goal_line(tmp_path):
    path = tmp_path / "PLAN.md"
    path.write_text("# Plan\n\n- [ ] Create index.html with the hero\n",
                    encoding="utf-8")
    assert loop.plan_matches_goal(path, "create index.html hero")
    assert not loop.plan_matches_goal(path, "wire the payment webhook")


def test_auto_bang_with_a_new_goal_archives_the_stale_plan(tmp_path,
                                                          monkeypatch):
    plans = tmp_path / ".pedacito" / "plans"
    plans.mkdir(parents=True)
    stale = plans / "stale.md"
    loop.write_plan(stale, "Build a weather dashboard", ["Add the chart"])
    session = _tui(tmp_path)
    generated: list[str] = []
    ran: list[str] = []
    _stub_auto(session, tmp_path, monkeypatch, generated, ran)
    try:
        session.run_auto("Build a recipe manager")
    finally:
        session.close()

    assert generated == ["Build a recipe manager"]
    assert loop.read_plan_goal(session._plan_path()) == "Build a recipe manager"
    archived = list((tmp_path / ".pedacito" / "sessions").glob("*plan-stale.md"))
    assert archived, "the superseded plan must be archived, not erased"
    assert "weather dashboard" in archived[0].read_text(encoding="utf-8")
    assert ran == ["Build a recipe manager"]


def test_auto_bang_archives_a_completed_plan_from_another_goal(tmp_path,
                                                              monkeypatch):
    plans = tmp_path / ".pedacito" / "plans"
    plans.mkdir(parents=True)
    done = plans / "done.md"
    loop.write_plan(done, "Build a weather dashboard", ["Add the chart"])
    loop.mark_done(done, "Add the chart")
    session = _tui(tmp_path)
    generated: list[str] = []
    ran: list[str] = []
    _stub_auto(session, tmp_path, monkeypatch, generated, ran)
    try:
        session.run_auto("Build a recipe manager")
    finally:
        session.close()

    assert generated == ["Build a recipe manager"]
    archived = list((tmp_path / ".pedacito" / "sessions").glob("*plan-done.md"))
    assert archived, "a superseded finished plan is archived, not erased"


def test_auto_bang_with_the_same_goal_reuses_the_plan(tmp_path, monkeypatch):
    plans = tmp_path / ".pedacito" / "plans"
    plans.mkdir(parents=True)
    current = plans / "current.md"
    loop.write_plan(current, "Build a weather dashboard", ["Add the chart"])
    session = _tui(tmp_path)
    generated: list[str] = []
    ran: list[str] = []
    _stub_auto(session, tmp_path, monkeypatch, generated, ran)
    try:
        session.run_auto("Build a weather dashboard")
    finally:
        session.close()

    assert generated == []                  # no planner call: the plan stands
    assert "- [ ] Add the chart" in current.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# TUI-06: SIGTERM/SIGINT unwind through close() and release the run lock.
# --------------------------------------------------------------------------- #

def test_headless_signal_handler_unwinds_and_releases_the_lock(tmp_path):
    workspace.acquire_lock(tmp_path)
    assert workspace._DEFAULT_LOCK_MANAGER.is_locked(tmp_path)
    session = _tui(tmp_path)
    try:
        session._prepare_terminal()          # headless: installs nothing
        session._install_signal_handlers()   # what run() now does for headless
        with pytest.raises(_TuiSignalExit) as excinfo:
            session._signal_handler(signal.SIGTERM, None)
        assert excinfo.value.signum == signal.SIGTERM
        assert session._quit is True
    finally:
        session.close()
    assert not workspace._DEFAULT_LOCK_MANAGER.is_locked(tmp_path)
    assert not workspace._lock_path(tmp_path).exists()


def test_close_never_removes_another_processs_lock(tmp_path):
    lock = workspace._lock_path(tmp_path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(
        '{"version": 2, "pid": %d, "start_time": 1.0, '
        '"owner_token": "not-ours", "session_id": "", "mode": "exclusive", '
        '"created_at": 0.0}' % __import__("os").getpid(),
        encoding="utf-8")
    session = _tui(tmp_path)
    session.close()
    assert lock.exists()


# --------------------------------------------------------------------------- #
# CLI-13: a bulleted single-file brief is one task, not N plan steps.
# --------------------------------------------------------------------------- #

BULLETED_ONE_FILE = (
    "Update todos.py. Do all of these:\n"
    "- add a due-date field\n"
    "- validate empty titles\n"
    "- sort by priority\n"
    "- add a CLI flag\n"
    "- write the docstring\n"
    "- keep the file under 120 lines\n"
)


def test_bulleted_single_file_brief_is_not_split():
    assert plan.requirement_titles(BULLETED_ONE_FILE) == []
    titles, how = plan.make_plan(BULLETED_ONE_FILE, None, None, Config(),
                                 Path("."))
    assert how == "requirements"
    assert titles == [BULLETED_ONE_FILE.strip()]


def test_bulleted_single_file_brief_does_not_auto_plan():
    cfg = Config()
    cfg.plan_threshold = 0
    assert plan.should_plan(BULLETED_ONE_FILE, None, cfg) is False
    cfg.plan_threshold = 3
    assert plan.should_plan(BULLETED_ONE_FILE, None, cfg) is False


def test_multi_file_bulleted_brief_still_splits():
    task = ("- In src/app.py add the retry helper.\n"
            "- In src/ui.py wire the retry button.\n"
            "- In tests/test_app.py cover it.")
    assert len(plan.requirement_titles(task)) == 3
    wide = ("- Add retry in a.py.\n- Log every retry in b.py.\n"
            "- Expose the flag in c.py.\n- Document it in d.py.\n"
            "- Cover it in e.py.")
    cfg = Config()
    cfg.sources = {}
    assert plan.should_plan(task, None, cfg) is False    # 3 < WIDE
    assert plan.should_plan(wide, None, cfg) is True      # 5 requirements


def test_explicit_multi_milestone_single_file_still_splits():
    task = ("Rework app.py in two phases.\n"
            "Phase 1: add the parser.\n"
            "Phase 2: add the renderer.")
    assert len(plan.requirement_titles(task)) >= 2


# --------------------------------------------------------------------------- #
# CFG-03: built-in local placeholder keys are not secrets at rest.
# --------------------------------------------------------------------------- #

def _lint(cfg):
    from pedacito.cli.cmd_tools import _plaintext_key_lint
    return _plaintext_key_lint(cfg)


def test_placeholder_api_keys_are_not_flagged():
    for value in ("lm-studio", "OLLAMA", "not-needed", "none", "local",
                  "dummy", "EMPTY"):
        cfg = _cfg()
        cfg.api_key = value
        cfg.sources["api_key"] = "config file (x)"
        assert _lint(cfg) == [], value


def test_real_inline_api_key_is_still_flagged():
    cfg = _cfg()
    cfg.api_key = "sk-ant-0123456789abcdef"
    cfg.sources["api_key"] = "config file (x)"
    warns = _lint(cfg)
    assert warns and "plaintext" in warns[0]

    cfg.profiles = {"hosted": {"model": "deepseek-chat",
                               "api_key": "AIzaSyDUMMYREALKEY"}}
    warns = _lint(cfg)
    assert any("[profiles.hosted]" in w for w in warns)

    cfg.profiles["local"] = {"model": "qwen3:14b", "api_key": "lm-studio"}
    assert not any("[profiles.local]" in w for w in _lint(cfg))


# --------------------------------------------------------------------------- #
# CFG-02: opt-in clamp of a context pin beyond 2x the VRAM estimate.
# --------------------------------------------------------------------------- #

def test_auto_clamp_context_lowers_the_effective_window_in_memory(tmp_path):
    cfg_text = f"""[universal]
vram_gb = 24
default_profile = "inkling"

[profiles.inkling]
model = "Inkling-2-Mini"
base_url = "{LOCAL}"
model_size_bytes = 17000000000
auto_clamp_context = true
context_tokens = 153709
"""
    path = tmp_path / "config.toml"
    path.write_text(cfg_text, encoding="utf-8")
    cfg = config_mod.load(explicit=path, use_env=False,
                          require_hardware=False, warn_budgets=False)
    fits = config_mod.hardware_context_tokens(24, 17_000_000_000)
    assert 0 < fits < cfg.context_tokens

    config_mod.auto_fit(cfg, verbose=False)

    assert cfg.context_tokens == fits
    assert "auto_clamp_context" in cfg.sources["context_tokens"]
    # The pin is not silently lost: the file on disk is untouched.
    assert path.read_text(encoding="utf-8") == cfg_text


def test_clamp_is_off_by_default_and_preserves_explicit_pins():
    cfg = _cfg("Inkling-2-Mini")
    cfg.context_tokens = 153_709
    cfg.sources["context_tokens"] = "config file (x)"
    cfg.model_size_bytes = 17_000_000_000
    cfg.sources["model_size_bytes"] = "profile (explicit)"
    assert config_mod.clamp_context_to_hardware(cfg) == 0
    assert cfg.context_tokens == 153_709


def test_clamp_helper_ignores_a_small_overshoot():
    cfg = _cfg("Inkling-2-Mini")
    cfg.auto_clamp_context = True
    cfg.model_size_bytes = 17_000_000_000
    cfg.sources["model_size_bytes"] = "profile (explicit)"
    fits = config_mod.hardware_context_tokens(24, 17_000_000_000)
    cfg.context_tokens = int(fits * 1.5)
    cfg.sources["context_tokens"] = "config file (x)"
    assert config_mod.clamp_context_to_hardware(cfg) == 0
    assert cfg.context_tokens == int(fits * 1.5)


# --------------------------------------------------------------------------- #
# CFG-04: a scan's weight size is persisted on the profile block.
# --------------------------------------------------------------------------- #

def test_scan_persists_model_size_bytes_on_the_profile(tmp_path):
    text = ('[universal]\nvram_gb = 24\n'
            'default_profile = "inkling-2-mini"\n')
    out = config_editor.upsert_profiles(text, [{
        "model": "Inkling-2-Mini", "base_url": LOCAL,
        "server_label": "Lemonade", "quant": "Q4_K_M",
        "size_gb": 18.2}], now="2026-12-07")
    assert "model_size_bytes = " in out

    path = tmp_path / "config.toml"
    path.write_text(out, encoding="utf-8")
    cfg = config_mod.load(explicit=path, use_env=False,
                          require_hardware=False, warn_budgets=False)
    assert cfg.model_size_bytes > 0
    rec = next(r for r in profiles_mod.list_profiles(cfg)
               if r["name"] == "inkling-2-mini")
    assert rec["tier"] not in ("", "-")
    assert rec["size_bytes"] > 0


def test_models_scan_entry_persists_exact_size_bytes(tmp_path):
    """CFG-04 root case: the scan hands `size_bytes` over; the profile block
    must carry the exact figure (not just the 1-decimal `size_gb` display)."""
    from pedacito.cli import cmd_models

    entry = cmd_models._to_scan_entry({
        "id": "Inkling-2-Mini", "base_url": LOCAL, "loaded": True,
        "size_bytes": 19_542_101_197})
    out = config_editor.upsert_profiles("[universal]\nvram_gb = 24\n",
                                        [entry], now="2026-12-07")
    assert "model_size_bytes = 19542101197" in out


def test_profile_body_size_gb_resolves_a_tier():
    cfg = _cfg("Inkling-2-Mini")
    cfg.profiles = {"inkling": {"model": "Inkling-2-Mini", "base_url": LOCAL,
                                "size_gb": 18.2}}
    cfg.active_profile = "inkling"
    rec = next(r for r in profiles_mod.list_profiles(cfg)
               if r["name"] == "inkling")
    assert rec["tier"] not in ("", "-")
    assert rec["size_bytes"] > 0


# --------------------------------------------------------------------------- #
# WP-8420: TUI-01 / P3-01 -- keep-going final repair pass + honest exit code.
# --------------------------------------------------------------------------- #

def _fail_then_ok(tmp_path, idx, calls, fail_title: str):
    def fake_run_task(root, cfg, client, agent, idx_, task, apply=True,
                      review=False, answer_system=None, is_repair=False):
        title = task.split("\n\n")[0]
        calls.append(title)
        if title == fail_title and calls.count(fail_title) == 1:
            return loop.TaskResult([], "It is probably the cache.", False, [],
                                   idx_)
        return loop.TaskResult([_edit_ok()], "done", True, ["a.py"], idx_)
    return fake_run_task


def test_keep_going_runs_a_bounded_final_repair_pass(tmp_path, monkeypatch):
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["task A", "task B"])
    idx = types.SimpleNamespace(root=tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(loop, "run_task", _fail_then_ok(tmp_path, idx, calls,
                                                        "task A"))
    # answer_system marks a multi-file scaffold build (complex `new`), which
    # keeps going past the failed task and then runs the final repair pass.
    code = loop.run_loop(tmp_path, _cfg(), None, idx, plan_path, apply=True,
                         answer_system="scaffold")
    assert code == 0
    assert calls.count("task A") == 2        # failed once, then repaired
    assert calls.count("task B") == 1
    text = plan_path.read_text(encoding="utf-8")
    assert "- [x] task A" in text
    assert "- [x] task B" in text


def test_run_loop_exits_nonzero_when_tasks_remain_unchecked(tmp_path,
                                                            monkeypatch):
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "", ["a", "b", "c"])
    idx = types.SimpleNamespace(root=tmp_path)
    monkeypatch.setattr(
        loop, "run_task",
        lambda *a, **k: loop.TaskResult([_edit_ok()], "done", True,
                                        ["x.py"], idx))
    code = loop.run_loop(tmp_path, _cfg(), None, idx, plan_path, apply=True,
                         max_tasks=2)
    assert code == 1                          # 'c' left unchecked -> not clean
    assert "- [ ] c" in plan_path.read_text(encoding="utf-8")


def test_reopen_failed_reopens_only_failed_boxes(tmp_path):
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["a", "b", "c"])
    loop.mark_done(plan_path, "a")
    loop.mark_failed(plan_path, "b")
    assert loop.reopen_failed(plan_path) == 1
    lines = plan_path.read_text(encoding="utf-8").splitlines()
    assert any(ln.strip() == "- [x] a" for ln in lines)
    assert any(ln.strip() == "- [ ] b" for ln in lines)
    assert any(ln.strip() == "- [ ] c" for ln in lines)


# --------------------------------------------------------------------------- #
# WP-8420: TUI-02 / TUI-05 -- filter filler + redundant create tasks.
# --------------------------------------------------------------------------- #

def test_planner_filters_verification_only_filler():
    from pedacito.loop.planner import _filter_fresh_plan_titles

    titles = ["Create the parser", "Verify everything works",
              "run tests to confirm the parser"]
    out = _filter_fresh_plan_titles(titles, "build a tool", None)
    assert out == ["Create the parser"]


def test_planner_keeps_verify_tasks_when_nothing_else_remains():
    from pedacito.loop.planner import _filter_fresh_plan_titles

    titles = ["Verify the spawn schedule", "Verify frog growth by pixels"]
    assert _filter_fresh_plan_titles(titles, "six checks", None) == titles


def test_planner_skips_redundant_create_tasks(tmp_path):
    from pedacito.loop.planner import _filter_fresh_plan_titles

    (tmp_path / "package.json").write_text(
        '{"scripts": {"test": "node --test"}}\n', encoding="utf-8")
    (tmp_path / "index.html").write_text("<html><body>hi</body></html>\n",
                                         encoding="utf-8")
    (tmp_path / "styles.css").write_text("body { color: red; }\n",
                                         encoding="utf-8")
    titles = ["Create package.json with the scripts",
              "Create index.html with the hero", "Create styles.css",
              "Implement the app.js logic"]
    out = _filter_fresh_plan_titles(titles, "build a website", tmp_path)
    assert "Implement the app.js logic" in out
    assert not any("package.json" in t for t in out)
    assert not any("index.html" in t for t in out)
    assert not any("styles.css" in t for t in out)


def test_planner_keeps_create_task_when_the_goal_names_the_file(tmp_path):
    from pedacito.loop.planner import _filter_fresh_plan_titles

    (tmp_path / "styles.css").write_text("body { color: red; }\n",
                                         encoding="utf-8")
    titles = ["Create styles.css with a dark theme"]
    out = _filter_fresh_plan_titles(
        titles, "restyle the landing page styles.css", tmp_path)
    assert out == titles


# --------------------------------------------------------------------------- #
# WP-8420: TUI-03 / CLI-04 -- grant a declared test command inside /auto!.
# --------------------------------------------------------------------------- #

def test_auto_grant_declared_test_command(tmp_path):
    (tmp_path / "package.json").write_text(
        '{"scripts": {"test": "node --test"}}\n', encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.test.js").write_text(
        "const test = require('node:test');\n", encoding="utf-8")
    cfg = _cfg()
    assert loop.grant_auto_test_command(tmp_path, cfg) == "npm test"
    assert cfg.test_command == "npm test"
    assert cfg.verify_tests is True


def test_auto_grant_skips_without_test_files(tmp_path):
    (tmp_path / "package.json").write_text(
        '{"scripts": {"test": "node --test"}}\n', encoding="utf-8")
    cfg = _cfg()
    assert loop.grant_auto_test_command(tmp_path, cfg) == ""
    assert not (getattr(cfg, "test_command", "") or "").strip()


def test_auto_grant_never_overrides_an_explicit_test_command(tmp_path):
    (tmp_path / "package.json").write_text(
        '{"scripts": {"test": "node --test"}}\n', encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.test.js").write_text("// test\n",
                                                  encoding="utf-8")
    cfg = _cfg()
    cfg.test_command = "pytest -q"
    assert loop.grant_auto_test_command(tmp_path, cfg) == ""
    assert cfg.test_command == "pytest -q"


# --------------------------------------------------------------------------- #
# WP-8420: CLI-05 / CLI-14 -- non-zero exit on a partial batch / RED verify.
# --------------------------------------------------------------------------- #

def test_strict_task_error_flags_a_partial_batch_by_default():
    from types import SimpleNamespace

    from pedacito.cli import _strict_task_error

    ok = types.SimpleNamespace(ok=True, file="a.py", message="applied")
    bad = types.SimpleNamespace(ok=False, file="b.py", message="not found")
    tr = types.SimpleNamespace(results=[ok, bad], tests_ok=None,
                               tests_preexisting_only=False)
    assert "1 of 2 edit block(s) failed" in _strict_task_error(
        SimpleNamespace(strict=False, allow_red=False), tr)
    # --allow-red softens the new default
    assert _strict_task_error(
        SimpleNamespace(strict=False, allow_red=True), tr) == ""
    # a bare namespace (no allow_red attr) keeps the historical --strict-only
    # behaviour so older unit tests are unaffected
    assert _strict_task_error(SimpleNamespace(strict=False), tr) == ""


def test_strict_task_error_flags_a_red_verify_cmd():
    from types import SimpleNamespace

    from pedacito.cli import _strict_task_error

    tr = types.SimpleNamespace(results=[], tests_ok=None,
                               tests_preexisting_only=False, _verify_red=True)
    assert "verification failed" in _strict_task_error(
        SimpleNamespace(strict=False, allow_red=False), tr)
    assert _strict_task_error(
        SimpleNamespace(strict=False, allow_red=True), tr) == ""
    assert _strict_task_error(SimpleNamespace(strict=False), tr) == ""


# --------------------------------------------------------------------------- #
# WP-8420: TUI-10 -- /goal prints a clear message on a headless denial.
# --------------------------------------------------------------------------- #

def test_headless_goal_denial_prints_a_clear_message(tmp_path, monkeypatch):
    from pedacito import policy as policy_mod

    deny = types.SimpleNamespace(decision="deny", reason="test deny")
    monkeypatch.setattr(
        policy_mod, "PolicyEngine",
        lambda *a, **k: types.SimpleNamespace(
            evaluate_escalation=lambda **kw: deny))
    session = _tui(tmp_path)
    session._last_route = "ask"
    try:
        session.run_goal("make the tests pass")
    finally:
        session.close()
    joined = "\n".join(line for _kind, line in session.transcript)
    assert "mode_escalation denied in headless mode" in joined


# --------------------------------------------------------------------------- #
# WP-8420: TUI-11 -- a killed `pdc ask` releases its run lock.
# --------------------------------------------------------------------------- #

def test_ask_signal_handler_releases_the_lock(tmp_path):
    from pedacito.cli import cmd_run

    workspace.acquire_lock(tmp_path)
    assert workspace._DEFAULT_LOCK_MANAGER.is_locked(tmp_path)
    try:
        cmd_run._ASK_LOCK_ROOTS.append(tmp_path)
        with pytest.raises(KeyboardInterrupt):
            cmd_run._ask_signal_handler(signal.SIGTERM, None)
    finally:
        cmd_run._ASK_LOCK_ROOTS[:] = [
            r for r in cmd_run._ASK_LOCK_ROOTS if str(r) != str(tmp_path)]
    assert not workspace._DEFAULT_LOCK_MANAGER.is_locked(tmp_path)
    assert not workspace._lock_path(tmp_path).exists()


# --------------------------------------------------------------------------- #
# WP-8420: CFG-02 follow-up -- universal default says "default", not "explicit".
# --------------------------------------------------------------------------- #

def test_stale_pin_warning_says_default_for_a_universal_pin():
    from pedacito import modelcard

    cfg = _cfg()
    cfg.context_tokens = 8192
    cfg.reserve_tokens = 7680
    cfg.sources["context_tokens"] = "user config"
    warn = modelcard.stale_context_pin_warning(cfg, 0)
    assert "default context_tokens (8192)" in warn
    assert "explicit context_tokens" not in warn


def test_stale_pin_warning_says_explicit_for_a_config_pin():
    from pedacito import modelcard

    cfg = _cfg()
    cfg.context_tokens = 8192
    cfg.reserve_tokens = 7680
    cfg.sources["context_tokens"] = "config file (x)"
    warn = modelcard.stale_context_pin_warning(cfg, 0)
    assert "explicit context_tokens (8192)" in warn
