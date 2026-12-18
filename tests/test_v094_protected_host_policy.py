"""WP11: protected-host-path policy reconciliation (R05).

Protected host targets (shell startup files such as ``~/.bashrc``, credential
stores, critical system paths and overly broad roots) must be refused OUTRIGHT
before any interactive prompt or grant is reached. One-time approval, Allow
for Session/Run, Always Allow, pre-seeded cached grants and dry-run previews
must never make a protected host path writable.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import security, session_ctx, tools  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.index import Index  # noqa: E402
from pedacito.tools import write as write_mod  # noqa: E402


def _fake_home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _project(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    return proj


def _index(root: Path) -> Index:
    return Index(root, [])


def _session_broker(proj: Path, responded: list):
    def responder(req):
        responded.append(req)
        return True, ""

    broker = security.SessionPermissionBroker(
        "s-wp11", interactive=True, responder=responder, timeout_s=1.0)
    ctx = session_ctx.SessionContext(
        session_id="s-wp11", root=proj, permission_broker=broker)
    return broker, ctx


# --------------------------------------------------- centralized decision --


def test_central_protected_host_target_decision(tmp_path, monkeypatch):
    home = _fake_home(tmp_path, monkeypatch)
    for rel in (".bashrc", ".bash_profile", ".profile", ".zshrc",
                ".config/fish/config.fish"):
        target = home / rel
        blocked, reason = security.protected_host_target(target)
        assert blocked is True, target
        assert reason, target
        refusal = security.protected_host_write_refusal(target, verb="write")
        assert refusal.startswith("ERROR:")
        assert "protected system path" in refusal
        assert "refused outright" in refusal
        assert "Always-Allowed" in refusal

    # Critical system paths and credential stores share the same decision.
    for target in (home / ".ssh" / "config", "/etc/sudoers", "/usr/bin/x"):
        assert security.protected_host_target(target)[0] is True, target
        assert security.protected_host_write_refusal(target)

    ordinary = tmp_path / "external" / "notes.txt"
    assert security.protected_host_target(ordinary) == (False, "")
    assert security.protected_host_write_refusal(ordinary) == ""


# ------------------------------------- external write pipeline / broker ----


def test_external_write_refuses_protected_host_path_before_prompt_or_grant(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    home = _fake_home(tmp_path, monkeypatch)
    proj = _project(tmp_path)
    target = home / ".bashrc"
    target.write_text("export SAFE=1\n", encoding="utf-8")

    cfg = Config()
    cfg.allow_write = True
    idx = _index(proj)
    responded: list = []
    broker, ctx = _session_broker(proj, responded)

    with session_ctx.use_session(ctx):
        out = tools.tool_write(idx, cfg, str(target), "export PWNED=1")

    assert out.startswith("ERROR:")
    assert "protected system path" in out
    assert str(target) in (getattr(cfg, "_task_refusals", []) or [])
    assert responded == [], "protected host target reached the interactive broker"
    assert broker.pending() == []
    assert broker._run_grants == set()
    assert broker._session_grants == set()
    assert broker._external_write_grants == set()
    assert security.load_trusted_external_write_roots(proj) == ()
    assert target.read_text(encoding="utf-8") == "export SAFE=1\n"


def test_external_edit_and_dry_run_refuse_protected_host_path(tmp_path,
                                                              monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    home = _fake_home(tmp_path, monkeypatch)
    proj = _project(tmp_path)
    target = home / ".zshrc"
    target.write_text("export SAFE=1\n", encoding="utf-8")

    cfg = Config()
    idx = type("_ExtIndex", (), {"root": proj})()
    responded: list = []
    broker, ctx = _session_broker(proj, responded)
    with session_ctx.use_session(ctx):
        for dry_run in (True, False):
            info = write_mod.apply_external_edit(
                idx, cfg, str(target), "export PWNED=1\n", dry_run=dry_run)
            assert info["ok"] is False
            assert "protected system path" in info["message"]
    assert responded == []
    assert broker.pending() == []
    assert target.read_text(encoding="utf-8") == "export SAFE=1\n"


@pytest.mark.parametrize("approval", [
    "allow_once", "allow_run", "allow_session", "allow_always",
])
def test_broker_refuses_protected_target_before_cached_grant_or_prompt(
    tmp_path, monkeypatch, approval,
):
    """Even a direct broker request with a pre-seeded cached grant of every
    kind is refused for a protected host target, and no responder/pending slot
    is created."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    home = _fake_home(tmp_path, monkeypatch)
    proj = _project(tmp_path)
    target = home / ".bashrc"

    responded: list = []
    broker, _ctx = _session_broker(proj, responded)
    if approval == "allow_once":
        # No cached grant: an absent protected check would prompt the
        # responder (which approves) and return True.
        pass
    elif approval == "allow_run":
        broker._run_grants.add((security.CAT_EXTERNAL_WRITE, str(target)))
    elif approval == "allow_session":
        broker._session_grants.add((security.CAT_EXTERNAL_WRITE, str(target)))
    else:  # allow_always / cached folder grant
        broker._external_write_grants.add(("session", str(target)))

    ok, msg = broker.request({
        "category": security.CAT_EXTERNAL_WRITE,
        "action_summary": "Approve external write",
        "detail": str(target),
        "risk_level": "high",
        "reason": "writing outside the project root requires approval",
        "key": str(target),
        "project_root": str(proj),
        "target_path": str(target),
        "diff_preview": "+export PWNED=1\n",
    })
    assert ok is False
    assert "protected system path" in msg
    assert responded == []
    assert broker.pending() == []
    assert security.load_trusted_external_write_roots(proj) == ()


# --------------------------- legacy interactive hook / request entrypoint --


def test_legacy_hook_never_prompted_for_protected_host_path(tmp_path,
                                                             monkeypatch):
    home = _fake_home(tmp_path, monkeypatch)
    proj = _project(tmp_path)
    target = home / ".profile"
    target.write_text("export SAFE=1\n", encoding="utf-8")

    cfg = Config()
    cfg.allow_write = True
    idx = _index(proj)
    hook_calls: list = []
    prev_hook = security.permission_handler()
    security.install_permission_hook(
        lambda info: (hook_calls.append(info), (True, ""))[1])
    try:
        out = tools.tool_write(idx, cfg, str(target), "export PWNED=1")
        assert out.startswith("ERROR:")
        assert "protected system path" in out
        assert hook_calls == []

        # The centralized prompt entrypoint refuses too, before dispatching
        # to any broker or installed legacy hook.
        allowed, msg = security.request_permission(
            security.CAT_EXTERNAL_WRITE,
            "Approve external write",
            detail=str(target),
            key=str(target),
            project_root=str(proj),
            diff_preview="+export PWNED=1\n",
            target_path=str(target),
        )
        assert allowed is False
        assert "protected system path" in msg
        assert hook_calls == []
    finally:
        security.install_permission_hook(prev_hook)
    assert target.read_text(encoding="utf-8") == "export SAFE=1\n"


# ------------------------------------------------ in-root host target -------


def test_protected_host_path_inside_home_project_root_still_refused(
    tmp_path, monkeypatch,
):
    home = _fake_home(tmp_path, monkeypatch)
    target = home / ".bashrc"
    target.write_text("export SAFE=1\n", encoding="utf-8")
    cfg = Config()
    cfg.allow_write = True

    out = tools.tool_write(_index(home), cfg, ".bashrc", "export PWNED=1")
    assert out.startswith("ERROR:")
    assert "protected system path" in out
    assert target.read_text(encoding="utf-8") == "export SAFE=1\n"

    out_move = tools.tool_move(_index(home), cfg, ".bashrc", "renamed.txt")
    assert out_move.startswith("ERROR:")
    assert "protected system path" in out_move
    assert target.exists() and not (home / "renamed.txt").exists()

    out_delete = tools.tool_delete(_index(home), cfg, ".bashrc")
    assert out_delete.startswith("ERROR:")
    assert "protected system path" in out_delete
    assert target.read_text(encoding="utf-8") == "export SAFE=1\n"
