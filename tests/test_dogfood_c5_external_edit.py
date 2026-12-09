"""R-502 (v0.8.6 Cycle 5 dogfood, C2): external *edit blocks* in the two-phase
GUI/TUI answer.

Dogfood failure: after a GUI Task read ``/tmp/pedacito-ext-test/app.json``
(``CAT_EXTERNAL_READ`` approved once), the answer phase emitted a
``--- FILE: /tmp/pedacito-ext-test/app.json`` edit block and the editor refused
it with ``"path escapes the project root"`` BEFORE ``_apply_external_group`` /
``CAT_EXTERNAL_WRITE`` ever ran.

Root cause: an earlier path validator (``resolve_edit_intent``'s create-intent
guard, and the atomic batch's preimage resolution) ran the target through
``security.resolve_safe_path``, which refuses any absolute path outside the
project root -- instead of recognising it as an external edit target and
letting ``commit_batch._apply_external_group`` / ``tools.write._external_write_run``
route it through ``CAT_EXTERNAL_WRITE`` (hard denylist + diff-gated approval +
``external_backups/`` undo).

Pinned here, deterministically and offline:

* a two-phase edit block for an external absolute path passes target
  validation and routes into ``_apply_external_group`` -> ``CAT_EXTERNAL_WRITE``
  with a before/after diff preview (also under ``atomic_edits``);
* a relative traversal (``../../etc/passwd``) is STILL refused;
* the hard-blocked host denylist (``~/.ssh/config``) is STILL refused.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import edits as edits_mod  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito import security, session_ctx  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.loop import answer as answer_mod  # noqa: E402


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


def _index(root: Path) -> index_mod.Index:
    return index_mod.Index(root, [])


def _edit_block(target: Path) -> str:
    """The two-phase answer reply the model emits for the dogfood task."""
    return (
        f"--- FILE: {target}\n"
        "<<<<<<< SEARCH\n"
        '"debug": false\n'
        "=======\n"
        '"debug": true\n'
        ">>>>>>> REPLACE\n"
    )


class _FakeAgent:
    """Just enough of the agent for `resolve_edit_intent`'s target validation."""

    def __init__(self, idx: index_mod.Index, cfg: Config):
        self.index = idx
        self.cfg = cfg

    def _emit(self, *args, **kwargs):
        pass


# ---------------------------------------------------------------- R-502-1 --
# The external edit block passes target validation and routes through the
# CAT_EXTERNAL_WRITE pipeline with a diff preview.

def test_external_edit_block_passes_target_validation(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"port": 8080, "debug": false}\n', encoding="utf-8")

    # The answer phase's two-phase edit block parses to the absolute target.
    [edit] = edits_mod.parse_edits(_edit_block(target))
    assert Path(edit.file) == target
    assert edit.search == '"debug": false'
    assert edit.replace == '"debug": true'

    # Target validation (the incremental planner's `resolve_edit_intent`)
    # must accept the external absolute path instead of refusing it as
    # "path escapes the project root".
    agent = _FakeAgent(_index(proj), Config())
    resolved, failure = answer_mod.resolve_edit_intent(
        agent, {"file": str(target), "symbol": "",
                "intended_change": "set debug to true"})
    assert failure is None, failure.message
    assert resolved and Path(resolved["file"]) == target


def test_external_edit_block_routes_to_cat_external_write_with_diff(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"port": 8080, "debug": false}\n', encoding="utf-8")

    [edit] = edits_mod.parse_edits(_edit_block(target))
    cfg = Config()
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    out: dict = {}
    with session_ctx.use_session(ctx):

        def run():
            with session_ctx.use_session(ctx):
                out["results"] = edits_mod.apply_edits(proj, [edit], cfg=cfg)

        t = threading.Thread(target=run)
        t.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = list(broker.pending())
        assert pending, "external edit did not prompt CAT_EXTERNAL_WRITE"
        req = pending[0]
        assert req["category"] == security.CAT_EXTERNAL_WRITE
        assert Path(req["target_path"]) == target.resolve()
        assert '"debug": false' in req["diff_preview"]
        assert '"debug": true' in req["diff_preview"]

        broker.decide("s", req["id"], "allow_once")
        t.join(5.0)
        assert not t.is_alive()

    results = out["results"]
    assert results and results[0].ok, results
    assert target.read_text(encoding="utf-8") == '{"port": 8080, "debug": true}\n'


def test_external_edit_block_atomic_routes_to_cat_external_write(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"port": 8080, "debug": false}\n', encoding="utf-8")

    [edit] = edits_mod.parse_edits(_edit_block(target))
    cfg = Config()
    cfg.atomic_edits = True
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    out: dict = {}
    with session_ctx.use_session(ctx):

        def run():
            with session_ctx.use_session(ctx):
                out["results"] = edits_mod.apply_edits_atomic(proj, [edit],
                                                              cfg=cfg)

        t = threading.Thread(target=run)
        t.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = list(broker.pending())
        assert pending, "atomic external edit did not prompt CAT_EXTERNAL_WRITE"
        req = pending[0]
        assert req["category"] == security.CAT_EXTERNAL_WRITE
        assert Path(req["target_path"]) == target.resolve()
        assert '"debug": false' in req["diff_preview"]
        assert '"debug": true' in req["diff_preview"]

        broker.decide("s", req["id"], "allow_once")
        t.join(5.0)
        assert not t.is_alive()

    results = out["results"]
    assert results and results[0].ok, results
    assert target.read_text(encoding="utf-8") == '{"port": 8080, "debug": true}\n'


# ---------------------------------------------------------------- R-502-2 --
# Relative traversal is STILL refused as escaping the project root.

def test_relative_traversal_still_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, _ext = _project_and_external(tmp_path)

    results = edits_mod.apply_edits(
        proj, [edits_mod.Edit("../../etc/passwd", "", "pwned")], cfg=Config())

    assert results and not results[0].ok
    assert "outside project root" in results[0].message
    assert not (proj / ".." / ".." / "etc" / "passwd").exists()


def test_relative_traversal_still_rejected_by_target_validation(tmp_path):
    proj, _ext = _project_and_external(tmp_path)
    agent = _FakeAgent(_index(proj), Config())

    _resolved, failure = answer_mod.resolve_edit_intent(
        agent, {"file": "../../etc/passwd", "symbol": "",
                "intended_change": "pwn"})
    assert failure is not None
    assert "path traversal refused" in failure.message


# ---------------------------------------------------------------- R-502-3 --
# The hard-blocked host denylist (~/.ssh/config) is STILL refused.

def test_host_denylist_still_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, _ext = _project_and_external(tmp_path)

    # Redirect HOME so `~/.ssh/config` is a throwaway tree, never the real one.
    fake_home = tmp_path / "home"
    (fake_home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    target = fake_home / ".ssh" / "config"
    preimage = "Host example\n"
    target.write_text(preimage, encoding="utf-8")

    results = edits_mod.apply_edits(
        proj,
        [edits_mod.Edit(str(target), "Host example", "pwned")],
        cfg=Config())

    assert results and not results[0].ok
    assert "protected system path" in results[0].message
    assert target.read_text(encoding="utf-8") == preimage
