"""WP-9108 Task 8A: CLI, piping, JSON errors, locking, Git & JS SDK tests.

All tests run 100% offline with temporary directories/repos and stubbed clients
(plus real `git` and `node` subprocesses where available).
"""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    ci_workflows as ci,
    cli,
    config as config_mod,
    events,
    gitinfo,
    gitops,
    index as index_mod,
    policy as policy_mod,
    workspace,
)
from pedacito.cli import common as cli_common, dispatch as cli_dispatch  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import LLMError  # noqa: E402
from pedacito.llm.errors import RateLimitPausedError  # noqa: E402


REPO_ROOT = Path(__file__).resolve().parents[1]


class _StubClient:
    def __init__(self, cfg, reply="ok answer"):
        self.cfg = cfg
        self.reply = reply
        self.on_call = None
        self.on_start = None
        self.site = ""
        self.fewshot = []
        self.chars_per_token = 0.0
        self.truncated_field = ""
        self.stream_truncated = False
        self.step_truncated = False
        self.partial_text = ""
        self.cancelled = False
        self.seen_tasks: list[str] = []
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
        self.cancelled = True

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        self.stats["calls"] += 1
        events.note_call({
            "site": "gather", "prompt_tokens": 10, "completion_tokens": 5,
            "total_tokens": 15, "seconds": 0.05, "tok_per_sec": 100.0,
            "cost": 0.0, "model": self.cfg.model, "provider": "stub",
        })
        return {
            "action": "done", "file": "", "pattern": "", "symbol": "",
            "start": 0, "end": 0, "content": "", "reasoning": "done",
        }

    def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
        self.stats["calls"] += 1
        events.note_call({
            "site": "answer", "prompt_tokens": 20, "completion_tokens": 10,
            "total_tokens": 30, "seconds": 0.05, "tok_per_sec": 200.0,
            "cost": 0.0, "model": self.cfg.model, "provider": "stub",
        })
        return self.reply


def _make_cfg_file(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    user_cfg = tmp_path / "user.toml"
    user_cfg.write_text(
        'vram_gb = 8\nrefresh_summaries = 0\nlog_sessions = false\n'
        'show_telemetry = false\nauto_micro_calibrate = false\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_cfg)
    return user_cfg


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", shell=False,
    )


def _init_git_repo(root: Path, branch: str = "main", commit: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", branch], cwd=str(root), check=True,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert _git(root, "config", "user.email", "test@example.com").returncode == 0
    assert _git(root, "config", "user.name", "Test User").returncode == 0
    if commit:
        (root / "README.md").write_text("# repo\n", encoding="utf-8")
        assert _git(root, "add", "README.md").returncode == 0
        assert _git(root, "commit", "-m", "chore: init").returncode == 0
    return root


# ---------------------------------------------------------------------------
# 1. CLI argument, path, root, TUI --resume/--yes, infer_root, lazy runtime
# ---------------------------------------------------------------------------

def test_ask_with_root_does_not_prepend_root_to_prompt(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    cfg_file = _make_cfg_file(tmp_path, monkeypatch)

    seen: dict = {}
    cfg = Config()
    cfg.model = "stub"
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.auto_micro_calibrate = False
    cfg.show_telemetry = False
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False, root=proj)

    def fake_run_task(root, run_cfg, client, agent, run_idx, task, **kw):
        seen["task"] = task
        seen["root"] = Path(root)
        return SimpleNamespace(
            reply="done", applied=False, results=[], steps=[], stats={},
            tests_ok=None, ok=True, idx=run_idx,
        )

    monkeypatch.setattr(cli, "LLMClient", lambda c: _StubClient(c))
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    monkeypatch.setattr(cli.loop, "run_task", fake_run_task)

    rc = cli.main([
        "ask", "--root", str(proj), "fix the bug",
        "--config", str(cfg_file), "--model", "stub",
        "--url", "http://127.0.0.1:9/v1", "--no-plan",
    ])
    assert rc == 0
    assert seen["task"] == "fix the bug"
    assert seen["root"] == proj.resolve()


def test_root_helper_expands_tilde(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    args = SimpleNamespace(root="~/myproj", paths=None)
    assert cli_common._root(args) == (tmp_path / "myproj").resolve()


def test_infer_root_walks_up_past_cwd_and_for_external_subpaths(
        tmp_path, monkeypatch):
    for marker_kind in (".git", ".pedacito", ".pedacito.toml"):
        repo = tmp_path / f"repo_{marker_kind.strip('.')}"
        sub = repo / "src" / "pkg"
        sub.mkdir(parents=True)
        (sub / "mod.py").write_text("x = 1\n", encoding="utf-8")
        if marker_kind == ".pedacito.toml":
            (repo / marker_kind).write_text("vram_gb = 8\n", encoding="utf-8")
        else:
            (repo / marker_kind).mkdir()

        # In-subdir invocation: cwd is inside repo/src/pkg
        monkeypatch.chdir(sub)
        assert index_mod.infer_root(["."]) == repo.resolve()
        assert index_mod.infer_root(["mod.py"]) == repo.resolve()

        # External repo subpath: cwd is unrelated directory
        other = tmp_path / f"other_{marker_kind.strip('.')}"
        other.mkdir()
        monkeypatch.chdir(other)
        assert index_mod.infer_root([str(sub / "mod.py")]) == repo.resolve()
        assert index_mod.infer_root([str(sub)]) == repo.resolve()


def test_tui_resume_without_task_seeds_resume_context_and_waits(
        tmp_path, monkeypatch):
    from pedacito import checkpoint as cp_mod, tui as tui_mod

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    cfg_file = _make_cfg_file(tmp_path, monkeypatch)
    cp_mod.save(proj, "tui", "earlier question", [], "earlier answer", Config())

    created: dict = {}

    class _FakeTuiSession:
        def __init__(self, root, cfg, **kw):
            created["root"] = root
            created["cfg"] = cfg
            created["initial_task"] = kw.get("initial_task", "")
            created["instance"] = self
            self.resume_context = ""
            self._resume_ctx_from_store = False

        def run(self):
            created["resume_context_at_run"] = self.resume_context
            return 0

    monkeypatch.setattr(tui_mod, "TuiSession", _FakeTuiSession)
    rc = cli.main(["tui", str(proj), "--resume", "--config", str(cfg_file)])
    assert rc == 0
    assert created["initial_task"] == ""
    assert "earlier question" in created["resume_context_at_run"]


def test_tui_yes_wires_permission_posture_without_widening_hard_rules(
        tmp_path, monkeypatch):
    from pedacito import tui as tui_mod

    proj = tmp_path / "proj"
    proj.mkdir()
    cfg_file = _make_cfg_file(tmp_path, monkeypatch)

    seen: list = []

    def fake_run_tui(root, cfg, **kw):
        seen.append(cfg)
        return 0

    monkeypatch.setattr(tui_mod, "run_tui", fake_run_tui)
    rc = cli.main(["tui", str(proj), "--yes", "--config", str(cfg_file)])
    assert rc == 0
    assert seen[0]._tui_auto_yes is True
    assert seen[0].review is False
    assert seen[0].permission_mode == "accept-edits"

    # --safe-mode or explicit --permission-mode plan must NOT be widened by --yes
    seen.clear()
    rc2 = cli.main([
        "--safe-mode", "tui", str(proj), "--yes", "--config", str(cfg_file),
    ])
    assert rc2 == 0
    assert seen[0].permission_mode == "plan"

    # Hard policy.toml plan ceiling must still win over --yes accept-edits
    eng = policy_mod.PolicyEngine(
        Config(permission_mode="accept-edits"),
        policy_doc={"policy": {"permission_mode": "plan"}},
    )
    verdict = eng.evaluate_escalation(from_route="ask", to_route="task")
    assert verdict.decision == "deny"


def test_help_and_version_defer_runtime_and_make_no_model_requests():
    for argv in (["--version"], ["--help"], ["ask", "--help"]):
        code = (
            "import sys\n"
            "import pedacito.cli.dispatch as d\n"
            f"try:\n    d.main({argv!r})\nexcept SystemExit as e:\n    assert e.code == 0\n"
            "assert d._RUNTIME is None, 'runtime loaded eagerly'\n"
            "for m in ('pedacito.llm', 'pedacito.loop', 'pedacito.agent'):\n"
            "    assert m not in sys.modules, f'eager import: {m}'\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], cwd=str(REPO_ROOT),
            capture_output=True, text=True, encoding="utf-8",
        )
        assert proc.returncode == 0, proc.stderr


def test_preparse_lang_does_not_call_load_config(tmp_path, monkeypatch):
    user_cfg = tmp_path / "config.toml"
    user_cfg.write_text('language = "es"\n', encoding="utf-8")
    monkeypatch.delenv("PEDACITO_LANG", raising=False)
    monkeypatch.delenv("PEDACITO_LANGUAGE", raising=False)
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_cfg)
    # Set the legacy package override BEFORE cli_common: resolving the package
    # attribute triggers _sync_runtime_overrides(), which re-propagates the
    # package override (or the import-time default) into cli_common.USER_CONFIG.
    monkeypatch.setattr(cli, "USER_CONFIG", user_cfg, raising=False)
    monkeypatch.setattr(cli_common, "USER_CONFIG", user_cfg)

    def boom(*a, **k):
        raise AssertionError("load_config must not be called during _preparse_lang")

    monkeypatch.setattr(cli_common, "load_config", boom)
    monkeypatch.setattr(config_mod, "load", boom)
    try:
        assert cli_common._preparse_lang([]) == "es"
        assert cli_dispatch._preparse_lang_light([]) == "es"
    finally:
        from pedacito import i18n
        i18n.set_current_lang("en")


def test_auto_micro_calibrate_prints_stderr_notice(tmp_path, monkeypatch, capsys):
    from pedacito import modelcard

    proj = tmp_path / "proj"
    proj.mkdir()
    user_cfg = tmp_path / "config.toml"
    user_cfg.write_text(
        'vram_gb = 8\nbase_url = "http://127.0.0.1:1234/v1"\n'
        'model = "qwen3-8b"\nauto_micro_calibrate = true\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_cfg)
    monkeypatch.setattr(cli_common, "USER_CONFIG", user_cfg)
    monkeypatch.setattr(modelcard, "load", lambda *_a, **_k: None)
    calls = []
    monkeypatch.setattr(
        modelcard, "auto_micro_calibrate",
        lambda cfg: calls.append(cfg.model) or None,
    )
    monkeypatch.setattr(cli_common, "auto_fit", lambda *_a, **_k: None)

    args = SimpleNamespace(
        cmd="ask", paths=[str(proj)], root=str(proj), config=None,
        profile=None, lang="en", no_refs=False, jsonl=False, rpc=False,
        role=None, auto_route=False, no_auto_route=False, creative=False,
        ext=None, url=None, model=None, steps=None, execution_mode=None,
        max_tokens_budget=None, max_cost=None, strict_cost=False,
        sandbox_mode=None, safe_mode=False, no_think=False, effort=None,
    )
    cli_common._config(args)
    err = capsys.readouterr().err
    assert calls == ["qwen3-8b"]
    assert "calibrating qwen3-8b" in err


# ---------------------------------------------------------------------------
# 2. Piping, ask --json errors, BrokenPipeError, closed stdin, SIGINT, locks
# ---------------------------------------------------------------------------

def test_piped_stdin_preserved_with_prompt_arg_in_ask_json(
        tmp_path, monkeypatch, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    cfg_file = _make_cfg_file(tmp_path, monkeypatch)

    cfg = Config()
    cfg.model = "stub"
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.auto_micro_calibrate = False
    cfg.show_telemetry = False
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False, root=proj)

    captured_tasks: list[str] = []

    def fake_run_task(root, run_cfg, client, agent, run_idx, task, **kw):
        captured_tasks.append(task)
        return SimpleNamespace(
            reply="Looks good.", applied=False, results=[], steps=[], stats={},
            tests_ok=None, ok=True, idx=run_idx,
        )

    monkeypatch.setattr(sys, "stdin", io.StringIO("diff --git a/x b/x\n+y\n"))
    monkeypatch.setattr(cli, "LLMClient", lambda c: _StubClient(c))
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    monkeypatch.setattr(cli.loop, "run_task", fake_run_task)

    rc = cli.main([
        "ask", "review", "--root", str(proj), "--json",
        "--config", str(cfg_file), "--model", "stub",
        "--url", "http://127.0.0.1:9/v1", "--no-plan",
    ])
    assert rc == 0
    assert len(captured_tasks) == 1
    assert "review" in captured_tasks[0]
    assert "diff --git a/x b/x" in captured_tasks[0]
    out = capsys.readouterr().out
    payload = json.loads(out.strip())
    assert payload["ok"] is True
    assert payload["reply"] == "Looks good."


def test_piped_stdin_supported_in_auto_and_new(tmp_path, monkeypatch):
    from pedacito import scaffold

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    cfg_file = _make_cfg_file(tmp_path, monkeypatch)

    cfg = Config()
    cfg.model = "stub"
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.auto_micro_calibrate = False
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False, root=proj)

    seen_auto: list[str] = []
    monkeypatch.setattr(cli, "LLMClient", lambda c: _StubClient(c))
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    monkeypatch.setattr(
        cli_dispatch, "_resolve_handler",
        lambda name: (lambda args, *a, **k: seen_auto.append(args.task) or 0)
        if name == "auto" else cli_dispatch._RUNTIME[name],
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("piped auto goal"))
    assert cli.main([
        "auto", str(proj), "--config", str(cfg_file),
        "--model", "stub", "--url", "http://127.0.0.1:9/v1",
    ]) == 0
    assert seen_auto == ["piped auto goal"]

    # `new` with both -t and piped stdin combines them
    seen_new: list[str] = []
    monkeypatch.setattr(
        scaffold, "run_new",
        lambda root, run_cfg, client, spec, **kw: seen_new.append(spec.text) or 0,
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("with sqlite storage"))
    target_new = tmp_path / "newapp"
    assert cli.main([
        "new", str(target_new), "-t", "build todo CLI", "--no-git",
        "--config", str(cfg_file), "--model", "stub",
        "--url", "http://127.0.0.1:9/v1",
    ]) == 0
    assert len(seen_new) == 1
    assert "build todo CLI" in seen_new[0]
    assert "with sqlite storage" in seen_new[0]


def test_ask_json_early_failures_emit_structured_json_and_sanitized_stderr(
        tmp_path, monkeypatch, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    cfg_file = _make_cfg_file(tmp_path, monkeypatch)

    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz1234"

    class _FailingCheckClient(_StubClient):
        def check(self, warn=True):
            raise LLMError(f"401 Unauthorized using {secret}")

    monkeypatch.setattr(cli, "LLMClient", lambda c: _FailingCheckClient(c))
    rc = cli.main([
        "ask", str(proj), "-t", "hi", "--json", "--config", str(cfg_file),
        "--model", "stub", "--url", "http://127.0.0.1:9/v1",
    ])
    cap = capsys.readouterr()
    assert rc == 1
    assert secret not in cap.err and secret not in cap.out
    obj = json.loads(cap.out.strip())
    assert obj["ok"] is False
    assert "401 Unauthorized" in obj["error"]

    # Missing task early failure
    rc2 = cli.main(["ask", str(proj), "--json", "--config", str(cfg_file)])
    cap2 = capsys.readouterr()
    assert rc2 == 2
    obj2 = json.loads(cap2.out.strip())
    assert obj2["ok"] is False and obj2["error"]

    # RateLimitPausedError early failure
    class _RateLimitedClient(_StubClient):
        def check(self, warn=True):
            raise RateLimitPausedError(
                "rate limited", provider="anthropic", reset_at=time.time() + 60
            )

    monkeypatch.setattr(cli, "LLMClient", lambda c: _RateLimitedClient(c))
    rc3 = cli.main([
        "ask", str(proj), "-t", "hi", "--json", "--config", str(cfg_file),
        "--model", "stub", "--url", "http://127.0.0.1:9/v1",
    ])
    cap3 = capsys.readouterr()
    assert rc3 == 1
    obj3 = json.loads(cap3.out.strip())
    assert obj3["ok"] is False and "Rate limited" in obj3["error"]


def test_broken_pipe_terminates_cleanly_without_traceback(tmp_path, monkeypatch):
    # Real subprocess piped to an early-closing consumer (W033)
    script = (
        "import sys\n"
        "from pedacito.cli import dispatch\n"
        "def fake_main(argv=None):\n"
        "    for _ in range(10000):\n"
        "        sys.stdout.write('line\\n')\n"
        "        sys.stdout.flush()\n"
        "    return 0\n"
        "dispatch._main = fake_main\n"
        "raise SystemExit(dispatch.main([]))\n"
    )
    p1 = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
    )
    assert p1.stdout is not None
    p1.stdout.readline()
    p1.stdout.close()
    # Avoid Windows spawning a _readerthread against the closed handle during
    # communicate().
    p1.stdout = None
    _, err = p1.communicate(timeout=10)
    if sys.platform == "win32":
        # CPython 3.12 on Windows exits with 120 when interpreter finalization
        # hits a broken pipe while flushing sys.__stdout__.
        assert p1.returncode in (0, 120)
    else:
        assert p1.returncode == 0
    assert b"Traceback" not in err
    assert b"BrokenPipeError" not in err


def test_closed_stdin_on_approval_only_action_fails_promptly():
    cli_dispatch._load_runtime()
    closed_stdin = io.StringIO("")
    closed_stdin.close()
    orig = sys.stdin
    try:
        sys.stdin = closed_stdin
        broker = cli_dispatch._CliTtyBroker(Config())
        t0 = time.monotonic()
        allowed, msg = broker({"category": "shell", "detail": "rm -rf build"})
        elapsed = time.monotonic() - t0
        assert allowed is False
        assert elapsed < 1.0
        assert "closed" in msg.lower() or "denied" in msg.lower()
    finally:
        sys.stdin = orig


def test_keyboard_interrupt_returns_130_across_subcommands(
        tmp_path, monkeypatch, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg_file = _make_cfg_file(tmp_path, monkeypatch)

    class _CtrlCClient(_StubClient):
        def check(self, warn=True):
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "LLMClient", lambda c: _CtrlCClient(c))
    rc = cli.main([
        "index", str(proj), "--config", str(cfg_file),
        "--model", "stub", "--url", "http://127.0.0.1:9/v1",
    ])
    assert rc == 130
    capsys.readouterr()

    # Early/light command KeyboardInterrupt also returns 130
    cli_dispatch._load_runtime()
    monkeypatch.setattr(cli, "_cmd_recover", lambda a: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert cli.main(["recover", "list"]) == 130


def test_index_acquires_run_lock_and_wait_lock_waits(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    cfg_file = _make_cfg_file(tmp_path, monkeypatch)

    # Hold the lock via a different thread (ProjectLockManager checks thread id!)
    held = threading.Event()
    release = threading.Event()

    def locker():
        owner = workspace.acquire_lock(proj, return_owner=True)
        held.set()
        release.wait(timeout=5.0)
        workspace.release_lock(proj, owner)

    t = threading.Thread(target=locker, daemon=True)
    t.start()
    assert held.wait(timeout=2.0)

    # Without --wait-lock, `pdc index` refuses immediately with exit code 2
    rc_busy = cli.main([
        "index", str(proj), "--no-summaries", "--config", str(cfg_file),
    ])
    assert rc_busy == 2

    # Release lock shortly after --wait-lock starts waiting
    threading.Timer(0.15, release.set).start()
    rc_ok = cli.main([
        "index", str(proj), "--no-summaries", "--wait-lock", "3",
        "--config", str(cfg_file),
    ])
    t.join(timeout=2.0)
    assert rc_ok == 0


# ---------------------------------------------------------------------------
# 3. GitOps / GitInfo / CI Workflows / JS SDK
# ---------------------------------------------------------------------------

def test_gitops_and_gitinfo_handle_unborn_and_detached_head(tmp_path):
    unborn = _init_git_repo(tmp_path / "unborn", branch="feature-unborn", commit=False)
    assert gitops.status_hunks(unborn)["branch"] == "feature-unborn"
    assert gitinfo.status(unborn)["branch"] == "feature-unborn"

    repo = _init_git_repo(tmp_path / "detached", branch="main", commit=True)
    assert _git(repo, "checkout", "--detach", "HEAD").returncode == 0
    assert gitops.status_hunks(repo)["branch"] == ""
    assert gitinfo.status(repo)["branch"] == ""
    assert "(detached)" in gitinfo.preamble(repo)


def test_gitops_create_commit_refuses_conflict_markers_but_allows_edit_protocol(
        tmp_path):
    repo = _init_git_repo(tmp_path / "conflicts", branch="main", commit=True)
    (repo / "bad.py").write_text(
        "<<<<<<< HEAD\nx = 1\n=======\nx = 2\n>>>>>>> feature\n",
        encoding="utf-8",
    )
    gitops.stage_files(repo, ["bad.py"])
    with pytest.raises(gitops.GitOpsError, match="conflict markers"):
        gitops.create_commit(repo, "fix: broken merge")

    # Unstage conflict file; Pedacito SEARCH/REPLACE literal strings are allowed
    gitops.unstage_files(repo, ["bad.py"])
    (repo / "bad.py").unlink()
    (repo / "proto.py").write_text(
        'EXAMPLE = """\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n"""\n',
        encoding="utf-8",
    )
    gitops.stage_files(repo, ["proto.py"])
    res = gitops.create_commit(repo, "test: allow edit protocol fixture")
    assert res["ok"] is True


def test_ci_review_computes_diff_stats_before_12kb_truncation(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    big_lines = "\n".join(f"+line_{i} = {i}" for i in range(600))  # > 12 KB
    diff = (
        "diff --git a/first.py b/first.py\n"
        "--- a/first.py\n"
        "+++ b/first.py\n"
        "@@ -1 +1,600 @@\n"
        f"{big_lines}\n"
        "diff --git a/mid_omitted.py b/mid_omitted.py\n"
        "--- a/mid_omitted.py\n"
        "+++ b/mid_omitted.py\n"
        "@@ -1 +1 @@\n"
        "+MID_CHANGE = True\n"
    )
    # Put mid_omitted in the middle by adding a large tail file too
    tail_lines = "\n".join(f"+tail_{i} = {i}" for i in range(600))
    diff += (
        "diff --git a/z_tail.py b/z_tail.py\n"
        "--- a/z_tail.py\n"
        "+++ b/z_tail.py\n"
        "@@ -1 +1,600 @@\n"
        f"{tail_lines}\n"
    )
    res = ci.run_review_pr(
        proj, base="main", no_model=True, dry_run=True,
        diff_reader=lambda *_a: diff,
    )
    assert res["ok"] is True
    assert res["files"] == ["first.py", "mid_omitted.py", "z_tail.py"]
    assert res["added"] == 1201
    assert res["diff_truncated"] is True
    assert "mid_omitted.py" in res["omitted_files"]
    assert "omitted/partial review scope" in res["body"]
    assert "mid_omitted.py" in res["body"]


def test_js_sdk_env_var_restart_and_forward_minor_compat(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    # First run the existing JS SDK conformance suite
    sdk_test = REPO_ROOT / "sdks" / "js" / "test" / "conformance.test.mjs"
    conf = subprocess.run(
        [node, "--test", str(sdk_test)],
        cwd=str(REPO_ROOT), capture_output=True, text=True, encoding="utf-8",
    )
    assert conf.returncode == 0, conf.stdout + conf.stderr

    # Fake RPC server emitting protocol_version 0.6.0 + additive fields + PID
    fake_srv = tmp_path / "fake_rpc.py"
    fake_srv.write_text(
        "import json, os, sys\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    m = req.get('method')\n"
        "    if m == 'hello':\n"
        "        res = {'protocol_version': '0.6.0', 'capabilities': ['ask', 'extra_cap'], 'additive_field': 42}\n"
        "    elif m == 'status':\n"
        "        res = {'busy': False, 'pid': os.getpid(), 'additive_status': True}\n"
        "    elif m == 'crash':\n"
        "        sys.exit(1)\n"
        "    else:\n"
        "        res = {}\n"
        "    sys.stdout.write(json.dumps({'kind': 'rpc_response', 'id': req['id'], 'ok': True, 'result': res}) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )

    sdk_url = (REPO_ROOT / "sdks" / "js" / "src" / "index.mjs").as_uri()
    js_script = f"""
import assert from "node:assert/strict";
import {{ buildArgv, checkProtocol, PedacitoClient, ProtocolMismatchError }} from {json.dumps(sdk_url)};

process.env.PEDACITO_PYTHON = "/custom/py";
const argv = buildArgv(".");
assert.equal(argv[0], "/custom/py");

// W043: same-major additive minors accepted in both directions; major
// mismatch and malformed versions rejected identically to the Python SDK.
checkProtocol("0.6.0");
checkProtocol("0.5.2");
checkProtocol("0.4.0");
for (const bad of ["1.0.0", "0.5.2-beta", "0.5.foo", "0.5.2.1",
                   "0x.5", "0.6.0-extra", "v0.5.2", "", "nonsense"]) {{
  assert.throws(() => checkProtocol(bad), ProtocolMismatchError, bad);
}}

const client = new PedacitoClient(".", {{ argv: [{json.dumps(sys.executable)}, {json.dumps(str(fake_srv))}] }});
const hello1 = await client.start();
assert.equal(hello1.protocol_version, "0.6.0");
assert.deepEqual(client.capabilities, ["ask", "extra_cap"]);
const s1 = await client.status();
const pid1 = s1.pid;

// Crash the worker and verify W042: child cleared to null and next start() spawns a fresh PID
await assert.rejects(() => client._request("crash", {{}}));
await new Promise((r) => setTimeout(r, 100));
assert.equal(client.child, null);

const hello2 = await client.start();
assert.equal(hello2.protocol_version, "0.6.0");
const s2 = await client.status();
assert.notEqual(s2.pid, pid1);
await client.close();
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", js_script],
        cwd=str(REPO_ROOT), capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
