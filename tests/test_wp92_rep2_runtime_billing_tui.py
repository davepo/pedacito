"""WP-92 REP-2 real-boundary regressions for v0.9.2 runtime, billing,
rate-limit/Stop, TUI, serve bind and MCP auth surfaces.

Uses real loopback HTTP servers (``LocalHTTPServer`` /
``LoopbackMultiProviderServer``), real config loading, real clients/atomic
edits and real TUI rendering; no hosted network is touched.
"""
from __future__ import annotations

import io
import json
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, edits as edits_mod, index as index_mod, mcp, roles
from pedacito.agent import Agent
from pedacito.cli import dispatch
from pedacito.config import Config, load
from pedacito.config.endpoints import is_hosted
from pedacito.gui import core, jobs
from pedacito.llm import LLMClient, LLMError
from pedacito.llm import cooldowns as cooldowns_mod
_cooldowns = cooldowns_mod
from pedacito.llm.errors import BudgetExceeded, CancelledError
from pedacito.local_server import LocalHTTPServer
from pedacito.tui import TuiSession
from tests.helpers.v092_harnesses import LoopbackMultiProviderServer


@pytest.fixture(autouse=True)
def _clean_global_state():
    cooldowns_mod._entries.clear()
    mcp.close_all()
    yield
    cooldowns_mod._entries.clear()
    mcp.close_all()


def _wait_until(predicate, timeout=8.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _write_config(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _server_cfg(base_url: str, *, model="mock-model", api_key="sk-rep2") -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.provider = "openai"
    cfg.active_tier = "hosted"
    cfg.api_key = api_key
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.auto_fit = False
    cfg.context_tokens = 8192
    cfg.reserve_tokens = 2048
    cfg.max_tokens_answer = 64
    return cfg


# ---------------------------------------------------------------------------
# 1. R5-092-NEW-01: Qwen3.5-4B reasoning starvation on streaming warmup
# ---------------------------------------------------------------------------

def test_local_warmup_is_non_streaming_and_disables_thinking_for_reasoning_model(
        tmp_path):
    posts: list[dict] = []
    get_paths: list[str] = []
    model = "Qwen3.5-4B-3D-Coder-Q8_0"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return None

        def _send(self, status: int, obj: dict):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            get_paths.append(self.path)
            if self.path.endswith("/models"):
                self._send(200, {"data": [{"id": model}]})
            elif self.path.endswith("/api/v0/models"):
                self._send(200, {"data": [{"id": model, "state": "loaded"}]})
            elif self.path.endswith("/health") or self.path.endswith("/props"):
                self._send(200, {"status": "ok", "model": model})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            if self.path.endswith("/chat/completions"):
                posts.append(payload)
                # Lemonade/Qwen3.5 ignores the thinking-off fields in stream
                # mode and emits only hidden reasoning with finish length.
                if payload.get("stream"):
                    self._send(200, {
                        "id": "chatcmpl-warmup", "model": model,
                        "choices": [{"index": 0, "message": {
                            "role": "assistant", "content": "",
                            "reasoning_content": "hidden " * 40,
                        }, "finish_reason": "length"}],
                        "usage": {"prompt_tokens": 10,
                                  "completion_tokens": 32},
                    })
                else:
                    self._send(200, {
                        "id": "chatcmpl-warmup", "model": model,
                        "choices": [{"index": 0, "message": {
                            "role": "assistant", "content": "",
                            "reasoning_content": "hidden " * 40,
                        }, "finish_reason": "length"}],
                        "usage": {"prompt_tokens": 10,
                                  "completion_tokens": 32},
                    })
            elif self.path.endswith("/tokenize") or \
                    self.path.endswith("/api/v0/tokenize"):
                self._send(200, {"count": 6, "tokens": list(range(6))})
            else:
                self._send(404, {"error": "not found"})

    srv = LocalHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        cfg = _server_cfg(
            f"http://127.0.0.1:{srv.server_port}/v1", model=model)
        cfg.provider = "lemonade"
        cfg.active_tier = "tiny"
        cfg.disable_thinking = False
        cfg.thinking_level = "default"
        client = LLMClient(cfg)
        # GUI fixes a job cancel_event on the client; old warmup then defaulted
        # to stream=True even though it detached callbacks.
        client.cancel_event = threading.Event()
        client.stream_callback = lambda _delta: None
        client.warmup(force=True)
        assert len(posts) == 1
        sent = posts[0]
        assert sent.get("stream") is False
        kwargs = sent.get("chat_template_kwargs") or {}
        assert kwargs.get("enable_thinking") is False or \
            sent.get("think") is False
        assert sent.get("max_tokens") == 32
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(2.0)


# ---------------------------------------------------------------------------
# 2. R7V2-NEW-01 / R7V2-NEW-04: derived hosted helper tier + no probe storm
# ---------------------------------------------------------------------------

def test_derived_profile_scoped_hosted_helper_fails_closed_without_price_leak(
        tmp_path):
    with LoopbackMultiProviderServer() as srv:
        repo = tmp_path / "repo"
        repo.mkdir()
        cfg_path = _write_config(tmp_path / "config.toml", [
            "vram_gb = 8",
            "log_sessions = false",
            "log_events = false",
            "",
            "[profiles.parent]",
            'tier = "hosted"',
            f'base_url = "{srv.openai_base_url}"',
            'provider = "openai"',
            'model = "gpt-parent-mock"',
            'api_key = "sk-rep2-parent"',
            "price_input_per_mtok = 10.0",
            "price_output_per_mtok = 30.0",
            "price_cached_per_mtok = 0.0",
            "",
            "[profiles.helper_unpriced]",
            'tier = "hosted"',
            f'base_url = "{srv.anthropic_base_url}"',
            'provider = "anthropic"',
            'model = "claude-unpriced-helper-rep2"',
            'api_key = "sk-rep2-helper"',
            "",
            "[profiles.helper_priced]",
            'tier = "hosted"',
            f'base_url = "{srv.openai_base_url}"',
            'provider = "openai"',
            'model = "gpt-helper-priced-rep2"',
            'api_key = "sk-rep2-priced"',
            "price_input_per_mtok = 2.0",
            "price_output_per_mtok = 10.0",
            "price_cached_per_mtok = 0.25",
        ])
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
            parent_cfg = load(
                root=repo, explicit=cfg_path, profile="parent",
                upgrade_user_config=False, warn_budgets=False)
        assert parent_cfg.active_tier == "hosted"

        helper = roles.derive_config(parent_cfg, "helper_unpriced")
        assert helper is not None
        assert helper.active_tier == "hosted"
        assert helper._hosted_server is True
        assert is_hosted(helper) is True
        rates = billing.resolve_rates(helper)
        assert rates.price_status == billing.PRICE_STATUS_UNKNOWN
        assert rates.input_per_mtok is None
        assert rates.output_per_mtok is None
        assert rates.rate_source == "unknown"

        priced = roles.derive_config(parent_cfg, "helper_priced")
        assert priced is not None
        priced_rates = billing.resolve_rates(priced)
        assert priced_rates.price_status == billing.PRICE_STATUS_KNOWN
        assert priced_rates.input_per_mtok == 2.0
        assert priced_rates.output_per_mtok == 10.0
        assert priced_rates.cached_per_mtok == 0.25

        ledger = billing.create_task_ledger(
            "rep2-derived-helper", max_cost_usd=1.0, strict=True,
            workspace_root=tmp_path)
        with billing.use_ledger(ledger, helper):
            with pytest.raises(BudgetExceeded):
                LLMClient(helper).chat(
                    [{"role": "user", "content": "hi"}], 100, stream=False)
        assert srv.requests == []

        srv.enqueue({
            "provider": "openai", "model": "gpt-helper-priced-rep2",
            "text": "priced ok",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
        })
        with billing.use_ledger(ledger, priced):
            client = LLMClient(priced)
            client.echo_stream = False
            assert client.chat(
                [{"role": "user", "content": "hi"}], 100, stream=False
            ) == "priced ok"
        cost = (1000 * 2.0 + 100 * 10.0) / 1_000_000.0
        assert abs(client.stats["cost"] - cost) < 1e-9
        assert [(r["provider"], r["model"]) for r in srv.requests] == [
            ("openai", "gpt-helper-priced-rep2")]


def test_hosted_loopback_profiles_do_not_trigger_local_lifecycle_probes(
        tmp_path, monkeypatch):
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            body = b'{"data": []}'
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    srv = LocalHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        port = srv.server_port
        lines = [
            "vram_gb = 8",
            "auto_micro_calibrate = false",
            "log_sessions = false",
            "log_events = false",
        ]
        for idx in range(4):
            lines += [
                "",
                f"[profiles.oa{idx}]",
                'tier = "hosted"',
                f'base_url = "http://127.0.0.1:{port}/p{idx}/v1"',
                'provider = "openai"',
                f'model = "gpt-oa-{idx}"',
                'api_key = "sk-rep2-oa"',
                "price_input_per_mtok = 1.0",
                "price_output_per_mtok = 2.0",
            ]
        cfg_path = _write_config(tmp_path / "config.toml", lines)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        cfg = load(root=None, explicit=cfg_path, profile="oa0",
                   upgrade_user_config=False, warn_budgets=False)
        assert is_hosted(cfg) is True
        assert dispatch._cli_evict_other_local_servers(cfg) is False
        assert hits == []
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(2.0)


# ---------------------------------------------------------------------------
# 3. R7V2-NEW-02: CLI ask / planner long 429 auto-resume + honest banner
# ---------------------------------------------------------------------------

def _cli_cfg_lines(base_url: str, *, auto_resume: bool = True) -> list[str]:
    return [
        "vram_gb = 8",
        "refresh_summaries = 0",
        "log_sessions = false",
        "log_events = false",
        "auto_micro_calibrate = false",
        "",
        "[profiles.mock]",
        f'base_url = "{base_url}"',
        'provider = "openai"',
        'model = "gpt-mock"',
        'api_key = "sk-rep2-cli-000000000000"',
        'tier = "hosted"',
        "price_input_per_mtok = 10.0",
        "price_output_per_mtok = 30.0",
        f"auto_resume_rate_limits = {'true' if auto_resume else 'false'}",
    ]


def test_cli_ask_long_429_auto_resume_waits_in_place_without_misleading_banner(
        tmp_path, monkeypatch, capsys):
    from pedacito.llm import client as llm_client_mod

    monkeypatch.setattr(llm_client_mod, "_MAX_INLINE_RATE_WAIT", 0.2)
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {"status": 429, "retry_after": 0.5,
             "body": {"error": {"message": "slow",
                                "code": "rate_limit_exceeded"}}},
            {"text": "OK",
             "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
        )
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
        cfg_path = _write_config(
            tmp_path / "config.toml", _cli_cfg_lines(srv.openai_base_url))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.chdir(repo)
        cfg = load(root=repo, explicit=cfg_path, profile="mock",
                   upgrade_user_config=False, warn_budgets=False)
        index_mod.build([str(repo)], cfg, client=None, summarise=False,
                        root=repo, verbose=False)
        started = time.monotonic()
        rc = dispatch.main([
            "ask", str(repo), "--profile", "mock",
            "--config", str(cfg_path), "-t", "Reply with OK only.",
            "--execution-mode", "interleaved", "--print", "--no-review",
            "--steps", "1", "--no-plan",
        ])
        elapsed = time.monotonic() - started
        _out, err = capsys.readouterr()
        assert rc == 0, err
        assert elapsed >= 0.35
        chat_calls = srv.requests_for("openai", "/v1/chat/completions")
        assert len(chat_calls) >= 2
        assert "waiting" in err and "in place" in err
        assert "Enable auto-resume" not in err


def test_cli_auto_planner_long_429_auto_resume_waits_in_place(
        tmp_path, monkeypatch, capsys):
    from pedacito.llm import client as llm_client_mod

    monkeypatch.setattr(llm_client_mod, "_MAX_INLINE_RATE_WAIT", 0.2)
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {"status": 429, "retry_after": 0.5,
             "body": {"error": {"message": "slow",
                                "code": "rate_limit_exceeded"}}},
            {"text": json.dumps({"tasks": [{"title": "Say OK"}]}),
             "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
        )
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
        cfg_path = _write_config(
            tmp_path / "config.toml", _cli_cfg_lines(srv.openai_base_url))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.chdir(repo)
        cfg = load(root=repo, explicit=cfg_path, profile="mock",
                   upgrade_user_config=False, warn_budgets=False)
        index_mod.build([str(repo)], cfg, client=None, summarise=False,
                        root=repo, verbose=False)
        rc = dispatch.main([
            "auto", str(repo), "--profile", "mock",
            "--config", str(cfg_path), "-t", "Say OK",
        ])
        out, err = capsys.readouterr()
        assert rc == 0, err
        assert len(srv.requests_for(
            "openai", "/v1/chat/completions")) == 2
        assert "waiting" in err and "in place" in err
        assert "Enable auto-resume" not in err
        plan = repo / "PLAN.md"
        assert plan.is_file()
        assert "Say OK" in plan.read_text(encoding="utf-8")


def test_rate_limit_banner_never_tells_enabled_auto_resume_to_enable_itself():
    from pedacito.cli.dispatch import _rate_limit_banner
    from pedacito.llm.errors import RateLimitPausedError

    err = RateLimitPausedError(
        "cooldown", provider="openai", retry_after_s=300.0,
        reset_at=time.time() + 300.0)
    err.hard_quota = False
    cfg_on = Config(auto_resume_rate_limits=True)
    cfg_off = Config(auto_resume_rate_limits=False)
    on_msg = _rate_limit_banner(err, cfg_on)
    off_msg = _rate_limit_banner(err, cfg_off)
    assert "auto_resume_rate_limits = true" in off_msg
    assert "Enable auto-resume" not in on_msg
    assert "Auto-resume is already enabled" in on_msg


# ---------------------------------------------------------------------------
# 4. R7V2-NEW-03: GUI next Ask after Stop during a long shared cooldown
# ---------------------------------------------------------------------------

def _proxy(state):
    class _StateProxy:
        def _resolve(self):
            return state

        def __getattr__(self, name):
            return getattr(state, name)

    return _StateProxy()


def _gui_state(tmp_path: Path, cfg: Config):
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
    state = core.State(session_id="rep2-gui", load_global_threads=False)
    state.cfg = cfg
    state.root = root
    state.idx = None
    state.agent = None
    state.client = LLMClient(cfg)
    state.save_active_thread = lambda **_k: None
    return state


def _spawn_chat(state):
    calls: list[int] = []

    def worker(job):
        calls.append(1)
        p = jobs._project(need_index=False)
        with jobs.session(p, job, interactive=False, lock=False) as feed:
            answer = p.client.chat(
                [{"role": "user", "content": "Reply OK"}],
                max_tokens=32, stream=False)
            feed.finish(str(answer), kind="answer")

    job = jobs.spawn("task", "rate-limit chat", worker)
    assert job is not None
    return job, calls


def test_gui_next_ask_after_stop_does_not_silently_hang_in_shared_cooldown(
        tmp_path, monkeypatch):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {"status": 429, "retry_after": 400},
            {"text": "OK",
             "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        )
        cfg = _server_cfg(
            srv.openai_base_url, api_key="sk-rep2-gui-cooldown")
        state = _gui_state(tmp_path, cfg)
        monkeypatch.setattr(jobs, "STATE", _proxy(state))
        monkeypatch.setattr(jobs, "_notify_job", lambda *_a: None)
        monkeypatch.setattr(jobs, "_push_hardware", lambda: None)

        # An unrelated credential slot must survive this job's Stop.
        _cooldowns.register("anthropic", "unrelated-cred", time.time() + 400)
        job, calls = _spawn_chat(state)
        assert _wait_until(lambda: state.rate_limit is not None, timeout=8.0)
        assert len(srv.requests_for("openai")) == 1
        provider, cred_id = state.client._credential_identity()
        assert _cooldowns.join_info(provider, cred_id) is not None
        assert jobs.stop_job() is True
        assert _wait_until(lambda: not job.active, timeout=8.0)
        assert job.thread.join(timeout=5.0) or not job.thread.is_alive()
        assert job.terminal_status == "cancelled"
        assert state.rate_limit is None
        assert _cooldowns.join_info(provider, cred_id) is None
        assert _cooldowns.join_info("anthropic", "unrelated-cred") is not None
        assert calls == [1]

        job2, calls2 = _spawn_chat(state)
        assert _wait_until(
            lambda: len(srv.requests_for("openai")) == 2, timeout=8.0)
        assert _wait_until(lambda: not job2.active, timeout=8.0)
        assert job2.terminal_status == "success"
        assert calls2 == [1]


def test_shared_active_cooldown_surfaces_gui_card_immediately(
        tmp_path, monkeypatch):
    with LoopbackMultiProviderServer() as srv:
        cfg = _server_cfg(
            srv.openai_base_url, api_key="sk-rep2-gui-shared-card")
        state = _gui_state(tmp_path, cfg)
        monkeypatch.setattr(jobs, "STATE", _proxy(state))
        monkeypatch.setattr(jobs, "_notify_job", lambda *_a: None)
        monkeypatch.setattr(jobs, "_push_hardware", lambda: None)
        provider, cred_id = LLMClient(cfg)._credential_identity()
        _cooldowns.register(provider, cred_id, time.time() + 400)

        job, calls = _spawn_chat(state)
        assert _wait_until(lambda: state.rate_limit is not None, timeout=5.0)
        assert state.rate_limit["provider"] == provider
        assert state.rate_limit["credential_id"] == cred_id
        assert state.job is job and job.active
        assert srv.requests == []
        assert calls == [1]
        assert jobs.stop_job() is True
        assert _wait_until(lambda: not job.active, timeout=8.0)
        assert job.terminal_status == "cancelled"
        assert state.rate_limit is None
        # The cooldown was joined (not registered by this job), so Stop must
        # not erase the unrelated active slot.
        assert _cooldowns.join_info(provider, cred_id) is not None


# ---------------------------------------------------------------------------
# 5. R1 Cooperative Stop: post-commit outcome is honestly cancelled
# ---------------------------------------------------------------------------

def test_gui_stop_in_atomic_commit_window_finishes_batch_and_reports_cancelled(
        tmp_path, monkeypatch):
    from pedacito import fileio
    from pedacito.loop import TaskResult

    root = tmp_path / "repo"
    root.mkdir()
    names = ["alpha.txt", "beta.txt", "gamma.txt", "delta.txt"]
    for name in names:
        (root / name).write_text("START\nEND\n", encoding="utf-8")
    cfg = _server_cfg("http://127.0.0.1:9/v1", api_key="sk-rep2-commit")
    cfg.strict_cost_budget = True
    cfg.max_cost = 5.0
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 2.0
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    state = _gui_state(tmp_path, cfg)
    state.root = root
    state.idx = idx
    state.agent = Agent(idx, LLMClient(cfg), cfg)
    monkeypatch.setattr(jobs, "STATE", _proxy(state))
    monkeypatch.setattr(jobs, "_notify_job", lambda *_a: None)
    monkeypatch.setattr(jobs, "_push_hardware", lambda: None)
    monkeypatch.setattr(jobs, "_refresh_index", lambda _p: None)

    write_started = threading.Event()
    continue_commit = threading.Event()
    real_write = fileio.write

    def slow_first_write(path, text, style):
        real_write(path, text, style)
        if Path(path).name == "alpha.txt":
            write_started.set()
            continue_commit.wait(5.0)

    monkeypatch.setattr(fileio, "write", slow_first_write)

    def fake_run_task(r, c, client, agent, ix, task, **kw):
        batch = [edits_mod.Edit(name, "END", "DONE") for name in names]
        results = edits_mod.apply_edits_atomic(
            r, batch, backup=True, cfg=c)
        assert all(r.ok for r in results), results
        return TaskResult(
            results=results, reply="Applied 4 edits.", applied=True,
            changed=list(names), idx=ix,
        )

    monkeypatch.setattr(jobs.loop, "run_task", fake_run_task)
    job = jobs.spawn(
        "task", "atomic edit",
        lambda job: jobs.run_task(job, {
            "text": "replace END in the four files",
            "write": "apply", "steps": 1, "execution_mode": "interleaved",
        }))
    assert job is not None
    assert write_started.wait(10.0), "atomic commit never reached first write"
    assert jobs.stop_job() is True
    continue_commit.set()
    assert _wait_until(lambda: not job.active, timeout=10.0)
    assert job.thread.join(timeout=5.0) or not job.thread.is_alive()
    assert job.terminal_status == "cancelled"
    # Atomic batch finished all-new, zero partial files.
    for name in names:
        text = (root / name).read_text(encoding="utf-8")
        assert "DONE" in text and "END" not in text
    messages = state.messages_snapshot()
    cancelled = [m for m in messages
                 if str(m.get("kind") or "") == "cancelled"]
    assert cancelled, messages
    note = " ".join(str(m.get("text") or "") for m in cancelled)
    assert "cancelled" in note.lower()
    assert "Restore" in note
    assert "alpha.txt" in note
    assert not any(
        str(m.get("head") or "") == "Wrote 4 file(s)."
        for m in messages if str(m.get("role") or "") == "assistant")


# ---------------------------------------------------------------------------
# 6. TUI: socket abort, nested fences, stale cancel warning
# ---------------------------------------------------------------------------

def test_tui_cancel_closes_blocking_non_stream_http_socket(tmp_path):
    post_seen = threading.Event()
    client_closed = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return None

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            post_seen.set()
            started = time.monotonic()
            while time.monotonic() - started < 5.0:
                try:
                    readable, _, _ = select.select([self.connection], [], [], 0.05)
                except Exception:
                    client_closed.set()
                    return
                if readable:
                    try:
                        peek = self.connection.recv(1, socket.MSG_PEEK)
                    except Exception:
                        peek = b""
                    if peek == b"":
                        client_closed.set()
                        self.close_connection = True
                        return
            body = b'{"choices": [], "usage": {}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = LocalHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    session = TuiSession(
        tmp_path, _server_cfg(f"http://127.0.0.1:{srv.server_port}/v1"),
        headless=True, stdin=io.StringIO(""), stdout=io.StringIO())
    try:
        client = session._ensure_client()
        outcome: dict = {}

        def work():
            try:
                client.chat([{"role": "user", "content": "HOLD"}], 32,
                            stream=False)
            except BaseException as exc:  # noqa: BLE001 - asserted below
                outcome["exc"] = exc

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        assert post_seen.wait(5.0)
        assert _wait_until(lambda: bool(client._active_connections),
                           timeout=3.0)
        session._cancel_task()
        worker.join(timeout=3.0)
        assert not worker.is_alive()
        assert client_closed.wait(2.0), "server never saw the socket close"
        assert isinstance(outcome.get("exc"),
                          (CancelledError, LLMError))
    finally:
        session.close()
        srv.shutdown()
        srv.server_close()
        thread.join(2.0)


def test_nested_four_backtick_fence_does_not_release_code_state(tmp_path):
    session = TuiSession(tmp_path, Config(), headless=True,
                         stdin=io.StringIO(""), stdout=io.StringIO())
    try:
        body = (
            "````markdown\n"
            "# Demo\n"
            "```python\n"
            'print("hello")\n'
            "```\n"
            "````\n"
            "After the fence\n"
        )
        rows = session._wrap_transcript_line("assistant", body, 80)
        print_rows = [r for r in rows if 'print("hello")' in r]
        assert print_rows and all("\u25c6" not in r for r in print_rows)
        fence_rows = [r for r in rows if "```" in r]
        assert fence_rows and all("\u25c6" not in r for r in fence_rows)
        after = [r for r in rows if "After the fence" in r]
        assert after and after[0].startswith("\u25c6 ")
        assert any("````markdown" in r for r in rows)
    finally:
        session.close()


def test_tui_ctrl_c_during_warmup_clears_stale_cancel_warning(tmp_path):
    class ColdClient:
        def __init__(self):
            self.cancel_event = threading.Event()
            self._cancel = threading.Event()
            self.warn_calls = 0

        def set_cancel_event(self, event):
            self.cancel_event = event

        def cancel(self):
            self._cancel.set()

        def check(self, warn=False):
            self.warn_calls += 1
            if self._cancel.is_set():
                raise LLMError("model check cancelled (Stop pressed)")
            return ""

        def warmup(self):
            return None

    session = TuiSession(tmp_path, Config(), headless=True,
                         stdin=io.StringIO(""), stdout=io.StringIO())
    try:
        client = ColdClient()
        session.client = client
        cancel = threading.Event()
        session._cancel_event = cancel
        session._worker_cancel_events[threading.get_ident()] = cancel
        cancel.set()
        client.cancel()
        # Ctrl-C cancelled this warmup/check: it must not append a stale model
        # warning to the transcript for the next /ask.
        with pytest.raises(CancelledError):
            session._refresh_warmup(client)
        joined = "\n".join(text for _kind, text in session.transcript)
        assert "model warning" not in joined
        assert "model check cancelled" not in joined
        assert client.cancel_event is None
        assert client._cancel.is_set() is False

        # The next ask's warmup/check runs cleanly with no leftover Stop flag.
        client2 = ColdClient()
        session._cancel_event = threading.Event()
        session._worker_cancel_events = {}
        session.client = client2
        session._refresh_warmup(client2)
        assert client2.warn_calls == 1
        assert "model warning" not in "\n".join(
            text for _kind, text in session.transcript)
    finally:
        session.close()


# ---------------------------------------------------------------------------
# 7. R9 §5.1: clean pdc serve bind error
# ---------------------------------------------------------------------------

def test_pdc_serve_unassignable_bind_prints_clean_error_exit_2(
        tmp_path, monkeypatch, capsys):
    cfg_path = _write_config(tmp_path / "config.toml", [
        "vram_gb = 8",
        "log_events = false",
        "log_sessions = false",
    ])
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    root = tmp_path / "repo"
    root.mkdir()
    rc = dispatch.main([
        "serve", "--root", str(root), "--host", "192.0.2.1", "--port", "0",
        "--allow-remote", "--insecure-lan-http", "--config", str(cfg_path),
    ])
    out, err = capsys.readouterr()
    assert rc == 2, (out, err)
    assert "WARNING: --insecure-lan-http" in err
    assert "serve error:" in err
    assert "Traceback" not in err and "Traceback" not in out


# ---------------------------------------------------------------------------
# 8. R11-NEW-08: call_mcp_tool surfaces real HTTP 401
# ---------------------------------------------------------------------------

def test_call_mcp_tool_surfaces_http_401_instead_of_unknown_tool(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return None

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            body = json.dumps({
                "error": {"code": -32600, "message": "authentication required"},
                "detail": "missing bearer token",
            }).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    srv = LocalHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        cfg = Config()
        cfg.allow_mcp = True
        cfg.enable_mcp = True
        cfg.mcp_servers = {
            "remote": {
                "url": f"http://127.0.0.1:{srv.server_port}/mcp",
                "enabled": True,
            }
        }
        result = mcp.call_mcp_tool(cfg, "remote", "remote_echo", {"q": "x"})
        assert "401" in result
        assert "authentication" in result.lower()
        assert "unknown MCP tool" not in result
        assert "(none listed)" not in result
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(2.0)
