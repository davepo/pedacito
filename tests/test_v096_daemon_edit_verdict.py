"""Regression tests for daemon edit verdict honesty and changed_files accuracy.

Covers the C11 R15 4B edit-miss failure family deterministically over loopback:
- Permission timeout (foreground & background): surfaces error, phase=failed,
  state=failed (background), prompt_error(ok=False) (never prompt_finished ok=True),
  does not auto-drain queued prompts, and leaves autopsy clean-terminal False.
- Malformed edit block (missing ======= separator / unanchored SEARCH) and
  prose-only non-edit reply with failed coverage follow-up on apply=True:
  surfaces NOTHING APPLIED failure instead of clean done/prompt_finished(ok=True).
- Honest "No changes:" reply stays clean.
- Rejected review, stale-file review refusal, and dry-run never report unapplied
  files in `changed_files`.
- Interleaved backend HTTP error propagates `terminal_error` into daemon failure.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from pedacito.local_server import LocalHTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import autopsy, daemon  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Result  # noqa: E402
from pedacito.loop.types import TaskResult  # noqa: E402


INITIAL_GREET = (
    'def greet(name: str) -> str:\n'
    '    """v2"""\n'
    '    return f"Hello, {name}!"\n'
)

VALID_EDIT_REPLY = (
    "Added shout().\n\n"
    "--- FILE: greet.py\n"
    "<<<<<<< SEARCH\n"
    "def greet(name: str) -> str:\n"
    '    """v2"""\n'
    '    return f"Hello, {name}!"\n'
    "=======\n"
    "def greet(name: str) -> str:\n"
    '    """v2"""\n'
    '    return f"Hello, {name}!"\n\n'
    "def shout(name: str) -> str:\n"
    '    return f"HELLO, {name}!"\n'
    ">>>>>>> REPLACE\n"
)

R15_MALFORMED_REPLY = (
    "FILE: greet.py\n"
    "Lines 0-3\n"
    "Add shout function while preserving greet.\n\n"
    "<<<<<<< SEARCH\n"
    "def greet(name: str) -> str:\n"
    '    """v2"""\n'
    '    return f"Hello, {name}!"\n'
    ">>>>>>> REPLACE\n"
    "def greet(name: str) -> str:\n"
    '    """v2"""\n'
    '    return f"Hello, {name}!"\n\n'
    "def shout(name: str) -> str:\n"
    '    return f"HELLO, {name}!"\n'
)


class _LoopbackMockLLM:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._plan: dict = {}
        self._gather_idx = 0
        self._srv: LocalHTTPServer | None = None

    def set_plan(self, plan: dict) -> None:
        with self._lock:
            self._plan = dict(plan)
            self._gather_idx = 0

    def start(self) -> str:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _send(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if "/models" in self.path:
                    self._send(200, {
                        "object": "list",
                        "data": [{"id": "mock-4b", "object": "model"}],
                    })
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                if "/chat/completions" not in self.path:
                    self._send(404, {"error": "not found"})
                    return
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                msgs = body.get("messages") or []
                sys_text = " ".join(
                    str(m.get("content") or "")
                    for m in msgs if m.get("role") == "system"
                )
                is_tools = bool(body.get("tools"))
                resp_fmt = body.get("response_format") or {}
                is_gather = (
                    (isinstance(resp_fmt, dict)
                     and resp_fmt.get("type") in ("json_schema", "json_object"))
                    or "lookup" in sys_text.lower()
                ) and not is_tools

                with parent._lock:
                    plan = dict(parent._plan)
                    if is_gather:
                        gidx = parent._gather_idx
                        parent._gather_idx += 1
                    else:
                        gidx = 0

                if plan.get("http_error"):
                    self._send(int(plan["http_error"]), {
                        "error": {"message": "mock backend failure"},
                    })
                    return

                usage = {
                    "prompt_tokens": 50,
                    "completion_tokens": 20,
                    "total_tokens": 70,
                }
                if is_gather:
                    steps = plan.get("gather_steps") or [
                        {"action": "read", "file": "greet.py",
                         "start": 1, "end": 50},
                        {"action": "done"},
                    ]
                    step = steps[gidx] if gidx < len(steps) else {
                        "action": "done"}
                    content = json.dumps(step)
                else:
                    content = str(plan.get("answer_text", "No edits."))

                if body.get("stream"):
                    c1 = {
                        "id": "cmpl-1", "object": "chat.completion.chunk",
                        "created": int(time.time()), "model": body.get("model"),
                        "choices": [{"index": 0,
                                     "delta": {"role": "assistant",
                                               "content": content},
                                     "finish_reason": None}],
                    }
                    c2 = {
                        "id": "cmpl-1", "object": "chat.completion.chunk",
                        "created": int(time.time()), "model": body.get("model"),
                        "choices": [{"index": 0, "delta": {},
                                     "finish_reason": "stop"}],
                        "usage": usage,
                    }
                    payload = (
                        f"data: {json.dumps(c1)}\n\n"
                        f"data: {json.dumps(c2)}\n\n"
                        "data: [DONE]\n\n"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self._send(200, {
                        "id": "cmpl-1", "object": "chat.completion",
                        "created": int(time.time()), "model": body.get("model"),
                        "choices": [{"index": 0,
                                     "message": {"role": "assistant",
                                                 "content": content},
                                     "finish_reason": "stop"}],
                        "usage": usage,
                    })

        self._srv = LocalHTTPServer(("127.0.0.1", 0), Handler)
        port = self._srv.server_address[1]
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{port}/v1"

    def stop(self) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()


def _req(info, method: str, path: str, body=None, timeout: float = 10.0):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path,
        data=data,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Pedacito-Token": info["token"],
        },
        method=method,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status), json.loads(
                resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") or "{}"
        return int(exc.code), json.loads(raw)


def _cfg(base_url: str, *, mode: str = "two_phase") -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = "mock-4b"
    cfg.api_key = "mock-key"
    cfg.sources = {}
    cfg.execution_mode = mode
    cfg.allow_write = False
    cfg.backup = True
    cfg.checkpoints = False
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.auto_fit = False
    cfg.auto_detect_context = False
    cfg.open_browser = False
    cfg.post_edit_check = False
    cfg.static_gate = False
    cfg.verify_tests = False
    cfg.repair_rounds = 0
    cfg.permission_relay_timeout_s = 0.25
    cfg.review_timeout = 10
    return cfg


def _wait_settled(info, sid: str, *, on_review=None, timeout_s: float = 10.0):
    deadline = time.time() + timeout_s
    seen_reviews: set[str] = set()
    review_responses: list[tuple[int, dict]] = []
    last: dict = {}
    while time.time() < deadline:
        _code, snap = _req(info, "GET", f"/v1/sessions/{sid}")
        last = snap
        for rid in (snap.get("pending_review_ids") or []):
            if rid not in seen_reviews and on_review is not None:
                seen_reviews.add(rid)
                acts = on_review(rid, snap)
                if isinstance(acts, str):
                    acts = [acts]
                for act in (acts or []):
                    review_responses.append(
                        _req(info, "POST", f"/v1/sessions/{sid}/review",
                             {"review_id": rid, "action": act}))
        if snap.get("state") in ("idle", "done", "failed", "cancelled") \
                and not (snap.get("pending_permission_ids") or []):
            return snap, review_responses
        time.sleep(0.03)
    return last, review_responses


def test_daemon_edit_pipeline_verdicts_and_changed_files(tmp_path):
    mock = _LoopbackMockLLM()
    base_url = mock.start()
    task = (
        "Add a function shout(name) to greet.py that returns the uppercased "
        "greeting with an exclamation mark. Keep greet() unchanged."
    )
    try:
        # 1. Valid edit applies and reports clean completion + changed_files.
        root1 = tmp_path / "valid"
        root1.mkdir()
        (root1 / "greet.py").write_text(INITIAL_GREET, encoding="utf-8")
        mock.set_plan({"answer_text": VALID_EDIT_REPLY})
        srv = daemon.DaemonServer(
            state_dir=tmp_path / "st1",
            cfg=_cfg(base_url),
            runner=daemon.run_task_in_session,
        )
        info = srv.start()
        try:
            _, created = _req(info, "POST", "/v1/sessions", {"root": str(root1)})
            sid = created["session_id"]
            code, _ = _req(info, "POST", f"/v1/sessions/{sid}/prompt",
                           {"task": task, "apply": True})
            assert code == 202
            snap, _ = _wait_settled(info, sid)
            evs = [e.to_dict() for e in srv.get_session(sid).ctx.event_bus.replay(0)[0]]
            assert snap["state"] == "idle"
            assert snap["progress"]["phase"] == "done"
            assert snap["error"] == ""
            assert snap["changed_files"] == ["greet.py"]
            assert "def shout(" in (root1 / "greet.py").read_text(encoding="utf-8")
            assert any(e.get("kind") == "prompt_finished" and e.get("ok") is True for e in evs)
            assert autopsy._has_clean_terminal(evs) is True
        finally:
            srv.stop(drain_timeout_s=1.0)

        # 2. Malformed edit (exact R15 missing =======) fails honestly.
        root2 = tmp_path / "malformed"
        root2.mkdir()
        (root2 / "greet.py").write_text(INITIAL_GREET, encoding="utf-8")
        mock.set_plan({"answer_text": R15_MALFORMED_REPLY})
        srv = daemon.DaemonServer(
            state_dir=tmp_path / "st2",
            cfg=_cfg(base_url),
            runner=daemon.run_task_in_session,
        )
        info = srv.start()
        try:
            _, created = _req(info, "POST", "/v1/sessions", {"root": str(root2)})
            sid = created["session_id"]
            _req(info, "POST", f"/v1/sessions/{sid}/prompt",
                 {"task": task, "apply": True})
            snap, _ = _wait_settled(info, sid)
            evs = [e.to_dict() for e in srv.get_session(sid).ctx.event_bus.replay(0)[0]]
            assert snap["state"] == "idle"
            assert snap["progress"]["phase"] == "failed"
            assert "nothing applied" in snap["error"].lower()
            assert snap["changed_files"] == []
            assert (root2 / "greet.py").read_text(encoding="utf-8") == INITIAL_GREET
            assert any(e.get("kind") == "prompt_error" and e.get("ok") is False for e in evs)
            assert not any(e.get("kind") == "prompt_finished" and e.get("ok") is True for e in evs)
            assert autopsy._has_clean_terminal(evs) is False
        finally:
            srv.stop(drain_timeout_s=1.0)

        # 3. Prose-only response on edit task (coverage follow-up fails with
        # "contained no edit block") must NOT be misread as an honest no-op.
        root3 = tmp_path / "prose_only"
        root3.mkdir()
        (root3 / "greet.py").write_text(INITIAL_GREET, encoding="utf-8")
        mock.set_plan({
            "answer_text": "Sure! You should add a shout(name) function to greet.py.",
        })
        srv = daemon.DaemonServer(
            state_dir=tmp_path / "st3",
            cfg=_cfg(base_url),
            runner=daemon.run_task_in_session,
        )
        info = srv.start()
        try:
            _, created = _req(info, "POST", "/v1/sessions", {"root": str(root3)})
            sid = created["session_id"]
            _req(info, "POST", f"/v1/sessions/{sid}/prompt",
                 {"task": task, "apply": True})
            snap, _ = _wait_settled(info, sid)
            evs = [e.to_dict() for e in srv.get_session(sid).ctx.event_bus.replay(0)[0]]
            assert snap["progress"]["phase"] == "failed"
            assert "nothing applied" in snap["error"].lower()
            assert snap["changed_files"] == []
            assert (root3 / "greet.py").read_text(encoding="utf-8") == INITIAL_GREET
            assert any(e.get("kind") == "prompt_error" and e.get("ok") is False for e in evs)
            assert autopsy._has_clean_terminal(evs) is False
        finally:
            srv.stop(drain_timeout_s=1.0)

        # 4. Rejected review and stale-file review never claim changed_files.
        for label, mutate_before_accept, actions in (
            ("rejected", False, ["reject"]),
            ("stale", True, ["accept", "reject"]),
        ):
            root4 = tmp_path / label
            root4.mkdir()
            gp = root4 / "greet.py"
            gp.write_text(INITIAL_GREET, encoding="utf-8")
            mock.set_plan({"answer_text": VALID_EDIT_REPLY})
            srv = daemon.DaemonServer(
                state_dir=tmp_path / f"st_{label}",
                cfg=_cfg(base_url),
                runner=daemon.run_task_in_session,
            )
            info = srv.start()
            try:
                _, created = _req(info, "POST", "/v1/sessions", {"root": str(root4)})
                sid = created["session_id"]
                _req(info, "POST", f"/v1/sessions/{sid}/prompt",
                     {"task": task, "review": True})

                def _decide(rid, snap, mut=mutate_before_accept, p=gp, acts=actions):
                    if mut:
                        p.write_text(INITIAL_GREET + "# external\n", encoding="utf-8")
                    return acts

                snap, rev_resps = _wait_settled(info, sid, on_review=_decide)
                if mutate_before_accept:
                    assert rev_resps[0][0] == 409
                    assert "changed on disk" in str(rev_resps[0][1].get("detail", ""))
                assert snap["changed_files"] == []
                assert "def shout(" not in gp.read_text(encoding="utf-8")
            finally:
                srv.stop(drain_timeout_s=1.0)

        # 5. Permission timeout (background) marks state=failed, phase=failed,
        # emits prompt_error(ok=False), and leaves queued prompts un-drained.
        root5 = tmp_path / "perm_timeout"
        root5.mkdir()
        (root5 / "greet.py").write_text(INITIAL_GREET, encoding="utf-8")
        mock.set_plan({
            "gather_steps": [
                {"action": "write", "file": "greet.py",
                 "content": INITIAL_GREET + "\ndef shout(n): return n.upper()\n"},
                {"action": "read", "file": "greet.py", "start": 1, "end": 50},
                {"action": "done"},
            ],
            "answer_text": VALID_EDIT_REPLY,
        })
        srv = daemon.DaemonServer(
            state_dir=tmp_path / "st5",
            cfg=_cfg(base_url),
            runner=daemon.run_task_in_session,
        )
        info = srv.start()
        try:
            _, created = _req(info, "POST", "/v1/sessions",
                              {"root": str(root5), "background": True})
            sid = created["session_id"]
            _req(info, "POST", f"/v1/sessions/{sid}/prompt",
                 {"task": task, "apply": True, "background": True})
            # Queue a follow-up item while running; it must NOT auto-drain on timeout.
            _req(info, "POST", f"/v1/sessions/{sid}/queue",
                 {"action": "enqueue", "text": "queued follow-up"})
            snap, _ = _wait_settled(info, sid)
            evs = [e.to_dict() for e in srv.get_session(sid).ctx.event_bus.replay(0)[0]]
            assert snap["state"] == "failed"
            assert snap["progress"]["phase"] == "failed"
            assert snap["permission_timeout_count"] >= 1
            assert "permission timeout" in snap["error"].lower()
            assert snap["changed_files"] == []
            assert (root5 / "greet.py").read_text(encoding="utf-8") == INITIAL_GREET
            assert any(e.get("kind") == "prompt_error" and e.get("ok") is False for e in evs)
            assert not any(e.get("kind") == "prompt_finished" and e.get("ok") is True for e in evs)
            assert autopsy._has_clean_terminal(evs) is False
            _, q = _req(info, "GET", f"/v1/sessions/{sid}/queue")
            assert len(q.get("queue") or []) == 1
        finally:
            srv.stop(drain_timeout_s=1.0)

        # 6. Interleaved backend HTTP 500 propagates into daemon failure.
        root6 = tmp_path / "http500"
        root6.mkdir()
        (root6 / "greet.py").write_text(INITIAL_GREET, encoding="utf-8")
        mock.set_plan({"http_error": 500})
        srv = daemon.DaemonServer(
            state_dir=tmp_path / "st6",
            cfg=_cfg(base_url, mode="interleaved"),
            runner=daemon.run_task_in_session,
        )
        info = srv.start()
        try:
            _, created = _req(info, "POST", "/v1/sessions", {"root": str(root6)})
            sid = created["session_id"]
            _req(info, "POST", f"/v1/sessions/{sid}/prompt",
                 {"task": task, "apply": True})
            snap, _ = _wait_settled(info, sid)
            evs = [e.to_dict() for e in srv.get_session(sid).ctx.event_bus.replay(0)[0]]
            assert snap["progress"]["phase"] == "failed"
            assert "500" in snap["error"]
            assert snap["changed_files"] == []
            assert any(e.get("kind") == "prompt_error" and e.get("ok") is False for e in evs)
            assert autopsy._has_clean_terminal(evs) is False
        finally:
            srv.stop(drain_timeout_s=1.0)
    finally:
        mock.stop()


def test_task_result_failure_honors_noop_and_dry_run_changed_files(monkeypatch, tmp_path):
    from pedacito import loop, session_ctx

    noop_tr = TaskResult(
        results=[],
        reply="No changes: greet.py already defines shout().",
        applied=False,
        changed=[],
        idx=None,
        unaccepted=["R1"],
        settled=False,
        no_change_needed=True,
    )
    assert daemon._task_result_failure(noop_tr, apply_=True, review=False) == ""

    failed_tr = TaskResult(
        results=[Result(False, "greet.py", "contained no edit block")],
        reply="Coverage follow-up:\n[FAILED greet.py -- contained no edit block]",
        applied=False,
        changed=[],
        idx=None,
        settled=False,
        no_change_needed=False,
    )
    err = daemon._task_result_failure(failed_tr, apply_=True, review=False)
    assert "NOTHING APPLIED" in err

    # Dry-run review/preview results with ok=True and applied=False must not
    # leak into changed_files when run_task_in_session adapts them, while
    # preserving preview diff text.
    dry_tr = SimpleNamespace(
        results=[Result(True, "greet.py", "dry run",
                        diff="--- a/greet.py\n+++ b/greet.py\n")],
        changed=[],
        applied=False,
        settled=False,
        ok=None,
        stats={},
        reply="preview",
        checkpoint_id="",
    )
    assert daemon._task_result_failure(dry_tr, apply_=False, review=False) == ""
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(loop, "run_task", lambda *a, **kw: dry_tr)
    ctx = session_ctx.SessionContext(
        root=root, cfg=Config(model="offline"), mode="daemon")
    out = daemon.run_task_in_session(ctx, "preview greet.py", False)
    assert out["ok"] is True
    assert out["error"] == ""
    assert out["changed_files"] == []
    assert "--- a/greet.py" in out["diff"]
