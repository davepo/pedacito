"""v0.8.5 dogfood resilience: local-model streaming, interleaved and read-range.

Three live dogfood failures, fixed together because each one is a small local
model repeating something the harness failed to bound:

* BUG-004 -- DaisyRose-27B (thinking disabled) streamed ~200 repeating `</s>`
  lines as visible text. The cycle detector needs an 80+ char cycle, so the
  special-token loop ran to the token cap. A run of five literal EOS/chat-stop
  tokens now aborts the stream and the trailing spam is stripped; one or two
  mentions in prose/HTML never abort.
* BUG-010 -- qwopus3_5-9b wrote `{"tool_calls": [...]}` as plain assistant text
  with a missing `name`; the turn looked like prose and ended with
  `[no edit blocks in the reply]`. A runnable envelope is recovered and a
  broken one gets one bounded corrective protocol message (never a silent
  stop).
* BUG-012a -- qwopus3_5-9b asked for `read src/main.js` with start=226,
  end=223 six times in a row. `tool_read` now rejects an inverted range with
  the corrected values, and gather stops after a repeat of an identical
  failed step instead of resetting its repeat counter.

Offline and deterministic: no model server, no network.
"""
from __future__ import annotations

import copy
import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod
from pedacito import tools
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.interleaved import (parse_text_tool_calls, run_interleaved,
                                  text_tool_calls_error)
from pedacito.llm import LLMClient
from pedacito.loop import gather as gather_mod


# =========================================================================
# BUG-004: special-token repetition in the streaming guard
# =========================================================================
class _Resp:
    def __init__(self, lines=None):
        self.status_code = 200
        self._lines = list(lines or [])
        self.headers = {"Content-Type": "text/event-stream"}
        self.text = ""
        self.closed = False
        self.consumed = 0

    def iter_lines(self, decode_unicode=False):
        for line in self._lines:
            self.consumed += 1
            yield line

    def json(self):
        return None

    def close(self):
        self.closed = True


def _cfg(**kw):
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "tiny"
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _sse(obj) -> str:
    return "data: " + json.dumps(obj)


def _chunk(text: str = "", finish=None) -> str:
    return _sse({"choices": [{"delta": {"content": text},
                              "finish_reason": finish}]})


def _client_with_stream(monkeypatch, lines):
    resp = _Resp(lines)
    monkeypatch.setattr("pedacito.llm.requests.post",
                        lambda *a, **k: resp)
    client = LLMClient(_cfg())
    client.echo_stream = False
    return client, resp


def _ask(client) -> str:
    return client.chat([{"role": "user", "content": "hi"}], 100, stream=True)


def test_special_token_repetition_aborts_early_and_strips_the_spam(monkeypatch):
    lines = [_chunk("Here is the fix.\n")]
    lines += [_chunk("</s>\n")] * 12
    lines += ["data: [DONE]"]
    client, resp = _client_with_stream(monkeypatch, lines)

    text = _ask(client)

    assert text == "Here is the fix."
    assert client.stream_repetition is True
    assert client.stream_truncated is True
    assert client._nudge_presence is True
    # Aborted on the fifth token, long before the 12-line spam was consumed.
    assert resp.consumed <= 7


def test_ordinary_mentions_of_a_stop_token_never_abort(monkeypatch):
    lines = [
        _chunk("Close the tag with </s> when the answer ends.\n"),
        _chunk("A code sample may quote </s> twice; that is fine.\n"),
        "data: [DONE]",
    ]
    client, _resp = _client_with_stream(monkeypatch, lines)

    text = _ask(client)

    assert "</s>" in text and "code sample" in text
    assert client.stream_repetition is False
    assert client.stream_truncated is False


def test_strip_helper_keeps_a_single_token_and_drops_a_trailing_run():
    from pedacito.llm.streaming import strip_trailing_stop_token_spam

    assert strip_trailing_stop_token_spam(
        "Done.\n</s>\n</s>\n</s>\n") == "Done."
    assert strip_trailing_stop_token_spam(
        "the end token is </s>") == "the end token is </s>"
    assert strip_trailing_stop_token_spam("no tokens") == "no tokens"


# =========================================================================
# BUG-010: bare text `{"tool_calls": [...]}` in interleaved mode
# =========================================================================
VALID = frozenset({"read", "edit_file", "write_file", "finish"})


def test_bare_text_tool_calls_envelope_is_recovered():
    text = ('I will look first.\n```json\n{"tool_calls": [{"name": "read", '
            '"arguments": {"path": "a.py"}}]}\n```')
    calls = parse_text_tool_calls(text, VALID)
    assert [(c.name, c.arguments) for c in calls] == [("read", {"path": "a.py"})]
    # A runnable envelope is dispatched by the normal parser, never corrected.
    assert text_tool_calls_error(text, VALID) == ""


def test_missing_name_envelope_gets_a_corrective_protocol_message():
    text = '{"tool_calls": [{"arguments": {"path": "a.py"}}]}'
    assert parse_text_tool_calls(text, VALID) == []
    err = text_tool_calls_error(text, VALID)
    assert "no tool `name`" in err
    # prose, and an envelope with one runnable call, need no correction
    assert text_tool_calls_error("just prose", VALID) == ""
    assert text_tool_calls_error(
        '{"tool_calls": [{"name": "read", "arguments": {"file": "a"}}, '
        '{"arguments": {}}]}', VALID) == ""
    # a truncated envelope is reported, never silently treated as prose
    assert "could not be parsed" in text_tool_calls_error(
        '{"tool_calls": [{"name": "read", "arguments": {"file": "a.py"',
        VALID)


class _EnvelopeTools:
    """A native-channel double whose scripted turns may arrive as plain text.

    Each step is either a list of `(tool, arguments)` calls or a dict with
    `content` (the raw assistant text, e.g. a text-emitted tool envelope)."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests: list[list] = []

    def chat_tools(self, messages, tools_, max_tokens, **kw):
        self.requests.append(copy.deepcopy(messages))
        step = self.steps.pop(0) if self.steps else [("finish", {"summary": "ok"})]
        if isinstance(step, dict):
            return {"content": step.get("content", ""),
                    "usage": {"completion_tokens": 20}, "tool_calls": []}
        return {"content": "", "usage": {"completion_tokens": 20}, "tool_calls": [
            {"id": f"call_{len(self.requests)}_{i}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}
            for i, (name, args) in enumerate(step)]}


def _agent(tmp_path, client, files=None):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in (files or {"a.py": "def a():\n    return 1\n"}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, Agent(idx, client, cfg)


def _tool_outputs(res) -> list[str]:
    return [m["content"] for m in res.transcript if m["role"] == "tool"]


def test_interleaved_recovers_a_runnable_text_envelope(tmp_path):
    client = _EnvelopeTools([
        {"content": '```json\n{"tool_calls": [{"name": "read", '
                    '"arguments": {"path": "a.py"}}]}\n```'},
        [("finish", {"summary": "looked"})],
    ])
    _root, agent = _agent(tmp_path, client)

    res = run_interleaved(agent, "explore the project", apply=False)

    assert res.ok and res.stop_reason == "finish" and res.summary == "looked"
    assert any("def a" in out for out in _tool_outputs(res))


def test_interleaved_corrects_a_name_less_envelope_then_recovers(tmp_path):
    client = _EnvelopeTools([
        {"content": '{"tool_calls": [{"arguments": {"path": "a.py"}}]}'},
        {"content": '{"tool_calls": [{"name": "read", '
                    '"arguments": {"path": "a.py"}}]}'},
        [("finish", {"summary": "looked"})],
    ])
    _root, agent = _agent(tmp_path, client)

    res = run_interleaved(agent, "explore the project", apply=False)

    assert res.ok and res.stop_reason == "finish"
    assert any("def a" in out for out in _tool_outputs(res))
    nudge = client.requests[1][-1]
    assert nudge["role"] == "user"
    assert "could not be executed" in nudge["content"]
    assert '{"tool_calls": [{"name": "read"' in nudge["content"]
    assert "Valid tool names:" in nudge["content"]


def test_interleaved_stops_with_the_protocol_error_on_a_second_bad_envelope(
        tmp_path):
    bad = '{"tool_calls": [{"arguments": {"path": "a.py"}}]}'
    client = _EnvelopeTools([{"content": bad}, {"content": bad},
                             [("finish", {"summary": "never"})]])
    _root, agent = _agent(tmp_path, client)

    res = run_interleaved(agent, "explore the project", apply=False)

    assert not res.ok and res.stop_reason == "error"
    assert "could not be executed" in res.error
    # The correction is offered once, then the run stops: no infinite loop.
    assert len(client.requests) == 2


# =========================================================================
# BUG-012a: inverted read line range (start > end)
# =========================================================================
def test_tool_read_rejects_an_inverted_range_with_the_corrected_hint(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.js").write_text(
        "\n".join(f"line{i}" for i in range(1, 301)) + "\n", encoding="utf-8")
    index = types.SimpleNamespace(
        root=tmp_path,
        resolve_file=lambda name: name,
        in_file=lambda _rel: [],
    )

    out = tools.tool_read(index, Config(), "src/main.js", 226, 223)

    assert out.startswith("ERROR: inverted line range")
    assert "start=226" in out and "end=223" in out
    assert "start=223, end=226" in out


def test_tool_read_still_serves_a_valid_range(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.js").write_text(
        "\n".join(f"line{i}" for i in range(1, 11)) + "\n", encoding="utf-8")
    index = types.SimpleNamespace(
        root=tmp_path,
        resolve_file=lambda name: name,
        in_file=lambda _rel: [],
    )

    out = tools.tool_read(index, Config(), "src/main.js", 1, 5)

    assert "src/main.js lines 1-5:" in out
    assert "1 | line1" in out and "5 | line5" in out


def test_gather_rejects_an_inverted_read_range_before_dispatch():
    err = gather_mod.inverted_read_range_error(
        {"action": "read", "file": "src/main.js", "start": 226, "end": 223})
    assert err.startswith("ERROR: inverted line range")
    assert "start=223, end=226" in err
    assert gather_mod.inverted_read_range_error(
        {"action": "read", "file": "a.js", "start": 1, "end": 5}) == ""
    assert gather_mod.inverted_read_range_error(
        {"action": "grep", "pattern": "x", "start": 9, "end": 2}) == ""


def test_a_repeated_failed_step_stops_gather_quickly():
    assert gather_mod._failed_repeat_should_stop(2) is False
    assert gather_mod._failed_repeat_should_stop(3) is True
    assert gather_mod._MAX_FAILED_STEP_REPEATS <= 3


def test_interleaved_read_tool_rejects_an_inverted_range(tmp_path):
    client = _EnvelopeTools([
        [("read", {"file": "a.py", "start_line": 226, "end_line": 223})],
        [("finish", {"summary": "ok"})],
    ])
    _root, agent = _agent(tmp_path, client,
                          files={"a.py": "def a():\n    return 1\n"})

    res = run_interleaved(agent, "explore the project", apply=False)

    assert res.ok
    assert any("ERROR: inverted line range" in out
               for out in _tool_outputs(res))
