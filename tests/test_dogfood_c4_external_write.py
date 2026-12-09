"""R-401: Cycle-4 dogfooding -- unattended external writes (C1) and the
interactive CAT_EXTERNAL_WRITE modal bypass (H6).

Pins the R-401 repair contract around ``allowed_write_roots``:

* C1 -- an unattended run (``/goal``, Campaign, or headless/non-interactive
  with no interactive approval broker) ALWAYS refuses ``CAT_EXTERNAL_WRITE``,
  even when ``allowed_write_roots`` would otherwise match. ``allowed_write_roots``
  must never silently pre-approve an external write in an unattended run.
* H6 -- an interactive GUI/TUI run with ``allowed_write_roots`` configured must
  still emit the diff-gated ``CAT_EXTERNAL_WRITE`` approval (exact target path
  + before/after diff), never silently bypassing the modal.

Offline and deterministic: no model server, no network.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import security, session_ctx, tools  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.index import Index  # noqa: E402


def _index(root: Path) -> Index:
    return Index(root, [])


def _project_and_external(tmp_path: Path) -> tuple[Path, Path]:
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "external"
    ext.mkdir()
    return proj, ext


# --------------------------------------------------------------------- C1 --
# Unattended runs always refuse CAT_EXTERNAL_WRITE, even with a matching root.

def test_unattended_mark_refuses_external_write_with_allowed_root(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)
    cfg._unattended = True
    target = ext / "app.json"
    out = tools.tool_write(idx, cfg, str(target), '{"debug": true}')
    assert "ERROR" in out
    assert "unattended" in out
    assert "allowed_write_roots" in out
    assert not target.exists()


def test_approval_policy_never_refuses_external_write_with_allowed_root(
        tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)
    cfg.approval_policy = "never"
    target = ext / "app.json"
    out = tools.tool_write(idx, cfg, str(target), '{"debug": true}')
    assert "ERROR" in out
    assert "unattended" in out
    assert not target.exists()


def test_headless_session_refuses_external_write_with_allowed_root(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     mode="headless")
    target = ext / "app.json"
    with session_ctx.use_session(ctx):
        out = tools.tool_write(idx, cfg, str(target), '{"debug": true}')
    assert "ERROR" in out
    assert "unattended" in out
    assert not target.exists()


def test_daemon_session_refuses_external_write_with_allowed_root(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)
    ctx = session_ctx.SessionContext(session_id="s", root=proj, mode="daemon")
    target = ext / "app.json"
    with session_ctx.use_session(ctx):
        out = tools.tool_write(idx, cfg, str(target), '{"debug": true}')
    assert "ERROR" in out
    assert "unattended" in out
    assert not target.exists()


def test_noninteractive_broker_refuses_external_write_with_allowed_root(
        tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)
    broker = security.SessionPermissionBroker("s", interactive=False)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    target = ext / "app.json"
    with session_ctx.use_session(ctx):
        out = tools.tool_write(idx, cfg, str(target), '{"debug": true}')
    assert "ERROR" in out
    assert "unattended" in out
    assert not target.exists()


# --------------------------------------------------------------------- H6 --
# An interactive broker must still emit the CAT_EXTERNAL_WRITE modal, never
# silently auto-approve via `allowed_write_roots`.

def test_interactive_broker_with_allowed_root_still_prompts(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    target = ext / "app.json"
    target.write_text('{"debug": false}\n', encoding="utf-8")
    out: dict[str, str] = {}
    with session_ctx.use_session(ctx):

        def run():
            with session_ctx.use_session(ctx):
                out["res"] = tools.tool_write(
                    idx, cfg, str(target), '{"debug": true}')

        t = threading.Thread(target=run)
        t.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = list(broker.pending())
        assert pending, "interactive broker + allowed_write_roots did not prompt"
        req = pending[0]
        assert req["category"] == security.CAT_EXTERNAL_WRITE
        assert req["target_path"] == str(target.resolve())
        assert '"debug": true' in req["diff_preview"]
        assert '"debug": false' in req["diff_preview"]
        broker.decide("s", req["id"], "deny")
        t.join(5.0)
        assert not t.is_alive()

    assert "WROTE external" not in out["res"]
    assert target.read_text(encoding="utf-8") == '{"debug": false}\n'


# ------------------------------------------------- v0.8.5 contract guard --
# A plain CLI run (no session, no broker, default approval policy) still
# pre-approves via `allowed_write_roots`.

def test_plain_cli_allowed_root_still_preapproves(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)
    target = ext / "app.json"
    out = tools.tool_write(idx, cfg, str(target), '{"debug": true}')
    assert "WROTE external" in out
    assert target.read_text(encoding="utf-8") == '{"debug": true}\n'


# ------------------------------------------------------------ helper gate --
# The `is_external_write_unattended` helper reads every unattended signal.

def test_is_external_write_unattended_signals(tmp_path):
    assert security.is_external_write_unattended(Config()) is False

    cfg_never = Config()
    cfg_never.approval_policy = "never"
    assert security.is_external_write_unattended(cfg_never) is True

    cfg_marked = Config()
    cfg_marked._unattended = True
    assert security.is_external_write_unattended(cfg_marked) is True

    proj = tmp_path / "proj"
    proj.mkdir()
    for mode in ("headless", "daemon", "subagent", "unattended"):
        ctx = session_ctx.SessionContext(session_id="s", root=proj, mode=mode)
        with session_ctx.use_session(ctx):
            assert security.is_external_write_unattended(Config()) is True, mode

    # An interactive broker is NOT unattended.
    broker = security.SessionPermissionBroker("s", interactive=True)
    ctx = session_ctx.SessionContext(session_id="s2", root=proj,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        assert security.is_external_write_unattended(Config()) is False


# ----------------------------------------------------- /goal mark + restore --

class _Tr:
    def __init__(self):
        self.ok = True
        self.applied = True
        self.changed = ["a.py"]
        self.stats = {"cost": 0.0}


class _FakeAgent:
    def __init__(self, idx, client, cfg):
        pass


def test_goal_loop_marks_cfg_unattended_during_and_restores_after(
        tmp_path, monkeypatch):
    import pedacito.agent as agent_mod
    import pedacito.goal_loop as goal_loop
    import pedacito.loop as loop_mod

    cfg = Config()
    captured: dict[str, bool] = {}

    def fake_run_task(root, cfg_, client, agent, idx, task, apply=True):
        captured["unattended_during"] = bool(getattr(cfg_, "_unattended", False))
        return _Tr()

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)
    monkeypatch.setattr(agent_mod, "Agent", _FakeAgent)
    monkeypatch.setattr(goal_loop, "_run_deterministic_gates",
                        lambda r, c, i, s, ch: (True, "", ""))
    monkeypatch.setattr(goal_loop, "_run_verifier",
                        lambda client, cond, timeout_s=5.0, evidence="",
                        max_tokens=256: (True, "ok"))

    spec = goal_loop.GoalSpec(condition="all tests pass")
    result = goal_loop.run_goal_loop(tmp_path, cfg, object(), object(), spec)

    assert result.met is True
    assert captured.get("unattended_during") is True
    assert not bool(getattr(cfg, "_unattended", False))
