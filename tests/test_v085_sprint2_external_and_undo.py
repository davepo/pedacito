"""WP-8521 Sprint 2: external read/write deadlocks and TUI ``/undo`` parity.

Three regressions fixed together because each one is a live dogfood stall or a
silent safety gap in the external-file boundaries:

* BUG-014 -- the GUI `CAT_EXTERNAL_READ` modal carried an empty ``target_path``
  and the worker stalled indefinitely after `allow_once`. Two causes:
  ``_authorize_external_read`` never passed ``target_path``, and
  ``gather.scoped_rules`` fed the external ABSOLUTE path into
  ``memory.rules_for``, whose ancestor walk climbs to the filesystem root and
  spins forever (``Path("/").parent is "/"``).
* BUG-015 -- the default two-phase GUI could not edit an external absolute path:
  ``apply_edits`` refused (or coerced) ``--- FILE: /tmp/...`` instead of routing
  it through the `CAT_EXTERNAL_WRITE` pipeline.
* BUG-019 -- ``undo_last_run`` refused on a moved git HEAD / workspace clobber
  WITHOUT reverting a pending external backup, and the TUI silently fell through
  to a legacy restore that skipped it too.

Offline and deterministic: no model server, no network.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import checkpoints  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito import edits as edits_mod  # noqa: E402
from pedacito import external_backups  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito import memory  # noqa: E402
from pedacito import security, session_ctx  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core  # noqa: E402

from test_tui import FakeClient  # noqa: E402


# ------------------------------------------------------------------ helpers --

def _project_and_external(tmp_path: Path) -> tuple[Path, Path]:
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "external"
    ext.mkdir()
    return proj, ext


def _symlink(src: Path, dst: Path) -> None:
    try:
        dst.symlink_to(src)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("unprivileged symlink creation unavailable on Windows")
        raise


def _iso_state(tmp_path: Path) -> Path:
    """Point USER_STATE_DIR at a throwaway folder so external backups and
    Always-Allow stores never leak between tests."""
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    return state


class _Scripted:
    """`chat_json` pops scripted gather steps; `chat` pops scripted replies."""

    step_truncated = False
    stream_truncated = False

    def __init__(self, steps=()):
        self.steps = list(steps)
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        step = self.steps.pop(0) if self.steps else {"action": "done"}
        return {"reasoning": "r", **step}

    def chat(self, messages, max_tokens=0, stream=False, **kw):
        return ""


def _wait_pending_gui(st, timeout: float = 5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with st.lock:
            pp = dict(st.pending_permission or {})
        if pp:
            return pp
        time.sleep(0.02)
    raise AssertionError("no pending permission request appeared")


def _external_restored(result: dict) -> list[Path]:
    return [Path(p) for p in result.get("external_restored") or ()]


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(root), check=True,
                   capture_output=True, text=True, encoding="utf-8",
                   stdin=subprocess.DEVNULL)


def _git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "a@b.c")
    _git(root, "config", "user.name", "test")
    return root


pytest_git = pytest.mark.skipif(not shutil.which("git"), reason="git required")


# ==================================================================== BUG-014

def test_bug014_gui_external_read_allow_once_completes(tmp_path):
    """The GUI `CAT_EXTERNAL_READ` modal populates `target_path`, and after
    `allow_once` the worker thread completes promptly (no deadlock) with the
    external file's content returned to the model."""
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"name": "app"}\n', encoding="utf-8")

    cfg = Config()
    cfg.sources = {}
    cfg.log_events = False
    cfg.log_sessions = False
    idx = index_mod.build([str(proj)], cfg, root=proj, summarise=False,
                          verbose=False)

    client = _Scripted([
        {"action": "read", "file": str(target)},
        {"action": "done"},
    ])
    agent = Agent(idx, client, cfg)

    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    try:
        result: dict = {}

        def worker():
            with session_ctx.use_session(session_ctx.SessionContext(
                    session_id="gui-default", root=proj, cfg=cfg)):
                try:
                    result["out"] = agent.gather("read the app.json",
                                                 verbose=False)
                except Exception as exc:  # pragma: no cover - diagnostics
                    result["err"] = repr(exc)

        t = threading.Thread(target=worker)
        t.start()

        pp = _wait_pending_gui(st)
        # BUG-014a: the modal must name the exact resolved target.
        assert pp["category"] == security.CAT_EXTERNAL_READ
        assert pp["target_path"] == str(target.resolve())

        ok, _detail = st.decide_permission(pp["id"], "allow_once")
        assert ok

        t0 = time.monotonic()
        t.join(5.0)
        assert not t.is_alive(), "worker stalled after allow_once"
        assert time.monotonic() - t0 < 2.0, "gather did not complete promptly"
        assert "err" not in result, result.get("err")
        assert '"name": "app"' in result["out"]
    finally:
        core.uninstall_permission_broker()
        core.STATE.bus.close()


# ==================================================================== BUG-015

def test_bug015_external_edit_headless_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"name": "app"}\n', encoding="utf-8")

    results = edits_mod.apply_edits(
        proj, [edits_mod.Edit(str(target), '"name": "app"', '"name": "v2"')],
        cfg=Config())

    assert results and not results[0].ok
    assert security.EXTERNAL_WRITE_DENIED_MESSAGE in results[0].message
    assert target.read_text(encoding="utf-8") == '{"name": "app"}\n'


def test_bug015_external_edit_broker_approves_and_reverts(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"name": "app"}\n', encoding="utf-8")

    cfg = Config()
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    out: dict = {}
    with session_ctx.use_session(ctx):

        def run():
            with session_ctx.use_session(ctx):
                out["results"] = edits_mod.apply_edits(
                    proj,
                    [edits_mod.Edit(str(target), '"name": "app"',
                                    '"name": "v2"')],
                    cfg=cfg)

        t = threading.Thread(target=run)
        t.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = list(broker.pending())
        assert pending, "external edit did not prompt CAT_EXTERNAL_WRITE"
        req = pending[0]
        assert req["category"] == security.CAT_EXTERNAL_WRITE
        assert req["target_path"] == str(target.resolve())
        assert '"name": "v2"' in req["diff_preview"]
        assert '"name": "app"' in req["diff_preview"]

        ok, _ = broker.decide("s", req["id"], "allow_once")
        assert ok
        t.join(5.0)
        assert not t.is_alive()

    results = out["results"]
    assert results and results[0].ok
    assert target.read_text(encoding="utf-8") == '{"name": "v2"}\n'

    # A preimage backup was recorded before the write.
    backups = external_backups.list_external_backups(proj)
    assert backups and backups[-1]["existed"] is True
    assert backups[-1]["sha256_before"]

    # `undo_last_run` reverts it (no checkpoints: the external-only branch).
    result = checkpoints.undo_last_run(proj)
    assert result["ok"] is True
    assert _external_restored(result) == [target.resolve()]
    assert target.read_text(encoding="utf-8") == '{"name": "app"}\n'


def test_bug015_external_edit_refuses_secret_content(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"name": "app"}\n', encoding="utf-8")

    results = edits_mod.apply_edits(
        proj,
        [edits_mod.Edit(str(target), '"name": "app"',
                        'api_key = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"')],
        cfg=Config())

    assert results and not results[0].ok
    assert "secret" in results[0].message.lower()
    assert target.read_text(encoding="utf-8") == '{"name": "app"}\n'


def test_bug015_external_edit_refuses_binary_asset(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "logo.png"

    results = edits_mod.apply_edits(
        proj, [edits_mod.Edit(str(target), "", "placeholder")], cfg=Config())

    assert results and not results[0].ok
    assert "binary" in results[0].message.lower()
    assert not target.exists()


def test_bug015_external_edit_refuses_host_denylist(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, _ext = _project_and_external(tmp_path)
    # A denylisted directory that does not exist yet (empty-SEARCH creation):
    # the resolve + host-denylist refusal must fire before any write.
    target = Path.home() / ".ssh" / "pedacito_probe.conf"

    results = edits_mod.apply_edits(
        proj, [edits_mod.Edit(str(target), "", "pwned")], cfg=Config())

    assert results and not results[0].ok
    assert "protected system path" in results[0].message
    assert not target.exists()


def test_rules_for_absolute_path_returns_immediately(tmp_path):
    # A direct caller passing an absolute path used to make the ancestor walk
    # climb forever (`Path("/").parent == Path("/")`). It must simply return.
    root = tmp_path / "proj"
    root.mkdir()
    assert memory.rules_for(root, "/tmp/some/abs/file.json") == []
    # `..` escapes the same way: no walk beyond the root either.
    assert memory.rules_for(root, "../../etc/passwd") == []


def test_bug015_external_edit_denied_leaks_no_diff_or_preimage(tmp_path,
                                                              monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, _ext = _project_and_external(tmp_path)
    # Redirect the home directory so the denylisted `~/.ssh` is a throwaway
    # tree: the target EXISTS with a recognizable preimage.
    fake_home = tmp_path / "home"
    (fake_home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    target = fake_home / ".ssh" / "id_rsa"
    preimage = "SECRET-PREIMAGE-DO-NOT-LEAK\n"
    target.write_text(preimage, encoding="utf-8")

    results = edits_mod.apply_edits(
        proj,
        [edits_mod.Edit(str(target), "SECRET-PREIMAGE-DO-NOT-LEAK", "pwned")],
        cfg=Config())

    assert results and not results[0].ok
    assert "protected system path" in results[0].message
    assert results[0].diff == ""
    assert "SECRET-PREIMAGE" not in results[0].message
    assert "SECRET-PREIMAGE" not in results[0].before
    assert "SECRET-PREIMAGE" not in results[0].after
    assert target.read_text(encoding="utf-8") == preimage


def test_bug015_external_edit_refuses_symlink_escape(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, ext = _project_and_external(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    _symlink(outside / "secret.txt", ext / "link.txt")

    results = edits_mod.apply_edits(
        proj, [edits_mod.Edit(str(ext / "link.txt"), "secret", "pwned")],
        cfg=Config())

    assert results and not results[0].ok
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret\n"


def test_bug015_external_edit_dry_run_never_prompts_or_writes(tmp_path,
                                                              monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"name": "app"}\n', encoding="utf-8")

    cfg = Config()
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        results = edits_mod.apply_edits(
            proj,
            [edits_mod.Edit(str(target), '"name": "app"', '"name": "v2"')],
            cfg=cfg, dry_run=True)

    # No broker prompt was parked, nothing was written.
    assert broker.pending() == []
    assert results and results[0].ok
    assert "dry run" in results[0].message
    assert target.read_text(encoding="utf-8") == '{"name": "app"}\n'


# ==================================================================== BUG-019

@pytest_git
def test_bug019_undo_reverts_external_after_git_head_moved(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj = _git_repo(tmp_path / "proj")
    ext = tmp_path / "external"
    ext.mkdir()
    (proj / "a.py").write_text("a1\n", encoding="utf-8")
    _git(proj, "add", "a.py")
    _git(proj, "commit", "-qm", "init")

    checkpoints.create_checkpoint(proj, "before")
    (proj / "a.py").write_text("a2\n", encoding="utf-8")
    checkpoints.create_checkpoint(proj, "the run")

    # A commit after the run moves HEAD: workspace undo would be refused.
    _git(proj, "add", "a.py")
    _git(proj, "commit", "-qm", "later commit")

    # An external edit happened too; its preimage must still be reverted.
    target = ext / "host.conf"
    target.write_text("original\n", encoding="utf-8")
    backup = external_backups.record_external_backup(proj, target)
    target.write_text("broken\n", encoding="utf-8")
    external_backups.finalize_external_backup(proj, backup["backup_id"])

    result = checkpoints.undo_last_run(proj)
    assert result["ok"] is True
    assert _external_restored(result) == [target.resolve()]
    assert target.read_text(encoding="utf-8") == "original\n"
    # The workspace undo was skipped (HEAD moved) but noted, not silenced.
    assert result.get("external_note") and "HEAD" in result["external_note"]
    assert result["files"] == 0
    assert (proj / "a.py").read_text(encoding="utf-8") == "a2\n"


def test_bug019_undo_reverts_external_on_workspace_clobber(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    (proj / "a.py").write_text("a1\n", encoding="utf-8")
    checkpoints.ensure_baseline(proj, "baseline")
    (proj / "a.py").write_text("a2\n", encoding="utf-8")
    checkpoints.create_checkpoint(proj, "the run")
    # A manual edit after the run (not in the run's own delta): clobber.
    (proj / "manual.py").write_text("manual\n", encoding="utf-8")

    target = ext / "host.conf"
    target.write_text("original\n", encoding="utf-8")
    backup = external_backups.record_external_backup(proj, target)
    target.write_text("broken\n", encoding="utf-8")
    external_backups.finalize_external_backup(proj, backup["backup_id"])

    result = checkpoints.undo_last_run(proj)
    assert result["ok"] is True
    assert _external_restored(result) == [target.resolve()]
    assert target.read_text(encoding="utf-8") == "original\n"
    assert result.get("external_note") and "working tree" in result["external_note"]
    assert result["files"] == 0
    # The manual (clobbered) file was NOT touched.
    assert (proj / "manual.py").read_text(encoding="utf-8") == "manual\n"


def test_bug019_tui_undo_reverts_external_on_clobber(tmp_path, monkeypatch):
    """TUI `/undo` reverts the pending external backup after a clobber refusal,
    and does not silently fall through to a legacy workspace restore."""
    from pedacito.tui import TuiSession

    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    (proj / "a.py").write_text("a1\n", encoding="utf-8")
    checkpoints.ensure_baseline(proj, "baseline")
    (proj / "a.py").write_text("a2\n", encoding="utf-8")
    checkpoints.create_checkpoint(proj, "the run")
    (proj / "manual.py").write_text("manual\n", encoding="utf-8")

    target = ext / "host.conf"
    target.write_text("original\n", encoding="utf-8")
    backup = external_backups.record_external_backup(proj, target)
    target.write_text("broken\n", encoding="utf-8")
    external_backups.finalize_external_backup(proj, backup["backup_id"])

    cfg = Config()
    out = io.StringIO()
    session = TuiSession(proj, cfg, client=FakeClient(), headless=True,
                         stdin=io.StringIO(""), stdout=out)
    try:
        session._undo()
    finally:
        session.close()

    text = "\n".join(t for _k, t in session.transcript)
    assert "reverted external" in text
    assert "working tree changed" in text
    assert target.read_text(encoding="utf-8") == "original\n"
    assert (proj / "manual.py").read_text(encoding="utf-8") == "manual\n"


def test_bug019_tui_undo_shows_clobber_hint_without_external(tmp_path, monkeypatch):
    """With a clobber and NO external backup, the TUI shows the reason + hint
    and does NOT fall through to a legacy `workspace.restore`."""
    from pedacito.tui import TuiSession

    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, _ext = _project_and_external(tmp_path)
    (proj / "a.py").write_text("a1\n", encoding="utf-8")
    checkpoints.ensure_baseline(proj, "baseline")
    (proj / "a.py").write_text("a2\n", encoding="utf-8")
    checkpoints.create_checkpoint(proj, "the run")
    (proj / "manual.py").write_text("manual\n", encoding="utf-8")

    cfg = Config()
    out = io.StringIO()
    session = TuiSession(proj, cfg, client=FakeClient(), headless=True,
                         stdin=io.StringIO(""), stdout=out)
    try:
        session._undo()
    finally:
        session.close()

    text = "\n".join(t for _k, t in session.transcript)
    assert "working tree changed" in text
    assert "--force" in text
    assert (proj / "manual.py").read_text(encoding="utf-8") == "manual\n"


def test_bug019_legacy_backup_dir_still_reverts_external(tmp_path, monkeypatch):
    """A checkpoint-less legacy project: `undo_last_run` reverts the pending
    external backup even when there is no checkpoint tree at all."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    (proj / "app.py").write_text("content\n", encoding="utf-8")

    target = ext / "host.conf"
    target.write_text("original\n", encoding="utf-8")
    backup = external_backups.record_external_backup(proj, target)
    target.write_text("broken\n", encoding="utf-8")
    external_backups.finalize_external_backup(proj, backup["backup_id"])

    result = checkpoints.undo_last_run(proj)
    assert result["ok"] is True
    assert _external_restored(result) == [target.resolve()]
    assert target.read_text(encoding="utf-8") == "original\n"
