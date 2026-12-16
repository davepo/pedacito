"""WP-9201-B2a: core W041 rate-limit pause/resume propagation + W057 planner preflight.

Real-boundary regression tests using LoopbackMultiProviderServer (real HTTP
429/Retry-After 400 and real completion responses, no mocked LLMClient internals).
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod  # noqa: E402
from pedacito import interleaved  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.loop import planner  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import LLMClient, LLMError  # noqa: E402
from pedacito.llm.errors import (  # noqa: E402
    RateLimitPausedError,
    RunCancelledError,
)
from tests.helpers.v092_harnesses import (  # noqa: E402
    LoopbackMultiProviderServer,
)


def _tiny_project(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text(
        "def greet(name: str) -> str:\n    return f'hi {name}'\n",
        encoding="utf-8",
    )
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.post_edit_check = False
    cfg.verify_answer = "off"
    cfg.sources = {}
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


def _configure(cfg: Config, srv: LoopbackMultiProviderServer, *,
               native: bool = False, api_key: str = "sk-wp9201b2a-test",
               auto_resume: bool = False) -> Config:
    cfg.base_url = srv.openai_base_url
    cfg.model = "tiny-4k-model"
    cfg.api_key = api_key
    cfg.tool_mode = "native" if native else "json"
    cfg.active_tier = "hosted" if native else "tiny"
    cfg.context_tokens = 8192
    cfg.reserve_tokens = 2048
    cfg.max_tokens_step = 400
    cfg.max_tokens_answer = 512
    cfg.auto_resume_rate_limits = auto_resume
    return cfg


@pytest.mark.parametrize("native", [False, True])
def test_interleaved_propagates_rate_limit_paused_error(
        tmp_path: Path, native: bool):
    """A real 429 Retry-After 400 must escape interleaved as
    RateLimitPausedError, never finish as a completed/no-op turn."""
    _root, idx, cfg = _tiny_project(tmp_path)
    with LoopbackMultiProviderServer() as srv:
        _configure(cfg, srv, native=native,
                   api_key=f"sk-wp9201b2a-prop-{native}",
                   auto_resume=False)
        srv.enqueue({"status": 429, "retry_after": 400})
        client = LLMClient(cfg)
        agent = Agent(idx, client, cfg)
        with pytest.raises(RateLimitPausedError) as exc:
            interleaved.run_interleaved(agent, "Reply OK", apply=False)
        err = exc.value
        assert err.retry_after_s == pytest.approx(400.0, abs=1.0)
        assert err.reset_at > time.time()
        assert err.provider
        assert err.hard_quota is False
        # The misleading auto-resume text must never be emitted when disabled.
        assert "paused for automatic resume" not in str(err).lower()
        assert "auto-resume is off" in str(err).lower()
        assert len(srv.requests_for("openai")) == 1


def test_rate_limit_pause_hook_resumes_pending_call_in_place(tmp_path: Path):
    """With auto_resume on and a surface pause hook, the pending call parks,
    resumes in place on approval, and retries only the pending request."""
    _root, idx, cfg = _tiny_project(tmp_path)
    with LoopbackMultiProviderServer() as srv:
        _configure(cfg, srv, native=False, api_key="sk-wp9201b2a-hook",
                   auto_resume=True)
        srv.enqueue({"status": 429, "retry_after": 400})
        srv.enqueue({"text": json.dumps({
            "tool": "finish",
            "arguments": {"summary": "Resumed in place."},
        })})
        seen: list[dict] = []

        def hook(provider, cred_id, reset_at, retry_after_s, hard_quota):
            seen.append({
                "provider": provider,
                "credential_id": cred_id,
                "reset_at": reset_at,
                "retry_after_s": retry_after_s,
                "hard_quota": hard_quota,
            })
            return True

        cfg._rate_limit_pause_hook = hook
        client = LLMClient(cfg)
        agent = Agent(idx, client, cfg)
        res = interleaved.run_interleaved(agent, "Reply OK", apply=False)
        assert res.ok is True
        assert "Resumed in place." in res.summary
        assert len(seen) == 1
        assert seen[0]["provider"]
        assert seen[0]["retry_after_s"] == pytest.approx(400.0, abs=1.0)
        assert seen[0]["reset_at"] > 0
        assert seen[0]["hard_quota"] is False
        reqs = srv.requests_for("openai")
        assert len(reqs) == 2
        assert reqs[0]["body"]["messages"][:2] == reqs[1]["body"]["messages"][:2]


def test_rate_limit_pause_hook_cancel_event_blocks_retry(tmp_path: Path):
    """A Stop landing in the same wakeup slice as hook approval must abort
    with RunCancelledError and zero extra wire calls."""
    with LoopbackMultiProviderServer() as srv:
        cfg = Config()
        cfg.base_url = srv.openai_base_url
        cfg.model = "tiny-4k-model"
        cfg.api_key = "sk-wp9201b2a-cancel-race"
        cfg.tool_mode = "json"
        cfg.active_tier = "tiny"
        cfg.auto_resume_rate_limits = True
        srv.enqueue({"status": 429, "retry_after": 400})
        srv.enqueue({"text": "must never be requested"})
        cancel = threading.Event()
        hook_calls: list[int] = []

        def hook(provider, cred_id, reset_at, retry_after_s, hard_quota):
            hook_calls.append(1)
            cancel.set()          # Stop lands in the wakeup slice
            return True

        cfg._rate_limit_pause_hook = hook
        client = LLMClient(cfg)
        with pytest.raises(RunCancelledError) as exc:
            client.chat([{"role": "user", "content": "hi"}],
                        max_tokens=32, stream=False, cancel_event=cancel)
        assert "rate-limit wait" in str(exc.value)
        assert hook_calls == [1]
        assert len(srv.requests_for("openai")) == 1


def test_rate_limit_pause_hook_wait_cancel_aborts_with_no_retry() -> None:
    """Cancelling while a surface hook is parked returns cleanly with zero
    further requests."""
    with LoopbackMultiProviderServer() as srv:
        cfg = Config()
        cfg.base_url = srv.openai_base_url
        cfg.model = "tiny-4k-model"
        cfg.api_key = "sk-wp9201b2a-cancel-wait"
        cfg.active_tier = "tiny"
        cfg.auto_resume_rate_limits = True
        srv.enqueue({"status": 429, "retry_after": 400})
        srv.enqueue({"text": "must never be requested"})
        cancel = threading.Event()
        entered = threading.Event()

        def hook(provider, cred_id, reset_at, retry_after_s, hard_quota):
            entered.set()
            cancel.wait(timeout=5.0)
            return not cancel.is_set()

        cfg._rate_limit_pause_hook = hook
        client = LLMClient(cfg)
        outcome: dict = {}

        def run_chat() -> None:
            try:
                client.chat([{"role": "user", "content": "hi"}],
                            max_tokens=32, stream=False, cancel_event=cancel)
            except BaseException as exc:  # noqa: BLE001 - asserted below
                outcome["exc"] = exc

        worker = threading.Thread(target=run_chat, daemon=True)
        worker.start()
        srv.wait_for_requests(1, timeout=5.0)
        assert entered.wait(timeout=5.0)
        cancel.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()
        assert isinstance(outcome.get("exc"), RunCancelledError)
        assert len(srv.requests_for("openai")) == 1


def test_auto_resume_off_terminal_message_is_honest() -> None:
    """When auto-resume is disabled the terminal RateLimitPausedError must say
    so and never claim the task was paused for automatic resume."""
    with LoopbackMultiProviderServer() as srv:
        cfg = Config()
        cfg.base_url = srv.openai_base_url
        cfg.model = "tiny-4k-model"
        cfg.api_key = "sk-wp9201b2a-honest-off"
        cfg.active_tier = "tiny"
        cfg.auto_resume_rate_limits = False
        srv.enqueue({"status": 429, "retry_after": 400})
        client = LLMClient(cfg)
        with pytest.raises(RateLimitPausedError) as exc:
            client.chat([{"role": "user", "content": "hi"}],
                        max_tokens=32, stream=False)
        msg = str(exc.value)
        assert "auto-resume is off" in msg.lower()
        assert "auto_resume_rate_limits = false" in msg
        assert "paused until" in msg.lower()
        assert "paused for automatic resume" not in msg.lower()
        assert exc.value.retry_after_s == pytest.approx(400.0, abs=1.0)
        assert len(srv.requests_for("openai")) == 1


def test_auto_resume_on_without_inplace_path_message_is_honest() -> None:
    """Auto-resume on but no hook/deadline still reports the terminal pause
    honestly instead of promising a resume that cannot happen."""
    with LoopbackMultiProviderServer() as srv:
        cfg = Config()
        cfg.base_url = srv.openai_base_url
        cfg.model = "tiny-4k-model"
        cfg.api_key = "sk-wp9201b2a-honest-on"
        cfg.active_tier = "tiny"
        cfg.auto_resume_rate_limits = True
        srv.enqueue({"status": 429, "retry_after": 400})
        client = LLMClient(cfg)
        with pytest.raises(RateLimitPausedError) as exc:
            client.chat([{"role": "user", "content": "hi"}],
                        max_tokens=32, stream=False)
        msg = str(exc.value)
        assert "no in-place resume path" in msg.lower()
        assert "paused for automatic resume" not in msg.lower()
        assert len(srv.requests_for("openai")) == 1


def test_planner_generate_tasks_enforces_context_preflight(tmp_path: Path):
    """planner.generate_tasks refuses a 4k-overflowing goal with zero wire
    calls, and clamps max_tokens through preflight for an in-budget goal."""
    root, _idx, cfg = _tiny_project(tmp_path)
    with LoopbackMultiProviderServer() as srv:
        _configure(cfg, srv, native=False, api_key="sk-wp9201b2a-plan",
                   auto_resume=False)
        cfg.context_tokens = 4096
        cfg.reserve_tokens = 1024
        cfg.max_tokens_answer = 512
        cfg.max_tokens_plan = 8192
        cfg.max_spec_chars = 60_000
        cfg.flat_map_token_budget = 300
        client = LLMClient(cfg)
        huge_spec = "Refactor the module:\n" + ("requirement detail " * 3000)
        with pytest.raises(LLMError) as exc:
            planner.generate_tasks(huge_spec, client, cfg, root=root)
        assert "Reduce ONE OR MORE" in str(exc.value)
        assert "4,096" in str(exc.value)
        assert srv.requests_for("openai") == []

        srv.clear_requests()
        srv.enqueue({"text": json.dumps({
            "tasks": [{"title": "Add a helper function"}],
        })})
        titles = planner.generate_tasks(
            "Add a helper function", client, cfg, root=root)
        assert titles == ["Add a helper function"]
        reqs = srv.requests_for("openai")
        assert len(reqs) == 1
        sent_max = reqs[0]["body"]["max_tokens"]
        assert 256 <= sent_max < 4096
