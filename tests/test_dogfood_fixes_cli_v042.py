"""v0.4.2 dogfood regressions: CLI scope, opt-ins, plans, watching, noise.

Covers BUG-004 (pkg dual-scope list/reload + trust hint), BUG-006
(codemod --allow-write), BUG-007 (plan --init and the missing-plan hint),
BUG-017 (watch --once --wait), BUG-018 (quiet auto-fit on non-model commands)
and BUG-022 (nested instructions in `pdc context`). Every test is offline:
no model server, no network, and the package stores live under tmp_path.
"""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, packages, pkg_manifest  # noqa: E402
from pedacito import watcher  # noqa: E402
from pedacito.config import Config  # noqa: E402


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _package(path: Path, *, name: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / pkg_manifest.MANIFEST_FILENAME).write_text(
        f'''schema_version = 1
name = "{name}"
version = "1.0.0"
kind = "command"
capabilities = ["prompts"]

[assets]
commands = ["commands"]
''',
        encoding="utf-8",
    )
    _write(path, "commands/greet.md", "Hello $1\n")
    return path


# ---------------------------------------------------------------- BUG-004 ---

def test_pkg_list_and_reload_show_both_scopes(tmp_path, monkeypatch, capsys):
    user_source = _package(tmp_path / "user-source", name="userpkg")
    project_source = _package(tmp_path / "project-source", name="projpkg")
    project = tmp_path / "project"
    project.mkdir()

    packages.install_package(user_source)
    packages.install_package(project_source, scope="project", root=project)
    monkeypatch.chdir(project)

    for action in ("list", "reload"):
        capsys.readouterr()
        assert cli.main(["pkg", action, "--json"]) == 0
        rows = json.loads(capsys.readouterr().out)
        assert {(row["name"], row["scope"]) for row in rows} == {
            ("userpkg", "user"), ("projpkg", "project")}

    # An explicit scope still filters, and --root keeps its documented meaning
    # (the store itself for user scope, the project root for project scope).
    assert cli.main(["pkg", "list", "--scope", "user", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(row["name"], row["scope"]) for row in rows] == [("userpkg", "user")]

    assert cli.main(["pkg", "list", "--scope", "project", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(row["name"], row["scope"]) for row in rows] == [
        ("projpkg", "project")]

    # With no scope, --root is the project root for the project half.
    monkeypatch.chdir(tmp_path)
    assert cli.main(["pkg", "list", "--root", str(project), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {(row["name"], row["scope"]) for row in rows} == {
        ("userpkg", "user"), ("projpkg", "project")}

    # --root keeps the documented meanings: project root for project scope,
    # the store itself for user scope.
    assert cli.main([
        "pkg", "list", "--scope", "project", "--root", str(project),
        "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["name"] for row in rows] == ["projpkg"]

    user_store = packages._packages_root("user", None)
    assert cli.main([
        "pkg", "list", "--scope", "user", "--root", str(user_store),
        "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["name"] for row in rows] == ["userpkg"]


def test_pkg_audit_untrusted_prints_the_trust_hint(tmp_path, capsys):
    source = _package(tmp_path / "source", name="sample")
    report = packages.audit_package(source)
    assert report.trusted is False
    assert ("Run 'pdc trust --package sample' to trust it."
            in " ".join(report.warnings))

    assert cli.main(["pkg", "audit", str(source)]) == 0
    out = capsys.readouterr().out
    assert "Run 'pdc trust --package sample' to trust it." in out


# ---------------------------------------------------------------- BUG-006 ---

def _coding_project(tmp_path: Path) -> Path:
    root = tmp_path / "codemod-project"
    root.mkdir()
    _write(root, "app.py", 'def run():\n    print("hello")\n')
    return root


def test_codemod_apply_allow_write_is_an_explicit_opt_in(tmp_path, capsys):
    root = _coding_project(tmp_path)
    assert cli.main([
        "codemod", "apply", "print_to_logger", "--file", "app.py",
        "--allow-write", str(root)]) == 0
    assert "logger.info" in (root / "app.py").read_text(encoding="utf-8")


def test_codemod_apply_denied_message_names_both_opt_ins(tmp_path, capsys):
    root = _coding_project(tmp_path)
    assert cli.main([
        "codemod", "apply", "print_to_logger", "--file", "app.py",
        str(root)]) != 0
    err = capsys.readouterr().err
    assert "--allow-write" in err
    assert "allow_write = true" in err
    assert (root / "app.py").read_text(encoding="utf-8") == (
        'def run():\n    print("hello")\n')


# ---------------------------------------------------------------- BUG-007 ---

def test_plan_init_creates_refuses_and_forces(tmp_path, capsys):
    root = tmp_path / "plan-project"
    root.mkdir()
    plan = root / "PLAN.md"

    assert cli.main(["plan", "--init", str(root)]) == 0
    text = plan.read_text(encoding="utf-8")
    assert text.startswith("# Plan")
    assert "- [ ]" in text
    # The starter is a valid checklist, not just a placeholder file.
    assert cli.main(["plan", "--check", str(root)]) == 0

    plan.write_text("# Custom plan\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["plan", "--init", str(root)]) == 1
    assert "--force" in capsys.readouterr().err
    assert plan.read_text(encoding="utf-8") == "# Custom plan\n"

    assert cli.main(["plan", "--init", str(root), "--force"]) == 0
    assert plan.read_text(encoding="utf-8").startswith("# Plan")


def test_plan_check_missing_file_hints_at_plan_flag_and_init(tmp_path, capsys):
    root = tmp_path / "empty-project"
    root.mkdir()
    _write(root, "app.py", "x = 1\n")

    assert cli.main(["plan", "--check", str(root)]) == 2
    out = capsys.readouterr().out
    assert "--plan FILE" in out
    assert "pdc plan --init" in out

    assert cli.main(["plan", "--check", str(root), "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert "--plan FILE" in payload["hint"]
    assert "pdc plan --init" in payload["hint"]


# ---------------------------------------------------------------- BUG-017 ---

def test_watch_once_default_is_an_instant_check(tmp_path, monkeypatch):
    rule = watcher.WatchRule("w", str(tmp_path), ("*.py",), (), "task")
    monkeypatch.setattr(watcher, "run_task_guarded",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    seq = iter([{"a.py": (1, 1)}, {"a.py": (1, 1)}])
    out = watcher.watch_once(rule, Config(), _sleep=lambda s: None,
                             _snapshot=lambda *a, **k: next(seq))
    assert out == {"fired": False, "changed": [], "waited": False}


def test_watch_once_wait_fires_on_the_first_change(tmp_path, monkeypatch):
    rule = watcher.WatchRule("w", str(tmp_path), ("*.py",), (), "task",
                             debounce_ms=100, max_minutes=5)
    monkeypatch.setattr(watcher, "run_task_guarded",
                        lambda *a, **k: {"ok": True, "event": "done"})
    clock = [0.0]
    snaps = iter([
        {"a.py": (1, 1)},              # baseline
        {"a.py": (1, 1)},              # first poll: quiet
        {"a.py": (2, 1)},              # second poll: changed
    ])
    out = watcher.watch_once(
        rule, Config(), wait=True,
        _snapshot=lambda *a, **k: next(snaps),
        _sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        _clock=lambda: clock[0])
    assert out["fired"] is True
    assert out["waited"] is True
    assert out["changed"] == ["a.py"]
    assert out["outcome"]["ok"] is True


def test_watch_once_wait_times_out(tmp_path, monkeypatch):
    rule = watcher.WatchRule("w", str(tmp_path), ("*.py",), (), "task",
                             debounce_ms=100, max_minutes=0.01)
    monkeypatch.setattr(watcher, "run_task_guarded",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    clock = [0.0]
    out = watcher.watch_once(
        rule, Config(), wait=True,
        _snapshot=lambda *a, **k: {"a.py": (1, 1)},
        _sleep=lambda seconds: clock.__setitem__(0, clock[0] + 10.0),
        _clock=lambda: clock[0])
    assert out == {"fired": False, "changed": [], "waited": True,
                   "timed_out": True}


def test_watch_cli_wait_requires_once_and_json_reports_waited(tmp_path,
                                                             capsys):
    root = tmp_path / "watch-project"
    root.mkdir()
    assert cli.main(["watch", str(root), "-t", "noop", "--wait"]) == 2
    assert "--once" in capsys.readouterr().err

    assert cli.main([
        "watch", str(root), "-t", "noop", "--once", "--json",
        "--debounce-ms", "0"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["fired"] is False
    assert payload["waited"] is False


# ---------------------------------------------------------------- BUG-018 ---

def _quiet_config_args(cmd: str, root: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        cmd=cmd, paths=[str(root)], project=None, root=str(root), config=None,
        profile=None, lang=None, no_refs=False, jsonl=False, rpc=False,
        role=[], auto_route=False, no_auto_route=False, creative=False,
        ext=None, url=None, model=None, steps=None, execution_mode=None,
        max_tokens_budget=None, max_cost=None, strict_cost=False,
        safe_mode=False, attach_daemon=False)


def test_non_model_commands_do_not_verbose_auto_fit(tmp_path, monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: Config())
    monkeypatch.setattr(cli, "auto_fit",
                        lambda cfg, verbose=True: calls.append(verbose) or [])
    monkeypatch.setattr(cli.modelcard, "apply", lambda cfg: None)

    for cmd in sorted(cli._NON_MODEL_COMMANDS):
        cli._config(_quiet_config_args(cmd, tmp_path))
    assert calls and all(verbose is False for verbose in calls)

    calls.clear()
    cli._config(_quiet_config_args("ask", tmp_path))
    assert calls == [True]


def test_restore_list_prints_no_auto_fit_banner(tmp_path, monkeypatch, capsys):
    root = tmp_path / "restore-project"
    root.mkdir()
    _write(root, "a.txt", "hello\n")

    def noisy_auto_fit(cfg, verbose=True):
        if verbose:
            print("[auto-fit] fake hardware note", file=sys.stderr)
        return []

    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    monkeypatch.setattr(cli, "auto_fit", noisy_auto_fit)
    # Exit 1 is the documented "no backups to list"; the point here is that the
    # non-model command printed no hardware banner on stderr.
    cli.main(["restore", str(root), "--list"])
    captured = capsys.readouterr()
    assert "[auto-fit]" not in captured.err


# ---------------------------------------------------------------- BUG-022 ---

def test_context_reports_nested_instructions_for_task_paths(tmp_path, capsys):
    root = tmp_path / "context-project"
    root.mkdir()
    _write(root, "app.py", "x = 1\n")
    _write(root, "web/app.py", "y = 2\n")
    _write(root, "web/AGENTS.md", "Use the web conventions.\n")

    assert cli.main([
        "context", str(root), "--task", "update web/app.py", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    nested = report["nested_instructions"]
    assert [row["file"] for row in nested] == ["web/AGENTS.md"]
    assert nested[0]["tokens"] > 0

    assert cli.main([
        "context", str(root), "--task", "update web/app.py"]) == 0
    out = capsys.readouterr().out
    assert "Nested instructions:" in out
    assert "web/AGENTS.md" in out

    assert cli.main(["context", str(root), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["nested_instructions"] == []
