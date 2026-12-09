"""R-103 (F-05, P0): GUI `/api/run` honours ``execution_mode`` and external
writes route through the ``CAT_EXTERNAL_WRITE`` diff-gated pipeline.

Dogfood failure: a GUI `/api/run` asking the model to update
``/tmp/pedacito-ext-test/app.json`` parked the external *read* on
``pending_permission``, but the write leg never produced a
``CAT_EXTERNAL_WRITE`` prompt -- the model reported "No write_file tool
exists" / "File is external and access was denied" and the file stayed
unchanged.

Two root causes are pinned here:

1. ``/api/run`` silently dropped the request's ``execution_mode`` (the run
   defaulted to the config's engine instead of the interleaved engine the
   payload asked for), so the native-tool-calling ``write`` path never ran.
2. Writing an external absolute path (like ``/tmp/...``) in a GUI task run
   must route through ``CAT_EXTERNAL_WRITE`` (exact path + before/after diff),
   record a preimage in ``external_backups/``, and be reverted by GUI Undo --
   while the hard-blocked host denylist (``~/.ssh``, ``~/.bashrc``) stays
   strictly refused.

Offline and deterministic: no model server, no network.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import checkpoints  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito import edits as edits_mod  # noqa: E402
from pedacito import external_backups  # noqa: E402
from pedacito import security, session_ctx  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs, server  # noqa: E402


def _iso_state(tmp_path: Path) -> Path:
    """Point USER_STATE_DIR at a throwaway folder so external backups and
    Always-Allow stores never leak between tests."""
    state = tmp_path / "user_state"
    state.mkdir(parents=True, exist_ok=True)
    return state


def _project_and_external(tmp_path: Path) -> tuple[Path, Path]:
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "external"
    ext.mkdir()
    return proj, ext


def _wait_pending(state: core.State, timeout: float = 5.0) -> dict:
    """Poll the GUI broker's modal payload until a request appears."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with state.lock:
            pp = dict(state.pending_permission or {})
        if pp:
            return pp
        time.sleep(0.02)
    raise AssertionError("no pending permission request appeared")


# ===================================================================== R-103-1
# `/api/run` honours `execution_mode`.

def test_api_run_honours_execution_mode_interleaved(monkeypatch):
    """`execution_mode: "interleaved"` in the `/api/run` payload reaches the
    spawned job's opts (where `run_task` applies it to the per-run config)."""
    captured: dict = {}

    def fake_run_task(job, opts):
        captured["opts"] = opts

    def fake_spawn(kind, title, fn, *, echo=None, **kwargs):
        fn(None)  # run the route's closure synchronously; no real job
        return SimpleNamespace(id=1)

    monkeypatch.setattr(jobs, "run_task", fake_run_task)
    monkeypatch.setattr(jobs, "spawn", fake_spawn)

    status, body = server.POST_ROUTES["/api/run"](
        {}, {"mode": "task", "text": "update debug to true",
             "execution_mode": "interleaved"})
    assert status == 202 and body["ok"], body
    assert captured["opts"]["execution_mode"] == "interleaved"


def test_api_run_ignores_invalid_execution_mode_safely(monkeypatch):
    """An invalid `execution_mode` must not crash the route: it is passed
    through to the job (202) and ignored by the per-run applier."""
    captured: dict = {}

    def fake_run_task(job, opts):
        captured["opts"] = opts

    def fake_spawn(kind, title, fn, *, echo=None, **kwargs):
        fn(None)
        return SimpleNamespace(id=1)

    monkeypatch.setattr(jobs, "run_task", fake_run_task)
    monkeypatch.setattr(jobs, "spawn", fake_spawn)

    status, body = server.POST_ROUTES["/api/run"](
        {}, {"mode": "task", "text": "update debug to true",
             "execution_mode": "bogus"})
    assert status == 202 and body["ok"], body
    assert captured["opts"]["execution_mode"] == "bogus"


def test_apply_execution_mode_applies_valid_and_ignores_invalid():
    """The per-run applier sets valid modes and leaves the config untouched
    for absent/empty/invalid values (no sibling tab mutation: the config is
    a per-run clone, but the applier itself is also side-effect-free on the
    engine choice it is handed)."""
    cfg = Config()
    cfg.execution_mode = "two_phase"
    jobs._apply_execution_mode(cfg, {"execution_mode": "interleaved"})
    assert cfg.execution_mode == "interleaved"
    assert config_mod.resolve_execution_mode(cfg) == "interleaved"
    assert cfg.sources.get("execution_mode") == "gui /api/run"

    # "auto" is a valid explicit choice too.
    cfg2 = Config()
    cfg2.execution_mode = "two_phase"
    jobs._apply_execution_mode(cfg2, {"execution_mode": "auto"})
    assert cfg2.execution_mode == "auto"

    # Invalid / empty / absent values are ignored: the config default stands.
    for value in ("bogus", "", " INTERLEAVED-typo ", 123, None):
        cfg3 = Config()
        cfg3.execution_mode = "two_phase"
        cfg3.sources = {}
        jobs._apply_execution_mode(cfg3, {"execution_mode": value})
        assert cfg3.execution_mode == "two_phase", value
    jobs._apply_execution_mode(cfg3, {})  # no key at all
    assert cfg3.execution_mode == "two_phase"


# ===================================================================== R-103-2
# GUI external write flow: CAT_EXTERNAL_WRITE + diff + backup + undo.

def test_gui_external_write_raises_cat_external_write_and_undo(tmp_path,
                                                               monkeypatch):
    """Writing an external absolute path from a GUI run raises
    ``CAT_EXTERNAL_WRITE`` with the exact target and a before/after diff, the
    edit applies after ``allow_once``, a preimage lands in ``external_backups/``
    and GUI Undo reverts the file cleanly."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"debug": false}\n', encoding="utf-8")

    cfg = Config()
    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    try:
        result: dict = {}

        def worker():
            with session_ctx.use_session(session_ctx.SessionContext(
                    session_id="gui-default", root=proj, cfg=cfg)):
                try:
                    result["results"] = edits_mod.apply_edits(
                        proj,
                        [edits_mod.Edit(str(target), '"debug": false',
                                         '"debug": true')],
                        cfg=cfg)
                except Exception as exc:  # pragma: no cover - diagnostics
                    result["err"] = repr(exc)

        t = threading.Thread(target=worker)
        t.start()

        pp = _wait_pending(st)
        assert pp["category"] == security.CAT_EXTERNAL_WRITE
        assert pp["target_path"] == str(target.resolve())
        assert '"debug": false' in pp["diff_preview"]
        assert '"debug": true' in pp["diff_preview"]

        ok, _detail = st.decide_permission(pp["id"], "allow_once")
        assert ok
        t.join(5.0)
        assert not t.is_alive(), "worker stalled after allow_once"
        assert "err" not in result, result.get("err")
        results = result["results"]
        assert results and results[0].ok, results
        assert target.read_text(encoding="utf-8") == '{"debug": true}\n'

        # A preimage backup was recorded before the write.
        backups = external_backups.list_external_backups(proj)
        assert backups and backups[-1]["existed"] is True
        assert backups[-1]["sha256_before"]

        # GUI Undo reverts the external file via the external_backups ledger.
        undo = checkpoints.undo_last_run(proj)
        assert undo["ok"] is True
        assert [Path(p).resolve() for p in undo["external_restored"]] == \
            [target.resolve()]
        assert target.read_text(encoding="utf-8") == '{"debug": false}\n'
    finally:
        core.uninstall_permission_broker()
        core.STATE.bus.close()


def test_gui_undo_reverts_external_without_workspace_snapshot(tmp_path,
                                                              monkeypatch):
    """`jobs.restore_snapshot` (the GUI Undo button) reverts a pending external
    write even when the workspace has no snapshot at all -- an external-only
    edit must still be undoable in one click."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"debug": false}\n', encoding="utf-8")

    backup = external_backups.record_external_backup(proj, target)
    target.write_text('{"debug": true}\n', encoding="utf-8")
    external_backups.finalize_external_backup(proj, backup["backup_id"])

    core.STATE.__init__()
    st = core.STATE._resolve()
    st.root = proj
    st.cfg = Config()
    st.idx = None
    try:
        ok, detail = jobs.restore_snapshot()
        assert ok is True, detail
        assert "Reverted 1 external file" in detail
        assert target.read_text(encoding="utf-8") == '{"debug": false}\n'
    finally:
        core.STATE.bus.close()


def test_gui_external_write_denylist_still_refused(tmp_path, monkeypatch):
    """The hard-blocked host denylist still refuses an external edit to
    ``~/.ssh/...`` before any prompt or write, leaving the file untouched."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, _ext = _project_and_external(tmp_path)
    target = Path.home() / ".ssh" / "pedacito_probe.conf"

    results = edits_mod.apply_edits(
        proj, [edits_mod.Edit(str(target), "", "pwned")], cfg=Config())

    assert results and not results[0].ok
    assert "protected system path" in results[0].message
    assert not target.exists()
