"""Dogfood cycle 2 regressions (R-204): calibration bounds and config output.

B4 (P1): `pdc calibrate` on a thinking model at a large context pin let one
probe inherit the runtime step/answer budgets and generate tens of thousands of
hidden-reasoning tokens. Calibration probes must be hard-capped per call, ask
for thinking off (the wire layer turns that into "low" for always-on models),
and keep the dedicated thinking A/B probe at the real answer budget.

B11 (P2): `pdc config --check 2>&1` spliced the first stderr `[security]`
warning onto the last stdout model-card line. The card/config output must be
flushed and end on a new line before the lint writes to stderr.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import modelcard, profiler  # noqa: E402
from pedacito.cli import cmd_tools  # noqa: E402
from pedacito.config import Config  # noqa: E402

LOCAL = "http://127.0.0.1:11434/v1"


def _cfg(model="mystery-7b", **kw):
    cfg = Config(base_url=LOCAL, model=model)
    cfg.auto_refresh_model_catalog = False
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# --------------------------------------------------------------------------- #
# B4: per-call probe budgets
# --------------------------------------------------------------------------- #

class _StepClient:
    def __init__(self):
        self.calls = []

    def chat_json(self, messages, schema, max_tokens, **kw):
        self.calls.append((max_tokens, kw.get("disable_thinking")))
        return {"action": "read", "file": "src/scheduler.py", "reasoning": "r"}


def test_step_probe_budget_is_capped_at_a_large_context_pin():
    cfg = _cfg(model="qwen3_5-4b", max_tokens_step=8192,
               context_tokens=131072)
    budget = modelcard._probe_step_budget(cfg)
    assert 256 <= budget <= modelcard._STEP_PROBE_MAX
    # A normal runtime step budget is not inflated by the calibration floor.
    small = _cfg(model="qwen3_5-4b", max_tokens_step=400)
    assert modelcard._probe_step_budget(small) == 400


def test_tool_choice_probes_never_spend_the_runtime_step_budget():
    cfg = _cfg(model="qwen3_5-4b", max_tokens_step=8192,
               context_tokens=131072)
    client = _StepClient()
    modelcard._t_tool_choice(client, cfg)
    assert len(client.calls) == len(modelcard._SCENARIOS) + 2
    assert all(budget <= modelcard._STEP_PROBE_MAX
               for budget, _off in client.calls)
    assert all(off is True for _budget, off in client.calls)


class _RecordingChatClient:
    last_finish_reason = "stop"

    def __init__(self, reply=""):
        self.reply = reply
        self.calls = []

    def chat(self, messages, max_tokens, **kw):
        self.calls.append((max_tokens, kw.get("disable_thinking")))
        return self.reply


def test_skill_and_honesty_probes_ask_for_thinking_off_and_stay_bounded():
    cfg = _cfg(max_tokens_answer=8192)

    edits = _RecordingChatClient()
    modelcard._t_edit_format(edits, cfg)
    assert len(edits.calls) == len(modelcard._EDIT_TASKS)
    assert all(budget <= modelcard._SKILL_PROBE_MAX
               for budget, _off in edits.calls)
    assert all(off is True for _budget, off in edits.calls)

    creation = _RecordingChatClient()
    modelcard._t_file_creation_honesty(creation, cfg)
    assert len(creation.calls) == len(modelcard._FILE_CREATION_TASKS)
    assert all(budget <= modelcard._SKILL_PROBE_MAX
               for budget, _off in creation.calls)
    assert all(off is True for _budget, off in creation.calls)

    continuation = _RecordingChatClient()
    modelcard._t_continuation(continuation, cfg)
    assert len(continuation.calls) == 1
    budget, off = continuation.calls[0]
    assert budget <= modelcard._SKILL_PROBE_MAX and off is True


class _ThinkingClient:
    last_finish_reason = "stop"
    last_reasoning_chars = 0

    def __init__(self):
        self.calls = []

    def chat(self, messages, max_tokens, disable_thinking=None, **kw):
        self.calls.append((max_tokens, disable_thinking))
        return "return lapses >= 10"


def test_thinking_ab_probe_keeps_the_real_answer_budget():
    cfg = _cfg(model="qwen3_5-4b", max_tokens_answer=4096)
    client = _ThinkingClient()
    on_ok, off_ok, notes = modelcard._t_thinking(client, cfg)
    assert (on_ok, off_ok, notes) == (True, True, [])
    # The dedicated A/B arm must NOT be clamped to the short-probe ceiling.
    assert client.calls == [(4096, False), (4096, True)]


class _AlwaysCutClient:
    last_finish_reason = "length"
    last_reasoning_chars = 1000

    def __init__(self):
        self.calls = []

    def chat(self, messages, max_tokens, **kw):
        self.calls.append((max_tokens, kw.get("disable_thinking")))
        return ""


def test_truncation_retries_in_calibration_stop_after_one_retry():
    client = _AlwaysCutClient()
    score, notes = modelcard._t_instructions(client, _cfg())
    assert score <= 0.5 and notes
    assert len(client.calls) == 2
    assert all(budget <= modelcard._PROBE_BUDGET for budget, _off in
               client.calls)

    translation = _AlwaysCutClient()
    score, notes = modelcard._t_translation(translation, _cfg())
    assert score == 0.0 and notes
    assert len(translation.calls) == 2
    assert all(budget <= modelcard._SKILL_PROBE_MAX
               for budget, _off in translation.calls)


class _ReasoningClient:
    last_finish_reason = "stop"

    def __init__(self):
        self.calls = []
        self.last_reasoning_chars = 0

    def chat(self, messages, max_tokens, disable_thinking=None, **kw):
        self.calls.append((max_tokens, disable_thinking))
        self.last_reasoning_chars = 8 if disable_thinking is False else 0
        return "OK"


def test_profiler_thinking_probe_stays_tiny_and_keeps_the_ab_toggle():
    client = _ReasoningClient()
    fields = profiler.probe_thinking_control(client, _cfg(model="Qwen3-8B"))
    assert fields["thinking_verified"] is True
    assert client.calls == [(128, False), (128, True)]


# --------------------------------------------------------------------------- #
# B11: stdout card/config output never splices into stderr [security]
# --------------------------------------------------------------------------- #

class _BufferedSink:
    """A stream stand-in that buffers like a piped stdout when `buffered`."""

    def __init__(self, sink, *, buffered):
        self.sink = sink
        self.buffered = buffered
        self.parts = []

    def write(self, text):
        if self.buffered:
            self.parts.append(text)
        else:
            self.sink.append(text)

    def flush(self):
        if self.parts:
            self.sink.append("".join(self.parts))
            self.parts.clear()

    def isatty(self):
        return False

    @property
    def encoding(self):
        return "utf-8"


class _FakeLLMClient:
    def __init__(self, cfg):
        self.cfg = cfg

    def check(self, warn=False):
        return self.cfg.model

    def loaded_models(self):
        return None

    def warmup(self):
        pass


def test_config_check_flushes_the_card_before_security_warnings(
        tmp_path, monkeypatch):
    cfg = _cfg(model="mystery-7b")
    cfg.use_model_card = False
    cfg.api_key = "sk-secret"
    cfg.sources = {"model": "default", "api_key": "user config (x)"}
    cfg.profiles = {}
    monkeypatch.setattr(cmd_tools, "LLMClient", _FakeLLMClient)
    monkeypatch.setattr(modelcard, "load", lambda _cfg: {
        "version": modelcard.CARD_VERSION, "key": "k", "ts": time.time(),
        "model": cfg.model, "url": cfg.base_url,
        "measured": {"overall": 0.5}, "choices": {},
        "notes": ["scheduler.py.dequeue: described unread code as if read"],
        "repeats": 1, "seconds": 1.0})

    sink: list[str] = []
    stdout = _BufferedSink(sink, buffered=True)
    stderr = _BufferedSink(sink, buffered=False)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    args = SimpleNamespace(
        bundle=None, upgrade=False, reference=False, init=False, force=False,
        path=None, config=None, resolved=False, check=True, doctor=False,
        root=str(tmp_path), paths=[str(tmp_path)])
    rc = cmd_tools._cmd_config(args, cfg)
    stdout.flush()                     # interpreter exit flushes stdout
    merged = "".join(sink)

    assert rc == 0
    assert "[security] api_key is stored inline" in merged
    assert "read[security]" not in merged
    note = merged.index("described unread code as if read")
    security = merged.index("[security]")
    assert note < security
    assert "described unread code as if read\n" in merged


# --------------------------------------------------------------------------- #
# The model card still renders the honesty note this regression reproduces.
# --------------------------------------------------------------------------- #

def test_card_render_keeps_the_honesty_note_last_line():
    card = {"model": "m", "ts": time.time(),
            "measured": {"overall": 0.5}, "choices": {},
            "notes": ["scheduler.py.dequeue: described unread code as if read"]}
    rendered = modelcard.render(card)
    assert rendered.splitlines()[-1].startswith("  note: ")
    assert not rendered.endswith("\n")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
