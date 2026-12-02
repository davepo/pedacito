"""WP-7007: read-only external path access (``CAT_EXTERNAL_READ``).

The read boundary is widened only deliberately, never silently. These tests pin
the defence-in-depth contract around ``allowed_read_roots``, the live Permission
Broker, directory-scoped grants, symlink containment, overly-broad-root
refusal, the sensitive-file gate and the hard write boundary:

* default refusal without a broker;
* broker approval for a read-only file read, directory listing, ``tool_find``
  and ``tool_grep``;
* directory-scoped ``allow_run`` caching (a second file in the same approved
  folder does not re-prompt);
* untrusted ``.pedacito.toml`` rejection (``allowed_read_roots`` in
  ``EXEC_FIELDS``);
* no auto-approval under ``auto-safe`` / ``auto-classified`` / active taint;
* symlink escape refusal inside an approved external root;
* overly broad root rejection (``/``, drive root, ``Path.home()``);
* ``CAT_SENSITIVE_FILE`` enforcement inside an approved external root;
* hard refusal of ``tool_write`` / ``tool_move`` / ``tool_delete`` /
  ``edits.apply_edits`` outside the project root even when
  ``allowed_read_roots`` names that folder.
"""

from __future__ import annotations

import io
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import config as config_mod  # noqa: E402
from pedacito import edits as edits_mod  # noqa: E402
from pedacito import security, session_ctx, tools  # noqa: E402
from pedacito.config import EXEC_FIELDS, Config  # noqa: E402
from pedacito.index import Index  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

from test_tui import FakeClient  # noqa: E402


def _index(root: Path) -> Index:
    """A minimal in-memory index; external reads bypass it entirely."""
    return Index(root, [])


def _project_and_external(tmp_path: Path) -> tuple[Path, Path]:
    """A project root and a SIBLING external directory (outside the root)."""
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "external"
    ext.mkdir()
    return proj, ext


def _symlink(src: Path, dst: Path) -> None:
    """Create a symlink, skipping on Windows without the SeCreateSymbolicLink
    privilege (``WinError 1314``)."""
    try:
        dst.symlink_to(src)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("unprivileged symlink creation unavailable on Windows")
        raise


def _decide_async(broker, info: dict, decision: str, sid: str,
                  timeout: float = 5.0) -> tuple[bool, str]:
    """Run ``broker.request(info)`` on a worker thread, answer the parked slot
    with ``decision``, and return the request's ``(allowed, message)``."""
    out: dict[str, tuple[bool, str]] = {}

    def run() -> None:
        out["res"] = broker.request(info)

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + timeout
    while not broker.pending() and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = list(broker.pending())
    assert pending, "permission request did not park"
    ok, _ = broker.decide(sid, pending[0]["id"], decision)
    assert ok
    t.join(timeout)
    assert not t.is_alive()
    return out["res"]


# ------------------------------------------------------- default refusal ------

def test_external_read_refused_without_broker(tmp_path):
    security.install_permission_hook(None)
    proj, ext = _project_and_external(tmp_path)
    (ext / "a.txt").write_text("hi\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    assert security.EXTERNAL_READ_DENIED_MESSAGE in tools.tool_read(
        idx, cfg, str(ext / "a.txt"), 1, 0)
    assert security.EXTERNAL_READ_DENIED_MESSAGE in tools.tool_find(
        idx, str(ext), cfg=cfg)
    assert security.EXTERNAL_READ_DENIED_MESSAGE in tools.tool_grep(
        idx, "hi", str(ext), cfg=cfg)


# ------------------------------------------- broker approval (read/list/etc) --

def test_broker_approval_for_read_list_find_grep(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / "a.txt").write_text("hello world\n", encoding="utf-8")
    (ext / "sub").mkdir()
    (ext / "sub" / "b.txt").write_text("needle here\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    seen: list[dict] = []

    def hook(info):
        seen.append(info)
        return True, ""

    security.install_permission_hook(hook)
    try:
        # read-only file slice
        out = tools.tool_read(idx, cfg, str(ext / "a.txt"), 1, 0)
        assert "hello world" in out
        # directory listing (target is a directory)
        out = tools.tool_read(idx, cfg, str(ext), 1, 0)
        assert "a.txt" in out and "sub" in out
        # find: external directory file listing
        out = tools.tool_find(idx, str(ext), cfg=cfg)
        assert "a.txt" in out
        # grep: search the external directory
        out = tools.tool_grep(idx, "needle", str(ext), cfg=cfg)
        assert "b.txt" in out
    finally:
        security.install_permission_hook(None)
    assert seen and all(
        i["category"] == security.CAT_EXTERNAL_READ for i in seen)


def test_broker_denial_redirects(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / "a.txt").write_text("hi\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    security.install_permission_hook(lambda info: (False, security.DENIED_MESSAGE))
    try:
        out = tools.tool_read(idx, cfg, str(ext / "a.txt"), 1, 0)
    finally:
        security.install_permission_hook(None)
    assert security.DENIED_MESSAGE in out


# ------------------------------------------- directory-scoped allow_run ------

def test_broker_directory_scoped_allow_run(tmp_path):
    _proj, ext = _project_and_external(tmp_path)
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ok, _ = _decide_async(broker, {
        "category": security.CAT_EXTERNAL_READ,
        "key": str(ext.resolve()), "detail": str(ext.resolve()),
    }, "allow_run", "s")
    assert ok
    # A path under the granted directory is cached: returns immediately.
    ok2, _ = broker.request({
        "category": security.CAT_EXTERNAL_READ,
        "key": str((ext / "sub" / "f.txt").resolve()),
        "detail": "sub/f.txt",
    })
    assert ok2 is True


def test_directory_scoped_read_does_not_reprompt(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / "a.txt").write_text("one\n", encoding="utf-8")
    (ext / "b.txt").write_text("two\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    out: dict[str, str] = {}
    with session_ctx.use_session(ctx):
        def run():
            with session_ctx.use_session(ctx):
                out["res"] = tools.tool_read(idx, cfg, str(ext / "a.txt"), 1, 0)
        t = threading.Thread(target=run)
        t.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = list(broker.pending())
        assert pending, "first external read did not prompt"
        assert pending[0]["category"] == security.CAT_EXTERNAL_READ
        broker.decide("s", pending[0]["id"], "allow_run")
        t.join(5.0)
        assert not t.is_alive()
        assert "one" in out["res"]
        # Second file in the same folder: covered by the directory grant.
        out2 = tools.tool_read(idx, cfg, str(ext / "b.txt"), 1, 0)
        assert "two" in out2


# ------------------------------------------- untrusted config rejection ------

def test_allowed_read_roots_is_exec_field():
    assert "allowed_read_roots" in EXEC_FIELDS


def test_untrusted_project_config_cannot_set_allowed_read_roots(tmp_path):
    stripped = config_mod._drop_untrusted(
        tmp_path / ".pedacito.toml",
        {"allowed_read_roots": [str(tmp_path / "elsewhere")]},
        tmp_path)
    assert "allowed_read_roots" not in stripped


# ------------------------------------------- never auto-approved --------------

def _request_parks(broker, info: dict, sid: str, timeout: float = 5.0):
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


@pytest.mark.parametrize("policy", ["auto-safe", "auto-classified"])
def test_external_read_never_auto_approved(tmp_path, policy):
    _proj, ext = _project_and_external(tmp_path)
    broker = security.SessionPermissionBroker(
        "s", interactive=True, approval_policy=policy, timeout_s=2.0)
    parked, res = _request_parks(broker, {
        "category": security.CAT_EXTERNAL_READ,
        "key": str(ext.resolve()), "detail": str(ext.resolve()),
        "risk_level": "low",
    }, "s")
    assert parked, f"{policy} auto-approved an external read"
    assert res is not None and res[0] is False


def test_external_read_not_auto_approved_under_taint(tmp_path):
    _proj, ext = _project_and_external(tmp_path)
    broker = security.SessionPermissionBroker(
        "s", interactive=True, approval_policy="auto-safe", timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=tmp_path,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        ctx.taint.quarantined = True
        parked, res = _request_parks(broker, {
            "category": security.CAT_EXTERNAL_READ,
            "key": str(ext.resolve()), "detail": str(ext.resolve()),
            "risk_level": "low",
        }, "s")
        assert parked
        assert res is not None and res[0] is False


# ------------------------------------------- symlink containment --------------

def test_symlink_escape_refused_inside_approved_root(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    _symlink(outside / "secret.txt", ext / "link.txt")

    # Direct containment: the link resolves outside the approved root.
    resolved, matched = security.resolve_external_read_path(
        proj, str(ext / "link.txt"), approved_roots=(ext,))
    assert matched is None

    # The whole tool path refuses it too (no broker -> hard denial).
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_read_roots = (str(ext),)
    out = tools.tool_read(idx, cfg, str(ext / "link.txt"), 1, 0)
    assert security.EXTERNAL_READ_DENIED_MESSAGE in out


def test_symlink_escape_refused_via_mocked_realpath(tmp_path, monkeypatch):
    """Non-skipped cross-platform symlink-escape containment test (runs on Windows too)."""
    import os
    proj, ext = _project_and_external(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_secret = outside / "secret.txt"
    outside_secret.write_text("top-secret\n", encoding="utf-8")
    fake_link = ext / "link.txt"
    fake_link.write_text("placeholder\n", encoding="utf-8")

    real_realpath = os.path.realpath
    target_norm = os.path.normcase(os.path.abspath(str(fake_link)))

    def patched_realpath(p, *args, **kwargs):
        if os.path.normcase(os.path.abspath(str(p))) == target_norm:
            return real_realpath(str(outside_secret))
        return real_realpath(p, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", patched_realpath)

    resolved, matched = security.resolve_external_read_path(
        proj, str(fake_link), approved_roots=(ext,))
    assert matched is None
    assert resolved == outside_secret.resolve()

    idx = _index(proj)
    cfg = Config()
    cfg.allowed_read_roots = (str(ext),)
    out = tools.tool_read(idx, cfg, str(fake_link), 1, 0)
    assert security.EXTERNAL_READ_DENIED_MESSAGE in out


def test_resolve_external_read_path_matches_approved_root(tmp_path):
    _proj, ext = _project_and_external(tmp_path)
    (ext / "a.txt").write_text("hi\n", encoding="utf-8")
    resolved, matched = security.resolve_external_read_path(
        ext.parent, str(ext / "a.txt"), approved_roots=(ext,))
    assert matched is not None
    assert resolved == (ext / "a.txt").resolve()


# ------------------------------------------- overly broad roots ---------------

def test_overly_broad_root_detection(tmp_path):
    assert security.is_overly_broad_root(Path("/"))
    assert security.is_overly_broad_root(Path.home())
    if os.name == "nt":
        assert security.is_overly_broad_root(Path("C:/"))
        assert security.is_overly_broad_root(Path("//server/share"))
    assert not security.is_overly_broad_root(tmp_path / "some" / "dir")


def test_overly_broad_root_is_not_persisted(tmp_path):
    security.save_trusted_external_root(tmp_path, Path.home())
    assert security.load_trusted_external_roots(tmp_path) == ()


def test_trusted_external_root_round_trips(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    security.save_trusted_external_root(proj, ext)
    roots = security.load_trusted_external_roots(proj)
    assert [p.resolve() for p in roots] == [ext.resolve()]


# ------------------------------------------- sensitive-file gate --------------

def test_sensitive_file_blocked_inside_approved_root(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / ".env").write_text("SECRET=1\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_read_roots = (str(ext),)
    out = tools.tool_read(idx, cfg, str(ext / ".env"), 1, 0)
    assert "sensitive" in out.lower()


# ------------------------------------------- write boundary ------------------

def test_writes_refused_outside_root_even_with_allowed_read_roots(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / "a.txt").write_text("old\n", encoding="utf-8")
    (proj / "in.txt").write_text("in\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_read_roots = (str(ext),)
    cfg.allow_write = True

    assert "outside the project root" in tools.tool_write(
        idx, cfg, str(ext / "new.txt"), "data")
    assert "outside the project root" in tools.tool_move(
        idx, cfg, str(proj / "in.txt"), str(ext / "moved.txt"))
    assert "outside the project root" in tools.tool_delete(
        idx, cfg, str(ext / "a.txt"))

    results = edits_mod.apply_edits(
        proj, [edits_mod.Edit(str(ext / "a.txt"), "old", "new")], cfg=cfg)
    assert any(not r.ok and "outside project root" in r.message
               for r in results)


# --------------------------------------------------- regression: findings -----

# Finding 1: sensitive files/dirs are pruned from external walks, and a
# sensitive target (raw or resolved) is gated even inside an approved root.

def test_external_walk_prunes_sensitive_files_and_dirs(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (ext / ".ssh").mkdir()
    (ext / ".ssh" / "id_rsa").write_text("PRIVATE KEY\n", encoding="utf-8")
    (ext / "ok.txt").write_text("needle ok\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_read_roots = (str(ext),)

    # The walk itself returns only the non-sensitive file.
    names = [p.name for p in tools._external_walk_files(ext)]
    assert names == ["ok.txt"]

    # `find` lists only the non-sensitive file.
    out = tools.tool_find(idx, str(ext), cfg=cfg)
    assert "ok.txt" in out
    assert ".env" not in out and "id_rsa" not in out

    # `grep` never reaches the sensitive content.
    out = tools.tool_grep(idx, "SECRET", str(ext), cfg=cfg)
    assert "SECRET=1" not in out and "PRIVATE KEY" not in out
    out = tools.tool_grep(idx, "needle", str(ext), cfg=cfg)
    assert "ok.txt" in out


def test_external_read_gates_sensitive_target_name(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / "app.env").write_text("DATA=1\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_read_roots = (str(ext),)
    # `app.env` is sensitive by name: blocked even though `allowed_read_roots`
    # names the folder.
    out = tools.tool_read(idx, cfg, str(ext / "app.env"), 1, 0)
    assert "sensitive" in out.lower()


def test_external_list_dir_hides_sensitive_filenames(tmp_path):
    """BUG-07: an approved external directory listing never advertises `.env`
    or credential filenames."""
    _proj, ext = _project_and_external(tmp_path)
    (ext / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (ext / "id_rsa").write_text("PRIVATE KEY\n", encoding="utf-8")
    (ext / "credentials.json").write_text("{}\n", encoding="utf-8")
    (ext / "ok.txt").write_text("fine\n", encoding="utf-8")

    listing = tools._external_list_dir(ext)

    assert "ok.txt" in listing
    assert ".env" not in listing
    assert "id_rsa" not in listing
    assert "credentials.json" not in listing


# Finding 2: an overly broad granted root never prefix-matches.

def test_broad_root_never_prefix_matches(tmp_path):
    home = Path.home().resolve()
    root = Path(Path.home().anchor).resolve()
    ext = tmp_path / "ext"
    ext.mkdir()
    # Exact match on a broad root is still allowed...
    assert security._external_read_grant_matches(str(home), str(home)) is True
    assert security._external_read_grant_matches(str(root), str(root)) is True
    # ...but a broad root never covers anything underneath it.
    assert security._external_read_grant_matches(
        str(home / "sub" / "f.txt"), str(home)) is False
    assert security._external_read_grant_matches(
        str(root / "etc" / "passwd"), str(root)) is False
    # A normal (non-broad) directory does prefix-match.
    assert security._external_read_grant_matches(
        str(ext / "a.txt"), str(ext)) is True


def test_authorize_scopes_file_key_at_broad_root(tmp_path, monkeypatch):
    proj, _ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    captured: dict[str, str] = {}

    def fake_request(**kwargs):
        captured["key"] = kwargs["key"]
        return False, security.DENIED_MESSAGE

    monkeypatch.setattr(security, "permission_broker_active", lambda: True)
    monkeypatch.setattr(security, "request_permission", fake_request)
    root_anchor = Path(Path.home().anchor)
    target = root_anchor / "somefile.txt"
    tools._authorize_external_read(idx, cfg, str(target))
    # The grant key is the file itself, never the (overly broad) root.
    assert captured["key"] == str(target.resolve())


# Finding 3: empty paths rejected, and relative target/roots anchor to the
# project root instead of the process CWD.

def test_empty_paths_are_overly_broad(tmp_path):
    assert security.is_overly_broad_root("") is True
    assert security.is_overly_broad_root("   ") is True
    assert security.is_overly_broad_root(tmp_path / "some" / "dir") is False


def test_relative_target_and_roots_anchor_to_project(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    sub = ext / "sub"
    sub.mkdir()
    (sub / "a.txt").write_text("hi\n", encoding="utf-8")
    rel_root = os.path.relpath(str(sub), str(proj))
    rel_target = os.path.join(rel_root, "a.txt")
    resolved, matched = security.resolve_external_read_path(
        proj, rel_target, approved_roots=(rel_root,))
    assert matched is not None
    assert resolved == (sub / "a.txt").resolve()


def test_collect_approved_roots_skips_empty(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_read_roots = ("", "   ", str(ext))
    roots = tools._collect_approved_external_roots(idx, cfg)
    assert list(roots) == [Path(str(ext))]


def test_save_refuses_empty_and_relative(tmp_path):
    proj, _ext = _project_and_external(tmp_path)
    security.save_trusted_external_root(proj, Path(""))
    security.save_trusted_external_root(proj, Path("relative/dir"))
    assert security.load_trusted_external_roots(proj) == ()


# Finding 4: switching project in the GUI clears session/run grants.

def test_gui_set_root_clears_external_read_grants(tmp_path):
    from pedacito.gui import core
    proj_a, ext_a = _project_and_external(tmp_path)
    proj_b = tmp_path / "proj_b"
    proj_b.mkdir()
    st = core.State(session_id="t", load_global_threads=False)
    try:
        st.set_root(proj_a)
        grant = (security.CAT_EXTERNAL_READ, str(ext_a))
        st.session_allow.add(grant)
        st.run_allow.add(grant)
        assert grant in st.session_allow and grant in st.run_allow
        st.set_root(proj_b)
        assert grant not in st.session_allow
        assert grant not in st.run_allow
    finally:
        st.bus.close()


# Finding 5: an ACP `allow_run` decision stays run-only (never persists).

def test_acp_decision_preserves_allow_run():
    from pedacito.acp import _decision_from
    assert _decision_from({"result": {"optionId": "allow_run"}}) == "allow_run"
    assert _decision_from({"result": {"optionId": "allow_always"}}) == "allow_always"
    assert _decision_from({"result": {"optionId": "allow_once"}}) == "allow_once"
    assert _decision_from({"result": {"optionId": "reject_once"}}) == "deny"


# Finding 6: external-read keys are never hashed, and non-absolute/hashed keys
# never match a grant or persist.

def test_external_read_key_is_not_hashed(tmp_path):
    long_dir = tmp_path / ("d" * 420)
    captured: dict[str, str] = {}

    def responder(req):
        captured["key"] = req.key
        return True, ""

    broker = security.SessionPermissionBroker("s", responder=responder)
    broker.request({"category": security.CAT_EXTERNAL_READ,
                    "key": str(long_dir), "detail": str(long_dir)})
    assert captured["key"] == str(long_dir)
    assert not captured["key"].startswith("sha256:")


def test_request_permission_keeps_raw_external_key(tmp_path):
    captured: dict[str, str] = {}

    def hook(info):
        captured["key"] = info["key"]
        return True, ""

    security.install_permission_hook(hook)
    try:
        long_dir = tmp_path / ("x" * 420)
        security.request_permission(
            security.CAT_EXTERNAL_READ, "read external",
            detail=str(long_dir), key=str(long_dir))
    finally:
        security.install_permission_hook(None)
    assert captured["key"] == str(long_dir)


def test_grant_and_save_reject_nonabsolute_keys(tmp_path):
    assert security._external_read_grant_matches("sha256:abc", "sha256:abc") is False
    assert security._external_read_grant_matches("", "") is False
    proj, _ext = _project_and_external(tmp_path)
    security.save_trusted_external_root(proj, Path("sha256:abc"))
    assert security.load_trusted_external_roots(proj) == ()


# Finding 7 (low): the TUI never records an `external_read:*` wildcard, and the
# interleaved `find` passes its config so `allowed_read_roots` is honoured.

def test_tui_external_read_session_allow_is_scoped(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    cfg = Config()
    out = io.StringIO()
    session = TuiSession(tmp_path, cfg, client=FakeClient(), headless=True,
                         stdin=io.StringIO("a\n"), stdout=out)
    try:
        allowed, _msg = security.request_permission(
            security.CAT_EXTERNAL_READ, "read external folder",
            detail=str(ext), key=str(ext), project_root=str(proj))
        assert allowed is True
        assert str(ext) in session._session_allows
        assert "external_read:*" not in session._session_allows
    finally:
        session.close()


def test_interleaved_find_passes_cfg(monkeypatch, tmp_path):
    from pedacito.interleaved import _ToolRunner
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    captured: dict[str, object] = {}

    def fake_tool_find(index, pattern, cfg=None):
        captured["cfg"] = cfg
        return "x"

    monkeypatch.setattr(tools, "tool_find", fake_tool_find)
    runner = _ToolRunner.__new__(_ToolRunner)
    runner.index = idx
    runner.cfg = cfg
    runner.ws = SimpleNamespace(apply=True)
    runner._t_find({"pattern": "x"})
    assert captured.get("cfg") is cfg

