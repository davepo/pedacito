"""R-303 (B11) regression tests: applying a staged review with an external
file write *after* the job has ended must surface the ``CAT_EXTERNAL_WRITE``
permission modal and wait for it -- never auto-deny from a leftover cancelled
job flag.

Dogfood failure (Cycle 3): a GUI task staged a review carrying an external
write (``/tmp/.../app.json``). When the user clicked Apply via
``/api/review/decide`` / ``State.decide_review`` after the job had finished (or
from a reopened tab), ``decide_review`` routed the edit through
``CAT_EXTERNAL_WRITE``, which parked the broker waiter -- but the waiter broke
out immediately with "Permission request ... went unanswered and was denied"
and no modal ever surfaced.

Root cause: ``State.request_permission`` interrupts its modal wait when the
captured ``State.job`` has ``cancelled`` set, which is the "Stop interrupted a
gated tool call" signal. A review applied *after* the job already ended still
sees that finished job in ``State.job`` (``active`` is False but a stopped
job's ``cancelled`` flag is still True), so the wait broke on the first
0.5 s tick and auto-denied the write. The modal is surfaced (``pending_permission``
set + SSE ``permission`` event emitted) only if the waiter actually waits, so
the check must be scoped to an *active* job.

Offline and deterministic: no model server, no network, no timing beyond short
bounded polls and a single 0.8 s parked-waiter assertion.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import edits as edits_mod  # noqa: E402
from pedacito import external_backups  # noqa: E402
from pedacito import review as review_mod  # noqa: E402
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


def _bus_event(state: core.State, event_type: str, after: int,
               timeout: float = 5.0) -> dict | None:
    """The first ``event_type`` bus event published with ``seq > after``."""
    deadline = time.monotonic() + timeout
    last = after
    while time.monotonic() < deadline:
        events, _resync = state.bus.wait(last, timeout=0.2)
        for e in events:
            last = max(last, int(e.get("seq", last)))
            if e.get("type") == event_type:
                return e
    return None


def _finished_cancelled_job(state: core.State) -> jobs.Job:
    """B11 precondition: a stopped job that has already ended, still referenced
    by ``State.job`` (``active`` is False, ``cancelled`` is still True)."""
    job = jobs.Job(1, "task", "stale stopped job")
    job.cancelled = True
    job.active = False
    with state.lock:
        state.job = job
    return job


def _stage_external_review(state: core.State, proj: Path, target: Path,
                           cfg: Config) -> core.Review:
    """Stage a whole-file external edit of ``target`` for review (B3 path)."""
    results = edits_mod.apply_edits(
        proj, [edits_mod.Edit(str(target), '"debug": false', '"debug": true')],
        dry_run=True, cfg=cfg)
    assert results and results[0].ok, results
    diffs = review_mod.diffs_from_results(results, proj)
    assert diffs, "the external edit never reached the review"
    return state.stage_review({
        "task": "update app.json",
        "diffs": diffs,
        "writer": lambda: review_mod.write_files(proj, diffs, None),
    })


def _external_write_info(target: Path, ext: Path) -> dict:
    """The broker payload ``security.request_permission`` builds for an
    external write to ``target``."""
    return {"category": security.CAT_EXTERNAL_WRITE,
            "action_summary": f"Approve external write to `{target}`",
            "detail": str(target),
            "risk_level": "high",
            "reason": "writing outside the project root requires approval",
            "key": str(ext),
            "diff_preview": '--- a/app.json\n+++ b/app.json\n@@ -1 +1 @@\n',
            "target_path": str(target),
            "always_allow_blocked": False,
            "always_allow_block_reason": ""}


# ===================================================================== B11 root cause
# `request_permission` must not auto-deny on a *finished* (cancelled) job; it
# must only interrupt the wait when an *active* job is cancelled (Stop).

def test_request_permission_waits_despite_inactive_cancelled_job(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"

    cfg = Config()
    cfg.sources = {}
    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    try:
        with st.lock:
            st.root = proj
            st.cfg = cfg
        _finished_cancelled_job(st)

        info = _external_write_info(target, ext)
        result: dict = {}

        def worker():
            result["res"] = st.request_permission(dict(info))

        t = threading.Thread(target=worker)
        t.start()

        # The request is surfaced, then the waiter stays parked: the stale
        # `cancelled` flag must not break the modal wait.
        pp = _wait_pending(st)
        assert pp["category"] == security.CAT_EXTERNAL_WRITE
        time.sleep(0.8)                       # past the old 0.5 s auto-deny tick
        assert t.is_alive(), ("request_permission auto-denied on a finished "
                              "(cancelled) job instead of waiting")
        with st.lock:
            still = dict(st.pending_permission or {})
        assert still, "pending_permission was cleared by an immediate auto-deny"

        ok, _detail = st.decide_permission(pp["id"], "allow_once")
        assert ok
        t.join(5.0)
        assert not t.is_alive(), "waiter stalled after allow_once"
        assert result.get("res") == (True, "")
    finally:
        core.uninstall_permission_broker()
        core.STATE.bus.close()


def test_request_permission_still_interrupted_by_active_job_cancel(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"

    cfg = Config()
    cfg.sources = {}
    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    try:
        with st.lock:
            st.root = proj
            st.cfg = cfg
        # An ACTIVE job being stopped: `cancelled` set while still active. This
        # is the "Stop interrupted a gated tool call" signal, which must still
        # fail closed (never leave a worker hanging).
        job = jobs.Job(1, "task", "active stopping job")
        job.active = True
        job.cancelled = True
        with st.lock:
            st.job = job

        result: dict = {}

        def worker():
            result["res"] = st.request_permission(_external_write_info(target, ext))

        t = threading.Thread(target=worker)
        t.start()
        t.join(3.0)
        assert not t.is_alive(), "active-job cancel did not interrupt the waiter"
        assert result.get("res") == (False, security.DENIED_MESSAGE)
    finally:
        core.uninstall_permission_broker()
        core.STATE.bus.close()


# ===================================================================== B11 apply
# The core regression: a review applied after its job ended must WAIT for the
# modal, then write the external file, back it up and stay undoable.

def test_review_external_write_apply_after_job_end_waits_and_writes(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"debug": false}\n', encoding="utf-8")

    cfg = Config()
    cfg.sources = {}
    cfg.backup = True

    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    try:
        with st.lock:
            st.root = proj
            st.cfg = cfg
        _finished_cancelled_job(st)          # the job already ended (stopped)
        rv = _stage_external_review(st, proj, target, cfg)
        assert st.job is not None and not st.job.active, "job_running must be False"

        result: dict = {}

        def worker():
            with session_ctx.use_session(session_ctx.SessionContext(
                    session_id=st.session_id, root=proj, cfg=cfg)):
                ok, detail = st.decide_review(rv.id, "apply", None)
                result["ok"] = ok
                result["detail"] = detail

        after = st.bus.seq
        t = threading.Thread(target=worker)
        t.start()

        # The modal payload is surfaced (category/diff/target) even though no
        # job is running.
        pp = _wait_pending(st)
        assert pp["category"] == security.CAT_EXTERNAL_WRITE
        assert pp["target_path"] == str(target.resolve())
        assert '"debug": false' in pp["diff_preview"]
        assert '"debug": true' in pp["diff_preview"]

        # The SSE `permission` event reached the bus (what the page's stream
        # consumes to open the modal).
        ev = _bus_event(st, "permission", after)
        assert ev is not None, "no `permission` SSE event was published"
        assert ev.get("request", {}).get("category") == security.CAT_EXTERNAL_WRITE

        # The waiter stays parked past the old auto-deny tick, so the modal
        # has time to appear and be answered.
        time.sleep(0.8)
        assert t.is_alive(), "decide_review auto-denied before the modal answered"
        with st.lock:
            still = dict(st.pending_permission or {})
        assert still, "pending_permission was cleared by an immediate auto-deny"

        ok, _detail = st.decide_permission(still["id"], "allow_once")
        assert ok
        t.join(5.0)
        assert not t.is_alive(), "review apply stalled after allow_once"
        assert result.get("ok") is True, result.get("detail")
        assert target.read_text(encoding="utf-8") == '{"debug": true}\n'

        # A preimage backup was recorded, and the edit is undoable.
        backups = external_backups.list_external_backups(proj)
        assert backups and backups[-1]["existed"] is True
        assert backups[-1]["sha256_before"]
        undo = external_backups.undo_last_external_write(proj)
        assert undo["ok"] is True, undo
        assert target.read_text(encoding="utf-8") == '{"debug": false}\n'
    finally:
        core.uninstall_permission_broker()
        core.STATE.bus.close()


# ===================================================================== B11 live API
# The same flow over the live loopback HTTP server: `/api/state` exposes the
# pending request and `/api/permission/decide` approves it -- exactly what the
# browser does when the user clicks Apply.

def test_review_external_write_apply_after_job_end_via_live_api(tmp_path,
                                                                monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"debug": false}\n', encoding="utf-8")

    cfg = Config()
    cfg.sources = {}
    cfg.backup = True

    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    srv = None
    thread = None
    try:
        with st.lock:
            st.root = proj
            st.cfg = cfg
        _finished_cancelled_job(st)
        rv = _stage_external_review(st, proj, target, cfg)

        srv = server.create_server(0)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        # No job is running, yet the review is still pending.
        with urllib.request.urlopen(f"{base}/api/state", timeout=5) as resp:
            status = json.loads(resp.read().decode("utf-8"))
        assert status.get("job") is None
        assert (status.get("review") or {}).get("pending") is True

        # Apply via the HTTP route (the browser's fetch), in a background
        # thread so the waiter can be observed from /api/state.
        result: dict = {}

        def apply_route():
            body = json.dumps({"id": rv.id, "action": "apply",
                               "files": [str(target)]}).encode("utf-8")
            req = urllib.request.Request(
                f"{base}/api/review/decide", data=body, method="POST",
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    result["status"] = resp.status
                    result["body"] = json.loads(resp.read().decode("utf-8"))
            except Exception as exc:  # pragma: no cover - diagnostics
                result["err"] = repr(exc)

        t = threading.Thread(target=apply_route)
        t.start()

        # /api/state surfaces the diff-gated external-write request.
        deadline = time.monotonic() + 5.0
        pending = None
        while time.monotonic() < deadline:
            with urllib.request.urlopen(f"{base}/api/state", timeout=5) as resp:
                live = json.loads(resp.read().decode("utf-8"))
            pending = live.get("pending_permission")
            if pending:
                break
            time.sleep(0.02)
        assert pending, "GUI /api/state never exposed pending_permission"
        assert pending["category"] == security.CAT_EXTERNAL_WRITE
        assert pending["target_path"] == str(target.resolve())
        assert pending["diff_preview"]

        # /api/permission/decide approves the single edit and unblocks Apply.
        body = json.dumps({"id": pending["id"],
                           "decision": "allow_once"}).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/permission/decide", data=body, method="POST",
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            decided = json.loads(resp.read().decode("utf-8"))
        assert decided["ok"] is True

        t.join(10.0)
        assert not t.is_alive(), "review apply stalled after allow_once"
        assert result.get("status") == 200, result
        assert result["body"]["ok"] is True, result["body"]
        assert target.read_text(encoding="utf-8") == '{"debug": true}\n'

        backups = external_backups.list_external_backups(proj)
        assert backups and backups[-1]["existed"] is True
    finally:
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if thread is not None:
            thread.join(5.0)
        core.uninstall_permission_broker()
        core.STATE.bus.close()


# ===================================================================== B11 deny
# A deliberate denial still fails closed: the external file stays untouched and
# the review reports the refusal.

def test_review_external_write_apply_after_job_end_denied_leaves_unchanged(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"debug": false}\n', encoding="utf-8")

    cfg = Config()
    cfg.sources = {}
    cfg.backup = True

    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    try:
        with st.lock:
            st.root = proj
            st.cfg = cfg
        _finished_cancelled_job(st)
        rv = _stage_external_review(st, proj, target, cfg)

        result: dict = {}

        def worker():
            with session_ctx.use_session(session_ctx.SessionContext(
                    session_id=st.session_id, root=proj, cfg=cfg)):
                ok, detail = st.decide_review(rv.id, "apply", None)
                result["ok"] = ok
                result["detail"] = detail

        t = threading.Thread(target=worker)
        t.start()
        pp = _wait_pending(st)
        assert pp["category"] == security.CAT_EXTERNAL_WRITE

        ok, _detail = st.decide_permission(pp["id"], "deny")
        assert ok
        t.join(5.0)
        assert not t.is_alive(), "review apply stalled after deny"
        assert result.get("ok") is False
        assert "PERMISSION DENIED" in result.get("detail", "")
        # The external file is unchanged and no backup was recorded.
        assert target.read_text(encoding="utf-8") == '{"debug": false}\n'
        assert external_backups.list_external_backups(proj) == []
    finally:
        core.uninstall_permission_broker()
        core.STATE.bus.close()


# ===================================================================== B11 timeout
# An unattended review-apply still times out into a clean denial (fail closed).

def test_review_external_write_apply_after_job_end_timeout_fails_closed(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    monkeypatch.setattr(core, "PERMISSION_TIMEOUT", 0.5)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"debug": false}\n', encoding="utf-8")

    cfg = Config()
    cfg.sources = {}
    cfg.backup = True

    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    try:
        with st.lock:
            st.root = proj
            st.cfg = cfg
        _finished_cancelled_job(st)
        rv = _stage_external_review(st, proj, target, cfg)

        result: dict = {}

        def worker():
            with session_ctx.use_session(session_ctx.SessionContext(
                    session_id=st.session_id, root=proj, cfg=cfg)):
                ok, detail = st.decide_review(rv.id, "apply", None)
                result["ok"] = ok
                result["detail"] = detail

        t = threading.Thread(target=worker)
        t.start()
        # Never answer: the waiter must time out (fail closed), not hang.
        t.join(5.0)
        assert not t.is_alive(), "review apply did not time out"
        assert result.get("ok") is False
        assert result.get("detail"), "the refusal was not reported"
        assert target.read_text(encoding="utf-8") == '{"debug": false}\n'
        assert external_backups.list_external_backups(proj) == []
    finally:
        core.uninstall_permission_broker()
        core.STATE.bus.close()
