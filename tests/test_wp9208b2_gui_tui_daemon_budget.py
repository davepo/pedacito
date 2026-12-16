"""WP-9208-B2 real-boundary tests for GUI, TUI and daemon strict budgets.

Every surface runs against the real ``LoopbackMultiProviderServer`` (wire HTTP),
real ``LLMClient`` / ledger / receipt filesystem, real GUI HTTP routes, real
daemon HTTP sessions, and a real headless ``TuiSession`` worker.
"""
from __future__ import annotations

import io
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import daemon, index as index_mod  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito.llm import LLMClient  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from tests.helpers.v092_harnesses import LoopbackMultiProviderServer  # noqa: E402

# ruff: noqa: F811
from test_gui import gui  # noqa: F401, E402

DONE_ACTION = {
    "action": "done",
    "file": "",
    "pattern": "",
    "symbol": "",
    "start": 0,
    "end": 0,
    "content": "",
    "reasoning": "done",
}


def _hosted_cfg(
    srv: LoopbackMultiProviderServer,
    root: Path,
    *,
    strict: bool = True,
    max_cost: float = 0.0001,
    prices: bool = True,
) -> Config:
    cfg = Config()
    cfg.base_url = srv.openai_base_url
    cfg.model = "gpt-mock"
    cfg.provider = "openai"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-wp9208b2-test-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.auto_fit = False
    cfg.context_tokens = 8192
    cfg.reserve_tokens = 2048
    cfg.max_tokens_answer = 128
    cfg.max_tokens_step = 256
    cfg.max_tokens_build = 256
    cfg.strict_cost_budget = bool(strict)
    cfg.max_cost = float(max_cost)
    cfg._root = str(root)
    if prices:
        cfg.price_input_per_mtok = 10.0
        cfg.price_output_per_mtok = 30.0
        cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
        cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    return cfg


def _enqueue_budget_run(srv: LoopbackMultiProviderServer) -> None:
    srv.enqueue(
        {
            "provider": "openai",
            "text": json.dumps(DONE_ACTION),
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
        },
        {
            "provider": "openai",
            "text": "Done replying.",
            "usage": {"prompt_tokens": 200, "completion_tokens": 50},
        },
    )


def _clear_first_run_setup(gui):
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": "8",
    })
    assert st == 200 and body["ok"], body


def _setup_gui_project(gui, tmp_path: Path, srv, cfg):
    _clear_first_run_setup(gui)
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False,
                          root=proj, verbose=False)
    client = LLMClient(cfg)
    agent = Agent(idx, client, cfg)
    with core.STATE.lock:
        core.STATE.root = proj
        core.STATE.args = core.args_for(str(proj), "")
        core.STATE.cfg = cfg
        core.STATE.idx = idx
        core.STATE.client = client
        core.STATE.agent = agent
    return proj


def _daemon_http(info, method: str, path: str, body=None, *, timeout=8.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    headers["X-Pedacito-Token"] = info["token"]
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path, data=data, headers=headers,
        method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            status = int(getattr(resp, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = int(exc.code)
    payload = json.loads(raw.decode("utf-8")) if raw else {}
    return status, payload


def _wait_until(predicate, timeout=10.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


# ---------------------------------------------------------------- GUI -------


def test_gui_strict_tiny_cap_refuses_before_wire_and_records_strict_receipt(
        gui, tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "provider": "openai",
        "text": json.dumps(DONE_ACTION),
        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
    }) as srv:
        cfg = _hosted_cfg(srv, tmp_path / "proj", strict=True,
                          max_cost=0.0001)
        proj = _setup_gui_project(gui, tmp_path, srv, cfg)
        st, body = gui.post("/api/run", {
            "mode": "task", "text": "Say done", "write": "review",
            "plan": "never",
        })
        assert st == 202, body
        assert gui.wait_idle(20)
        assert srv.requests == []

        state = gui.get("/api/state")[1]
        assert state["budget_mode"] == "strict"
        receipt_path = Path(state["last_receipt_path"])
        assert receipt_path.is_file()
        assert receipt_path.parent == proj / ".pedacito" / "receipts"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["budget_mode"] == "strict"
        assert receipt["root_task_id"] == receipt_path.stem
        assert receipt["totals"]["refused_attempts"] >= 1
        assert receipt["totals"]["metered_api_usd"] == 0.0
        error_msgs = [m for m in state["messages"] if m.get("role") == "error"]
        assert error_msgs
        assert "strict" in error_msgs[-1]["text"].lower()
        assert error_msgs[-1].get("budget_mode") == "strict"
        assert error_msgs[-1].get("receipt_path") == str(receipt_path)


def test_gui_strict_in_budget_run_exports_valid_receipt(gui, tmp_path):
    with LoopbackMultiProviderServer() as srv:
        _enqueue_budget_run(srv)
        cfg = _hosted_cfg(srv, tmp_path / "proj", strict=True, max_cost=5.0)
        proj = _setup_gui_project(gui, tmp_path, srv, cfg)
        st, body = gui.post("/api/run", {
            "mode": "task", "text": "Say done", "write": "review",
            "plan": "never",
        })
        assert st == 202, body
        assert gui.wait_idle(20)
        assert srv.requests, "in-budget run must dispatch through the wire"

        state = gui.get("/api/state")[1]
        assert state["budget_mode"] == "strict"
        receipt_path = Path(state["last_receipt_path"])
        assert receipt_path.is_file()
        assert receipt_path.parent == proj / ".pedacito" / "receipts"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["budget_mode"] == "strict"
        assert receipt["totals"]["metered_api_usd"] > 0.0
        result = [m for m in state["messages"] if m.get("kind") == "result"][-1]
        assert result.get("budget_mode") == "strict"
        assert result.get("receipt_path") == str(receipt_path)


# ---------------------------------------------------------------- daemon ----


def test_daemon_strict_tiny_cap_refuses_prewire_and_advertises_status(
        tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "provider": "openai",
        "text": json.dumps(DONE_ACTION),
        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
    }) as srv:
        root = tmp_path / "repo"
        root.mkdir()
        (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        cfg = _hosted_cfg(srv, root, strict=True, max_cost=0.0001)
        index_mod.build([str(root)], cfg, client=None, summarise=False,
                        root=root, verbose=False)
        srv_obj = daemon.DaemonServer(
            state_dir=tmp_path / "state", cfg=cfg,
            runner=daemon.run_task_in_session)
        info = srv_obj.start()
        try:
            code, created = _daemon_http(
                info, "POST", "/v1/sessions", {"root": str(root)})
            assert code == 201, created
            assert created["budget_mode"] == "strict"
            sid = created["session_id"]
            code, body = _daemon_http(
                info, "POST", f"/v1/sessions/{sid}/prompt",
                {"task": "Say done", "apply": False})
            assert code == 202, body
            ws = srv_obj.get_session(sid)
            assert _wait_until(
                lambda: not ws.workers and ws.state not in
                ("running", "waiting_permission"), timeout=10.0)
            assert srv.requests == []
            code, meta = _daemon_http(
                info, "GET", f"/v1/sessions/{sid}")
            assert code == 200
            assert meta["budget_mode"] == "strict"
            receipt_path = Path(meta["receipt_path"])
            assert receipt_path.is_file()
            assert receipt_path.parent == root / ".pedacito" / "receipts"
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            assert receipt["budget_mode"] == "strict"
            assert receipt["totals"]["refused_attempts"] >= 1
            assert "strict" in str(meta["error"]).lower()
        finally:
            srv_obj.stop()


def test_daemon_in_budget_run_exports_receipt_json(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        _enqueue_budget_run(srv)
        root = tmp_path / "repo2"
        root.mkdir()
        (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        cfg = _hosted_cfg(srv, root, strict=True, max_cost=5.0)
        index_mod.build([str(root)], cfg, client=None, summarise=False,
                        root=root, verbose=False)
        srv_obj = daemon.DaemonServer(
            state_dir=tmp_path / "state2", cfg=cfg,
            runner=daemon.run_task_in_session)
        info = srv_obj.start()
        try:
            code, created = _daemon_http(
                info, "POST", "/v1/sessions", {"root": str(root)})
            assert code == 201, created
            sid = created["session_id"]
            code, body = _daemon_http(
                info, "POST", f"/v1/sessions/{sid}/prompt",
                {"task": "Say done", "apply": False})
            assert code == 202, body
            ws = srv_obj.get_session(sid)
            assert _wait_until(
                lambda: not ws.workers and ws.state not in
                ("running", "waiting_permission"), timeout=10.0)
            assert ws.error == "", ws.error
            assert srv.requests
            code, meta = _daemon_http(
                info, "GET", f"/v1/sessions/{sid}")
            assert code == 200
            assert meta["budget_mode"] == "strict"
            receipt_path = Path(meta["receipt_path"])
            assert receipt_path.is_file()
            assert receipt_path.parent == root / ".pedacito" / "receipts"
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            assert receipt["budget_mode"] == "strict"
            assert receipt["totals"]["metered_api_usd"] > 0.0
        finally:
            srv_obj.stop()


# ---------------------------------------------------------------- TUI -------


def test_tui_strict_tiny_cap_refuses_prewire_and_prints_strict_ceiling(
        tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "provider": "openai",
        "text": json.dumps(DONE_ACTION),
        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
    }) as srv:
        proj = tmp_path / "tui_proj"
        proj.mkdir()
        (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        cfg = _hosted_cfg(srv, proj, strict=True, max_cost=0.0001)
        out = io.StringIO()
        session = TuiSession(proj, cfg, headless=True, stdout=out,
                             width=120, height=30, lang="en")
        try:
            session.handle_line("/ask Say done")
        finally:
            session.close()
        assert srv.requests == []
        text = out.getvalue().lower()
        assert "strict ceiling" in text
        assert "strict budget ceiling refused" in text
        receipts = list((proj / ".pedacito" / "receipts").glob("*.json"))
        assert receipts
        receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
        assert receipt["budget_mode"] == "strict"
        assert receipt["totals"]["refused_attempts"] >= 1
        assert "strict ceiling" in text
        assert session.last_budget.get("mode") == "strict"


def test_tui_strict_and_advisory_in_budget_runs_export_receipts_and_labels(
        tmp_path):
    with LoopbackMultiProviderServer() as srv:
        # Strict in-budget run.
        _enqueue_budget_run(srv)
        proj = tmp_path / "tui_strict"
        proj.mkdir()
        (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        cfg = _hosted_cfg(srv, proj, strict=True, max_cost=5.0)
        out = io.StringIO()
        session = TuiSession(proj, cfg, headless=True, stdout=out,
                             width=120, height=30, lang="en")
        try:
            session.handle_line("/ask Say done")
        finally:
            session.close()
        assert srv.requests
        strict_text = out.getvalue().lower()
        assert "strict ceiling" in strict_text
        assert "cost receipt:" in strict_text
        receipts = list((proj / ".pedacito" / "receipts").glob("*.json"))
        assert receipts
        receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
        assert receipt["budget_mode"] == "strict"
        assert receipt["totals"]["metered_api_usd"] > 0.0

        # Advisory in-budget run must show the distinct advisory label.
        srv.clear_requests()
        _enqueue_budget_run(srv)
        proj_adv = tmp_path / "tui_advisory"
        proj_adv.mkdir()
        (proj_adv / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        cfg_adv = _hosted_cfg(srv, proj_adv, strict=False, max_cost=5.0)
        out_adv = io.StringIO()
        session_adv = TuiSession(proj_adv, cfg_adv, headless=True,
                                 stdout=out_adv, width=120, height=30,
                                 lang="en")
        try:
            session_adv.handle_line("/ask Say done")
        finally:
            session_adv.close()
        adv_text = out_adv.getvalue().lower()
        assert "advisory estimate" in adv_text
        assert "strict ceiling" not in adv_text
        adv_receipts = list(
            (proj_adv / ".pedacito" / "receipts").glob("*.json"))
        assert adv_receipts
        adv_receipt = json.loads(
            adv_receipts[0].read_text(encoding="utf-8"))
        assert adv_receipt["budget_mode"] == "advisory"
        assert adv_receipt["totals"]["metered_api_usd"] > 0.0
