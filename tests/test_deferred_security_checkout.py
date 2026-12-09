"""Deferred Polish D-05: C5-M8 (Always-Allow refusal feedback) and
C5-L5 (checkout rollback integrity).

Two deferred polish items pinned here so neither can silently regress:

C5-M8 -- `save_trusted_external_write_root` used to silently refuse a
hard-blocked host denylist root (`~/.ssh`, `~/.bashrc`, ...) with no user
feedback when the GUI's "Always Allow" button was pressed. The new
`security.external_write_always_allow_refusal` helper exposes the reason, the
GUI's `/api/permission/decide` response now carries it in `detail`, and a chat
notice is logged -- while `save_trusted_external_write_root` stays
backwards-compatible (still refuses, still persists ordinary roots).

C5-L5 -- a dedicated, deterministic, isolated integration test for
`/checkout <cp_id>` rollback integrity across `checkpoints.restore_checkpoint`
(the shared core the TUI `/checkout` and CLI `pdc checkout` both call), the
CLI command, and the TUI slash command: restoring a prior checkpoint restores
modified files and removes files added after it; a safety snapshot is captured
first so the checkout itself can be undone; and a single `--file` restore only
touches that one file.
"""
from __future__ import annotations

import contextvars
import io
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import checkpoints, cli, config as config_mod, security  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core as gui_core  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402


# ------------------------------------------------------------ helpers --------

def _w(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _blocked_write_info(proj: Path, target: Path) -> dict:
    """The broker payload for an external write to a host-denylisted target."""
    return {
        "category": security.CAT_EXTERNAL_WRITE,
        "action_summary": "Approve external write",
        "detail": str(target),
        "risk_level": "high",
        "reason": "writing outside the project root requires approval",
        "key": str(target),
        "project_root": str(proj),
        "diff_preview": "+Host *\n",
        "target_path": str(target),
        "always_allow_blocked": True,
        "always_allow_block_reason":
            "credential / keychain / critical system directory",
    }


def _park_and_decide(state: gui_core.State, info: dict, decision: str
                     ) -> tuple[tuple[bool, str], dict, str]:
    """Park `state.request_permission(info)` on a worker thread, answer it with
    `decision` through `decide_permission`, and return
    `(worker_result, pending_request, decide_detail)`."""
    out: dict[str, tuple[bool, str]] = {}
    ctx_copy = contextvars.copy_context()

    def run() -> None:
        out["res"] = ctx_copy.run(state.request_permission, info)

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + 5.0
    while state.pending_permission is None and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = dict(state.pending_permission or {})
    assert pending, "GUI state did not expose pending_permission"
    ok, detail = state.decide_permission(pending["id"], decision)
    assert ok is True, detail
    t.join(5.0)
    assert not t.is_alive()
    return out["res"], pending, detail


# --------------------------------------------------------------- C5-M8 --------

def test_external_write_always_allow_refusal_reports_reason(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    # Hard-blocked host denylist roots carry a reason (never "overly broad").
    for path in (Path.home() / ".ssh", Path.home() / ".bashrc"):
        reason = security.external_write_always_allow_refusal(proj, path)
        assert reason, f"{path} was not refused"
        assert reason != "overly broad root"
    # Overly broad roots are refused too.
    assert security.external_write_always_allow_refusal(proj, Path("/"))
    assert security.external_write_always_allow_refusal(proj, Path.home())
    # A missing project root can never be persisted.
    assert security.external_write_always_allow_refusal("", proj) == \
        "no project root"
    # An ordinary, absolute, non-denylisted folder is allowed.
    ok_dir = tmp_path / "external"
    ok_dir.mkdir()
    assert security.external_write_always_allow_refusal(proj, ok_dir) == ""


def test_external_write_always_allow_refusal_matches_save(tmp_path, monkeypatch):
    """The refusal helper and the persist step agree: what the helper refuses,
    `save_trusted_external_write_root` never writes; what it allows, it saves."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ok_dir = tmp_path / "external"
    ok_dir.mkdir()

    for path in (Path("/"), Path.home(), Path.home() / ".ssh",
                 Path.home() / ".bashrc"):
        assert security.external_write_always_allow_refusal(proj, path)
        security.save_trusted_external_write_root(proj, path)
    assert security.load_trusted_external_write_roots(proj) == ()

    assert security.external_write_always_allow_refusal(proj, ok_dir) == ""
    security.save_trusted_external_write_root(proj, ok_dir)
    assert [p.resolve() for p in
            security.load_trusted_external_write_roots(proj)] == [ok_dir.resolve()]


def test_gui_decide_always_allow_reports_denylist_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ssh_cfg = Path.home() / ".ssh" / "config"
    state = gui_core.State("test-gui-refusal", load_global_threads=False)
    state.root = proj

    res, _pending, detail = _park_and_decide(
        state, _blocked_write_info(proj, ssh_cfg), "allow_always")

    # The single edit is still approved for this run...
    assert res == (True, "")
    # ...but the Always-Allow persistence refusal is reported, not silent.
    assert detail, "decide_permission did not report the refusal"
    assert security.load_trusted_external_write_roots(proj) == ()
    assert (security.CAT_EXTERNAL_WRITE, str(ssh_cfg)) not in state.session_allow
    # A chat notice was posted so the user sees explicit feedback.
    notices = [m["text"] for m in state.messages if m["role"] == "system"]
    assert any("Always Allow could not be saved" in text for text in notices)


def test_gui_decide_always_allow_plain_path_has_no_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "external"
    ext.mkdir()
    target = ext / "app.conf"
    state = gui_core.State("test-gui-ok", load_global_threads=False)
    state.root = proj

    info = {
        "category": security.CAT_EXTERNAL_WRITE,
        "action_summary": "Approve external write",
        "detail": str(target),
        "risk_level": "high",
        "key": str(ext),
        "project_root": str(proj),
        "diff_preview": "+key=1\n",
        "target_path": str(target),
        "always_allow_blocked": False,
        "always_allow_block_reason": "",
    }
    res, _pending, detail = _park_and_decide(state, info, "allow_always")
    assert res == (True, "")
    assert detail == ""
    assert [p.resolve() for p in
            security.load_trusted_external_write_roots(proj)] == [ext.resolve()]


def test_gui_route_permission_decide_forwards_refusal(tmp_path, monkeypatch):
    from pedacito.gui import routes

    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ssh_cfg = Path.home() / ".ssh" / "config"

    # Use the global singleton the route handler resolves through its own
    # namespace, so `/api/permission/decide` forwards the refusal verbatim.
    state_proxy = gui_core.STATE
    state_proxy.__init__()
    state = state_proxy._resolve()
    state.root = proj
    out: dict[str, tuple[bool, str]] = {}
    ctx_copy = contextvars.copy_context()

    def run() -> None:
        out["res"] = ctx_copy.run(
            state.request_permission, _blocked_write_info(proj, ssh_cfg))

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + 5.0
    while state.pending_permission is None and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = dict(state.pending_permission or {})
    assert pending

    decide_handler = dict(
        (path, fn) for method, path, fn in routes.ROUTE_DEFS if method == "POST"
    )["/api/permission/decide"]
    code, body = decide_handler(
        {}, {"id": pending["id"], "decision": "allow_always"})
    assert code == 200
    assert body["ok"] is True
    assert body["detail"], "route did not forward the refusal reason"
    t.join(5.0)
    assert not t.is_alive()
    assert out["res"] == (True, "")


# --------------------------------------------------------------- C5-L5 --------

def test_checkout_restores_modifies_and_removes_with_undoable_safety(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root / "a.txt", "v1\n")
    _w(root / "keep.txt", "keep\n")
    base = checkpoints.create_checkpoint(root, "base")

    # Modify a tracked file and add a new file after the checkpoint.
    _w(root / "a.txt", "v2\n")
    _w(root / "new.txt", "added\n")
    checkpoints.create_checkpoint(root, "after")

    result = checkpoints.restore_checkpoint(root, base["id"])
    assert result["ok"] is True
    # Modified files are restored, untouched files stay, added files vanish.
    assert _read(root / "a.txt") == "v1\n"
    assert _read(root / "keep.txt") == "keep\n"
    assert not (root / "new.txt").exists()
    assert checkpoints.head_id(root) == base["id"]

    # A safety snapshot captured the pre-checkout state before the checkout.
    assert result["safety_id"]
    safety = next(cp for cp in checkpoints.list_checkpoints(root)
                  if cp["id"] == result["safety_id"])
    assert safety["mode"] == "restore"

    # The checkout itself is undoable: restoring the safety snapshot returns
    # the dirty state (modified file back, added file recreated).
    undo = checkpoints.restore_checkpoint(root, result["safety_id"])
    assert undo["ok"] is True
    assert _read(root / "a.txt") == "v2\n"
    assert _read(root / "new.txt") == "added\n"


def test_cli_checkout_restores_and_removes_with_safety(tmp_path, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root / "a.txt", "v1\n")
    base = checkpoints.create_checkpoint(root, "base")
    _w(root / "a.txt", "v2\n")
    _w(root / "new.txt", "added\n")
    checkpoints.create_checkpoint(root, "after")

    code = cli.main(["checkout", base["id"], "--root", str(root)])
    assert code == 0
    assert _read(root / "a.txt") == "v1\n"
    assert not (root / "new.txt").exists()

    err = capsys.readouterr().err
    assert "restored a.txt" in err
    assert "deleted  new.txt" in err
    assert "safety snapshot:" in err

    # The safety snapshot named by the CLI undoes the checkout.
    match = re.search(r"safety snapshot:\s*(\S+)", err)
    assert match
    undo = checkpoints.restore_checkpoint(root, match.group(1))
    assert undo["ok"] is True
    assert _read(root / "a.txt") == "v2\n"
    assert _read(root / "new.txt") == "added\n"


def test_cli_checkout_single_file_only_restores_that_file(tmp_path, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root / "a.txt", "a1\n")
    _w(root / "b.txt", "b1\n")
    base = checkpoints.create_checkpoint(root, "base")
    _w(root / "a.txt", "a2\n")
    _w(root / "b.txt", "b2\n")
    checkpoints.create_checkpoint(root, "after")

    code = cli.main(["checkout", base["id"], "--root", str(root),
                     "--file", "a.txt"])
    assert code == 0
    assert _read(root / "a.txt") == "a1\n"
    # The other workspace file is left exactly as it was.
    assert _read(root / "b.txt") == "b2\n"
    capsys.readouterr()


def test_tui_checkout_restores_and_removes(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root / "a.txt", "v1\n")
    base = checkpoints.create_checkpoint(root, "base")
    _w(root / "a.txt", "v2\n")
    _w(root / "new.txt", "added\n")
    checkpoints.create_checkpoint(root, "after")

    session = TuiSession(root, Config(), headless=True, stdout=io.StringIO())
    try:
        session.handle_line(f"/checkout {base['id']}")
        assert _read(root / "a.txt") == "v1\n"
        assert not (root / "new.txt").exists()

        text = "\n".join(line for _kind, line in session.transcript)
        assert "checkout: restored" in text
        assert "deleted" in text
        assert "safety snapshot:" in text
    finally:
        session.close()
