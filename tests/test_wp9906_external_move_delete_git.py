"""WP-9906B (Plan 09): brokered external move/delete security controls,
platform/Git depth and the fast-tier dev/* CI split.

Positive controls: broker-parked one-shot `allow_once` moves/deletes an
external file/directory, exposes the complete two-step payload
(`two_step`/`one_shot`/`targets`/`item_count`/`total_size`/`canonical_paths`/
`operation`/warning/undo metadata), records the operation in
`external_backups/`, and `undo_last_external_write` reverses it cleanly.

Negative controls: `allow_session`/`allow_always`/`allow_project` decisions
fail closed with no cached/persisted grant and no wildcard; hard-denylisted
host paths (`~/.ssh`, `~/.gnupg`, `~/.bashrc`, `~/.config/pedacito`,
`/etc`, `/usr`, `/`, symlink escapes, managed_policy.toml) are hard-refused
BEFORE any prompt with zero override; taint-quarantined and unattended runs
refuse both operations outright; large recursive deletes carry the exact
`Permanent delete — cannot be undone with /undo` warning and `/undo` refuses
to claim restoration; backup failure fails closed leaving the target intact.

Also covers the CLI two-step gate (blocked-by-default Enter/EOF, explicit
review + one-shot y/N, hard-denied zero override), the GUI/TUI two-step
surfaces, the shell sandbox staying 100% locked against out-of-tree
`rm -rf`/`mv` (live bwrap + Landlock where available), Git depth (W024 LFS
pointer preservation, DCO sign-off, commit signing, submodules, pinned
packages), Apple unified-memory telemetry honesty, and the CI matrix split.

The shell sandbox (`bwrap`/Landlock) is never relaxed for these operations:
external move/delete is a Python-brokered pipeline only. This boundary is
security-sensitive and requires an independent Neon Medium audit; these
tests are controls, not an attestation.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import ci_preflight  # noqa: E402
from pedacito import (  # noqa: E402
    config as config_mod,
    external_backups,
    fileio,
    gitops,
    packages,
    resources,
    sandbox,
    sandbox_linux,
    sandbox_win,
    security,
    session_ctx,
    team_policy,
    taint,
    tools,
)
from pedacito.cli import dispatch as cli_dispatch  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core as gui_core, server as gui_server  # noqa: E402
from pedacito.index import Index  # noqa: E402
from pedacito.tools import schema as tools_schema  # noqa: E402
from pedacito.tools import write as write_mod  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

LOCALES = REPO / "pedacito" / "locales"
UI_CODES = ("en", "es", "de", "fr", "ja", "pt-br", "zh")

PERMANENT_WARNING = "Permanent delete \u2014 cannot be undone with /undo"


# --------------------------------------------------------------------------- #
# helpers                                                                     #
# --------------------------------------------------------------------------- #

def _index(root: Path) -> Index:
    return Index(root, [])


def _project_and_external(tmp_path: Path) -> tuple[Path, Path]:
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    ext = tmp_path / "external"
    ext.mkdir(exist_ok=True)
    return proj, ext


def _symlink(src: Path, dst: Path) -> None:
    try:
        dst.symlink_to(src)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("unprivileged symlink creation unavailable on Windows")
        raise


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", shell=False)


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(root), check=True,
                   capture_output=True, text=True,
                   encoding="utf-8", errors="replace")
    assert _git(root, "config", "user.email", "test@example.com").returncode == 0
    assert _git(root, "config", "user.name", "Pedacito Test").returncode == 0
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    assert _git(root, "add", "README.md").returncode == 0
    assert _git(root, "commit", "-m", "chore: initial commit").returncode == 0
    return root


def _run_brokered(proj: Path, call, decision: str, *, timeout: float = 5.0,
                  broker=None, cfg=None, expect_pending: bool = True):
    """Run `call(idx, cfg)` on a worker thread inside an interactive broker
    session; answer the parked permission request with `decision`; return
    `(result, pending_payloads, broker)`. The worker never auto-approves:
    only the explicit `decision` above resolves the request."""
    idx = _index(proj)
    cfg = cfg if cfg is not None else Config()
    broker = broker if broker is not None else security.SessionPermissionBroker(
        "s", interactive=True, timeout_s=timeout)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    out: dict[str, object] = {}

    def run():
        with session_ctx.use_session(ctx):
            out["res"] = call(idx, cfg)

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + timeout + 2.0
    while not broker.pending() and time.monotonic() < deadline:
        time.sleep(0.01)
        if not t.is_alive():
            break
    pending: list[dict] = []
    decide_result: tuple[bool, str] | None = None
    if expect_pending:
        pending = list(broker.pending())
        assert pending, "external operation did not prompt the broker"
        # NOTE: for one-shot categories a broader decision (allow_session/
        # allow_always/...) is refused by `decide` itself, so its return
        # value is deliberately not asserted here; the worker's result is.
        decide_result = broker.decide("s", pending[0]["id"], decision)
    t.join(timeout + 3.0)
    assert not t.is_alive()
    return out.get("res"), pending, broker, decide_result


def _request_parks(broker, info: dict, sid: str, timeout: float = 5.0):
    """Park a broker request on a worker thread and deny it (copy of the
    established WP-8501 test pattern)."""
    out: dict[str, tuple[bool, str]] = {}

    def run():
        out["res"] = broker.request(info)

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + timeout
    while not broker.pending() and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = list(broker.pending())
    if not pending:
        t.join(timeout)
        return False, out.get("res")
    broker.decide(sid, pending[0]["id"], "deny")
    t.join(timeout)
    assert not t.is_alive()
    return True, out["res"]


class _FakeClient:
    def cancel(self):
        return None


def _ext_info(category: str, targets: list[dict], **extra) -> dict:
    """A broker/GUI/TUI/CLI payload for external move/delete (mirrors the
    backend `shared` dict)."""
    info = {
        "category": category,
        "action_summary": "Brokered external operation",
        "detail": "external operation outside the project root",
        "risk_level": "high",
        "reason": "model requested it",
        "key": str(targets[0].get("src") or targets[0].get("path") or ""),
        "setting_key": "",
        "suggested_pattern": "",
        "project_root": "",
        "diff_preview": "",
        "target_path": "",
        "always_allow_blocked": True,
        "always_allow_block_reason": (
            "One-shot approval is mandatory; external move/delete cannot "
            "be remembered or allowed always."),
        "service_ports": (),
        "service_cli": "",
        "two_step": True,
        "one_shot": True,
        "targets": targets,
        "item_count": len(targets),
        "total_size": sum(int(t.get("size") or 0) for t in targets),
        "canonical_paths": [
            str(t.get("src") or t.get("path") or "") for t in targets],
        "operation": "move" if category == "external_move" else "delete",
        "permanent_delete": category == "external_delete",
        "undo_available": category == "external_move",
        "warning": PERMANENT_WARNING if category == "external_delete" else "",
        "review_label": ("Review External Move..."
                         if category == "external_move"
                         else "Review External Delete..."),
        "hard_denied": False,
        "protected_host": False,
        "zero_override": False,
        "denylist_hits": [],
        "override_allowed": True,
        "entry_count": len(targets),
    }
    info.update(extra)
    return info


def _catalog(code: str) -> dict:
    return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# 1. registration & contract                                                  #
# --------------------------------------------------------------------------- #

def test_external_move_delete_registration_and_contract():
    assert security.CAT_EXTERNAL_MOVE == "external_move"
    assert security.CAT_EXTERNAL_DELETE == "external_delete"
    assert security.CATEGORY_LABELS["external_move"] == "External Move"
    assert security.CATEGORY_LABELS["external_delete"] == "External Delete"
    assert security.CAT_EXTERNAL_MOVE in security.ONE_SHOT_CATEGORIES
    assert security.CAT_EXTERNAL_DELETE in security.ONE_SHOT_CATEGORIES
    assert security.CAT_EXTERNAL_WRITE not in security.ONE_SHOT_CATEGORIES
    for cat in (security.CAT_EXTERNAL_MOVE, security.CAT_EXTERNAL_DELETE):
        assert cat in security.NEVER_AUTO_APPROVE_CATEGORIES
        assert cat in security._FILE_MUTATION_ACTIONS
        assert security._CATEGORY_CAPABILITY[cat] == cat
        assert security._CAPABILITY_CATEGORY[cat] == cat
        assert security.CATEGORY_HINTS[cat]
    assert security.PERMANENT_DELETE_WARNING == PERMANENT_WARNING
    assert external_backups.PERMANENT_DELETE_WARNING == PERMANENT_WARNING
    assert external_backups.MAX_REVERSIBLE_DELETE_BYTES == 8 * 1024 * 1024
    assert external_backups.MAX_REVERSIBLE_DELETE_ITEMS == 1000
    assert "CAT_EXTERNAL_MOVE" in security.__all__
    assert "CAT_EXTERNAL_DELETE" in security.__all__
    assert "ONE_SHOT_CATEGORIES" in security.__all__
    assert "PERMANENT_DELETE_WARNING" in security.__all__
    assert "EXTERNAL_MOVE_DENIED_MESSAGE" in security.__all__
    assert "EXTERNAL_DELETE_DENIED_MESSAGE" in security.__all__
    assert "moving" in security.EXTERNAL_MOVE_DENIED_MESSAGE
    assert "deleting" in security.EXTERNAL_DELETE_DENIED_MESSAGE
    assert "unattended" in security.EXTERNAL_MOVE_DENIED_MESSAGE
    assert "unattended" in security.EXTERNAL_DELETE_DENIED_MESSAGE
    # taint quarantine, policy engine and the step schema all know the caps
    assert "external_move" in taint._MUTATING_CAPABILITIES
    assert "external_delete" in taint._MUTATING_CAPABILITIES
    assert tools_schema.EXTERNAL_MOVE_ACTION == "external_move"
    assert tools_schema.EXTERNAL_DELETE_ACTION == "external_delete"
    assert "external_move" in tools_schema.MUTATING_ACTIONS
    assert "external_delete" in tools_schema.MUTATING_ACTIONS
    enum = tools_schema.STEP_SCHEMA["properties"]["action"]["enum"]
    assert "external_move" in enum and "external_delete" in enum


def test_tool_actions_route_external_move_delete(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    idx = _index(proj)
    cfg = Config()
    cfg.allow_write = True
    seen: dict[str, tuple] = {}

    def fake_move(index, cfg_, file, to, *, dry_run=False):
        seen["move"] = (file, to)
        return "MOVED"

    def fake_delete(index, cfg_, file, *, dry_run=False):
        seen["delete"] = file
        return "DELETED"

    monkeypatch.setattr(write_mod, "tool_external_move", fake_move)
    monkeypatch.setattr(write_mod, "tool_external_delete", fake_delete)
    out = tools.dispatch(idx, cfg, {"action": "external_move",
                                    "file": "/x/a.txt", "to": "/y/b.txt"})
    assert out == "MOVED"
    assert seen["move"] == ("/x/a.txt", "/y/b.txt")
    out2 = tools.dispatch(idx, cfg, {"action": "external_delete",
                                     "file": "/x/c.txt"})
    assert out2 == "DELETED"
    assert seen["delete"] == "/x/c.txt"


def test_ordinary_external_write_contract_unchanged():
    # WP-8501's diff-gated external write keeps its own contract: it is not
    # a one-shot category, still never auto-approved, and still caches
    # session/folder grants for allow_session/allow_always.
    assert security.CAT_EXTERNAL_WRITE not in security.ONE_SHOT_CATEGORIES
    assert security.CAT_EXTERNAL_WRITE in security.NEVER_AUTO_APPROVE_CATEGORIES
    assert security._CATEGORY_CAPABILITY["external_write"] == "external_write"
    assert "allowed_write_roots" in security.EXTERNAL_WRITE_DENIED_MESSAGE \
        or "interactive approval" in security.EXTERNAL_WRITE_DENIED_MESSAGE


# --------------------------------------------------------------------------- #
# 2. external move positive controls                                          #
# --------------------------------------------------------------------------- #

def test_external_move_allow_once_moves_file_and_undo_reverses(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj, ext = _project_and_external(tmp_path)
    src = ext / "a.txt"
    data = b"payload-123"
    src.write_bytes(data)
    dst = tmp_path / "moved" / "moved.txt"

    res, pending, broker, _dec = _run_brokered(
        proj, lambda idx, cfg: tools._external_move_run(idx, cfg, str(src),
                                                        str(dst)),
        "allow_once")
    assert _dec is not None and _dec[0] is True

    # The parked payload exposes the complete two-step cautionary metadata.
    assert len(pending) == 1
    payload = pending[0]
    assert payload["category"] == security.CAT_EXTERNAL_MOVE
    assert payload["two_step"] is True
    assert payload["one_shot"] is True
    assert payload["operation"] == "move"
    assert payload["item_count"] == 1
    assert payload["total_size"] == len(data)
    assert payload["permanent_delete"] is False
    assert payload["undo_available"] is True
    assert payload["warning"] == ""
    assert payload["always_allow_blocked"] is True
    assert payload["override_allowed"] is True
    assert payload["review_label"]
    targets = payload["targets"]
    assert len(targets) == 1
    assert targets[0]["src"].endswith("a.txt")
    assert targets[0]["dst"].endswith("moved.txt")
    assert targets[0]["size"] == len(data)
    assert targets[0]["is_dir"] is False
    assert len(payload["canonical_paths"]) == 2
    assert any(p.endswith("a.txt") for p in payload["canonical_paths"])
    assert any(p.endswith("moved.txt") for p in payload["canonical_paths"])

    # The one-shot approval moved the file; nothing else was touched.
    assert res is not None and res["ok"] is True
    assert "MOVED external path" in res["message"]
    assert not src.exists()
    assert dst.exists() and dst.read_bytes() == data

    # The move is recorded in external_backups/ for /undo.
    entries = external_backups.list_external_backups(proj)
    moves = [e for e in entries if e.get("kind") == "external_move"]
    assert len(moves) == 1
    entry = moves[0]
    assert entry["src_path"].endswith("a.txt")
    assert entry["dst_path"].endswith("moved.txt")
    assert entry["undo_available"] is True
    assert entry["permanent_delete"] is False
    assert entry["restored"] is False

    # /undo reverses dst -> src cleanly.
    undo = external_backups.undo_last_external_write(proj)
    assert undo["ok"] is True
    assert undo["kind"] == "external_move"
    assert undo["restored"] is True
    assert Path(undo["external_restored"][0]).name == "a.txt"
    assert src.exists() and src.read_bytes() == data
    assert not dst.exists()

    # A second undo finds nothing left to restore.
    again = external_backups.undo_last_external_write(proj)
    assert again["ok"] is False

    # Strictly one-shot: no run/session grant was ever cached, and no
    # config knob (allowed_write_roots / wildcard) was created.
    assert not broker._run_grants
    assert not broker._session_grants


def test_external_move_directory_and_undo_restores_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj, ext = _project_and_external(tmp_path)
    tree = ext / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "a.txt").write_bytes(b"aaa")
    (tree / "sub" / "b.bin").write_bytes(bytes(range(256)))
    dst = tmp_path / "moved_tree" / "tree"

    res, _pending, _broker, _dec = _run_brokered(
        proj, lambda idx, cfg: tools._external_move_run(idx, cfg, str(tree),
                                                        str(dst)),
        "allow_once")
    assert res["ok"] is True
    assert not tree.exists()
    assert (dst / "a.txt").read_bytes() == b"aaa"
    assert (dst / "sub" / "b.bin").read_bytes() == bytes(range(256))

    undo = external_backups.undo_last_external_write(proj)
    assert undo["ok"] is True
    assert tree.is_dir()
    assert (tree / "a.txt").read_bytes() == b"aaa"
    assert (tree / "sub" / "b.bin").read_bytes() == bytes(range(256))
    assert not dst.exists()


def test_external_move_broader_decisions_fail_closed_no_grants(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj, ext = _project_and_external(tmp_path)
    src = ext / "a.txt"
    src.write_bytes(b"x")
    dst = tmp_path / "moved" / "moved.txt"
    call = lambda idx, cfg: tools._external_move_run(idx, cfg, str(src),  # noqa: E731
                                                     str(dst))
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=5.0)
    cfg = Config()
    for decision in ("allow_session", "allow_always", "allow_project",
                     "allow_run"):
        res, pending, _b, _dec = _run_brokered(
            proj, call, decision, broker=broker, cfg=cfg)
        assert res is not None and res["ok"] is False, decision
        assert "one-shot" in res["message"].lower(), decision
        # `decide` itself refuses the broader decision for one-shot cats.
        assert _dec is not None and _dec[0] is False, decision
        # The source is untouched and NO grant of any tier was cached.
        assert src.exists()
        assert not dst.exists()
        assert not any(cat == security.CAT_EXTERNAL_MOVE
                       for cat, _key in broker._run_grants)
        assert not any(cat == security.CAT_EXTERNAL_MOVE
                       for cat, _key in broker._session_grants)
        assert not cfg.allowed_write_roots

    # A repeated operation still prompts from scratch (no cached grant, no
    # wildcard): the next run parks a fresh request and a plain deny ends it.
    parked, res2 = _request_parks(broker, _ext_info(
        "external_move",
        [{"src": str(src), "dst": str(dst), "size": 1, "is_dir": False}]),
        "s")
    assert parked
    assert res2[0] is False
    assert src.exists()


def test_external_move_never_auto_approved_under_auto_policies(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    src = ext / "a.txt"
    src.write_bytes(b"x")
    for policy in ("auto-safe", "auto-classified"):
        broker = security.SessionPermissionBroker(
            "s", interactive=True, approval_policy=policy, timeout_s=2.0)
        ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                         permission_broker=broker)
        with session_ctx.use_session(ctx):
            parked, res = _request_parks(broker, _ext_info(
                "external_move",
                [{"src": str(src), "dst": str(ext / "d.txt"), "size": 1,
                  "is_dir": False}]), "s")
            assert parked, f"{policy} auto-approved an external move"
            assert res is not None and res[0] is False
        assert src.exists()


def test_external_move_dry_run_reports_payload_without_touching_files(
        tmp_path):
    proj, ext = _project_and_external(tmp_path)
    src = ext / "a.txt"
    src.write_bytes(b"payload")
    dst = ext / "dst.txt"
    idx = _index(proj)
    res = tools._external_move_run(idx, Config(), str(src), str(dst),
                                   dry_run=True)
    assert res["ok"] is True
    assert "would move" in res["message"]
    assert res["two_step"] is True
    assert res["one_shot"] is True
    assert res["operation"] == "move"
    assert res["item_count"] == 1
    assert res["total_size"] == len(b"payload")
    assert res["undo_available"] is True
    assert src.exists() and not dst.exists()


# --------------------------------------------------------------------------- #
# 3. external delete positive controls                                        #
# --------------------------------------------------------------------------- #

def test_external_delete_small_file_reversible_undo_restores_bytes(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj, ext = _project_and_external(tmp_path)
    target = ext / "del.txt"
    data = b"exact-bytes-456"
    target.write_bytes(data)

    res, pending, broker, _dec = _run_brokered(
        proj, lambda idx, cfg: tools._external_delete_run(idx, cfg,
                                                          str(target)),
        "allow_once")
    payload = pending[0]
    assert payload["category"] == security.CAT_EXTERNAL_DELETE
    assert payload["two_step"] is True
    assert payload["one_shot"] is True
    assert payload["operation"] == "delete"
    assert payload["item_count"] == 1
    assert payload["total_size"] == len(data)
    assert payload["permanent_delete"] is False
    assert payload["undo_available"] is True
    assert payload["warning"] == ""
    assert payload["targets"][0]["path"].endswith("del.txt")
    assert payload["canonical_paths"] and \
        payload["canonical_paths"][0].endswith("del.txt")

    assert res["ok"] is True
    assert "DELETED external path" in res["message"]
    assert not target.exists()

    entries = [e for e in external_backups.list_external_backups(proj)
               if e.get("kind") == "external_delete"]
    assert len(entries) == 1
    assert entries[0]["backup_kind"] == "file"
    assert entries[0]["undo_available"] is True

    undo = external_backups.undo_last_external_write(proj)
    assert undo["ok"] is True
    assert undo["kind"] == "external_delete"
    assert target.exists() and target.read_bytes() == data
    assert not broker._run_grants and not broker._session_grants


def test_external_delete_small_dir_reversible_undo_restores_tree(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj, ext = _project_and_external(tmp_path)
    tree = ext / "dtree"
    (tree / "sub").mkdir(parents=True)
    (tree / "a.txt").write_bytes(b"aaa")
    (tree / "sub" / "b.bin").write_bytes(bytes(range(256)))

    res, _pending, _broker, _dec = _run_brokered(
        proj, lambda idx, cfg: tools._external_delete_run(idx, cfg, str(tree)),
        "allow_once")
    assert res["ok"] is True
    assert not tree.exists()

    entries = [e for e in external_backups.list_external_backups(proj)
               if e.get("kind") == "external_delete"]
    assert entries and entries[0]["backup_kind"] == "tree"

    undo = external_backups.undo_last_external_write(proj)
    assert undo["ok"] is True
    assert (tree / "a.txt").read_bytes() == b"aaa"
    assert (tree / "sub" / "b.bin").read_bytes() == bytes(range(256))


def test_external_delete_large_is_permanent_with_exact_warning(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    # Lower the reversibility threshold so a small fixture counts as large.
    monkeypatch.setattr(external_backups, "MAX_REVERSIBLE_DELETE_BYTES", 4)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "big.txt"
    target.write_bytes(b"123456789")  # 9 bytes > 4-byte threshold

    res, pending, _broker, _dec = _run_brokered(
        proj, lambda idx, cfg: tools._external_delete_run(idx, cfg,
                                                          str(target)),
        "allow_once")
    payload = pending[0]
    assert payload["permanent_delete"] is True
    assert payload["undo_available"] is False
    assert payload["warning"] == PERMANENT_WARNING

    assert res["ok"] is True
    assert PERMANENT_WARNING in res["message"]
    assert not target.exists()

    # /undo refuses with the exact warning and restores nothing.
    undo = external_backups.undo_last_external_write(proj)
    assert undo["ok"] is False
    assert undo["detail"] == PERMANENT_WARNING
    assert undo["permanent_delete"] is True
    assert undo["external_restored"] == []
    assert not target.exists()


def test_external_delete_item_threshold_permanent(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(external_backups, "MAX_REVERSIBLE_DELETE_ITEMS", 2)
    proj, ext = _project_and_external(tmp_path)
    tree = ext / "many"
    tree.mkdir()
    (tree / "a.txt").write_bytes(b"a")
    (tree / "b.txt").write_bytes(b"b")  # root + 2 files = 3 entries > 2

    res, pending, _broker, _dec = _run_brokered(
        proj, lambda idx, cfg: tools._external_delete_run(idx, cfg, str(tree)),
        "allow_once")
    assert pending[0]["permanent_delete"] is True
    assert pending[0]["warning"] == PERMANENT_WARNING
    assert res["ok"] is True
    assert not tree.exists()


def test_external_delete_dry_run_permanent_warning_in_message(tmp_path,
                                                              monkeypatch):
    monkeypatch.setattr(external_backups, "MAX_REVERSIBLE_DELETE_BYTES", 4)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "big.txt"
    target.write_bytes(b"123456789")
    res = tools._external_delete_run(_index(proj), Config(), str(target),
                                     dry_run=True)
    assert res["ok"] is True
    assert "would delete" in res["message"]
    assert res["permanent_delete"] is True
    assert res["undo_available"] is False
    assert res["warning"] == PERMANENT_WARNING
    assert PERMANENT_WARNING in res["message"]
    assert target.exists()


def test_external_delete_backup_failure_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj, ext = _project_and_external(tmp_path)
    target = ext / "keep.txt"
    target.write_bytes(b"original")

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(external_backups, "record_external_delete", boom)
    res, _pending, _broker, _dec = _run_brokered(
        proj, lambda idx, cfg: tools._external_delete_run(idx, cfg,
                                                          str(target)),
        "allow_once")
    assert res is not None and res["ok"] is False
    assert "could not create delete backup" in res["message"]
    assert "not deleted" in res["message"]
    assert target.exists() and target.read_bytes() == b"original"


def test_external_move_record_failure_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj, ext = _project_and_external(tmp_path)
    src = ext / "a.txt"
    src.write_bytes(b"original")
    dst = tmp_path / "moved" / "moved.txt"

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(external_backups, "record_external_move", boom)
    res, _pending, _broker, _dec = _run_brokered(
        proj, lambda idx, cfg: tools._external_move_run(idx, cfg, str(src),
                                                        str(dst)),
        "allow_once")
    assert res is not None and res["ok"] is False
    assert "Nothing was moved" in res["message"]
    assert src.exists() and src.read_bytes() == b"original"
    assert not dst.exists()


# --------------------------------------------------------------------------- #
# 4. hard denylist zero override                                              #
# --------------------------------------------------------------------------- #

def _denylist_move_targets():
    home = Path.home()
    return [
        pytest.param(str(home / ".ssh" / "config"), id="ssh-config"),
        pytest.param(str(home / ".gnupg"), id="gnupg"),
        pytest.param(str(home / ".bashrc"), id="bashrc"),
        pytest.param(str(home / ".config" / "pedacito"), id="pedacito-config"),
        pytest.param("/etc/passwd", id="etc-passwd"),
        pytest.param("/usr", id="usr"),
        pytest.param("/", id="root"),
    ]


@pytest.mark.parametrize("target", _denylist_move_targets())
def test_external_move_denylist_zero_override(tmp_path, target):
    proj, ext = _project_and_external(tmp_path)
    res = tools._external_move_run(_index(proj), Config(), target,
                                   str(ext / "dst.txt"))
    assert res["ok"] is False
    assert res["hard_denied"] is True
    assert res["protected_host"] is True
    assert res["zero_override"] is True
    assert res["override_allowed"] is False
    assert "protected" in res["message"].lower()


@pytest.mark.parametrize("target", _denylist_move_targets()[:-1])
def test_external_delete_denylist_zero_override(tmp_path, target):
    proj, ext = _project_and_external(tmp_path)
    res = tools._external_delete_run(_index(proj), Config(), target)
    assert res["ok"] is False
    assert res["hard_denied"] is True
    assert res["protected_host"] is True
    assert res["zero_override"] is True
    assert res["override_allowed"] is False
    assert "protected" in res["message"].lower()


def test_external_delete_root_target_refused_as_workspace_parent(tmp_path):
    # `/` for a delete is refused by the workspace-parent guard (before the
    # denylist markers), and in every case the operation fails closed.
    proj, ext = _project_and_external(tmp_path)
    res = tools._external_delete_run(_index(proj), Config(), "/")
    assert res["ok"] is False
    assert "refusing" in res["message"].lower()


def test_managed_policy_path_denylisted(tmp_path, monkeypatch):
    if team_policy.system_managed_policy_path().is_file():
        pytest.skip("system managed policy present; env override is "
                    "ignored by design")
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    exact = cfg_dir / "managed_policy.toml"
    monkeypatch.setenv("PEDACITO_MANAGED_POLICY", str(exact))
    # The EXACT env-overridden managed policy file is blocked.
    blocked, reason = security.is_host_denylisted(str(exact))
    assert blocked is True
    assert reason == "managed policy"
    # The exact canonical system managed-policy path is blocked too.
    sys_blocked, sys_reason = security.is_host_denylisted(
        str(team_policy.system_managed_policy_path()))
    assert sys_blocked is True
    assert sys_reason == "managed policy"
    # An env override must NOT widen the denylist to its arbitrary parent:
    # a sibling under the override's directory stays allowed, because other
    # tests/projects legitimately share a tmp root (e.g. test_wp9202a keeps
    # its managed policy AND its gui_proj under one tmp_path), and a normal
    # project file under the temp root is allowed.
    assert security.is_host_denylisted(
        str(cfg_dir / "sibling.toml"))[0] is False
    assert security.is_host_denylisted(
        str(tmp_path / "project.toml"))[0] is False


def test_system_managed_policy_directory_boundary(tmp_path, monkeypatch):
    # The canonical `.../pedacito` system managed-policy directory stays
    # directory-blocked (even for a not-yet-existing policy file), while a
    # non-canonical parent directory (no `pedacito` segment) is not.
    sys_dir = tmp_path / "pedacito"
    sys_dir.mkdir()
    sys_file = sys_dir / "managed_policy.toml"
    monkeypatch.setattr(team_policy, "system_managed_policy_path",
                        lambda: sys_file)
    blocked, reason = security.is_host_denylisted(str(sys_file))
    assert blocked is True
    assert reason == "managed policy"
    inner = security.is_host_denylisted(str(sys_dir / "inner.toml"))
    assert inner[0] is True
    assert inner[1] == "managed policy"
    other = tmp_path / "otherdir"
    other.mkdir()
    assert security.is_host_denylisted(str(other / "x.toml"))[0] is False


def test_request_permission_denylist_refuses_before_any_prompt(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    target = str(Path.home() / ".ssh" / "config")
    with session_ctx.use_session(ctx):
        ok, msg = security.request_permission(
            category=security.CAT_EXTERNAL_MOVE,
            action_summary="Move external path",
            detail=target,
            key=target,
            target_path=target,
            two_step=True,
            one_shot=True,
            targets=[{"src": target, "dst": str(ext / "d.txt")}])
    assert ok is False
    assert "protected" in msg.lower()
    assert not broker.pending(), "a denylisted path reached the prompt"

    # A hard_denied/zero_override marker on an ordinary path also refuses
    # outright, without prompting.
    ordinary = str(ext / "d.txt")
    with session_ctx.use_session(ctx):
        ok2, msg2 = security.request_permission(
            category=security.CAT_EXTERNAL_DELETE,
            action_summary="Delete external path",
            detail=ordinary,
            key=ordinary,
            target_path=ordinary,
            two_step=True,
            one_shot=True,
            hard_denied=True,
            zero_override=True,
            override_allowed=False)
    assert ok2 is False
    assert "protected" in msg2.lower()
    assert not broker.pending()


def test_symlink_escape_refused_for_move_and_delete(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.txt").write_text("secret\n", encoding="utf-8")
    link = ext / "link"
    _symlink(outside, link)
    idx = _index(proj)
    cfg = Config()

    # A move through a symlinked component is refused.
    res = tools._external_move_run(idx, cfg, str(link / "f.txt"),
                                   str(ext / "dst.txt"))
    assert res["ok"] is False
    assert "symlink" in res["message"].lower()
    assert (outside / "f.txt").exists()

    # A move whose source itself is a symlink is refused.
    res2 = tools._external_move_run(idx, cfg, str(link),
                                    str(tmp_path / "elsewhere.txt"))
    assert res2["ok"] is False
    assert link.is_symlink()

    # A delete through/onto a symlink is refused; the link survives.
    res3 = tools._external_delete_run(idx, cfg, str(link))
    assert res3["ok"] is False
    assert link.is_symlink()
    assert (outside / "f.txt").exists()


# --------------------------------------------------------------------------- #
# 5. taint quarantine & unattended refusal                                    #
# --------------------------------------------------------------------------- #

def test_taint_quarantine_refuses_move_and_delete_without_prompt(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj, ext = _project_and_external(tmp_path)
    src = ext / "a.txt"
    src.write_bytes(b"x")
    idx = _index(proj)
    cfg = Config()
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        ctx.taint.quarantined = True
        # Even a stale cached run grant must never auto-approve a one-shot
        # category under taint quarantine.
        broker._run_grants.add((security.CAT_EXTERNAL_MOVE, str(src)))
        res = tools._external_move_run(idx, cfg, str(src),
                                       str(ext / "dst.txt"))
        assert res["ok"] is False
        assert "quarantin" in res["message"].lower() \
            or "taint" in res["message"].lower()
        assert not broker.pending(), "a quarantined turn prompted instead"
        assert src.exists()

        res2 = tools._external_delete_run(idx, cfg, str(src))
        assert res2["ok"] is False
        assert not broker.pending()
        assert src.exists()

        # The broker itself refuses the one-shot categories outright under
        # taint quarantine (no prompt, no auto-approve).
        ok, msg = broker.request({
            "category": security.CAT_EXTERNAL_MOVE,
            "key": str(src), "detail": str(src),
            "two_step": True, "one_shot": True,
            "targets": [{"src": str(src), "dst": str(ext / "dst.txt")}]})
        assert ok is False
        assert not broker.pending()
        # And the injected grant was never honoured.
        assert src.exists()


def test_unattended_run_refuses_move_and_delete(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    proj, ext = _project_and_external(tmp_path)
    src = ext / "a.txt"
    src.write_bytes(b"x")
    idx = _index(proj)

    # cfg._unattended (goal loop / campaign / headless) refuses both.
    cfg = Config()
    cfg._unattended = True
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        res = tools._external_move_run(idx, cfg, str(src),
                                       str(ext / "dst.txt"))
        assert res["ok"] is False
        assert "unattended" in res["message"].lower()
        assert not broker.pending()
        res2 = tools._external_delete_run(idx, cfg, str(src))
        assert res2["ok"] is False
        assert "unattended" in res2["message"].lower()
        assert not broker.pending()
    assert src.exists()

    # approval_policy == "never" is an explicit headless refusal.
    cfg_never = Config()
    cfg_never.approval_policy = "never"
    broker2 = security.SessionPermissionBroker("s2", interactive=True,
                                               timeout_s=2.0)
    ctx2 = session_ctx.SessionContext(session_id="s2", root=proj,
                                      permission_broker=broker2)
    with session_ctx.use_session(ctx2):
        res3 = tools._external_move_run(idx, cfg_never, str(src),
                                        str(ext / "dst.txt"))
        assert res3["ok"] is False
        assert "unattended" in res3["message"].lower()
        assert not broker2.pending()

    # A non-interactive broker (daemon/subagent/headless) also refuses.
    broker3 = security.SessionPermissionBroker("s3", interactive=False)
    ctx3 = session_ctx.SessionContext(session_id="s3", root=proj,
                                      permission_broker=broker3)
    with session_ctx.use_session(ctx3):
        res4 = tools._external_move_run(idx, Config(), str(src),
                                        str(ext / "dst.txt"))
        assert res4["ok"] is False
        assert not broker3.pending()
    assert src.exists()


# --------------------------------------------------------------------------- #
# 6. CLI two-step gate                                                        #
# --------------------------------------------------------------------------- #

def test_cli_two_step_enter_and_eof_default_keep_blocked(monkeypatch,
                                                         capsys):
    broker = cli_dispatch._CliTtyBroker(Config())
    targets = [{"src": str(Path.home() / "ext" / "a.txt"),
                "dst": str(Path.home() / "bkp" / "moved.txt"),
                "size": 10, "is_dir": False}]

    # A bare Enter keeps the action blocked (step 2 never shown).
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n"))
    allowed, msg = broker(_ext_info("external_move", targets))
    assert allowed is False
    assert msg == security.DENIED_MESSAGE
    captured = capsys.readouterr()
    err = captured.err
    assert "BLOCKED BY DEFAULT" in err
    assert "1 item(s)" in err
    assert "10 bytes" in err
    assert "a.txt" in err
    assert "Approve ONE" not in err + captured.out

    # EOF at step 1 fails closed with the interactive-capability refusal.
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    allowed2, msg2 = broker(_ext_info("external_move", targets))
    assert allowed2 is False
    assert msg2.startswith(security.DENIED_MESSAGE)
    assert "stdin unavailable" in msg2

    # A closed stdin also fails closed immediately.
    closed = io.StringIO("")
    closed.close()
    monkeypatch.setattr(sys, "stdin", closed)
    allowed3, msg3 = broker(_ext_info("external_delete", targets))
    assert allowed3 is False
    assert "closed" in msg3.lower() or "denied" in msg3.lower()


def test_cli_two_step_review_then_deny_shows_preview(monkeypatch, capsys):
    broker = cli_dispatch._CliTtyBroker(Config())
    targets = [{"src": "/ext/a.txt", "dst": "/bkp/moved.txt", "size": 10,
                "is_dir": False}]
    monkeypatch.setattr(sys, "stdin", io.StringIO("r\nn\n"))
    allowed, msg = broker(_ext_info("external_move", targets))
    assert allowed is False
    assert msg == security.DENIED_MESSAGE
    captured = capsys.readouterr()
    err = captured.err
    assert "Broker preview" in err
    assert "/ext/a.txt -> /bkp/moved.txt" in err
    assert "/undo can reverse this after it runs." in err
    # The one-shot approval prompt (input() writes it to stdout) offers
    # ONLY y/N — no persistent approval tier is ever presented.
    prompt_text = captured.out
    assert "Approve ONE-TIME Move" in prompt_text
    assert "[y/N]" in prompt_text
    assert "Always Allow" not in err + prompt_text
    assert "wildcard" not in (err + prompt_text).lower()
    assert "Allow for Session" not in err + prompt_text


def test_cli_two_step_review_then_approve_once(monkeypatch, capsys):
    broker = cli_dispatch._CliTtyBroker(Config())
    targets = [{"src": "/ext/a.txt", "dst": "/bkp/moved.txt", "size": 10,
                "is_dir": False}]
    monkeypatch.setattr(sys, "stdin", io.StringIO("r\ny\n"))
    allowed, msg = broker(_ext_info("external_move", targets))
    assert allowed is True
    assert "Allowed once" in msg
    captured = capsys.readouterr()
    assert "Broker preview" in captured.err
    assert "Approve ONE-TIME Move" in captured.out

    # Delete: one-shot approval + the exact permanent warning when marked.
    del_targets = [{"path": "/ext/gone.txt", "size": 20, "is_dir": False}]
    capsys.readouterr()
    monkeypatch.setattr(sys, "stdin", io.StringIO("r\ny\n"))
    allowed2, msg2 = broker(_ext_info("external_delete", del_targets))
    assert allowed2 is True
    assert "Allowed once" in msg2
    captured2 = capsys.readouterr()
    assert "Approve ONE-SHOT Delete" in captured2.out
    assert PERMANENT_WARNING in captured2.err

    # A reversible delete shows the /undo hint instead.
    capsys.readouterr()
    monkeypatch.setattr(sys, "stdin", io.StringIO("r\ny\n"))
    rev = _ext_info("external_delete", del_targets, permanent_delete=False,
                    warning="", undo_available=True)
    allowed3, _msg3 = broker(rev)
    assert allowed3 is True
    assert "/undo can reverse this after it runs." in capsys.readouterr().err


def test_cli_two_step_step2_eof_denies(monkeypatch, capsys):
    broker = cli_dispatch._CliTtyBroker(Config())
    targets = [{"src": "/ext/a.txt", "dst": "/bkp/moved.txt", "size": 10,
                "is_dir": False}]
    monkeypatch.setattr(sys, "stdin", io.StringIO("r\n"))
    allowed, msg = broker(_ext_info("external_move", targets))
    assert allowed is False
    assert msg == security.DENIED_MESSAGE
    assert "Broker preview" in capsys.readouterr().err


@pytest.mark.parametrize("marker", [
    {"target_path": str(Path.home() / ".ssh" / "config")},
    {"hard_denied": True},
    {"zero_override": True},
    {"denylist_hits": [str(Path.home() / ".gnupg")]},
])
def test_cli_hard_denied_zero_override(monkeypatch, capsys, marker):
    broker = cli_dispatch._CliTtyBroker(Config())
    targets = [{"src": "/ext/a.txt", "dst": "/bkp/moved.txt", "size": 10,
                "is_dir": False}]
    stdin = io.StringIO("y\ny\n")
    monkeypatch.setattr(sys, "stdin", stdin)
    allowed, msg = broker(_ext_info("external_move", targets, **marker))
    assert allowed is False
    assert "protected system path" in msg.lower()
    captured = capsys.readouterr()
    err = captured.err
    assert "Permission refused" in err
    assert "cannot be overridden" in err
    assert "Approve ONE" not in err + captured.out
    assert "Review External" not in err + captured.out
    # The refusal happens BEFORE any prompt: stdin was never consumed.
    assert stdin.getvalue() == "y\ny\n"


# --------------------------------------------------------------------------- #
# 7. GUI two-step gate & Git depth route                                      #
# --------------------------------------------------------------------------- #

def _run_with_gui_decision(state, info: dict, decision: str,
                           timeout: float = 5.0):
    import contextvars
    out: dict[tuple[bool, str]] = {}
    ctx_copy = contextvars.copy_context()

    def run():
        out["res"] = ctx_copy.run(state.request_permission, info)

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + timeout
    while state.pending_permission is None and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = dict(state.pending_permission or {})
    assert pending, "GUI state did not expose pending_permission"
    ok, detail = state.decide_permission(pending["id"], decision)
    assert ok is True, detail
    t.join(timeout)
    assert not t.is_alive()
    return out["res"], pending


def test_gui_state_ext_move_payload_and_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    state = gui_core.State("test-gui-ext-move-9c", load_global_threads=False)
    state.root = proj

    targets = [{"src": str(tmp_path / "ext" / "a.log"),
                "dst": str(tmp_path / "bkp" / "a.log"), "size": 4096,
                "is_dir": False}]
    info = _ext_info("external_move", targets)

    res, pending = _run_with_gui_decision(state, info, "allow_once")
    assert res == (True, "")
    assert pending["two_step"] is True
    assert pending["one_shot"] is True
    assert pending["operation"] == "move"
    assert pending["targets"] == targets
    assert pending["canonical_paths"] == [targets[0]["src"]]
    assert pending["item_count"] == 1
    assert pending["total_size"] == 4096
    assert pending["undo_available"] is True
    assert pending["permanent_delete"] is False
    assert pending["warning"] == ""
    assert pending["hard_denied"] is False
    assert pending["override_allowed"] is True

    # Strictly one-shot: no session/run grant is ever created.
    assert not any(cat == security.CAT_EXTERNAL_MOVE
                   for cat, _k in list(state.session_allow)
                   + list(state.run_allow))

    # Crafted session/always decisions fail closed with no grant.
    res2, _ = _run_with_gui_decision(state, info, "allow_session")
    assert res2[0] is False
    res3, _ = _run_with_gui_decision(state, info, "allow_always")
    assert res3[0] is False
    assert not any(cat == security.CAT_EXTERNAL_MOVE
                   for cat, _k in list(state.session_allow)
                   + list(state.run_allow))

    # A hard-denylisted payload (zero override) refuses even allow_once.
    hard = _ext_info("external_move", targets, zero_override=True,
                     always_allow_block_reason="SSH keys/config")
    res4, _ = _run_with_gui_decision(state, hard, "allow_once")
    assert res4[0] is False


def test_gui_git_depth_route_read_only(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    root = _repo(tmp_path)
    monkeypatch.setattr(gui_core.STATE, "root", root)
    monkeypatch.setattr(gui_core.STATE, "cfg", None)
    code, payload = gui_server.GET_ROUTES["/api/git/depth"]({})
    assert code == 200
    assert payload["ok"] is True
    assert payload["root"] == str(root)
    signing = payload["signing"]
    assert isinstance(signing, dict)
    assert signing["format"] in ("openpgp", "ssh", "x509")
    assert isinstance(signing["enabled"], bool)
    assert payload["submodules"] == []
    lfs = payload["lfs"]
    assert isinstance(lfs, dict)
    assert isinstance(lfs["available"], bool)
    # The depth route never mutates: the repo is still clean.
    status = _git(root, "status", "--porcelain")
    assert status.stdout == ""


# --------------------------------------------------------------------------- #
# 8. TUI two-step gate                                                        #
# --------------------------------------------------------------------------- #

def test_tui_ext_move_two_step_default_block_then_explicit_one_shot(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    targets = [{"src": str(tmp_path / "ext" / "a"),
                "dst": str(tmp_path / "bkp" / "a"), "size": 4096,
                "is_dir": True}]

    # Enter/EOF at step 1 keeps the action blocked; step 2 never shown.
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO(""), stdout=out)
    try:
        allowed, _msg = sess._permission_hook(
            _ext_info("external_move", targets))
        assert allowed is False
        rendered = out.getvalue()
        assert "Approve One-Time Move" not in rendered
        assert "Keep Blocked" in rendered
    finally:
        sess.close()

    # Explicit review then n at step 2: still blocked, no grants.
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO("r\nn\n"), stdout=out)
    try:
        allowed, _msg = sess._permission_hook(
            _ext_info("external_move", targets))
        assert allowed is False
        assert "Approve One-Time Move" in out.getvalue()
        assert not sess._session_allows and not sess._run_allows
    finally:
        sess.close()

    # Explicit review then y: one-shot approval, exact pair + /undo hint,
    # and NO grant caching of any kind.
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO("r\ny\n"), stdout=out)
    try:
        allowed, msg = sess._permission_hook(
            _ext_info("external_move", targets))
        assert allowed is True
        assert "Allowed once" in msg
        rendered = re.sub(r"\s+", " ", out.getvalue())
        assert "Approve One-Time Move" in rendered
        # The renderer wraps long paths (e.g. macOS pytest tmpdirs) with a
        # continuation indent; compare ignoring whitespace so the canonical
        # src -> dst pair must still be present in full.
        pair = f"{targets[0]['src']} -> {targets[0]['dst']}"
        assert re.sub(r"\s+", "", pair) in re.sub(r"\s+", "", out.getvalue())
        assert "/undo" in rendered
        assert not sess._session_allows and not sess._run_allows
        assert not sess._external_write_allows
    finally:
        sess.close()

    # EOF at step 2 keeps the action blocked.
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO("r\n"), stdout=out)
    try:
        allowed, _msg = sess._permission_hook(
            _ext_info("external_move", targets))
        assert allowed is False
    finally:
        sess.close()

    # Hard-denylisted payload (backend marker): zero override — the [y]
    # approve option is never offered.
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO("r\ny\n"), stdout=out)
    try:
        allowed, _msg = sess._permission_hook(
            _ext_info("external_move", targets, hard_denied=True,
                      always_allow_block_reason="SSH keys/config"))
        assert allowed is False
        rendered = out.getvalue()
        assert "Approve One-Time Move" not in rendered
        assert "no override" in rendered
        assert not sess._session_allows
    finally:
        sess.close()


def test_tui_ext_delete_permanent_warning_rendered(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    targets = [{"path": str(tmp_path / "ext" / "gone.txt"), "size": 99999999,
                "is_dir": False}]
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO("r\ny\n"), stdout=out)
    try:
        allowed, _msg = sess._permission_hook(
            _ext_info("external_delete", targets, undo_available=False))
        assert allowed is True
        rendered = re.sub(r"\s+", " ", out.getvalue())
        assert "Permanent delete" in rendered
        assert "/undo" in rendered
    finally:
        sess.close()


# --------------------------------------------------------------------------- #
# 9. GUI static assets & locale key coverage                                  #
# --------------------------------------------------------------------------- #

def test_gui_static_ext_two_step_and_git_depth_assets():
    perm_js = (REPO / "pedacito" / "gui" / "static" / "views"
               / "permission.js").read_text(encoding="utf-8")
    review_js = (REPO / "pedacito" / "gui" / "static" / "views"
                 / "review.js").read_text(encoding="utf-8")
    css = (REPO / "pedacito" / "gui" / "static" / "styles"
           / "components.css").read_text(encoding="utf-8")

    # The two-step gate offers ONLY deny / allow_once: no session, project,
    # always or wildcard tier, and Y/S/P shortcuts are inert by design.
    broker_slice = perm_js[perm_js.index("function showExtBrokerModal("):
                           perm_js.index("function showPermissionModal(")]
    assert "if (decision !== 'deny' && decision !== 'allow_once') return;" \
        in broker_slice
    assert "'allow_session'" not in broker_slice
    assert "'allow_always'" not in broker_slice
    assert "'allow_project'" not in broker_slice
    assert "Y / S / P are intentionally inert" in perm_js
    assert "extBrokerHardDenied" in perm_js
    assert "primaryBtn && primaryBtn.focus" in perm_js.replace("\n", " ") \
        or "primaryBtn.focus" in perm_js
    assert "gui.perm.ext.keep_blocked" in perm_js
    assert "gui.perm.ext.review_move" in perm_js
    assert "gui.perm.ext.review_delete" in perm_js
    assert "gui.perm.ext.approve_move" in perm_js
    assert "gui.perm.ext.approve_delete" in perm_js

    # Git depth panel: read-only signing/submodule/LFS rows + DCO/signing
    # commit controls, all served by GET /api/git/depth.
    for needle in (
        "function gitDepthPanel(",
        "/api/git/depth",
        "gui.git.signing_status",
        "gui.git.signing_available",
        "gui.git.submodules",
        "gui.git.lfs_on",
        "gui.git.lfs_off",
        "gui.git.signoff",
        "gui.git.signoff_title",
        "gui.git.signing_none",
        "gui.git.signing_gpg",
        "gui.git.signing_ssh",
        "id: 'gitSignoff'",
        "signoff: !!signoff.checked",
        "signing: String(signing.value || '') || null",
    ):
        assert needle in review_js, f"views/review.js missing {needle!r}"

    for cls in (".pb-external_move", ".pb-external_delete",
                ".perm-ext-targets", ".perm-ext-warning", ".perm-caution"):
        assert cls in css, f"styles/components.css missing {cls!r}"


def test_new_i18n_keys_present_in_all_seven_locales():
    sources = [
        REPO / "pedacito" / "gui" / "static" / "views" / "permission.js",
        REPO / "pedacito" / "gui" / "static" / "views" / "review.js",
        REPO / "pedacito" / "tui" / "session.py",
    ]
    pattern = re.compile(
        r"['\"]((?:gui\.perm\.ext\.[A-Za-z0-9_.]+"
        r"|gui\.git\.[A-Za-z0-9_.]+"
        r"|tui\.ext\.[A-Za-z0-9_.]+"
        r"|gui\.perm\.external_(?:move|delete)))['\"]")
    used: set[str] = set()
    for src in sources:
        used.update(pattern.findall(src.read_text(encoding="utf-8")))
    assert used, "no WP-9906B i18n keys found in the UI sources"
    # Every key the UI references exists in every shipped locale.
    for code in UI_CODES:
        catalog = _catalog(code)
        missing = used - set(catalog)
        assert not missing, f"{code}.json missing keys: {sorted(missing)}"
    en = _catalog("en")
    # The exact permanent-warning strings stay English-exact in en.json.
    assert en["gui.perm.ext.permanent"] == PERMANENT_WARNING
    assert en["tui.ext.permanent"] == PERMANENT_WARNING
    # Placeholders match the code's named parameters.
    assert "{count}" in en["gui.perm.ext.items"]
    assert "{size}" in en["gui.perm.ext.total_size"]
    assert "{why}" in en["gui.perm.ext.refusal"]
    assert "{op}" in en["tui.ext.blocked_note"]
    assert "{status}" in en["gui.git.signing_status"]


# --------------------------------------------------------------------------- #
# 10. shell sandbox stays 100% locked                                         #
# --------------------------------------------------------------------------- #

def test_shell_sandbox_plumbing_untouched_by_ext_broker():
    # External move/delete is a Python-brokered pipeline ONLY: the shell
    # sandbox modules never learn about these categories, so no confinement
    # hole can exist through them.
    sandbox_src = (REPO / "pedacito" / "sandbox.py").read_text(encoding="utf-8")
    isolation_src = (REPO / "pedacito" / "isolation.py").read_text(
        encoding="utf-8")
    for name, src in (("sandbox.py", sandbox_src),
                      ("isolation.py", isolation_src)):
        assert "external_move" not in src, name
        assert "external_delete" not in src, name


def test_bwrap_workspace_write_binds_only_the_root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    args = sandbox._bwrap_args(root, False, [], mode="workspace-write")
    # With no extra_rw, the ONLY writable bind mount is the project root:
    # everything else is ro-bind/tmpfs/dev-null (never an out-of-tree hole).
    for i, arg in enumerate(args):
        if arg == "--bind" and i + 1 < len(args):
            assert Path(args[i + 1]) == root, args[i + 1]


def _var_tmp_scratch() -> Path | None:
    if not os.access("/var/tmp", os.W_OK):
        return None
    scratch = Path("/var/tmp") / f"pedacito-wp9906b-{os.getpid()}-{time.time_ns()}"
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch


def _bwrap_can_start() -> bool:
    if shutil.which("bwrap") is None:
        return False
    try:
        r = subprocess.run(
            ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc",
             "/proc", "--tmpfs", "/tmp", "--", "/bin/true"],
            capture_output=True, timeout=30)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="Linux-only live bwrap confinement test")
def test_bwrap_live_blocks_out_of_tree_rm_and_mv(tmp_path, monkeypatch):
    if not _bwrap_can_start():
        pytest.skip("bwrap cannot start on this host (no user namespaces)")
    scratch = _var_tmp_scratch()
    if scratch is None:
        pytest.skip("/var/tmp not writable for the live confinement probe")
    target = scratch / "keep.txt"
    target.write_text("keep\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    root = tmp_path / "proj"
    root.mkdir()
    try:
        # `rm -rf` of an out-of-tree file inside the workspace-write shell
        # sandbox fails (read-only mount) and the file survives.
        rm_args = sandbox._bwrap_args(root, False, [], mode="workspace-write") \
            + ["sh", "-c", f"rm -f {target}"]
        r = subprocess.run(rm_args, capture_output=True, timeout=60)
        assert r.returncode != 0, "out-of-tree rm succeeded inside bwrap!"
        assert target.exists(), "out-of-tree file was deleted!"

        # `mv` of the out-of-tree file away from its tree also fails: the
        # source can never be removed or relocated out-of-tree (the copy
        # INTO the writable workspace may land, but the source survives, so
        # no out-of-tree delete/move ever succeeds).
        mv_args = sandbox._bwrap_args(root, False, [], mode="workspace-write") \
            + ["sh", "-c", f"mv {target} {root / 'stolen.txt'}"]
        r2 = subprocess.run(mv_args, capture_output=True, timeout=60)
        assert r2.returncode != 0, "out-of-tree mv succeeded inside bwrap!"
        assert target.exists(), "out-of-tree file was moved!"
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


@pytest.mark.skipif(not sys.platform.startswith("linux")
                    or sandbox_linux.landlock_abi_version() < 1,
                    reason="Linux-only live Landlock confinement test")
def test_landlock_live_blocks_out_of_tree_remove(tmp_path):
    ok, why = sandbox_linux.probe()
    if not ok:
        pytest.skip(f"Landlock cannot start here: {why}")
    scratch = _var_tmp_scratch()
    if scratch is None:
        pytest.skip("/var/tmp not writable for the live confinement probe")
    target = scratch / "keep.txt"
    target.write_text("keep\n", encoding="utf-8")
    root = tmp_path / "proj"
    root.mkdir()
    try:
        argv = sandbox_linux.build_wrapper_argv(
            [sys.executable, "-c",
             "import os, sys; os.remove(sys.argv[1])", str(target)],
            root=root, mode="workspace-write", extra_rw=[], guarded=(),
            network=False)
        r = subprocess.run(argv, capture_output=True, timeout=60)
        assert r.returncode != 0, \
            "out-of-tree remove succeeded inside Landlock!"
        assert target.exists(), "out-of-tree file was removed!"
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def test_sandbox_win_perf_helpers_pure():
    hints = getattr(sandbox_win, "_STAT_HINTS", None)
    assert hints is not None
    existing = getattr(hints, "by_path", None)
    if existing:
        existing.clear()
    st = os.stat_result((0o100644, 4242, 0, 1, 0, 0, 100, 0,
                         1_000_000_000, 1_000_000_000))
    sandbox_win._remember_stat_hint("/tmp/x/y", st)
    assert sandbox_win._pop_stat_hint("/tmp/x/y") is st
    assert sandbox_win._pop_stat_hint("/tmp/x/y") is None
    sandbox_win._remember_stat_hint("/tmp/x/z", None)  # no-op, never raises
    st2 = os.stat_result((0o100644, 99, 0, 1, 0, 0, 1, 0, 5, 5))
    sandbox_win._remember_stat_hint("/tmp/x/w", st2)
    key = sandbox_win._label_cache_key("/tmp/x/w")
    assert key[0] == os.path.normcase("/tmp/x/w")
    assert key[1] == 99  # the cached identity is consumed into the key
    # With the hint popped, a missing file yields the (key, None, None) key.
    assert sandbox_win._label_cache_key("/tmp/x/w") == \
        (os.path.normcase("/tmp/x/w"), None, None)


# --------------------------------------------------------------------------- #
# 11. Git depth: W024 LFS, DCO, signing, submodules                           #
# --------------------------------------------------------------------------- #

_LFS_POINTER = ("version https://git-lfs.github.com/spec/v1\n"
                "oid sha256:" + "ab" * 32 + "\nsize 12345\n")


def test_w024_lfs_pointer_detection_preservation_and_honest_status(
        tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    root = _repo(tmp_path)
    (root / "model.bin").write_text(_LFS_POINTER, encoding="utf-8")
    (root / "notes.md").write_text("# hi\n", encoding="utf-8")

    assert fileio.is_git_lfs_pointer(root / "model.bin") is True
    assert fileio.is_git_lfs_pointer(root / "notes.md") is False
    assert gitops.lfs_pointer_files(root) == ["model.bin"]
    assert gitops.lfs_pointer_files(
        root, paths=["model.bin", "notes.md"]) == ["model.bin"]
    assert gitops.lfs_pointer_files(
        [root / "model.bin", root / "notes.md"]) == [str(root / "model.bin")]

    # The read-only helpers never rewrite pointer bytes (W024 preservation).
    gitops.lfs_pointer_files(root)
    gitops.lfs_status(root)
    assert (root / "model.bin").read_text(encoding="utf-8") == _LFS_POINTER

    # Honest "unavailable" when `git lfs` is missing (simulated on any host).
    real_git = gitops._git

    def fake_git_missing(resolved, *args, **kwargs):
        if tuple(args[:2]) == ("lfs", "version"):
            return subprocess.CompletedProcess(
                list(args), 128, "", "git: 'lfs' is not a git command.")
        return real_git(resolved, *args, **kwargs)

    monkeypatch.setattr(gitops, "_git", fake_git_missing)
    status = gitops.lfs_status(root)
    assert status["ok"] is True
    assert status["available"] is False
    assert status["installed"] is False
    assert status["version"] == ""
    assert "not installed" in status["reason"]
    assert status["pointer_files"] == ["model.bin"]
    with pytest.raises(gitops.GitOpsError):
        gitops.lfs_track(root, "*.bin")

    # Honest "available" with a version parsed from `git lfs version`.
    def fake_git_present(resolved, *args, **kwargs):
        if tuple(args[:2]) == ("lfs", "version"):
            return subprocess.CompletedProcess(
                list(args), 0, "git-lfs/3.5.1 (GitHub)\n", "")
        return real_git(resolved, *args, **kwargs)

    monkeypatch.setattr(gitops, "_git", fake_git_present)
    status2 = gitops.lfs_status(root)
    assert status2["available"] is True
    assert status2["version"] == "3.5.1"
    assert status2["pointer_files"] == ["model.bin"]

    # Unsafe LFS patterns are refused before any git invocation.
    for bad in (["-z"], ["../escape"], ["/absolute"], [""], ["a\nb"]):
        with pytest.raises(gitops.GitOpsError):
            gitops._lfs_patterns(bad)


def test_create_commit_signoff_adds_dco_trailer(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    root = _repo(tmp_path)
    (root / "f.txt").write_text("hello\n", encoding="utf-8")
    gitops.stage_files(root, ["f.txt"])
    res = gitops.create_commit(root, "feat: demo", signoff=True)
    assert res["ok"] is True
    assert res["signoff"] is True
    assert res["signed_off_by"] == "Pedacito Test <test@example.com>"
    log = _git(root, "log", "-1", "--format=%B")
    assert "Signed-off-by: Pedacito Test <test@example.com>" in log.stdout

    # Without --signoff there is no trailer.
    (root / "g.txt").write_text("second\n", encoding="utf-8")
    gitops.stage_files(root, ["g.txt"])
    res2 = gitops.create_commit(root, "feat: plain")
    assert res2["signoff"] is False
    log2 = _git(root, "log", "-1", "--format=%B")
    assert "Signed-off-by" not in log2.stdout


def test_commit_signing_status_reports_config_honestly(tmp_path,
                                                       monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    root = _repo(tmp_path)
    status = gitops.commit_signing_status(root)
    assert status["ok"] is True
    assert status["format"] in ("openpgp", "ssh", "x509")
    assert status["enabled"] is False

    key = tmp_path / "ssh_key.pub"
    key.write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
    key_arg = str(key)
    assert _git(root, "config", "gpg.format", "ssh").returncode == 0
    assert _git(root, "config", "user.signingkey", key_arg).returncode == 0
    monkeypatch.setattr(gitops, "_program_available", lambda prog: True)
    status2 = gitops.commit_signing_status(root)
    assert status2["format"] == "ssh"
    assert status2["key_exists"] is True

    # A missing signing key file is reported honestly (never faked).
    missing_key_arg = str(tmp_path / "missing_key")
    assert _git(root, "config", "user.signingkey",
                missing_key_arg).returncode == 0
    status3 = gitops.commit_signing_status(root)
    assert status3["key_exists"] is False
    assert "not found" in status3["reason"]

    # commit.gpgsign flips `enabled`.
    assert _git(root, "config", "commit.gpgsign", "true").returncode == 0
    status4 = gitops.commit_signing_status(root)
    assert status4["enabled"] is True


def test_create_commit_signing_refusals(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    root = _repo(tmp_path)
    # Method mismatch: the repo uses openpgp but SSH signing was requested.
    with pytest.raises(gitops.GitOpsError, match="gpg.format"):
        gitops.create_commit(root, "feat: x", signing="ssh")

    # SSH requested but the signing program is unavailable: refused.
    assert _git(root, "config", "gpg.format", "ssh").returncode == 0
    monkeypatch.setattr(gitops, "_program_available", lambda prog: False)
    with pytest.raises(gitops.GitOpsError,
                       match="SSH commit signing is unavailable"):
        gitops.create_commit(root, "feat: x", signing="ssh")

    # GPG unavailable: refused too (fresh openpgp repo).
    root2 = _repo(tmp_path, name="repo2")
    with pytest.raises(gitops.GitOpsError,
                       match="GPG commit signing is unavailable"):
        gitops.create_commit(root2, "feat: x", signing="gpg")


def test_resolve_commit_signing_mocked_success(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    root = _repo(tmp_path)
    key = tmp_path / "k"
    key.write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
    key_arg = str(key)
    assert _git(root, "config", "gpg.format", "ssh").returncode == 0
    assert _git(root, "config", "user.signingkey", key_arg).returncode == 0
    monkeypatch.setattr(gitops, "_program_available", lambda prog: True)
    want, key_arg, method, status = gitops._resolve_commit_signing(
        root, "ssh", None)
    assert want is True
    assert method == "ssh"
    assert key_arg == ""
    assert status["format"] == "ssh"
    want2, _k2, method2, _s2 = gitops._resolve_commit_signing(root, True, None)
    assert want2 is True and method2 == "ssh"


@pytest.mark.skipif(shutil.which("ssh-keygen") is None
                    or shutil.which("git") is None,
                    reason="ssh-keygen/git not installed")
def test_create_commit_real_ssh_signing(tmp_path):
    root = _repo(tmp_path)
    key = tmp_path / "id_ed25519"
    r = subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f",
                        str(key), "-q"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=30)
    assert r.returncode == 0, r.stderr
    for args in (("gpg.format", "ssh"),
                 ("gpg.ssh.program", shutil.which("ssh-keygen")),
                 ("user.signingkey", str(key)),
                 ("commit.gpgsign", "true")):
        assert _git(root, "config", *args).returncode == 0
    (root / "f.txt").write_text("hi\n", encoding="utf-8")
    gitops.stage_files(root, ["f.txt"])
    res = gitops.create_commit(root, "feat: signed", signing="ssh")
    assert res["ok"] is True
    assert res["signed"] is True
    assert res["signing_method"] == "ssh"
    # A real SSH signature is present and cryptographically valid. Git
    # requires gpg.ssh.allowedSignersFile for SSH signature verification,
    # so register the fresh public key first (trust level is irrelevant
    # here; only signature validity is asserted).
    pub_line = key.with_suffix(".pub").read_text(encoding="utf-8").split()
    assert len(pub_line) >= 2
    # allowed_signers format: `principals keytype base64key` (the ssh-keygen
    # comment is the natural principal; a mismatch only lowers trust, never
    # signature validity).
    principal = pub_line[2] if len(pub_line) > 2 else "test@example.com"
    allowed = tmp_path / "allowed_signers"
    allowed.write_text(f"{principal} {pub_line[0]} {pub_line[1]}\n",
                       encoding="utf-8")
    allowed_arg = str(allowed)
    assert _git(root, "config", "gpg.ssh.allowedSignersFile",
                allowed_arg).returncode == 0
    show = _git(root, "log", "-1", "--show-signature")
    assert "Good" in show.stdout and "signature" in show.stdout.lower(), \
        show.stdout + show.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_submodule_add_init_status_disposable_repo(tmp_path):
    src = _repo(tmp_path / "src", name="source")
    main = _repo(tmp_path / "main", name="main")

    res = gitops.submodule_add(main, str(src), "sub")
    assert res["ok"] is True
    assert res["path"] == "sub"
    rows = gitops.list_submodules(main)
    assert rows and rows[0]["path"] == "sub"

    init = gitops.submodule_init(main)
    assert init["ok"] is True
    assert (main / "sub" / "README.md").is_file()

    status = gitops.submodule_status(main)
    assert status["ok"] is True
    assert any(row["initialized"] for row in status["submodules"])

    # Unsafe submodule URLs/names are refused before any git invocation.
    with pytest.raises(gitops.GitOpsError):
        gitops.submodule_add(main, "https://user:pass@example.com/x.git",
                             "s2")
    with pytest.raises(gitops.GitOpsError):
        gitops.submodule_add(main, "--upload-pack=evil", "s3")
    with pytest.raises(gitops.GitOpsError):
        gitops.submodule_add(main, str(tmp_path / "missing_dir"), "s4")


# --------------------------------------------------------------------------- #
# 12. pinned packages                                                         #
# --------------------------------------------------------------------------- #

def _package(path: Path, *, name: str = "sample") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "pedacito-package.toml").write_text(
        f'schema_version = 1\nname = "{name}"\nversion = "1.0.0"\n'
        'kind = "command"\ncapabilities = ["prompts"]\n\n'
        '[assets]\ncommands = ["commands"]\n',
        encoding="utf-8",
    )
    commands = path / "commands"
    commands.mkdir(exist_ok=True)
    (commands / "greet.md").write_text("Hello $1\n", encoding="utf-8")
    return path


def test_pinned_packages_verify_fail_closed_and_legacy_lock(tmp_path):
    source = _package(tmp_path / "source")
    store = tmp_path / "store"
    packages.install_package(source, root=store)

    # A legacy lockfile with no pins verifies clean and skips everything.
    legacy = packages.verify_pinned_packages(root=store)
    assert legacy["ok"] is True
    assert legacy["checked"] == 0

    pinned = packages.pin_package("sample", root=store)
    assert pinned["ok"] is True
    assert pinned["pinned"] is True
    assert pinned["version"] == "1.0.0"
    assert len(pinned["sha256"]) == 64

    okres = packages.verify_pinned_packages(root=store)
    assert okres["ok"] is True
    assert okres["checked"] == 1
    assert okres["errors"] == []

    # Tree drift fails closed (sha256 mismatch).
    (store / "sample" / "commands" / "extra.md").write_text("drift\n",
                                                            encoding="utf-8")
    bad = packages.verify_pinned_packages(root=store)
    assert bad["ok"] is False
    assert any("sha256 mismatch" in e for e in bad["errors"])

    # Version drift also fails closed.
    (store / "sample" / "commands" / "extra.md").unlink()
    manifest = store / "sample" / "pedacito-package.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8")
                        .replace('version = "1.0.0"', 'version = "2.0.0"'),
                        encoding="utf-8")
    bad2 = packages.verify_pinned_packages(root=store)
    assert bad2["ok"] is False
    assert any("version mismatch" in e for e in bad2["errors"])

    # Invalid names and uninstalled packages are refused.
    with pytest.raises(ValueError):
        packages.pin_package("not there", root=store)
    with pytest.raises(ValueError):
        packages.pin_package("Bad Name!", root=store)


# --------------------------------------------------------------------------- #
# 13. Apple unified-memory telemetry honesty                                  #
# --------------------------------------------------------------------------- #

_APPLE_SYSCTL = ("hw.memsize: 17179869184\n"
                 "machdep.cpu.brand_string: Apple M3 Pro\n"
                 "hw.optional.arm64: 1\n"
                 "hw.model: Mac14,9\n")


def test_apple_unified_memory_parser_darwin_fixture():
    res = resources.parse_apple_unified_memory(sysctl_text=_APPLE_SYSCTL,
                                               platform="darwin")
    assert res["available"] is True
    assert res["unified_memory"] is True
    assert res["apple_silicon"] is True
    assert res["platform"] == "darwin"
    assert res["total_memory_bytes"] == 17179869184

    # vm_stat extras (page size + free pages) are parsed when present.
    vm = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
          "Pages free:                12345.\n")
    res2 = resources.parse_apple_unified_memory(sysctl_text=_APPLE_SYSCTL,
                                                vm_stat_text=vm,
                                                platform="darwin")
    assert res2["page_size"] == 16384
    assert res2["free_memory_bytes"] == 12345 * 16384

    # system_profiler fallback when sysctl is absent.
    prof = ("Hardware Overview:\n"
            "  Model Name: MacBook Pro\n"
            "  Chip: Apple M2\n"
            "  Memory: 16 GB\n")
    res3 = resources.parse_apple_unified_memory(system_profiler_text=prof,
                                                platform="darwin")
    assert res3["available"] is True
    assert res3["total_memory_bytes"] == 16 * 1024 ** 3
    assert res3["source"] == "system_profiler"

    # A non-Apple Darwin host is honestly "not Apple Silicon".
    intel = ("hw.memsize: 17179869184\n"
             "machdep.cpu.brand_string: Intel(R) Core(TM) i9\n")
    res4 = resources.parse_apple_unified_memory(sysctl_text=intel,
                                                platform="darwin")
    assert res4["apple_silicon"] is False
    assert res4["available"] is False
    assert res4["unified_memory"] is False


def test_apple_unified_memory_unavailable_on_non_darwin(monkeypatch):
    for plat in ("linux", "win32"):
        res = resources.parse_apple_unified_memory(sysctl_text=_APPLE_SYSCTL,
                                                   platform=plat)
        assert res["available"] is False
        assert res["unified_memory"] is False
        assert "darwin" in res["reason"].lower() \
            or "macos" in res["reason"].lower()
    # The detector never shells out on a non-Darwin platform.
    calls: list = []
    monkeypatch.setattr(resources, "_run_text",
                        lambda *a, **k: calls.append(a) or "")
    res2 = resources.detect_apple_unified_memory(platform="linux")
    assert res2["available"] is False
    assert res2["unified_memory"] is False
    assert res2["reason"]
    assert calls == []
    # With explicit text the parse defaults to darwin honestly.
    res3 = resources.detect_apple_unified_memory(sysctl_text=_APPLE_SYSCTL)
    assert res3["available"] is True


# --------------------------------------------------------------------------- #
# 14. CI split: fast tier on dev/*, full matrix elsewhere, macos-15           #
# --------------------------------------------------------------------------- #

def test_ci_workflow_fast_tier_split_and_macos15():
    ci_path = REPO / ".github" / "workflows" / "ci.yml"
    text = ci_path.read_text(encoding="utf-8")
    # WP-91000 restored the full matrix to macos-15; no macos-26 remains.
    assert "macos-15" in text
    assert "macos-26" not in text
    # workflow_dispatch exists with the boolean full_matrix input defaulting
    # to true.
    assert "workflow_dispatch" in text
    m = re.search(r"full_matrix:\s*\n(?:.*\n)*?\s*default:\s*(\S+)", text)
    assert m is not None, "workflow_dispatch full_matrix input not found"
    assert m.group(1).strip() == "true"
    assert "type: boolean" in text
    # The fast-tier job exists and is gated on dev/* pushes.
    assert "test-fast:" in text
    assert "test-fast" in ci_preflight.REQUIRED_JOBS

    try:
        import yaml
    except ImportError:
        pytest.skip("pyyaml not installed")
    data = yaml.safe_load(text)
    jobs = data["jobs"]
    assert "test" in jobs and "test-fast" in jobs
    test_if = str(jobs["test"].get("if") or "")
    fast_if = str(jobs["test-fast"].get("if") or "")
    # Job-level `if` can only use github/needs/vars/inputs (never matrix).
    assert "matrix." not in test_if
    assert "refs/heads/dev/" in test_if
    assert "workflow_dispatch" in test_if
    assert "refs/heads/dev/" in fast_if
    assert "inputs.full_matrix" in fast_if
    # Full matrix: macos-15 only + Python 3.11-3.14.
    combos = ci_preflight._matrix_combinations(jobs["test"]["strategy"]
                                               ["matrix"])
    mac = [c for c in combos if "macos" in str(c.get("os"))]
    assert mac and all(c["os"] == "macos-15" for c in mac)
    pys = {str(c.get("python-version")) for c in combos}
    assert {"3.11", "3.12", "3.13", "3.14"} <= pys
    # Fast tier: Ubuntu 3.12 fast unit shards + Windows 3.12 & macos-15 3.12
    # targeted os_matrix jobs.
    fast_combos = ci_preflight._matrix_combinations(
        jobs["test-fast"]["strategy"]["matrix"])
    assert {c["os"] for c in fast_combos} == {
        "ubuntu-latest", "windows-latest", "macos-15"
    }
    assert {str(c.get("python-version")) for c in fast_combos} == {"3.12"}
    assert {c.get("tier") for c in fast_combos} == {"unit", "os_matrix"}
    assert "pull_request" in fast_if
    assert "schedule" in test_if


def test_ci_preflight_validate_ci_passes_on_repository():
    report = ci_preflight.validate_workflows(REPO)
    assert report["ok"], report["errors"]


def test_no_macos_26_expectations_remain_in_ci_workflows():
    # WP-91000 restored the full matrix to macos-15; no workflow may still
    # expect the retired macos-26 label. (WP-9906B had the mirror-image pin.)
    for wf in sorted((REPO / ".github" / "workflows").glob("*.yml")):
        text = wf.read_text(encoding="utf-8")
        assert "macos-26" not in text, f"{wf.name} still expects macos-26"