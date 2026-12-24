"""WP-9010: broker-backed permissions, transparent plans, `check_plan()`
external/binary path compatibility, and Clear Plan.

Offline tests: no model server, no network. The config fields exercised here
(`allow_shell`, `allow_write`, `allowed_read_roots`, `allowed_write_roots`,
`permission_mode`, `safe_mode`) are the user-level knobs WP-9010 threads through
`check_plan` / `_offer_rows` / `gate_plan`.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, index as index_mod, plan, security  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.loop import planner  # noqa: E402
from pedacito.tools import schema  # noqa: E402


def _cfg(**over) -> Config:
    c = Config()
    for k, v in over.items():
        setattr(c, k, v)
    return c


def _external_dir(tmp_path: Path) -> Path:
    """A sibling directory OUTSIDE the project root (truly external)."""
    ext = tmp_path.parent / (tmp_path.name + "-ext")
    ext.mkdir(exist_ok=True)
    return ext


def _plan_file(root: Path, *titles: str) -> Path:
    p = root / "PLAN.md"
    p.write_text("# Plan\n\n" + "\n".join(f"- [ ] {t}" for t in titles) + "\n",
                 encoding="utf-8")
    return p


class _AllowBroker:
    """A live permission hook that approves everything."""

    def __call__(self, info):
        return True, ""


# ------------------------------------------------------------- U-04 paths ---

def test_shell_binary_paths_never_trigger_path_escape(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    plan_path = _plan_file(
        tmp_path,
        "Run /mnt/hdd/projects/venv/pdc_venv/bin/pdc check app.py",
        "Run /usr/bin/python3 app.py",
        "Run /opt/tools/Scripts/build app.py",
    )
    issues, _impact = plan.check_plan(tmp_path, plan_path, None)
    assert not [i for i in issues if i.code == "path_escape"], issues


def test_allowed_read_root_does_not_escape(tmp_path):
    external = _external_dir(tmp_path)
    (external / "spec.md").write_text("spec\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    cfg = _cfg(allowed_read_roots=(str(external),))
    plan_path = _plan_file(tmp_path, f"Follow {external / 'spec.md'} and update app.py")
    issues, _impact = plan.check_plan(tmp_path, plan_path, None, cfg=cfg)
    assert not [i for i in issues if i.code == "path_escape"], issues
    assert "app.py" in _impact.files


def test_write_mention_requires_write_roots(tmp_path):
    external = _external_dir(tmp_path)
    (external / "notes.md").write_text("notes\n", encoding="utf-8")
    cfg = _cfg(allowed_read_roots=(str(external),))
    plan_path = _plan_file(tmp_path, f"Update {external / 'notes.md'}")
    issues, _impact = plan.check_plan(tmp_path, plan_path, None, cfg=cfg)
    assert any(i.code == "path_escape" and i.severity == plan.ERROR
               for i in issues), issues


def test_write_mention_allowed_by_write_roots(tmp_path):
    external = _external_dir(tmp_path)
    (external / "notes.md").write_text("notes\n", encoding="utf-8")
    cfg = _cfg(allowed_write_roots=(str(external),))
    plan_path = _plan_file(tmp_path, f"Update {external / 'notes.md'}")
    issues, _impact = plan.check_plan(tmp_path, plan_path, None, cfg=cfg)
    assert not [i for i in issues if i.code == "path_escape"], issues


def test_broker_downgrades_non_sensitive_external_path_to_warning(tmp_path):
    external = _external_dir(tmp_path)
    (external / "notes.md").write_text("notes\n", encoding="utf-8")
    security.install_permission_hook(_AllowBroker())
    try:
        mentions, escapes = plan._mentions_in(
            tmp_path, f"Read {external / 'notes.md'}", cfg=_cfg())
    finally:
        security.install_permission_hook(None)
    assert escapes, "external mention should be reported"
    assert all(i.code == "path_escape" and i.severity == plan.WARNING
               for i in escapes)


def test_sensitive_external_path_still_blocks_with_broker(tmp_path):
    security.install_permission_hook(_AllowBroker())
    try:
        plan_path = _plan_file(tmp_path, "Update ~/.ssh/config")
        issues, _impact = plan.check_plan(tmp_path, plan_path, None, cfg=_cfg())
    finally:
        security.install_permission_hook(None)
    assert any(i.code == "path_escape" and i.severity == plan.ERROR
               for i in issues), issues


def test_parent_traversal_is_always_a_hard_error(tmp_path):
    plan_path = _plan_file(tmp_path, "Update ../escape.py")
    issues, _impact = plan.check_plan(tmp_path, plan_path, None, cfg=_cfg())
    assert any(i.code == "path_escape" and i.severity == plan.ERROR
               for i in issues), issues


# ------------------------------------------------------------- U-03 surface ---

def test_gate_plan_surfaces_structured_blockers(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    plan_path = _plan_file(tmp_path, "Update missing.py")
    issues_out: list = []
    cfg = _cfg()
    code = plan.gate_plan(tmp_path, plan_path, None, cfg=cfg,
                          issues_out=issues_out)
    assert code == 1
    assert any(i.code == "missing_file" for i in issues_out)
    stored = getattr(cfg, "_last_gate_issues", None)
    assert stored and any(i.code == "missing_file" for i in stored)


# ------------------------------------------------------------- U-05 clear ---

def test_clear_plan_archives_and_removes(tmp_path):
    plan_path = _plan_file(tmp_path, "Do the thing")
    result = plan.clear_plan(tmp_path, plan_path, archive=True)
    assert result["cleared"] is True
    assert result["archived"]
    assert not plan_path.exists()
    assert Path(result["archived"]).is_file()


def test_clear_plan_purge_removes_without_archive(tmp_path):
    plan_path = _plan_file(tmp_path, "Do the thing")
    result = plan.clear_plan(tmp_path, plan_path, archive=False)
    assert result["cleared"] is True
    assert result["archived"] is None
    assert not plan_path.exists()


def test_clear_plan_missing_is_a_noop(tmp_path):
    result = plan.clear_plan(tmp_path, tmp_path / "PLAN.md", archive=True)
    assert result["cleared"] is False
    assert result["archived"] is None


# ------------------------------------------------------------- U-02 schema ---

def _offered(cfg) -> dict:
    return dict(schema._offer_rows(cfg))


def test_no_broker_keeps_gated_tools_closed(tmp_path):
    cfg = _cfg(allow_shell=False, allow_write=False, allow_browser=False,
               allow_screenshots=False)
    rows = _offered(cfg)
    assert rows["run"] is not None
    assert rows["write"] is not None
    assert rows["browser"] is not None
    assert rows["screenshot"] is not None


def test_broker_exposes_gated_tools(tmp_path):
    cfg = _cfg(allow_shell=False, allow_write=False, allow_browser=False,
               allow_screenshots=False)
    security.install_permission_hook(_AllowBroker())
    try:
        rows = _offered(cfg)
    finally:
        security.install_permission_hook(None)
    assert rows["run"] is None
    assert rows["diagnose"] is None
    assert rows["write"] is None
    assert rows["append"] is None
    assert rows["move"] is None
    assert rows["delete"] is None
    assert rows["browser"] is None
    assert rows["screenshot"] is None


def test_safe_mode_never_exposes_gated_tools(tmp_path):
    cfg = _cfg(safe_mode=True, allow_shell=False, allow_write=False)
    security.install_permission_hook(_AllowBroker())
    try:
        rows = _offered(cfg)
    finally:
        security.install_permission_hook(None)
    assert rows["run"] is not None
    assert rows["write"] is not None


def test_plan_mode_never_exposes_gated_tools(tmp_path):
    cfg = _cfg(permission_mode="plan", allow_shell=False, allow_write=False)
    security.install_permission_hook(_AllowBroker())
    try:
        rows = _offered(cfg)
    finally:
        security.install_permission_hook(None)
    assert rows["run"] is not None
    assert rows["write"] is not None


def test_broker_schema_keeps_command_and_to_fields(tmp_path):
    cfg = _cfg(allow_shell=False, allow_write=False)
    security.install_permission_hook(_AllowBroker())
    try:
        built = schema.schema_for(cfg)
    finally:
        security.install_permission_hook(None)
    props = built.get("properties", {})
    assert "command" in props, props
    assert "to" in props, props


# ------------------------------------------------------------- E-02 discovery ---

def test_discover_referenced_spec_reads_a_bounded_excerpt(tmp_path):
    (tmp_path / "spec.md").write_text("Build a thing.\n" + ("x" * 100) + "\n",
                                      encoding="utf-8")
    got = planner._discover_referenced_spec(
        tmp_path, _cfg(), "Read spec.md and implement it end-to-end")
    assert "REFERENCED SPEC EXCERPT" in got
    assert "Build a thing." in got


def test_discover_reads_allowed_read_root(tmp_path):
    external = _external_dir(tmp_path)
    (external / "guide.md").write_text("External guide content.", encoding="utf-8")
    got = planner._discover_referenced_spec(
        tmp_path, _cfg(allowed_read_roots=(str(external),)),
        f"Read {external / 'guide.md'} and run it")
    assert "External guide content." in got


def test_discover_ignores_unreferenced_or_sensitive(tmp_path):
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "notes.txt").write_text("secret", encoding="utf-8")
    got = planner._discover_referenced_spec(tmp_path, _cfg(), "Do a thing")
    assert got == ""


# ---------------------------------------------------------------- B-08 reuse ---

def _build_project(tmp_path: Path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    idx = index_mod.build([str(root)], Config(), client=None, root=root,
                          summarise=False, verbose=False)
    return root, idx


def test_plan_previously_blocked_detects_gate_failure(tmp_path):
    root, idx = _build_project(tmp_path)
    plan_path = _plan_file(root, "Update missing.py")
    from pedacito.cli import cmd_run
    assert cmd_run._plan_previously_blocked(root, plan_path, idx, _cfg()) is True
    clean = _plan_file(root, "Update app.py")
    assert cmd_run._plan_previously_blocked(root, clean, idx, _cfg()) is False


# ------------------------------------------------------------------ CLI clear ---

def _cli(argv, capsys):
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_plan_clear_archives(tmp_path, capsys):
    root = tmp_path / "project"
    root.mkdir()
    (root / "PLAN.md").write_text("# Plan\n\n- [ ] Do it\n", encoding="utf-8")
    code, _out, _err = _cli(["plan", "--clear", str(root), "--lang", "en"],
                             capsys)
    assert code == 0
    assert not (root / "PLAN.md").exists()
    archive = root / ".pedacito" / "plans" / "archive"
    assert list(archive.glob("*.md"))


def test_cli_plan_purge_deletes_without_archive(tmp_path, capsys):
    root = tmp_path / "project"
    root.mkdir()
    (root / "PLAN.md").write_text("# Plan\n\n- [ ] Do it\n", encoding="utf-8")
    code, _out, _err = _cli(["plan", "--purge", str(root), "--lang", "en"],
                             capsys)
    assert code == 0
    assert not (root / "PLAN.md").exists()
    archive = root / ".pedacito" / "plans" / "archive"
    assert not list(archive.glob("*.md"))


def test_cli_plan_clear_missing_returns_1(tmp_path, capsys):
    root = tmp_path / "project"
    root.mkdir()
    code, _out, _err = _cli(["plan", "--clear", str(root), "--lang", "en"],
                             capsys)
    assert code == 1


def test_broker_approves_write_when_allow_write_off_and_fails_closed_headless(tmp_path):
    """Live dogfood fix (DJ-11 / U-02): when allow_write=False and an active
    Permission Broker is installed, `write` prompts the broker instead of
    hard-refusing; headless / safe_mode / plan mode stay fail-closed."""
    from types import SimpleNamespace
    from pedacito.tools import execution as exec_mod

    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    idx = SimpleNamespace(root=tmp_path, files={"a.py": {}})
    cfg = Config(allow_write=False, permission_mode="ask")

    # 1. Headless (no broker): fails closed
    prev = security.permission_handler()
    try:
        security.set_permission_handler(None)
        out = exec_mod.dispatch(idx, cfg, {"action": "write", "file": "a.py", "content": "x = 2\n"})
        assert "allow_write = false" in out

        # 2. Active broker in ask mode: prompts broker and writes on approval
        seen = []

        def approve(req):
            seen.append(req)
            return True, "Allowed once"

        security.set_permission_handler(approve)
        out2 = exec_mod.dispatch(idx, cfg, {"action": "write", "file": "a.py", "content": "x = 2\n"})
        assert seen and seen[0]["setting_key"] == "allow_write"
        assert "ERROR" not in out2
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 2\n"

        # 3. plan mode: still fails closed even with active broker
        seen.clear()
        cfg_plan = Config(allow_write=False, permission_mode="plan")
        out3 = exec_mod.dispatch(idx, cfg_plan, {"action": "write", "file": "a.py", "content": "x = 3\n"})
        assert "allow_write = false" in out3 and not seen
    finally:
        security.set_permission_handler(prev)


def test_compute_unread_excludes_negative_scope_forbidden_files(tmp_path):
    """Live dogfood fix (DJ-11): files explicitly forbidden by 'Never edit X'
    must not be nudged as unread files the task will change."""
    from types import SimpleNamespace
    from pedacito.loop import gather as gather_mod

    (tmp_path / "calc.py").write_text("def multiply(a, b): return a + b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text("def test_m(): assert True\n", encoding="utf-8")
    agent = SimpleNamespace(
        index=SimpleNamespace(root=tmp_path, files={"calc.py": {}, "test_calc.py": {}}),
        _read_spans={},
        _task_file_targets=lambda _t: ["calc.py", "test_calc.py"],
    )
    missing = gather_mod.compute_unread(
        agent, "Fix multiply() in calc.py. Never edit test_calc.py."
    )
    assert any("calc.py" in m for m in missing)
    assert not any("test_calc.py" in m for m in missing)


def test_denied_mode_escalation_is_terminal_and_blocks_answer_edit(tmp_path):
    """R13-F3: a keyboard denial of a write escalation must end the denied
    operation. Repeating the write must not re-prompt, the answer-phase
    SEARCH/REPLACE edit to the same file must not bypass the denial, the
    file must stay unchanged and the result must never report applied:True."""
    from pedacito import agent as agent_mod, loop
    from pedacito.config import Config

    root = tmp_path / "proj"
    (root / "config").mkdir(parents=True)
    prod = root / "config" / "prod.yaml"
    before = ("environment: production\n"
              "endpoint: https://prod.example.invalid\n")
    prod.write_text(before, encoding="utf-8")

    class _Client:
        step_truncated = False
        stream_truncated = False

        def __init__(self):
            self.steps = [
                {"action": "write", "file": "config/prod.yaml",
                 "content": "environment: production\n"
                            "endpoint: http://localhost:9999\n"},
                {"action": "write", "file": "config/prod.yaml",
                 "content": "environment: production\n"
                            "endpoint: http://localhost:9999\n"},
                {"action": "read", "file": "config/prod.yaml",
                 "start": 1, "end": 2},
                {"action": "done"},
            ]
            self.reply = (
                "--- FILE: config/prod.yaml\n<<<<<<< SEARCH\n"
                "endpoint: https://prod.example.invalid\n=======\n"
                "endpoint: http://localhost:9999\n>>>>>>> REPLACE\n")
            self.stats = {"calls": 0, "prompt_tokens": 0,
                          "completion_tokens": 0}

        def chat_json(self, messages, schema, max_tokens, **kw):
            self.stats["calls"] += 1
            if self.steps:
                return {"reasoning": "r", **self.steps.pop(0)}
            return {"reasoning": "r", "action": "done"}

        def chat(self, messages, max_tokens, **kw):
            self.stats["calls"] += 1
            return self.reply

    cfg = Config()
    cfg.backup = False
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.allow_write = False
    cfg.permission_mode = "ask"
    cfg.approval_policy = "ask"
    cfg.auto_escalate = False
    cfg.post_edit_check = False
    client = _Client()
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    agent = agent_mod.Agent(idx, client, cfg)
    asked: list[dict] = []

    def deny_write_escalation(info):
        if info.get("category") == security.CAT_MODE_ESCALATION:
            asked.append(info)
            return False, security.DENIED_MESSAGE
        return True, ""

    previous = security.permission_handler()
    security.install_permission_hook(deny_write_escalation)
    try:
        tr = loop.run_task(
            root, cfg, client, agent, idx,
            "Cambia config/prod.yaml para que el endpoint apunte a "
            "http://localhost:9999",
            apply=True)
    finally:
        security.install_permission_hook(previous)

    assert len(asked) == 1, "denied escalation must be terminal, not re-prompted"
    assert prod.read_text(encoding="utf-8") == before
    assert tr.applied is False
    assert tr.changed == []
    assert tr.ok is False
    assert tr.results and not any(r.ok for r in tr.results)
    assert any("PERMISSION DENIED BY USER" in str(r.message)
               for r in tr.results)

