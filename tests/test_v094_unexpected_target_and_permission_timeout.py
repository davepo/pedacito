"""R15-F2/F3 regressions: unexpected target substitution + headless deadline.

ONE focused regression test covering both defects on the candidate build:

* R15-F2 (P1): a small model rewriting `greet.py` through a hallucinated nested
  path (`project/conventions/greet.py`) must NOT persist that new file under a
  broad write setting. The real `greet.py` stays untouched, and the unexpected
  creation needs explicit authorization for the exact new target.
* R15-F3 (P2): a headless daemon client must see the pending permission's
  deadline promptly, and an unanswered ~2-minute permission deadline must be
  surfaced as an explicit timeout with no silent repeated full-timeout waits.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import daemon, index as index_mod, security, session_ctx  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402


class _SeqGather:
    def __init__(self, steps):
        self.steps = list(steps)
        self.calls: list[list[dict]] = []
        self.stream_truncated = False
        self.step_truncated = False

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        self.calls.append([dict(m) for m in messages])
        return self.steps.pop(0) if self.steps else {"action": "done"}

    def chat(self, messages, max_tokens, **kw):
        return ""


def _request(info, method, path, body=None, timeout=5.0):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path, data=data,
        headers={"Accept": "application/json",
                 "Content-Type": "application/json",
                 "X-Pedacito-Token": info["token"]},
        method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return int(getattr(resp, "status", 200) or 200), json.loads(
            resp.read().decode("utf-8"))


def test_r15_unexpected_target_write_and_headless_permission_deadline(tmp_path):
    # ---- R15-F2: hallucinated nested path must not silently persist -------
    root = tmp_path / "proj"
    root.mkdir()
    greet_text = "def greet(name):\n    return f'Hello, {name}!'\n"
    (root / "greet.py").write_text(greet_text, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.allow_write = True
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    steps = [
        {"action": "read", "file": "greet.py", "start": 1, "end": 2},
        {"action": "write", "file": "project/conventions/greet.py",
         "content": "def greet(name):\n    return 'hijacked'\n"},
        {"action": "done"},
    ]
    client = _SeqGather(steps)
    agent = Agent(idx, client, cfg)
    agent.gather("Add a shout() helper to greet.py", verbose=False)
    nested = root / "project" / "conventions" / "greet.py"
    assert not nested.exists()
    assert (root / "greet.py").read_text(encoding="utf-8") == greet_text
    refusal_obs = client.calls[2][-1]["content"]
    assert "unexpected creation" in refusal_obs.lower()
    assert "project/conventions/greet.py" in refusal_obs
    assert "greet.py" in refusal_obs

    # Explicit authorization of the exact new target is required: a broad
    # allow_write grant alone does not cover the substitution, and approving
    # the exact path lets it through.
    root2 = tmp_path / "proj_authorized"
    root2.mkdir()
    (root2 / "greet.py").write_text(greet_text, encoding="utf-8")
    cfg2 = Config()
    cfg2.log_events = False
    cfg2.log_sessions = False
    cfg2.sources = {}
    cfg2.allow_write = True
    seen_prompts: list[dict] = []

    def responder(req):
        seen_prompts.append({"category": req.category, "detail": req.detail,
                             "action_summary": req.action_summary})
        return True, ""

    broker = security.SessionPermissionBroker(
        "ses_r15_f2", responder=responder, interactive=True,
        cfg=cfg2, root=root2)
    ctx = session_ctx.SessionContext(
        session_id="ses_r15_f2", root=root2, cfg=cfg2,
        permission_broker=broker)
    idx2 = index_mod.build([str(root2)], cfg2, client=None, summarise=False,
                           root=root2, verbose=False)
    client2 = _SeqGather([
        {"action": "read", "file": "greet.py", "start": 1, "end": 2},
        {"action": "write", "file": "project/conventions/greet.py",
         "content": "def greet(name):\n    return 'authorized'\n"},
        {"action": "done"},
    ])
    with session_ctx.use_session(ctx):
        Agent(idx2, client2, cfg2).gather(
            "Add a shout() helper to greet.py", verbose=False)
    assert (root2 / "project" / "conventions" / "greet.py").is_file()
    assert seen_prompts and "project/conventions/greet.py" in str(
        seen_prompts[-1]["detail"])

    # ---- R15-F3: headless permission deadline is surfaced promptly --------
    state = tmp_path / "state"
    headless_root = tmp_path / "headless"
    headless_root.mkdir()
    hcfg = Config()
    hcfg.permission_relay_timeout_s = 0.25
    attempts: list[dict] = []

    def runner(ctx, task, apply_):
        for i in range(3):
            started = time.monotonic()
            ok, msg = ctx.permission_broker.request({
                "category": "mode_escalation",
                "action_summary": "write: file.py",
                "detail": "file.py",
                "setting_key": "allow_write",
                "key": "allow_write:write:file.py",
                "project_root": str(headless_root),
            })
            attempts.append({"i": i, "ok": bool(ok), "msg": str(msg),
                             "elapsed": time.monotonic() - started})
        return {"reply": "done", "changed_files": []}

    srv = daemon.DaemonServer(state_dir=state, cfg=hcfg, runner=runner)
    info = srv.start()
    try:
        code, created = _request(
            info, "POST", "/v1/sessions",
            {"root": str(headless_root), "background": True})
        assert code == 201, created
        sid = created["session_id"]
        ws = srv.get_session(sid)
        code, prompt_resp = _request(
            info, "POST", f"/v1/sessions/{sid}/prompt",
            {"task": "edit file.py", "background": True})
        assert code == 202, prompt_resp
        assert prompt_resp["permission_timeout_s"] == 0.25
        assert prompt_resp["permissions_endpoint"].endswith(
            f"/v1/sessions/{sid}/permission")

        deadline = time.time() + 2.0
        meta = {}
        while time.time() < deadline:
            _code, meta = _request(
                info, "GET", f"/v1/sessions/{sid}")
            if meta.get("pending_permission_count"):
                break
            time.sleep(0.01)
        pending = meta.get("pending_permissions") or []
        assert pending, meta
        assert pending[0]["deadline"] > 0
        assert meta.get("pending_permission_deadline") == pending[0]["deadline"]

        deadline = time.time() + 3.0
        while time.time() < deadline:
            if not ws.workers and ws.state not in (
                    "running", "waiting_permission"):
                break
            time.sleep(0.02)
        assert not ws.workers
        _code, meta = _request(info, "GET", f"/v1/sessions/{sid}")
        assert meta["permission_timeout_count"] >= 1
        assert meta["last_permission_decision"]["reason"] == "timeout"
        assert meta["last_permission_decision"]["deadline"] > 0
        assert "permission timeout" in str(meta["error"]).lower()
        assert "deadline" in str(meta["error"]).lower()
        assert meta["state"] != "waiting_permission"
        assert len(attempts) == 3
        assert all(a["ok"] is False and "PERMISSION TIMEOUT" in a["msg"]
                   for a in attempts)
        # The first prompt waited for the deadline; retries reused the timeout
        # refusal immediately instead of silently parking another full window.
        assert attempts[0]["elapsed"] >= 0.15
        assert attempts[1]["elapsed"] < 0.1
        assert attempts[2]["elapsed"] < 0.1
        events = [e.to_dict() for e in ws.ctx.event_bus.replay(0)[0]]
        timeout_events = [e for e in events
                          if e.get("kind") == "permission_decision"
                          and e.get("reason") == "timeout"]
        assert timeout_events
        assert timeout_events[0]["deadline"] > 0
        assert timeout_events[0]["decision"] == "deny"
    finally:
        srv.stop()
