"""WP-91103B Slice 5C: canonical live hosted telemetry tests.

Covers the merged Slice 5A backend + Slice 5B GUI/TUI/CLI contracts against
real backend paths (no test doubles for the transport, ledger, event bus or
GUI server):

1. Multi-provider deterministic LOOPBACK usage normalization for DeepSeek,
   OpenRouter, Alibaba DashScope and Gemini -- streaming AND non-streaming
   usage payloads -- driving a multi-subagent GUI run through the real
   ``/api/run`` -> interleaved loop -> subagent scheduler -> BillingLedger
   pipeline. Every counter is asserted mid-run and at finish: fresh input,
   cached input, inclusive cache-write, output, reasoning subset (WP-9619
   non-double-counting), cache-hit %, context fill %, call count, active
   subagent count, cost and tok/s -- plus exact reconciliation across the
   live ``/api/state``/SSE telemetry, the ``BillingLedger`` live summary, the
   persisted ``sessions.db`` and ``.pedacito/receipts/*.json``.
2. Real-Chromium Playwright verification of the actual
   ``#liveTelemetryStrip`` child ``<span>`` data attributes during a
   multi-subagent run, with negative controls (absent provider fields never
   render fake non-zero numbers; stale per-tab telemetry never carries over).
3. Resume cumulative spend/budget continuity: an interrupted run's prior
   spend is carried across Resume, the remaining session budget is reduced
   (never reset to $0/full cap), and an exhausted prior cap refuses the run.
4. Focused regression tests (positive + negative controls) for the six
   Plan-05 defects: last-tab close preserving the project + live SSE bus,
   concurrent multi-``task(...)`` dispatch with real overlap, zero stray
   top-level subagent tabs, stale ``[cancelled]``/error/digest clearing with
   run-scoped child ids across Resume, parent ``finish`` model/provider
   isolation, and subagent card title hygiene.
5. 7-locale parity for the 20 WP-91103B keys (identical key sets and
   placeholders in all seven catalogs).

Every test is offline and deterministic: the only sockets are loopback
servers bound to 127.0.0.1 inside the test process.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import config as config_mod  # noqa: E402
from pedacito import config_editor  # noqa: E402
from pedacito import domcheck  # noqa: E402
from pedacito import events as events_mod  # noqa: E402
from pedacito import session_ctx  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito.gui import jobs as gui_jobs  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402

# ruff: noqa: F811
from test_gui import gui  # noqa: F401  (the shared GUI server fixture)

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed")

LOCALE_CODES = ("de", "en", "es", "fr", "ja", "pt-br", "zh")

# The 20 WP-91103B keys added to every catalog (Slice 5B).
WP91103B_KEYS = (
    "gui.tele.live_fresh",
    "gui.tele.live_cache_write",
    "gui.tele.live_cache_hit",
    "gui.tele.live_calls",
    "gui.tele.live_ctx",
    "gui.tele.live_tok_s",
    "gui.tele.live_prior",
    "gui.tele.live_cache_title",
    "gui.tele.live_calls_title",
    "gui.tele.live_ctx_title",
    "gui.tele.live_breakdown",
    "gui.tele.live_cache_row",
    "gui.tele.live_calls_row",
    "gui.tele.live_speed_row",
    "gui.tele.live_session_spend",
    "gui.subagent.no_brief",
    "gui.subagent.tokens_io",
    "gui.subagent.cached",
    "gui.subagent.reasoning",
    "gui.subagent.reasoning_subset",
)

MODEL = "wp91103b-loopback"
BRIEF_A = "BRIEF_ALPHA inspect the greet helper"
BRIEF_B = "BRIEF_BETA inspect the main entry point"

# Deterministic per-million-token pricing for every loopback profile.
PRICE_IN = 1.0
PRICE_OUT = 2.0
PRICE_CACHED = 0.5
PRICE_WRITE = 1.5

APP_SOURCE = (
    "def greet(name):\n"
    "    print('hello', name)\n"
    "\n"
    "\n"
    "def main():\n"
    "    greet('x')\n"
    "\n"
    "\n"
    "main()\n"
)


# --------------------------------------------------------------------------- #
# Deterministic provider usage payloads (one shape per real provider)
# --------------------------------------------------------------------------- #
# Every payload is a faithful spelling of what the provider reports; the
# billing normalizer (Slice 5A) must land each on the SAME normalized
# counters: prompt 800 / completion 60 / cached 500 for the parent tool turn.

TOOL_TURN_USAGE = {
    # DeepSeek: prompt_cache_hit_tokens / prompt_cache_miss_tokens.
    "deepseek": {
        "prompt_tokens": 800, "completion_tokens": 60, "total_tokens": 860,
        "prompt_cache_hit_tokens": 500, "prompt_cache_miss_tokens": 300,
    },
    # OpenRouter: nested prompt_tokens_details.cached_tokens, top-level
    # cache_write_tokens and nested completion reasoning.
    "openrouter": {
        "prompt_tokens": 800, "completion_tokens": 60, "total_tokens": 860,
        "prompt_tokens_details": {"cached_tokens": 500},
        "cache_write_tokens": 40,
        "completion_tokens_details": {"reasoning_tokens": 20},
    },
    # Alibaba DashScope (compatible mode): nested prompt_tokens_details with
    # cached_tokens AND cache_creation_tokens (explicit cache write).
    "alibaba": {
        "prompt_tokens": 800, "completion_tokens": 60, "total_tokens": 860,
        "prompt_tokens_details": {"cached_tokens": 500,
                                  "cache_creation_tokens": 40},
        "completion_tokens_details": {"reasoning_tokens": 20},
    },
    # Gemini native: usageMetadata with candidates+thoughts (additive output)
    # and cachedContentTokenCount.
    "gemini": {
        "promptTokenCount": 800, "candidatesTokenCount": 40,
        "thoughtsTokenCount": 20, "totalTokenCount": 860,
        "cachedContentTokenCount": 500,
    },
}

CHILD_USAGE = {
    "deepseek": {
        "prompt_tokens": 300, "completion_tokens": 10, "total_tokens": 310,
        "prompt_cache_hit_tokens": 150, "prompt_cache_miss_tokens": 150,
    },
    "openrouter": {
        "prompt_tokens": 300, "completion_tokens": 10, "total_tokens": 310,
        "prompt_tokens_details": {"cached_tokens": 150},
    },
    "alibaba": {
        "prompt_tokens": 300, "completion_tokens": 10, "total_tokens": 310,
        "prompt_tokens_details": {"cached_tokens": 150},
    },
    "gemini": {
        "promptTokenCount": 300, "candidatesTokenCount": 10,
        "totalTokenCount": 310, "cachedContentTokenCount": 150,
    },
}

FINISH_USAGE = {
    "deepseek": {
        "prompt_tokens": 900, "completion_tokens": 50, "total_tokens": 950,
        "prompt_cache_hit_tokens": 600, "prompt_cache_miss_tokens": 300,
    },
    "openrouter": {
        "prompt_tokens": 900, "completion_tokens": 50, "total_tokens": 950,
        "prompt_tokens_details": {"cached_tokens": 600},
    },
    "alibaba": {
        "prompt_tokens": 900, "completion_tokens": 50, "total_tokens": 950,
        "prompt_tokens_details": {"cached_tokens": 600},
    },
    "gemini": {
        "promptTokenCount": 900, "candidatesTokenCount": 50,
        "totalTokenCount": 950, "cachedContentTokenCount": 600,
    },
}

# The GUI model warmup probe ("Reply with the single word: ok") is a real
# backend call against the same loopback server; it is deterministic here so
# every aggregate stays exactly reconcilable.
PROBE_USAGE = {"prompt_tokens": 12, "completion_tokens": 1,
               "total_tokens": 13}
PROBE_USAGE_GEMINI = {"promptTokenCount": 12, "candidatesTokenCount": 1,
                      "totalTokenCount": 13}

PROVIDER_SHAPES = {
    "deepseek": {"provider": "deepseek", "model": "deepseek-chat",
                 "native_gemini": False, "nested_stream": False},
    "openrouter": {"provider": "openrouter", "model": "z-ai/glm-5.3-flash",
                   "native_gemini": False, "nested_stream": False},
    "alibaba": {"provider": "alibaba", "model": "qwen4-35b-a3b",
                "native_gemini": False, "nested_stream": True},
    "gemini": {"provider": "gemini", "model": "gemini-2.5-pro",
               "native_gemini": True, "nested_stream": False},
}

# Normalized expectations derived from the payloads above with the contract
# arithmetic (fresh = prompt - cached - cache_write; Gemini completion is
# candidates + thoughts; cost = fresh*in + cached*cached + write*write
# + output*out per million).
PROVIDER_EXPECTED = {
    "deepseek": {
        "tool": {"prompt": 800, "completion": 60, "cached": 500,
                 "cache_write": 0, "fresh": 300, "reasoning": 0,
                 "cost": 0.00067},
        "child": {"prompt": 300, "completion": 10, "cached": 150,
                  "cache_write": 0, "fresh": 150, "reasoning": 0,
                  "cost": 0.000245},
        "finish": {"prompt": 900, "completion": 50, "cached": 600,
                   "cache_write": 0, "fresh": 300, "reasoning": 0,
                   "cost": 0.0007},
    },
    "openrouter": {
        "tool": {"prompt": 800, "completion": 60, "cached": 500,
                 "cache_write": 40, "fresh": 260, "reasoning": 20,
                 "cost": 0.00069},
        "child": {"prompt": 300, "completion": 10, "cached": 150,
                  "cache_write": 0, "fresh": 150, "reasoning": 0,
                  "cost": 0.000245},
        "finish": {"prompt": 900, "completion": 50, "cached": 600,
                   "cache_write": 0, "fresh": 300, "reasoning": 0,
                   "cost": 0.0007},
    },
    "alibaba": {
        "tool": {"prompt": 800, "completion": 60, "cached": 500,
                 "cache_write": 40, "fresh": 260, "reasoning": 20,
                 "cost": 0.00069},
        "child": {"prompt": 300, "completion": 10, "cached": 150,
                  "cache_write": 0, "fresh": 150, "reasoning": 0,
                  "cost": 0.000245},
        "finish": {"prompt": 900, "completion": 50, "cached": 600,
                   "cache_write": 0, "fresh": 300, "reasoning": 0,
                   "cost": 0.0007},
    },
    "gemini": {
        "tool": {"prompt": 800, "completion": 60, "cached": 500,
                 "cache_write": 0, "fresh": 300, "reasoning": 20,
                 "cost": 0.00067},
        "child": {"prompt": 300, "completion": 10, "cached": 150,
                  "cache_write": 0, "fresh": 150, "reasoning": 0,
                  "cost": 0.000245},
        "finish": {"prompt": 900, "completion": 50, "cached": 600,
                   "cache_write": 0, "fresh": 300, "reasoning": 0,
                   "cost": 0.0007},
    },
}


# --------------------------------------------------------------------------- #
# Loopback provider server (real HTTP, deterministic frames)
# --------------------------------------------------------------------------- #

class _ProviderHarness:
    """One deterministic loopback provider server per test scenario.

    Scripts the multi-subagent GUI run: the parent's first native-tool turn
    emits TWO ``task(...)`` calls (real concurrent dispatch), each child's
    first call is held until the test releases it (so mid-run telemetry can
    be observed with both children provably in flight), and every call
    answers with the provider-shaped usage payload for its role.
    """

    def __init__(self, shape: str):
        self.shape = shape
        self.spec = PROVIDER_SHAPES[shape]
        # Reentrant: `_mark()` is called from inside locked sections.
        self.lock = threading.RLock()
        self.timeline: list[tuple[float, str]] = []
        self.parent_tool_calls = 0
        self.child_calls = {"A": 0, "B": 0}
        self.child_inflight = 0
        self.child_release = threading.Event()
        self.block_children = True
        self.tool_turns = 1
        self.probe_calls = 0
        # Negative control for parallel dispatch: emit a SINGLE task call
        # per turn (ineligible for batching -> strictly serial execution).
        self.single_task = False
        # Negative control for fabricated counters: answer with usage
        # payloads that carry ONLY prompt/completion/total (no cached,
        # cache-write or reasoning fields anywhere).
        self.bare_usage = False
        # Optional test hook: answer bare (tool-less) calls with this
        # provider-shaped usage payload instead of the untracked fallback.
        self.plain_usage = None
        self.server: LocalHTTPServer | None = None
        self.thread: threading.Thread | None = None

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        self.server = LocalHTTPServer(("127.0.0.1", 0), _make_handler(self))
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02}, daemon=True,
            name=f"wp91103b-provider-{self.shape}")
        self.thread.start()

    def stop(self) -> None:
        self.child_release.set()
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(5)
            self.thread = None
            self.server = None

    @property
    def port(self) -> int:
        assert self.server is not None
        return int(self.server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    # -- scenario control ---------------------------------------------------
    def reset_for_run(self) -> None:
        with self.lock:
            self.parent_tool_calls = 0
            self.child_calls = {"A": 0, "B": 0}
            self.child_inflight = 0
            self.tool_turns = 1
            # Per-run scenario marks: a resumed run's overlap proof must
            # never mix with the interrupted run's timeline.
            self.timeline.clear()
        self.child_release.clear()

    def _mark(self, label: str) -> None:
        with self.lock:
            self.timeline.append((time.monotonic(), label))

    def child_overlap_window(self) -> float:
        """Positive overlap window (s) between the two children's first
        calls; <= 0 when they ran serially."""
        with self.lock:
            starts = [ts for ts, lb in self.timeline
                      if lb in ("child_A_start", "child_B_start")]
            ends = [ts for ts, lb in self.timeline
                    if lb in ("child_A_end", "child_B_end")]
        if len(starts) < 2 or len(ends) < 2:
            return 0.0
        return min(ends) - max(starts)


def _brief_in_openai_msgs(msgs, brief) -> bool:
    """The brief lives in a system/user message of a CHILD run; the parent
    only ever carries it inside assistant ``tool_calls`` arguments."""
    return any(brief in str(m.get("content") or "")
               for m in msgs
               if isinstance(m, dict) and m.get("role") in ("system", "user"))


def _brief_in_gemini_body(body, brief) -> bool:
    inst = body.get("systemInstruction") or {}
    texts = [str(p.get("text") or "")
             for p in (inst.get("parts") or []) if isinstance(p, dict)]
    for content in body.get("contents") or []:
        if not isinstance(content, dict):
            continue
        if str(content.get("role") or "") != "user":
            continue
        for part in content.get("parts") or []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
    return any(brief in t for t in texts)


def _make_handler(harness: _ProviderHarness):
    shape = harness.shape
    spec = PROVIDER_SHAPES[shape]
    gemini = spec["native_gemini"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        # -- helpers --------------------------------------------------------
        def _send(self, obj, status=200):
            try:
                b = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            except Exception:
                pass  # a cancelled client may already be gone

        def _send_sse(self, frames):
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for frame in frames:
                    self.wfile.write(
                        ("data: " + json.dumps(frame) + "\n\n").encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except Exception:
                pass

        def _tool_call_response(self, calls, usage):
            return {
                "choices": [{
                    "message": {"role": "assistant", "content": None,
                                "tool_calls": calls},
                    "finish_reason": "tool_calls"}],
                "usage": usage,
            }

        def _gemini_call_response(self, parts, usage, stream=False):
            cand = {"content": {"parts": parts}, "finishReason": "STOP"}
            body = {"candidates": [cand], "usageMetadata": usage}
            if stream:
                return body
            return body

        # -- routing --------------------------------------------------------
        def do_GET(self):
            if self.path.startswith("/v1/models"):
                self._send({"object": "list",
                            "data": [{"id": spec["model"]}]})
            elif self.path.startswith("/v1beta/models"):
                self._send({"models": [{"name": f"models/{spec['model']}"}]})
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                body = {}
            harness._mark("req")
            if gemini:
                self._handle_gemini(body)
            else:
                self._handle_openai(body)

        # -- OpenAI-compatible providers (DeepSeek/OpenRouter/DashScope) ----
        def _handle_openai(self, body):
            if not self.path.endswith("/chat/completions"):
                self._send({"error": {"message": "not found"}}, status=404)
                return
            msgs = body.get("messages") or []
            child = ("A" if _brief_in_openai_msgs(msgs, BRIEF_A)
                     else "B" if _brief_in_openai_msgs(msgs, BRIEF_B) else "")
            if child:
                harness._mark(f"req_child_{child}")
                self._answer_child_openai(child, body)
                return
            last = json.dumps(msgs[-1]) if msgs else ""
            if "single word: ok" in last:
                harness.probe_calls += 1
                harness._mark("req_probe")
                self._send({"choices": [{"message": {"content": "ok"},
                                         "finish_reason": "stop"}],
                            "usage": dict(PROBE_USAGE)})
                return
            if body.get("tools"):
                harness._mark("req_parent_tools")
                self._answer_parent_openai(body)
                return
            harness._mark("req_plain")
            if harness.plain_usage is not None:
                usage = dict(harness.plain_usage)
                if body.get("stream"):
                    self._send_sse(self._stream_usage_frames(usage))
                else:
                    self._send({"choices": [{
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop"}], "usage": usage})
                return
            # Bare prose call (answer-phase fallback): untracked usage.
            self._send({"choices": [{"message": {
                "role": "assistant",
                "content": "All done. Both slices inspected."},
                "finish_reason": "stop"}], "usage": {}})

        def _answer_child_openai(self, key, body):
            with harness.lock:
                harness.child_calls[key] += 1
                first = harness.child_calls[key] == 1
                harness.child_inflight += 1
                harness._mark(f"child_{key}_start")
            if first and harness.block_children:
                # Held until the test releases: both children are then
                # provably in flight at the same time (real overlap).
                harness.child_release.wait(timeout=30)
            with harness.lock:
                harness.child_inflight -= 1
                harness._mark(f"child_{key}_end")
            usage = dict(CHILD_USAGE[shape])
            if harness.bare_usage:
                usage = {"prompt_tokens": 300, "completion_tokens": 10,
                         "total_tokens": 310}
            calls = [{
                "id": f"call_finish_{key.lower()}",
                "type": "function",
                "function": {"name": "finish",
                             "arguments": json.dumps(
                                 {"summary": f"child {key} digest done"})},
            }]
            self._send(self._tool_call_response(calls, usage))

        def _answer_parent_openai(self, body):
            with harness.lock:
                harness.parent_tool_calls += 1
                pc = harness.parent_tool_calls
            usage = dict(TOOL_TURN_USAGE[shape])
            if harness.bare_usage:
                usage = {"prompt_tokens": 800, "completion_tokens": 60,
                         "total_tokens": 860}
            if pc == 1:
                calls = [
                    {"id": "call_task_a", "type": "function",
                     "function": {"name": "task", "arguments": json.dumps(
                         {"role": "explore", "content": BRIEF_A})}},
                ]
                if not harness.single_task:
                    calls.append(
                        {"id": "call_task_b", "type": "function",
                         "function": {"name": "task", "arguments": json.dumps(
                             {"role": "explore", "content": BRIEF_B})}})
            else:
                calls = [{
                    "id": "call_finish_parent", "type": "function",
                    "function": {"name": "finish", "arguments": json.dumps(
                        {"summary": "Both slices inspected; done."})},
                }]
                usage = dict(FINISH_USAGE[shape])
                if harness.bare_usage:
                    usage = {"prompt_tokens": 900, "completion_tokens": 50,
                             "total_tokens": 950}
            # Buffered JSON: the transport consumes it identically for
            # streamed and buffered requests (usage included).
            self._send(self._tool_call_response(calls, usage))

        def _stream_usage_frames(self, usage):
            text = "delegating"
            frames = []
            if spec["nested_stream"]:
                # DashScope/Qwen native stream: choices AND usage nested
                # under `output` (Slice 5A parser path).
                frames.append({"output": {"choices": [
                    {"delta": {"content": text}, "finish_reason": None}]}})
                frames.append({"output": {"choices": [
                    {"delta": {}, "finish_reason": "stop"}],
                    "finish_reason": "stop"}})
                frames.append({"output": {"choices": [],
                                          "finish_reason": "stop"},
                               "usage": usage})
            else:
                frames.append({"choices": [
                    {"delta": {"content": text}, "finish_reason": None}]})
                frames.append({"choices": [
                    {"delta": {}, "finish_reason": "stop"}]})
                frames.append({"choices": [], "usage": usage})
            return frames

        def _stream_openai(self, calls, usage):
            self._send_sse(self._stream_usage_frames(usage))

        # -- Gemini native provider -----------------------------------------
        def _handle_gemini(self, body):
            stream = "streamGenerateContent" in self.path
            child = ("A" if _brief_in_gemini_body(body, BRIEF_A)
                     else "B" if _brief_in_gemini_body(body, BRIEF_B) else "")
            if child:
                harness._mark(f"req_child_{child}")
                self._answer_child_gemini(child, stream)
                return
            last_txt = ""
            for content in body.get("contents") or []:
                if isinstance(content, dict) and \
                        str(content.get("role") or "") == "user":
                    for part in content.get("parts") or []:
                        if isinstance(part, dict):
                            last_txt += str(part.get("text") or "")
            if "single word: ok" in last_txt:
                harness.probe_calls += 1
                self._gemini_send(
                    [{"text": "ok"}], dict(PROBE_USAGE_GEMINI), stream)
                return
            if body.get("tools"):
                self._answer_parent_gemini(body, stream)
                return
            if harness.plain_usage is not None:
                self._gemini_send([{"text": "ok"}],
                                  dict(harness.plain_usage), stream)
                return
            self._gemini_send(
                [{"text": "All done. Both slices inspected."}], {}, stream)

        def _answer_child_gemini(self, key, stream):
            with harness.lock:
                harness.child_calls[key] += 1
                first = harness.child_calls[key] == 1
                harness.child_inflight += 1
                harness._mark(f"child_{key}_start")
            if first and harness.block_children:
                harness.child_release.wait(timeout=30)
            with harness.lock:
                harness.child_inflight -= 1
                harness._mark(f"child_{key}_end")
            parts = [{"functionCall": {
                "name": "finish",
                "args": {"summary": f"child {key} digest done"}}}]
            self._gemini_send(parts, dict(CHILD_USAGE[shape]), stream)

        def _answer_parent_gemini(self, body, stream):
            with harness.lock:
                harness.parent_tool_calls += 1
                pc = harness.parent_tool_calls
            usage = dict(TOOL_TURN_USAGE[shape])
            if harness.bare_usage:
                usage = {"promptTokenCount": 800, "candidatesTokenCount": 60,
                         "totalTokenCount": 860}
            if pc == 1:
                parts = [
                    {"functionCall": {"name": "task", "args": {
                        "role": "explore", "content": BRIEF_A}}},
                    {"functionCall": {"name": "task", "args": {
                        "role": "explore", "content": BRIEF_B}}},
                ]
            else:
                parts = [{"functionCall": {
                    "name": "finish",
                    "args": {"summary": "Both slices inspected; done."}}}]
                usage = dict(FINISH_USAGE[shape])
            self._gemini_send(parts, usage, stream)

        def _gemini_send(self, parts, usage, stream):
            cand = {"content": {"parts": parts}, "finishReason": "STOP"}
            if stream:
                frames = []
                text_parts = [p.get("text") for p in parts
                              if isinstance(p, dict) and "text" in p]
                if text_parts:
                    frames.append({"candidates": [{
                        "content": {"parts": [{"text": t} for t in text_parts]}}]})
                frames.append({"candidates": [cand], "usageMetadata": usage})
                self._send_sse(frames)
                return
            self._send({"candidates": [cand], "usageMetadata": usage})

    return Handler


@pytest.fixture
def harness_factory():
    """Yield a factory of started, auto-stopped provider harnesses."""
    started: list[_ProviderHarness] = []

    def _make(shape: str) -> _ProviderHarness:
        h = _ProviderHarness(shape)
        h.start()
        started.append(h)
        return h

    yield _make
    for h in started:
        h.stop()


# --------------------------------------------------------------------------- #
# GUI project/run helpers (real backend paths)
# --------------------------------------------------------------------------- #

def _provider_config_text(shape: str, base_url: str) -> str:
    spec = PROVIDER_SHAPES[shape]
    text, _name = config_editor.starter_config_text(
        base_url, spec["model"],
        extra={"provider": spec["provider"],
               "allow_subagents": True,
               "tool_mode": "native",
               "price_input_per_mtok": PRICE_IN,
               "price_output_per_mtok": PRICE_OUT,
               "price_cached_per_mtok": PRICE_CACHED,
               "price_cache_write_per_mtok": PRICE_WRITE})
    return text


def _open_project(gui, harness: _ProviderHarness, tmp):  # noqa: F811
    """Configure the loopback provider and open a real project on it."""
    gui.post("/api/settings/setup",
             {"base_url": harness.base_url, "model": MODEL, "vram_gb": "8"})
    status, body = gui.post(
        "/api/settings/raw",
        {"file": "user", "text": _provider_config_text(harness.shape,
                                                       harness.base_url)})
    assert status == 200 and body.get("ok") is True, body
    root = tmp / "proj"
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text(APP_SOURCE, encoding="utf-8")
    status, body = gui.post("/api/project", {"path": str(root),
                                             "profile": ""})
    assert status == 202, body
    assert gui.wait_idle(60)
    # The background model probe must settle before the run starts.
    assert gui.wait_for(lambda s: s.get("model_ok") is not None, timeout=30)
    state = gui.get("/api/state")[1]
    assert state["root"] == str(root.resolve()), core.STATE.messages
    gui.root = root
    return root


def _start_multisubagent_run(gui, text=None):
    status, body = gui.post("/api/run", {
        "mode": "task",
        "text": text or "Delegate two inspections and summarize.",
        "write": "apply",
        "plan": "never",
        "execution_mode": "interleaved",
    })
    assert status == 202, body
    return body


def _wait_children_inflight(harness, timeout=30.0):
    """Wait until both children's first loopback requests are genuinely in
    flight (the deterministic overlap proof: release only after both have
    arrived, so neither child can complete before the other starts)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with harness.lock:
            n = harness.child_inflight
        if n >= 2:
            return True
        time.sleep(0.02)
    return False


def _wait_both_children_active(gui, timeout=30.0):
    """Poll /api/state until both subagents are active mid-run.

    Returns ``(state, snapshot)`` once ``active_subagent_count >= 2`` is
    observed, or ``(None, None)`` when the run ended (or timed out) without
    ever showing two active children -- the gate must never mistake a stale
    final snapshot for a mid-run observation.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = gui.get("/api/state")[1]
        tel = state.get("live_telemetry") or {}
        if int(tel.get("active_subagent_count") or 0) >= 2:
            return state, tel
        if not state.get("job"):
            break
        time.sleep(0.02)
    return None, None


def _read_receipts(root: Path) -> list[dict]:
    out = []
    rdir = root / ".pedacito" / "receipts"
    if rdir.is_dir():
        for path in sorted(rdir.glob("*.json")):
            out.append(json.loads(path.read_text(encoding="utf-8")))
    return out


def _db_child_turns(root: Path):
    db = root / ".pedacito" / "sessions.db"
    if not db.is_file():
        return []
    con = sqlite3.connect(str(db))
    try:
        return con.execute(
            "SELECT t.session_id, t.role, t.tokens_in, t.tokens_out,"
            " t.cost_usd, s.parent_session_id"
            " FROM turns t JOIN sessions s"
            " ON s.session_id = t.session_id ORDER BY t.seq").fetchall()
    finally:
        con.close()


def _live_span_attrs(page):  # noqa: F811  (Playwright page)
    """Collect every ``data-live-*`` attribute of the live strip -- its own
    root attributes plus all child <span> attributes."""
    return page.evaluate("""() => {
        const strip = document.getElementById('liveTelemetryStrip');
        const out = {};
        if (!strip) return out;
        for (const a of strip.attributes) {
            if (a.name.startsWith('data-live-')) out[a.name] = a.value;
        }
        strip.querySelectorAll('*').forEach((el) => {
            for (const a of el.attributes) {
                if (a.name.startsWith('data-live-')) out[a.name] = a.value;
            }
        });
        return out;
    }""")


def _dismiss_soft_overlay(page):  # noqa: F811
    """Dismiss the first-run auto-setup modal so it never intercepts clicks
    (WP-91103A P0 pattern)."""
    try:
        page.wait_for_selector(".overlay.soft", timeout=1500)
    except Exception:
        return
    close_btn = page.locator(".overlay.soft .modal-head button")
    if close_btn.count() > 0:
        try:
            close_btn.first.click(timeout=3000)
        except Exception:
            page.keyboard.press("Escape")
    else:
        page.keyboard.press("Escape")
    try:
        page.wait_for_selector(".overlay.soft", state="detached",
                               timeout=4000)
    except Exception:
        page.evaluate("""() => {
            const stack = (window.PDC && window.PDC.modalStack) || [];
            for (const m of stack.slice()) {
                const el = m && m.overlay;
                if (el && el.isConnected
                        && el.classList.contains('soft')) {
                    try { m.close(); } catch (e) { el.remove(); }
                }
            }
            const shell = document.getElementById('shell');
            if (shell) shell.style.removeProperty('pointer-events');
        }""")
        page.wait_for_selector(".overlay.soft", state="detached",
                               timeout=4000)
    assert page.locator(".overlay.soft").count() == 0


def _open_page(browser, url, errors):  # noqa: F811
    page = browser.new_page(viewport={"width": 1360, "height": 900})
    page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
    page.on(
        "console",
        lambda msg: errors.append(f"console: {msg.text}")
        if msg.type == "error"
        else None,
    )
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_function(
        "() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded",
        timeout=8000,
    )
    _dismiss_soft_overlay(page)
    return page


def _launch_chromium(pw):  # noqa: F811
    """Headless Chromium; a clean skip only when the browser cannot start."""
    try:
        return pw.chromium.launch(headless=True)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Chromium unavailable in this environment: {exc}")


# --------------------------------------------------------------------------- #
# 1. Multi-provider usage normalization (real LLMClient + loopback HTTP)
# --------------------------------------------------------------------------- #

@pytest.mark.network
def test_provider_usage_normalization_openai_family(harness_factory):
    """DeepSeek, OpenRouter and Alibaba DashScope usage payloads normalize
    to identical counters mid-flight -- streaming AND non-streaming -- with
    exact fresh/cached/cache-write/reasoning split and cost."""
    from pedacito.llm import LLMClient

    for shape in ("deepseek", "openrouter", "alibaba"):
        exp = PROVIDER_EXPECTED[shape]["tool"]
        for stream in (False, True):
            h = harness_factory(shape)
            try:
                cfg = config_mod.Config()
                cfg.base_url = h.base_url
                cfg.model = PROVIDER_SHAPES[shape]["model"]
                cfg.provider = PROVIDER_SHAPES[shape]["provider"]
                cfg.api_key = "loopback-key"
                cfg.api_key_env = ""
                cfg.price_input_per_mtok = PRICE_IN
                cfg.price_output_per_mtok = PRICE_OUT
                cfg.price_cached_per_mtok = PRICE_CACHED
                cfg.price_cache_write_per_mtok = PRICE_WRITE
                client = LLMClient(cfg)
                # Answer the tool-less probe call with the scripted
                # provider-shaped usage payload.
                h.plain_usage = TOOL_TURN_USAGE[shape]
                reply = client.chat([{"role": "user", "content": "hi"}],
                                    100, stream=stream)
                assert reply, shape
                stats = client.stats
                case = f"{shape}/stream={stream}"
                assert stats["prompt_tokens"] == exp["prompt"], case
                assert stats["completion_tokens"] == exp["completion"], case
                assert stats["cached_tokens"] == exp["cached"], case
                assert stats["cache_write_tokens"] == exp["cache_write"], case
                assert stats["fresh_input_tokens"] == exp["fresh"], case
                assert stats["reasoning_tokens"] == exp["reasoning"], case
                # WP-9619: reasoning is a subset of output, never added.
                assert stats["reasoning_tokens"] <= stats["completion_tokens"]
                assert stats["fresh_input_tokens"] + stats["cached_tokens"] \
                    + stats["cache_write_tokens"] <= stats["prompt_tokens"]
                assert stats["cost"] == pytest.approx(exp["cost"], abs=5e-7)
                tele = client.telemetry()
                # The client-level ribbon contract: cached share of the
                # reported prompt total (1 decimal).
                assert tele["cache_hit_pct"] == pytest.approx(
                    round(exp["cached"] / exp["prompt"] * 100, 1),
                    abs=0.05), case
                # The additive WP-91103B alias mirrors the utilization pct.
                assert tele["context_fill_pct"] == \
                    tele["context_utilization_pct"], case
                assert 0.0 < tele["context_fill_pct"] <= 100.0, case
            finally:
                h.stop()


@pytest.mark.network
def test_provider_usage_normalization_gemini_native(harness_factory):
    """Gemini native usageMetadata (candidates+thoughts additive output,
    cachedContentTokenCount) normalizes identically streaming and buffered,
    through the real /v1beta transport."""
    from pedacito.llm import LLMClient

    exp = PROVIDER_EXPECTED["gemini"]["tool"]
    for stream in (False, True):
        h = harness_factory("gemini")
        try:
            cfg = config_mod.Config()
            cfg.base_url = h.base_url
            cfg.model = PROVIDER_SHAPES["gemini"]["model"]
            cfg.provider = "gemini"
            cfg.api_key = "AIza-loopback"
            cfg.api_key_env = ""
            cfg.price_input_per_mtok = PRICE_IN
            cfg.price_output_per_mtok = PRICE_OUT
            cfg.price_cached_per_mtok = PRICE_CACHED
            cfg.price_cache_write_per_mtok = PRICE_WRITE
            client = LLMClient(cfg)
            h.plain_usage = TOOL_TURN_USAGE["gemini"]
            reply = client.chat([{"role": "user", "content": "hi"}],
                                100, stream=stream)
            assert reply, f"gemini/stream={stream}"
            stats = client.stats
            case = f"gemini/stream={stream}"
            assert stats["prompt_tokens"] == exp["prompt"], case
            # candidatesTokenCount 40 + thoughtsTokenCount 20 = 60 output.
            assert stats["completion_tokens"] == exp["completion"], case
            assert stats["cached_tokens"] == exp["cached"], case
            assert stats["cache_write_tokens"] == 0, case
            assert stats["fresh_input_tokens"] == exp["fresh"], case
            # thoughts are recorded as reasoning -- a subset of output.
            assert stats["reasoning_tokens"] == exp["reasoning"], case
            assert stats["reasoning_tokens"] <= stats["completion_tokens"]
            assert stats["cost"] == pytest.approx(exp["cost"], abs=5e-7)
        finally:
            h.stop()


@pytest.mark.network
def test_provider_usage_negative_controls_no_fabricated_counters(
        harness_factory):
    """Absent provider fields never fabricate non-zero counters, and a
    total-only response establishes the total without inventing components
    (WP-9619)."""
    from pedacito.llm import LLMClient
    from pedacito import billing

    h = harness_factory("openrouter")
    try:
        # (a) Bare usage: only prompt/completion/total reported.
        h.plain_usage = {"prompt_tokens": 100, "completion_tokens": 20,
                         "total_tokens": 120}
        cfg = config_mod.Config()
        cfg.base_url = h.base_url
        cfg.model = MODEL
        cfg.provider = "openrouter"
        cfg.api_key = "k"
        cfg.api_key_env = ""
        client = LLMClient(cfg)
        client.chat([{"role": "user", "content": "hi"}], 50)
        stats = client.stats
        assert stats["prompt_tokens"] == 100
        assert stats["completion_tokens"] == 20
        assert stats["cached_tokens"] == 0, "absent cache -> zero, not fake"
        assert stats["cache_write_tokens"] == 0
        assert stats["fresh_input_tokens"] == 100, "all-fresh honest read"
        assert stats["reasoning_tokens"] == 0

        # (b) Total-only response: total established, components never
        # derived from the total.
        evidence = billing.normalize_usage_evidence(
            {"total_tokens": 500}, provider="openrouter")
        comp = evidence["components"]
        assert comp["provider_total"]["value"] == 500
        assert comp["cached_input"]["value"] is None
        assert comp["cache_write"]["value"] is None
        assert comp["reasoning"]["value"] is None
        assert comp["fresh_input"]["value"] is None
        assert (evidence.get("checks") or {}).get("total_only") is True

        # (c) Negative cache overlap is rejected, never clamped into a
        # fabricated split.
        bad = billing.normalize_usage_evidence(
            {"prompt_tokens": 100, "completion_tokens": 10,
             "prompt_tokens_details": {"cached_tokens": 500}},
            provider="openrouter")
        checks = bad.get("checks") or {}
        assert checks.get("impossible_overlap") is True
        assert bad["components"]["fresh_input"]["value"] is None
        assert bad["components"]["fresh_input"]["valid"] is False
    finally:
        h.stop()

# --------------------------------------------------------------------------- #
# 2. Multi-subagent GUI run against real backend paths (per provider)
# --------------------------------------------------------------------------- #

def _entry_norm(ent: dict) -> dict:
    """Normalized counters for one settled ledger entry (contract
    arithmetic: fresh = prompt - cached - cache_write)."""
    prompt = int(ent.get("prompt_tokens") or 0)
    cached = int(ent.get("cached_tokens") or 0)
    write = int(ent.get("cache_write_tokens") or 0)
    try:
        fresh = int(ent.get("fresh_input_tokens"))
    except (TypeError, ValueError):
        fresh = max(0, prompt - cached - write)
    return {
        "prompt": prompt,
        "cached": cached,
        "cache_write": write,
        "fresh": fresh,
        "completion": int(ent.get("completion_tokens") or 0),
        "reasoning": int(ent.get("reasoning_tokens") or 0),
        "cost": float(ent.get("actual_usd")
                      if ent.get("actual_usd") is not None
                      else ent.get("estimated_usd") or 0.0),
    }


@pytest.mark.network
@pytest.mark.parametrize("shape", ["deepseek", "openrouter", "alibaba",
                                   "gemini"])
def test_gui_multisubagent_run_live_telemetry(shape, harness_factory,
                                              gui, tmp_path):  # noqa: F811
    """A real GUI multi-subagent run on a loopback provider populates every
    live counter mid-run and at finish, and reconciles exactly across the
    /api/state snapshot, the SSE live_telemetry events, the BillingLedger
    live summary, the persisted sessions.db and the run receipt."""
    h = harness_factory(shape)
    root = _open_project(gui, h, tmp_path)
    exp_tool = PROVIDER_EXPECTED[shape]["tool"]
    exp_child = PROVIDER_EXPECTED[shape]["child"]
    exp_finish = PROVIDER_EXPECTED[shape]["finish"]

    # Capture the SSE live_telemetry stream alongside /api/state (the GUI
    # Bus is a bounded replayable stream; consumers read events after a seq).
    sse_bus = core.STATE.bus
    sse_after = sse_bus.seq

    h.reset_for_run()
    _start_multisubagent_run(gui)

    try:
        # -- mid-run: both children held in flight --------------------------
        state, mid = _wait_both_children_active(gui)
        assert mid is not None, "never observed 2 active subagents mid-run"
        assert mid["running"] is True
        assert mid["active_subagents"] == 2
        assert mid["active_subagent_count"] == 2
        # Own bucket mid-run: the settled warmup probe (when it ran) plus
        # the parent tool turn; children have not settled yet.
        assert mid["tokens"]["cached"] == exp_tool["cached"]
        assert mid["tokens"]["cache_write"] == exp_tool["cache_write"]
        assert mid["tokens"]["reasoning"] == exp_tool["reasoning"]
        assert mid["tokens"]["input"] >= exp_tool["prompt"]
        assert mid["tokens"]["output"] >= exp_tool["completion"]
        assert mid["tokens"]["fresh_input"] == \
            mid["tokens"]["input"] - mid["tokens"]["cached"] \
            - mid["tokens"]["cache_write"]
        assert mid["subagent_tokens"]["total"] == 0
        assert mid["subagent_cost_usd"] == 0.0
        assert mid["call_count"] >= 2
        # cache-hit % is the snapshot contract: cached / (cached + fresh).
        assert mid["cache_hit_pct"] == pytest.approx(round(
            mid["cached_tokens"]
            / max(1, mid["cached_tokens"] + mid["fresh_input_tokens"]) * 100,
            2), abs=0.01)
        # Context fill reads the live parent call's prompt against the
        # configured window.
        assert mid["context_tokens"] == exp_tool["prompt"]
        assert mid["context_window"] > 0
        assert mid["context_fill_pct"] == pytest.approx(round(
            mid["context_tokens"] / mid["context_window"] * 100, 2),
            abs=0.01)
        assert mid["tok_per_s"] > 0.0
        # The nested cards are live with the real briefs.
        job_mid = state.get("job") or {}
        cards = {str(c.get("child_id")): c
                 for c in (job_mid.get("subagents") or [])}
        briefs = sorted(str(c.get("brief") or "") for c in cards.values())
        assert briefs == sorted([BRIEF_A, BRIEF_B]), briefs
        assert all(str(c.get("status")) == "running" for c in cards.values())
        # Both children's loopback requests must genuinely be in flight
        # before the release: that is what makes the post-run overlap window
        # a deterministic proof of concurrent dispatch.
        assert _wait_children_inflight(h), h.timeline
        # The live ledger agrees with the snapshot mid-run.
        with core.STATE.lock:
            live_job = core.STATE.job
        scope = getattr(live_job, "_budget_scope", None)
        ledger = getattr(scope, "ledger", None) if scope else None
        assert ledger is not None, "run has no BillingLedger scope"
        mid_summary = ledger.live_usage_summary(
            root_task_id=str(getattr(scope, "root_task_id", "") or "") or None)
        assert mid_summary["own_tokens"]["cached"] == mid["tokens"]["cached"]
        assert mid_summary["subagent_tokens"]["total"] == \
            mid["subagent_tokens"]["total"]
        assert mid_summary["calls"] == mid["call_count"]
        assert mid_summary["inclusive_cost_usd"] == pytest.approx(
            mid["inclusive_cost_usd"], abs=1e-9)
    finally:
        h.child_release.set()

    assert gui.wait_idle(60)

    # Overlap proof: both children were in flight simultaneously (the
    # scheduler really dispatched them concurrently) -- computed only after
    # the run settles so every child end mark is present.
    assert h.child_overlap_window() > 0.0, h.timeline
    assert h.child_calls == {"A": 1, "B": 1}, h.child_calls

    final_state = gui.get("/api/state")[1]
    snap = final_state.get("live_telemetry") or {}
    assert snap.get("running") is False
    assert snap["active_subagent_count"] == 0
    assert snap["active_subagents"] == 0

    # -- exact per-entry reconciliation from the durable receipt -----------
    receipts = _read_receipts(root)
    assert receipts, "no receipt written for the run"
    receipt = receipts[-1]
    entries = receipt.get("entries") or []
    by_prompt: dict[int, list[dict]] = {}
    for ent in entries:
        by_prompt.setdefault(int(ent.get("prompt_tokens") or 0), []).append(ent)
    tool_entries = by_prompt.get(exp_tool["prompt"], [])
    assert len(tool_entries) == 1
    tool = _entry_norm(tool_entries[0])
    assert tool["cached"] == exp_tool["cached"]
    assert tool["cache_write"] == exp_tool["cache_write"]
    assert tool["fresh"] == exp_tool["fresh"]
    assert tool["completion"] == exp_tool["completion"]
    assert tool["reasoning"] == exp_tool["reasoning"]
    assert tool["cost"] == pytest.approx(exp_tool["cost"], abs=5e-7)
    child_entries = [e for p, es in by_prompt.items()
                     if p == exp_child["prompt"] for e in es]
    assert len(child_entries) == 2
    for ent in child_entries:
        c = _entry_norm(ent)
        assert c["cached"] == exp_child["cached"]
        assert c["cache_write"] == exp_child["cache_write"]
        assert c["fresh"] == exp_child["fresh"]
        assert c["completion"] == exp_child["completion"]
        assert c["cost"] == pytest.approx(exp_child["cost"], abs=5e-7)
        assert str(ent.get("child_id") or "").strip(), "child attribution"
        assert str(ent.get("site") or "") == "subagent"
    finish_entries = by_prompt.get(exp_finish["prompt"], [])
    assert len(finish_entries) == 1
    finish = _entry_norm(finish_entries[0])
    assert finish["cached"] == exp_finish["cached"]
    assert finish["fresh"] == exp_finish["fresh"]
    assert finish["completion"] == exp_finish["completion"]
    assert finish["cost"] == pytest.approx(exp_finish["cost"], abs=5e-7)
    # Any further entry must be the deterministic warmup probe -- nothing
    # unaccounted-for ever slips into the reconciliation.
    probe_in = 0
    probe_out = 0
    for prompt, es in by_prompt.items():
        if prompt in (exp_tool["prompt"], exp_child["prompt"],
                      exp_finish["prompt"]):
            continue
        assert len(es) == 1 and prompt == 12, (prompt, es)
        probe = _entry_norm(es[0])
        assert probe["cached"] == 0 and probe["cache_write"] == 0
        probe_in += probe["prompt"]
        probe_out += probe["completion"]

    # -- aggregate snapshot == receipt totals (exact) -----------------------
    totals = receipt.get("totals") or {}
    assert totals["prompt_tokens"] == snap["session_tokens"]["input"]
    assert totals["cached_tokens"] == snap["cached_tokens"]
    assert totals["completion_tokens"] == snap["output_tokens"]
    assert totals["reasoning_tokens"] == snap["reasoning_tokens"]
    assert totals["settled_usd"] == pytest.approx(
        snap["inclusive_cost_usd"], abs=1e-9)
    assert totals["settled_attempts"] == snap["call_count"]
    assert snap["cached_tokens"] == exp_tool["cached"] \
        + exp_finish["cached"] + 2 * exp_child["cached"]
    assert snap["output_tokens"] == probe_out + exp_tool["completion"] \
        + 2 * exp_child["completion"] + exp_finish["completion"]
    assert snap["reasoning_tokens"] == exp_tool["reasoning"]
    assert snap["cache_write_tokens"] == exp_tool["cache_write"]
    assert snap["fresh_input_tokens"] == probe_in + exp_tool["fresh"] \
        + 2 * exp_child["fresh"] + exp_finish["fresh"]
    assert snap["cache_hit_pct"] == pytest.approx(round(
        snap["cached_tokens"]
        / max(1, snap["cached_tokens"] + snap["fresh_input_tokens"]) * 100,
        2), abs=0.01)
    # Own vs subagent split.
    assert snap["tokens"]["input"] == probe_in + exp_tool["prompt"] \
        + exp_finish["prompt"]
    assert snap["tokens"]["cached"] == \
        exp_tool["cached"] + exp_finish["cached"]
    assert snap["tokens"]["output"] == probe_out + exp_tool["completion"] \
        + exp_finish["completion"]
    assert snap["subagent_tokens"]["input"] == 2 * exp_child["prompt"]
    assert snap["subagent_tokens"]["cached"] == 2 * exp_child["cached"]
    assert snap["subagent_tokens"]["output"] == 2 * exp_child["completion"]
    assert snap["subagent_tokens"]["fresh_input"] == 2 * exp_child["fresh"]
    assert snap["subagent_tokens"]["cache_write"] == 0
    assert snap["subagent_cost_usd"] == pytest.approx(
        2 * exp_child["cost"], abs=5e-7)
    assert snap["cost_usd"] == pytest.approx(
        snap["inclusive_cost_usd"] - snap["subagent_cost_usd"], abs=1e-9)
    # Resume fields: session_cost_usd is prior + own (delegated spend rides
    # in the inclusive variants); inclusive_session mirrors inclusive.
    assert snap["prior_spend_usd"] == 0.0
    assert snap["session_cost_usd"] == pytest.approx(
        snap["prior_spend_usd"] + snap["cost_usd"], abs=1e-9)
    assert snap["inclusive_session_cost_usd"] == pytest.approx(
        snap["inclusive_cost_usd"], abs=1e-9)
    assert snap["session_cap_usd"] is None
    assert snap["remaining_session_budget_usd"] is None
    assert snap["session_tokens"]["input"] == \
        snap["tokens"]["input"] + snap["subagent_tokens"]["input"]
    # Reasoning stays a subset of output (WP-9619, no double counting).
    assert snap["reasoning_tokens"] <= snap["output_tokens"]
    assert snap["output_tokens"] == (snap["tokens"]["output"]
                                     + snap["subagent_tokens"]["output"])

    # -- SSE stream carried the same live telemetry -------------------------
    sse_events, _resync = sse_bus.wait(sse_after, timeout=2.0)
    live_events = [e for e in sse_events
                   if str(e.get("type") or "") == "live_telemetry"]
    assert live_events, "no live_telemetry SSE event during the run"
    assert any(int(e.get("active_subagent_count") or 0) >= 1
               for e in live_events), live_events[-3:]

    # -- sessions.db persists the children's usage --------------------------
    rows = _db_child_turns(root)
    child_assistants = [r for r in rows if r[1] == "assistant"
                        and int(r[2] or 0) == exp_child["prompt"]]
    assert len(child_assistants) == 2, rows
    for r in child_assistants:
        assert int(r[3] or 0) == exp_child["completion"]
        assert float(r[4] or 0.0) == pytest.approx(exp_child["cost"],
                                                   abs=5e-7)
        assert str(r[0]).startswith("ses_"), r
        assert str(r[5] or ""), "child turn must link its parent session"


# --------------------------------------------------------------------------- #
# 3. Resume cumulative spend / budget continuity
# --------------------------------------------------------------------------- #

@pytest.mark.network
def test_gui_resume_carries_prior_spend_and_enforces_remaining_cap(
        harness_factory, gui, tmp_path):  # noqa: F811
    """An interrupted run's prior spend carries across an explicit Resume:
    the resumed snapshot shows the carried spend and the REDUCED remaining
    session budget (never $0.00 / the full cap again), and a cap below the
    prior spend refuses the resumed run without any new model call."""
    h = harness_factory("deepseek")
    root = _open_project(gui, h, tmp_path)
    exp_tool = PROVIDER_EXPECTED["deepseek"]["tool"]
    exp_child = PROVIDER_EXPECTED["deepseek"]["child"]
    exp_finish = PROVIDER_EXPECTED["deepseek"]["finish"]

    # -- Run 1: strict budget; interrupted by Stop with both children held --
    status, body = gui.post("/api/run", {
        "mode": "task",
        "text": "Delegate two inspections and summarize.",
        "write": "apply",
        "plan": "never",
        "execution_mode": "interleaved",
        "strict_cost_budget": True,
        "max_cost_usd": 0.05,
    })
    assert status == 202, body
    state, mid = _wait_both_children_active(gui)
    assert mid is not None, "run 1 never reached 2 active subagents"
    assert _wait_children_inflight(h), h.timeline
    gui.post("/api/stop", {"force": True})
    assert gui.wait_idle(60)
    h.child_release.set()

    # The interrupted run is resumable (explicit action only) and its
    # durable ledger carries at least the settled parent tool turn.
    st = gui.get("/api/state")[1]
    rr = st.get("resumable_run") or {}
    assert rr.get("available") is True, rr
    assert rr.get("requires_explicit_action") is True
    assert core.STATE.retry_request is not None
    prior = gui_jobs._session_prior_usage(core.STATE)
    prior_cost = float(prior.get("cost_usd") or 0.0)
    assert prior_cost >= exp_tool["cost"], prior
    assert int(prior.get("call_count") or 0) >= 1
    receipts_r1 = _read_receipts(root)
    assert receipts_r1, "run 1 wrote no receipt"
    r1_totals = receipts_r1[-1].get("totals") or {}
    r1_settled = float(r1_totals.get("settled_usd") or 0.0)
    # The carried prior spend is exactly the durable ledger's committed
    # total (settled + any retained liability) -- never less, never zeroed.
    assert r1_settled <= prior_cost + 1e-9
    assert prior_cost == pytest.approx(
        float(r1_totals.get("total_committed_usd") or 0.0), abs=1e-9)
    assert float((receipts_r1[-1].get("totals") or {}).get(
        "settled_usd") or 0.0) >= exp_tool["cost"] - 1e-9

    # -- Negative control: a cap below the prior spend refuses the resume --
    with core.STATE.lock:
        ctx, request = core.STATE.retry_request
        request = dict(request)
    request["max_cost_usd"] = round(prior_cost / 2.0, 9)
    with core.STATE.lock:
        core.STATE.retry_request = (ctx, request)
    calls_before = h.parent_tool_calls
    status, body = gui.post("/api/run/resume", {"explicit": True})
    assert status == 202, body
    assert gui.wait_idle(60)
    h.child_release.set()
    err_text = ""
    job = core.STATE.job
    if job is not None:
        err_text = " ".join(str(getattr(job, k, "") or "") for k in
                            ("error", "stop_reason", "terminal_status"))
    st_err = str(core.STATE.error or "")
    assert "budget exhausted" in (err_text + st_err).lower(), \
        (err_text, st_err)
    # The refused resume made ZERO new model calls and never reset the
    # prior spend to $0 / the full cap.
    assert h.parent_tool_calls == calls_before
    snap_refused = (gui.get("/api/state")[1].get("live_telemetry") or {})
    assert float(snap_refused.get("prior_spend_usd") or 0.0) == \
        pytest.approx(prior_cost, abs=1e-9)

    # -- Positive: a raised cap resumes with the prior spend carried ----
    with core.STATE.lock:
        ctx, request = core.STATE.retry_request
        request = dict(request)
    request["max_cost_usd"] = 0.2
    with core.STATE.lock:
        core.STATE.retry_request = (ctx, request)
    h.reset_for_run()
    status, body = gui.post("/api/run/resume", {"explicit": True})
    assert status == 202, body

    state2, mid2 = _wait_both_children_active(gui)
    assert mid2 is not None, "resumed run never reached 2 active subagents"
    assert _wait_children_inflight(h), h.timeline
    resumed_receipt = str((state2.get("job") or {}).get("receipt_path") or "")
    assert resumed_receipt, "resumed run exposes no receipt path"
    # The resumed snapshot shows the carried prior spend and the REDUCED
    # remaining session budget -- never $0.00 / the full cap again.
    assert float(mid2.get("prior_spend_usd") or 0.0) == \
        pytest.approx(prior_cost, abs=1e-9)
    own_mid = float(mid2.get("cost_usd") or 0.0)
    assert float(mid2.get("session_cost_usd") or 0.0) == \
        pytest.approx(prior_cost + own_mid, abs=1e-9)
    cap_reduced = float(mid2.get("cap_usd") or 0.0)
    assert cap_reduced == pytest.approx(0.2 - prior_cost, abs=1e-9)
    assert float(mid2.get("session_cap_usd") or 0.0) == \
        pytest.approx(0.2, abs=1e-9)
    remaining = mid2.get("remaining_session_budget_usd")
    assert remaining is not None
    assert float(remaining) == pytest.approx(cap_reduced - own_mid,
                                             abs=1e-9)
    assert 0.0 < float(remaining) < 0.2

    h.child_release.set()
    assert gui.wait_idle(60)
    final2 = gui.get("/api/state")[1].get("live_telemetry") or {}
    receipts_r2 = _read_receipts(root)
    assert len(receipts_r2) >= 2
    # The resumed run's OWN receipt (sorted file names are task-id order,
    # not time order): read the path the resumed job exposed.
    r2_path = Path(resumed_receipt)
    assert r2_path.is_file(), resumed_receipt
    r2_receipt = json.loads(r2_path.read_text(encoding="utf-8"))
    r2_totals = r2_receipt.get("totals") or {}
    r2_settled = float(r2_totals.get("settled_usd") or 0.0)
    # Run 2's receipt carries exactly the scripted calls: tool turn + two
    # children + parent finish, each at its deterministic price.
    r2_entries = r2_receipt.get("entries") or []
    by_prompt: dict[int, list[dict]] = {}
    for ent in r2_entries:
        by_prompt.setdefault(int(ent.get("prompt_tokens") or 0), []).append(ent)
    assert len(by_prompt.get(exp_tool["prompt"], [])) == 1
    assert len(by_prompt.get(exp_child["prompt"], [])) == 2
    assert len(by_prompt.get(exp_finish["prompt"], [])) == 1
    scripted = (exp_tool["cost"] + 2 * exp_child["cost"]
                + exp_finish["cost"])
    assert r2_settled >= scripted - 5e-7
    # Cumulative session spend = prior + run 2, and the remaining budget
    # is measured against the FULL cap minus ALL spend.
    assert float(final2.get("prior_spend_usd") or 0.0) == \
        pytest.approx(prior_cost, abs=1e-9)
    assert float(final2.get("inclusive_cost_usd") or 0.0) == \
        pytest.approx(prior_cost + r2_settled, abs=1e-9)
    assert float(final2.get("inclusive_session_cost_usd") or 0.0) == \
        pytest.approx(prior_cost + r2_settled, abs=1e-9)
    assert float(final2.get("remaining_session_budget_usd") or 0.0) == \
        pytest.approx(0.2 - prior_cost - r2_settled, abs=1e-9)
    # The flat legacy remaining matches the session remaining (the ledger
    # cap is already reduced by the prior spend -- no double subtraction).
    assert float(final2.get("remaining_usd") or 0.0) == \
        pytest.approx(float(final2.get("remaining_session_budget_usd")),
                      abs=1e-9)
    assert float(final2.get("session_cost_usd") or 0.0) == \
        pytest.approx(prior_cost + float(final2.get("cost_usd") or 0.0),
                      abs=1e-9)
    # The resumed run really re-ran the two children concurrently.
    assert h.child_calls == {"A": 1, "B": 1}, h.timeline
    assert h.child_overlap_window() > 0.0


# --------------------------------------------------------------------------- #
# 4. Defect regressions (positive + negative controls)
# --------------------------------------------------------------------------- #

def _clear_child_records(*child_ids):
    """Drop daemon child records this test seeded (module-global state)."""
    from pedacito.gui.routes import jobs as jobs_routes
    with jobs_routes._CHILD_LOCK:
        for cid in child_ids:
            jobs_routes._CHILD_RECORDS.pop(cid, None)
            jobs_routes._CHILD_CANCEL_EVENTS.pop(cid, None)
            jobs_routes._CHILD_CANCELLED_IDS.discard(cid)


@pytest.mark.network
def test_defect1_last_tab_close_preserves_project_and_live_bus(
        gui, harness_factory, tmp_path):  # noqa: F811
    """Closing the LAST tab reseeds a fresh empty thread INSIDE the same
    project: root/config inherited, the closed conversation gone, and the
    live SSE bus transferred (never closed) so a listening page keeps its
    stream instead of freezing."""
    h = harness_factory("deepseek")
    root = _open_project(gui, h, tmp_path)
    default_id = core.REGISTRY.default_id
    old_state = core.REGISTRY.get(default_id)
    assert old_state is not None
    old_bus = old_state.bus
    assert old_bus is not None and not old_bus.closed
    assert str(old_state.root) == str(root.resolve())

    status, body = gui.post("/api/gui/sessions/close",
                            {"session_id": default_id, "replace": True})
    assert status == 200 and body["ok"] is True, body
    assert body["fresh"] is True
    assert body["fresh_session_id"] == default_id

    fresh = core.REGISTRY.get(default_id)
    assert fresh is not None
    # Positive: the replacement stays INSIDE the open project.
    assert str(fresh.root) == str(root.resolve())
    # ... and it is EMPTY: the closed conversation never comes back.
    assert fresh.messages == []
    status, state = gui.get("/api/state")
    assert status == 200
    assert state["messages"] == []
    assert state["root"] == str(root.resolve())
    # The project context (config) is inherited like a `+ New Tab`.
    assert fresh.cfg is not None
    assert str(getattr(fresh.cfg, "base_url", "")) == h.base_url

    # The live bus was TRANSFERRED, not closed: the old stream object is
    # still open and usable (no frozen EventSource, no dead-bus race).
    assert fresh.bus is old_bus
    assert not old_bus.closed
    seq0 = old_bus.seq
    old_bus.publish("wp91103b_ping", value=1)
    events_seen, resync = old_bus.wait(seq0, timeout=2.0)
    assert not resync
    assert any(e.get("type") == "wp91103b_ping" for e in events_seen)

    # Negative control: closing again is stable -- another fresh empty tab
    # in the same project, never a resurrection of the closed thread.
    status, body2 = gui.post("/api/gui/sessions/close",
                             {"session_id": default_id, "replace": True})
    assert status == 200 and body2["ok"] is True
    assert body2["fresh"] is True
    fresh2 = core.REGISTRY.get(default_id)
    assert fresh2 is not None and fresh2.messages == []
    assert str(fresh2.root) == str(root.resolve())


@pytest.mark.network
def test_defect2_parallel_task_calls_overlap_with_serial_control(
        gui, harness_factory, tmp_path):  # noqa: F811
    """Two eligible `task(...)` calls in one assistant turn execute with
    real overlapping start/end timestamps in the bounded pool; a single
    task call (ineligible for batching) runs strictly serially with exactly
    one child."""
    # Positive: two eligible explore tasks -> genuine overlap.
    h = harness_factory("deepseek")
    _open_project(gui, h, tmp_path)
    h.reset_for_run()
    _start_multisubagent_run(gui)
    try:
        state, mid = _wait_both_children_active(gui)
        assert mid is not None, "parallel run never showed 2 active children"
        assert _wait_children_inflight(h), h.timeline
    finally:
        h.child_release.set()
    assert gui.wait_idle(60)
    overlap = h.child_overlap_window()
    assert overlap > 0.0, h.timeline
    assert h.child_calls == {"A": 1, "B": 1}, h.timeline
    # The two children's first calls genuinely interleaved: each started
    # before the other finished.
    with h.lock:
        marks = dict((lb, ts) for ts, lb in h.timeline
                     if lb.startswith("child_"))
    assert marks["child_A_start"] < marks["child_B_end"]
    assert marks["child_B_start"] < marks["child_A_end"]
    # Nested cards, zero stray top-level tabs (Defect 3 side-check).
    tabs_after = gui.get("/api/gui/sessions")[1]
    assert [row["session_id"] for row in tabs_after.get("sessions", [])] == \
        [core.REGISTRY.default_id]

    # Negative control: a SINGLE task call never batches -> serial, one child.
    h2 = harness_factory("deepseek")
    h2.single_task = True
    _open_project(gui, h2, tmp_path / "proj2")
    h2.reset_for_run()
    _start_multisubagent_run(gui)
    try:
        # One child at a time: inflight never reaches 2.
        deadline = time.monotonic() + 30
        saw_single = False
        while time.monotonic() < deadline:
            st = gui.get("/api/state")[1]
            tel = st.get("live_telemetry") or {}
            with h2.lock:
                inflight = h2.child_inflight
            if int(tel.get("active_subagent_count") or 0) >= 1:
                saw_single = True
            assert inflight < 2, "single task call batched concurrently"
            if not st.get("job"):
                break
            time.sleep(0.02)
        h2.child_release.set()
        assert saw_single
        assert gui.wait_idle(60)
    finally:
        h2.child_release.set()
    assert h2.child_calls == {"A": 1, "B": 0}, h2.timeline
    assert h2.child_overlap_window() <= 0.0


def test_defect3_child_sessions_never_project_top_level_tabs():
    """A child subagent SessionContext never auto-creates/promotes a
    top-level registry tab (state polls from child threads resolve to the
    parent tab), while live `subagent_start` keeps children nested in the
    job cards only."""
    before_ids = set(core.REGISTRY.list_ids())
    # Positive: resolve() inside a subagent-mode session window resolves to
    # the DEFAULT tab and creates nothing for the child id.
    child_ctx = session_ctx.SessionContext(session_id="ses_stray_5c",
                                           mode="subagent")
    token = session_ctx._CURRENT_SESSION.set(child_ctx)
    try:
        resolved = core.REGISTRY.resolve()
        assert resolved.session_id == core.REGISTRY.default_id
        assert core.REGISTRY.get("ses_stray_5c", create=False) is None
    finally:
        session_ctx._CURRENT_SESSION.reset(token)

    # Negative control: a REAL (non-subagent) session context still resolves
    # to its own tab -- the guard is scoped to subagent windows only.
    gui_ctx = session_ctx.SessionContext(session_id="ses_real_tab_5c",
                                         mode="gui")
    token = session_ctx._CURRENT_SESSION.set(gui_ctx)
    try:
        resolved = core.REGISTRY.resolve()
        assert resolved.session_id == "ses_real_tab_5c"
        assert core.REGISTRY.get("ses_real_tab_5c", create=False) is not None
    finally:
        session_ctx._CURRENT_SESSION.reset(token)
    core.REGISTRY.remove("ses_real_tab_5c")
    assert set(core.REGISTRY.list_ids()) == before_ids

    # Live subagent_start during a job: zero tab changes, children nested.
    st = core.REGISTRY.create_session(session_id="tab-5c-defect3")
    try:
        job = st.begin_job("ask", "delegated run")
        assert job is not None
        try:
            tab_order_before = core.REGISTRY.tab_order()
            st.note_event("subagent_start", {
                "event": "subagent_start",
                "child_id": "stray_5c_c1", "run_id": "run_5c_d3",
                "role": "explore", "brief": "Inspect the stray tab",
                "status": "running"})
            st.note_event("subagent_start", {
                "event": "subagent_start",
                "child_id": "stray_5c_c2", "run_id": "run_5c_d3",
                "role": "explore", "brief": "Inspect another stray",
                "status": "running"})
            # Positive: no child projected as a tab / summary row.
            assert core.REGISTRY.tab_order() == tab_order_before
            ids = {row["session_id"]
                   for row in core.REGISTRY.list_summaries()}
            assert "stray_5c_c1" not in ids
            assert "stray_5c_c2" not in ids
            assert not any(s.startswith("stray_5c_") for s in ids)
            # Negative control: the children remain NESTED in the job.
            nested = {str(c.get("child_id")) for c in job.subagents}
            assert {"stray_5c_c1", "stray_5c_c2"} <= nested
            st.note_event("subagent_finished", {
                "event": "subagent_finished",
                "child_id": "stray_5c_c1", "run_id": "run_5c_d3",
                "status": "done", "ok": True})
            assert core.REGISTRY.tab_order() == tab_order_before
        finally:
            st.end_job(job)
    finally:
        core.REGISTRY.remove("tab-5c-defect3")
        _clear_child_records("stray_5c_c1", "stray_5c_c2")


def test_defect4_stale_cancelled_state_cleared_across_runs():
    """A Run-1 cancellation never poisons Run 2's fresh card for a reused
    child id: `subagent_start` with a new run_id clears stale
    error/digest/steps/conflict/swap residue, and Run-1 step/finish events
    can no longer mutate Run 2's running card."""
    from pedacito.gui.routes import jobs as jobs_routes

    st = core.REGISTRY.create_session(session_id="tab-5c-defect4")
    try:
        job = st.begin_job("ask", "resume cards")
        assert job is not None
        try:
            # Run 1: child '1' starts, then gets cancelled mid-run.
            jobs_routes._ingest_subagent_event(st, "subagent_start", {
                "child_id": "1", "run_id": "run_5c_r1",
                "role": "explore", "brief": "first run brief",
                "status": "running"})
            jobs_routes._CHILD_CANCELLED_IDS.add("1")
            jobs_routes._ingest_subagent_event(st, "subagent_finished", {
                "child_id": "1", "run_id": "run_5c_r1",
                "status": "cancelled", "error": "[cancelled]",
                "digest_preview": "stale digest from run 1",
                "tokens_in": 111, "tokens_out": 22, "cost_usd": 0.5})
            rec = jobs_routes._CHILD_RECORDS["1"]
            assert rec["status"] in core.SUBAGENT_TERMINAL_STATUSES

            # Run 2: the allocator reuses child id '1' under a NEW run.
            jobs_routes._ingest_subagent_event(st, "subagent_start", {
                "child_id": "1", "run_id": "run_5c_r2",
                "role": "explore", "brief": "second run brief",
                "status": "running"})
            rec = jobs_routes._CHILD_RECORDS["1"]
            # Positive: the fresh card carries NO terminal residue.
            assert rec["run_id"] == "run_5c_r2"
            assert rec["status"] == "running"
            assert rec["error"] == ""
            assert rec["digest_preview"] == ""
            assert rec["steps"] == []
            assert rec["conflict"] is None
            assert rec["swap"] is None
            assert rec["tokens_in"] == 0
            assert rec["tokens_out"] == 0
            assert rec["cost_usd"] == 0.0
            assert rec["brief"] == "second run brief"

            # Run-1 stragglers must never mutate the fresh Run-2 card.
            jobs_routes._ingest_subagent_event(st, "subagent_finished", {
                "child_id": "1", "run_id": "run_5c_r1",
                "status": "cancelled", "error": "[cancelled]"})
            jobs_routes._ingest_subagent_event(st, "subagent_step", {
                "child_id": "1", "run_id": "run_5c_r1", "step_index": 9,
                "action": "read", "summary": "stale step"})
            rec = jobs_routes._CHILD_RECORDS["1"]
            assert rec["status"] == "running"
            assert rec["error"] == ""
            assert not rec["steps"]
            # A dropped straggler must not roll the record's run_id back to
            # Run 1 -- or every later Run-2 event would look stale too.
            assert rec["run_id"] == "run_5c_r2"

            # Run 2's OWN terminal event still applies.
            jobs_routes._ingest_subagent_event(st, "subagent_finished", {
                "child_id": "1", "run_id": "run_5c_r2",
                "status": "done", "ok": True})
            rec = jobs_routes._CHILD_RECORDS["1"]
            assert rec["status"] == "done"
            assert rec["ok"] is True
        finally:
            st.end_job(job)
    finally:
        core.REGISTRY.remove("tab-5c-defect4")
        _clear_child_records("1")

    # JS contract: the frontend folds a fresh-run start the same way.
    chat_js = (STATIC / "views" / "chat.js").read_text(encoding="utf-8")
    assert "freshRun" in chat_js
    assert "next.error = ''" in chat_js or 'next.error = ""' in chat_js
    assert "next.digest_preview" in chat_js
    assert "next.steps = []" in chat_js


def test_defect5_parent_finish_event_keeps_parent_identity(tmp_path):
    """The parent `finish` event always records the parent's snapshotted
    model/provider/profile even when an active child worker's telemetry
    overwrote the job's last-model fields at timeout/stop; child usage is
    still recorded separately and never rewrites run identity."""
    from pedacito.config import Config

    cfg = Config()
    cfg.model = "parent-model"
    cfg.provider = "parent-provider"
    cfg.active_profile = "parent-profile"
    cfg.log_events = True
    st = core.State(session_id="tab-5c-defect5", load_global_threads=False)
    st.root = tmp_path
    try:
        job = st.begin_job("task", "interrupted run")
        assert job is not None
        job.run_id = "run_5c_finish_parent"
        # run_start snapshot (what `_emit_run_start` records).
        job._run_identity = {"model": "parent-model",
                             "provider": "parent-provider",
                             "profile": "parent-profile"}
        job._run_identity_by_run = {str(job.run_id): dict(job._run_identity)}
        # A child worker on a DIFFERENT model/provider bled into the job's
        # last telemetry while the run was active.
        job.telemetry = {"model": "child-model",
                         "provider": "child-provider"}
        job.terminal_status = "failed"
        job.stop_reason = "timeout"
        gui_jobs._emit_run_finish(str(job.run_id), tmp_path, cfg, job,
                                  err="Timed out after 30s waiting on model")
        st.end_job(job)

        recs = []
        for path in sorted((tmp_path / ".pedacito" / "events").glob("*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    recs.append(json.loads(line))
        finishes = [r for r in recs
                    if r.get("kind") == "finish"
                    and str(r.get("run_id") or "") == str(job.run_id)]
        assert len(finishes) == 1, finishes
        fin = finishes[0]
        # Positive: parent identity preserved despite the child bleed.
        assert fin.get("model") == "parent-model"
        assert fin.get("provider") == "parent-provider"
        assert fin.get("profile") == "parent-profile"
        assert fin.get("ok") is False
        assert fin.get("stop_reason") == "timeout"

        # Negative control 1: RunTelemetry folds child usage but NEVER lets
        # a child record rewrite the run's model/provider.
        rt = events_mod.RunTelemetry()
        rt.note({"prompt_tokens": 10, "completion_tokens": 5,
                 "child_id": "c_bleed", "site": "subagent",
                 "model": "child-model", "provider": "child-provider"})
        assert rt.model == "" and rt.provider == ""
        assert rt.completion_tokens == 5  # child usage still counted
        rt.note({"prompt_tokens": 20, "completion_tokens": 8,
                 "site": "call", "model": "parent-model",
                 "provider": "parent-provider"})
        assert rt.model == "parent-model"
        assert rt.provider == "parent-provider"
        assert rt.completion_tokens == 13

        # Negative control 2: without a snapshot the target model wins over
        # any stale child telemetry (tele is the LAST fallback only).
        job2 = st.begin_job("task", "no snapshot run")
        assert job2 is not None
        try:
            job2.run_id = "run_5c_finish_target"
            job2.target_model = "target-model"
            job2.target_provider = "target-provider"
            job2.target_profile = "target-profile"
            job2.telemetry = {"model": "child-model",
                              "provider": "child-provider"}
            job2.terminal_status = "cancelled"
            job2.stop_reason = "cancelled"
            gui_jobs._emit_run_finish(str(job2.run_id), tmp_path, cfg, job2,
                                      err="stopped")
            st.end_job(job2)
        finally:
            pass
        recs2 = []
        for path in sorted((tmp_path / ".pedacito" / "events").glob("*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    recs2.append(json.loads(line))
        finishes2 = [r for r in recs2
                     if r.get("kind") == "finish"
                     and str(r.get("run_id") or "") == str(job2.run_id)]
        assert len(finishes2) == 1
        assert finishes2[0].get("model") == "target-model"
        assert finishes2[0].get("provider") == "target-provider"
        assert finishes2[0].get("model") != "child-model"
    finally:
        st.bus.close()


def test_defect6_subagent_card_title_hygiene():
    """Subagent card titles summarize the worker's brief -- raw harness/tool
    labels (`tool_call`, `finish`, bare `task`, JSON blobs) never surface."""
    from pedacito.gui.routes import jobs as jobs_routes

    # Positive: a clean brief survives verbatim.
    assert jobs_routes._child_brief_title(
        "Inspect the greet helper and report call sites") == \
        "Inspect the greet helper and report call sites"
    # Negative: generic harness vocabulary collapses to "" (the frontend
    # falls back to the localized neutral label).
    for bad in ("tool_call", "toolcall", "finish", "finished", "task",
                "tasks", "worker", "subagent", "run", "job", "-", "--",
                "n/a", "none", "", "   ", "tool_call()", "finish.",
                "step", "spawn", "delegated"):
        assert jobs_routes._child_brief_title(bad) == "", bad
    # A JSON blob keeps only a human field, never raw metadata.
    assert jobs_routes._child_brief_title(
        '{"brief": "Real brief here"}') == "Real brief here"
    assert jobs_routes._child_brief_title(
        '{"meta": {"tool": "finish"}, "ok": true}') == ""
    # Activity labels: generic actions alone are dropped; summaries kept.
    assert jobs_routes._child_activity_label("tool_call", "") == ""
    assert jobs_routes._child_activity_label("finish", "") == ""
    assert jobs_routes._child_activity_label("read", "read app.py") == \
        "read read app.py"
    assert jobs_routes._child_activity_label("finish", "done inspecting") \
        == "done inspecting"
    # Record/view integration: sanitized titles ride the card views.
    clean = jobs_routes._sanitize_child_record(
        {"child_id": "c_title_a", "brief": "tool_call", "task": "finish"})
    assert clean["brief"] == ""
    assert clean["task"] == ""
    view = jobs_routes._job_subagent_view(
        {"child_id": "c_title_b", "brief": "Inspect the main entry point",
         "status": "running"})
    assert view["brief"] == "Inspect the main entry point"
    assert view["activity"] == ""

    # JS contract: the card title falls back to the localized neutral line.
    agents_js = (STATIC / "views" / "agents.js").read_text(encoding="utf-8")
    assert "subagentBriefText" in agents_js
    assert "gui.subagent.no_brief" in agents_js
    assert "tool_call" in agents_js  # generic-label filter is present


# --------------------------------------------------------------------------- #
# 5. 7-locale parity for the WP-91103B keys
# --------------------------------------------------------------------------- #

def test_wp91103b_locale_parity_seven_locales():
    """All 7 catalogs carry the 20 WP-91103B keys with identical key sets
    and identical placeholders."""
    assert len(WP91103B_KEYS) == 20
    key_sets: dict[str, set] = {}
    catalogs: dict[str, dict] = {}
    for code in LOCALE_CODES:
        data = json.loads(
            (LOCALES / f"{code}.json").read_text(encoding="utf-8"))
        catalogs[code] = data
        key_sets[code] = set(data)
        for key in WP91103B_KEYS:
            val = data.get(key)
            assert isinstance(val, str) and val.strip(), (code, key)
    en_keys = key_sets["en"]
    for code in LOCALE_CODES:
        assert key_sets[code] == en_keys, {
            "locale": code,
            "missing": sorted(en_keys - key_sets[code]),
            "extra": sorted(key_sets[code] - en_keys),
        }
    placeholder = re.compile(r"\{([^{}]+)\}")
    for key in WP91103B_KEYS:
        base = set(placeholder.findall(catalogs["en"][key]))
        for code in LOCALE_CODES:
            got = set(placeholder.findall(catalogs[code][key]))
            assert got == base, (code, key, got, base)
    # The Resume prior-spend placeholder is the one interpolated key.
    assert "{usd}" in catalogs["en"]["gui.tele.live_prior"]


# --------------------------------------------------------------------------- #
# 6. Real-Chromium Playwright verification (0 skips when Chromium is present)
# --------------------------------------------------------------------------- #

def _page_run_status(page) -> int:
    """Trigger the scripted multi-subagent run through the page's own fetch
    (the real GUI backend path) and return the HTTP status."""
    return page.evaluate("""() => window.fetch('/api/run', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            mode: 'task',
            text: 'Delegate two inspections and summarize.',
            write: 'apply',
            plan: 'never',
            execution_mode: 'interleaved'})
    }).then((r) => r.status)""")


def _wait_strip_attr(page, attr, value, timeout=30.0):
    """Poll the live strip until ``attr`` equals ``value`` (Python-side
    polling keeps the failure message honest about what was actually seen)."""
    deadline = time.monotonic() + timeout
    attrs: dict = {}
    while time.monotonic() < deadline:
        attrs = _live_span_attrs(page)
        if str(attrs.get(attr)) == str(value):
            return attrs
        time.sleep(0.05)
    raise AssertionError(
        f"#liveTelemetryStrip attribute {attr!r} never reached "
        f"{value!r} within {timeout}s; last seen: {attrs}")


@pytest.fixture
def clean_tabs():
    """Start and end each Playwright scenario on a pristine single-tab bar
    (a sibling test's created tab must never leak into these contracts)."""
    for sid in core.REGISTRY.list_ids():
        if sid != core.REGISTRY.default_id:
            core.REGISTRY.remove(sid)
    core.REGISTRY.tab_order()
    core.REGISTRY.activate(core.REGISTRY.default_id)
    yield
    for sid in core.REGISTRY.list_ids():
        if sid != core.REGISTRY.default_id:
            core.REGISTRY.remove(sid)
    core.REGISTRY.tab_order()
    core.REGISTRY.activate(core.REGISTRY.default_id)


@requires_pw
def test_playwright_live_telemetry_strip_multisubagent_run(
        gui, harness_factory, tmp_path, clean_tabs):  # noqa: F811
    """The actual GUI page in real Chromium renders non-zero live counters
    on the #liveTelemetryStrip child <span> data attributes mid-run and at
    finish, reconciling with the BillingLedger receipt and sessions.db."""
    from playwright.sync_api import sync_playwright

    h = harness_factory("openrouter")
    root = _open_project(gui, h, tmp_path)
    h.reset_for_run()

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = _launch_chromium(p)
        try:
            page = _open_page(browser, url, errors)
            assert _page_run_status(page) == 202

            # -- mid-run: both children held in flight ----------------------
            _wait_strip_attr(page, "data-live-active-subagents", 2)
            attrs = _live_span_attrs(page)
            assert attrs, "live strip rendered no data-live-* attributes"
            # Exact provider-invariant counters mid-run (the settled warmup
            # probe carries no cached/write/reasoning tokens).
            assert attrs["data-live-cached"] == "500"
            assert attrs["data-live-cache-write"] == "40"
            assert attrs["data-live-reasoning"] == "20"
            assert int(attrs["data-live-output"]) >= 60
            assert int(attrs["data-live-fresh-input"]) >= 260
            assert int(attrs["data-live-calls"]) >= 2
            assert attrs["data-live-active-subagents"] == "2"
            ctx_pct = float(attrs["data-live-context-pct"])
            assert 0.0 < ctx_pct < 100.0
            assert float(attrs["data-live-tok-s"]) > 0.0
            assert float(attrs["data-live-cost"]) > 0.0
            assert int(attrs["data-live-tokens"]) > 800
            # cache-write chip stays consistent with cache_hit_pct.
            hit = float(attrs["data-live-cache-hit"])
            fresh = int(attrs["data-live-fresh-input"])
            cached = int(attrs["data-live-cached"])
            assert hit == pytest.approx(
                cached / max(1, cached + fresh) * 100, abs=0.05)
            # Children have not settled yet: no subagent token chip.
            assert "data-live-subagent-tokens" not in attrs

            # -- finish: release the held children ---------------------------
            h.child_release.set()
            _wait_strip_attr(page, "data-live-running", "false")
            final = _live_span_attrs(page)
            assert final["data-live-active-subagents"] == "0"
            assert final["data-live-subagent-tokens"] == "620"
            # The strip's token counters ride the COORDINATOR bucket; the
            # delegated spend rides data-live-subagent-tokens + the
            # inclusive cost (own cached 500+600; children 300 cached).
            assert final["data-live-cached"] == "1100"
            assert final["data-live-cache-write"] == "40"
            assert final["data-live-reasoning"] == "20"
            assert int(final["data-live-output"]) >= 110
            assert int(final["data-live-fresh-input"]) >= 560

            # -- reconciliation: BillingLedger receipt -----------------------
            receipts = _read_receipts(root)
            assert receipts, "no receipt for the Playwright run"
            totals = receipts[-1].get("totals") or {}
            assert int(totals["cached_tokens"]) == 1400
            assert int(totals["cache_write_tokens"]) == 40
            assert int(totals["reasoning_tokens"]) == 20
            cost_attr = float(final["data-live-cost"])
            assert cost_attr == pytest.approx(
                float(totals["settled_usd"]), abs=5e-5)

            # -- reconciliation: sessions.db child turns ---------------------
            rows = _db_child_turns(root)
            child_assistants = [r for r in rows if r[1] == "assistant"
                                and int(r[2] or 0) == 300]
            assert len(child_assistants) == 2, rows
            for r in child_assistants:
                assert int(r[3] or 0) == 10
                assert float(r[4] or 0.0) == pytest.approx(0.000245,
                                                           abs=5e-7)
            page.close()
        finally:
            h.child_release.set()
            browser.close()
    assert errors == [], errors


@requires_pw
def test_playwright_live_telemetry_negative_and_stale_controls(
        gui, harness_factory, tmp_path, clean_tabs):  # noqa: F811
    """Negative controls in real Chromium: a provider that reports NO
    cache/cache-write/reasoning fields never renders fake non-zero numbers
    on the strip, and per-tab telemetry resets -- a fresh tab never shows
    the previous run's stale values."""
    from playwright.sync_api import sync_playwright

    h = harness_factory("openrouter")
    h.bare_usage = True
    _open_project(gui, h, tmp_path)
    h.reset_for_run()

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = _launch_chromium(p)
        try:
            page = _open_page(browser, url, errors)
            assert _page_run_status(page) == 202
            _wait_strip_attr(page, "data-live-active-subagents", 2)
            attrs = _live_span_attrs(page)
            # Absent provider fields render as honest zeros -- never fake.
            assert attrs["data-live-cached"] == "0"
            assert attrs["data-live-cache-write"] == "0"
            assert attrs["data-live-cache-hit"] == "0"
            assert attrs["data-live-reasoning"] == "0"
            assert int(attrs["data-live-fresh-input"]) >= 800
            assert int(attrs["data-live-output"]) >= 60

            h.child_release.set()
            _wait_strip_attr(page, "data-live-running", "false")
            final = _live_span_attrs(page)
            assert final["data-live-cached"] == "0"
            assert final["data-live-cache-write"] == "0"
            assert final["data-live-reasoning"] == "0"
            # Real token/call accounting still rides along (no over-correction).
            assert final["data-live-subagent-tokens"] == "620"
            assert float(final["data-live-cost"]) > 0.0

            # Stale control: a fresh tab resets the per-tab live telemetry;
            # the previous run's strip must never carry over.
            new_sid = page.evaluate("""() => window.fetch(
                '/api/gui/sessions/new', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({title: 'Tab 5C stale control'})
                }).then((r) => r.json()).then((j) => j.session_id)""")
            assert new_sid
            page.locator(
                f"#sessionTabs .sess-tab[data-session-id='{new_sid}']"
            ).click()
            page.wait_for_function(
                """(sid) => window.PDC.S.activeSessionId === sid""",
                arg=new_sid, timeout=8000)
            page.wait_for_timeout(300)
            assert page.locator("#liveTelemetryStrip").count() == 0, \
                "stale live telemetry carried into the fresh tab"
            # The original tab still holds its own (completed) strip.
            page.locator(
                f"#sessionTabs .sess-tab"
                f"[data-session-id='{core.REGISTRY.default_id}']").click()
            page.wait_for_function(
                """(sid) => window.PDC.S.activeSessionId === sid""",
                arg=core.REGISTRY.default_id, timeout=8000)
            page.wait_for_function("""() => {
                const el = document.querySelector(
                    '#liveTelemetryStrip [data-live-subagent-tokens]');
                return !!el
                    && el.getAttribute('data-live-subagent-tokens') === '620';
            }""", timeout=8000)
            restored = _live_span_attrs(page)
            assert restored.get("data-live-subagent-tokens") == "620"
            page.close()
        finally:
            h.child_release.set()
            browser.close()
    assert errors == [], errors


@requires_pw
def test_playwright_last_tab_close_keeps_project_alive(
        gui, harness_factory, tmp_path, clean_tabs):  # noqa: F811
    """Defect 1 in real Chromium: closing the LAST tab through the visible
    close button reseeds a fresh empty tab INSIDE the same project, the page
    stays usable (no frozen SSE/loop), and the closed conversation never
    reopens."""
    from playwright.sync_api import sync_playwright

    h = harness_factory("deepseek")
    root = _open_project(gui, h, tmp_path)
    default_id = core.REGISTRY.default_id
    old_state = core.REGISTRY.get(default_id)
    assert old_state is not None
    old_bus = old_state.bus

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = _launch_chromium(p)
        try:
            page = _open_page(browser, url, errors)
            page.wait_for_selector("#sessionTabs .sess-tab", timeout=8000)
            assert page.locator("#sessionTabs .sess-tab").count() == 1

            # Close the only tab through its visible close button.
            page.locator(
                f"#sessionTabs .sess-tab"
                f"[data-session-id='{default_id}'] "
                f".sess-tab-close").click()

            # The shell reseeds ONE fresh tab on the same default id and
            # activates it -- never orphaned, never the closed thread back.
            page.wait_for_function(
                """() => document.querySelectorAll(
                    '#sessionTabs .sess-tab').length === 1""",
                timeout=8000)
            page.wait_for_function(
                """(sid) => window.PDC.S.activeSessionId === sid""",
                arg=default_id, timeout=8000)
            assert page.locator(
                f"#sessionTabs .sess-tab.on"
                f"[data-session-id='{default_id}']").count() == 1

            # Server truth: fresh EMPTY thread inside the SAME project.
            status, state = gui.get(f"/api/state?session_id={default_id}")
            assert status == 200
            assert state["messages"] == []
            assert state["root"] == str(root.resolve())
            fresh = core.REGISTRY.get(default_id)
            assert fresh is not None and fresh.messages == []
            assert str(fresh.root) == str(root.resolve())

            # The live SSE bus was transferred and stays usable (no freeze):
            # the page's next poll/subscribe path works and the bus still
            # delivers events.
            assert fresh.bus is old_bus
            assert not old_bus.closed
            seq0 = old_bus.seq
            old_bus.publish("wp91103b_alive", value=2)
            seen, resync = old_bus.wait(seq0, timeout=2.0)
            assert not resync
            assert any(e.get("type") == "wp91103b_alive" for e in seen)

            # The page itself is still alive: a same-origin fetch resolves
            # and no page/console error occurred.
            poll = page.evaluate("""() => window.fetch('/api/state')
                .then((r) => r.status)""")
            assert poll == 200
            page.close()
        finally:
            browser.close()
    assert errors == [], errors
