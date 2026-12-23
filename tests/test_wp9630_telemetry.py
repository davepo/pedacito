"""WP-9630 (A4-TELEMETRY): product action telemetry, bounded/redacted.

Offline, stdlib/fake-client tests for the action recorder and its
instrumentation across two-phase, interleaved, delegation and scaffold
paths. All assertions check real observed timestamps/bounds and that prompts,
messages and tool schemas stay byte-identical with telemetry on/off.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import action_log, benchmarks, config, evalrun, index as index_mod
from pedacito import interleaved, loop, scaffold, scorecard, session_ctx, subagent
from pedacito.agent import Agent
from pedacito.config import Config

try:  # tests run with the tests directory on sys.path
    from test_interleaved import (JsonChat, ScriptedTools, edit, make_agent)
except Exception:  # pragma: no cover - self-contained fallback imports below
    ScriptedTools = JsonChat = edit = make_agent = None


# ---------------------------------------------------------------------------
# 1. ActionRecorder unit tests
# ---------------------------------------------------------------------------
def test_recorder_schema_timestamps_and_default_classifier(tmp_path):
    rec = action_log.ActionRecorder(root=str(tmp_path), root_task_id="r1")
    rec.set_task_start(1000.0, 50.0)
    a = rec.record(
        phase="gather", action="read", ok=True, target=str(tmp_path / "a.py"),
        start_epoch=1000.1, start_mono=50.1,
        end_epoch=1000.2, end_mono=50.2)
    assert a["seq"] == 1
    assert a["target"] == "a.py" and a["targets"] == ["a.py"]
    assert a["duration_s"] == pytest.approx(0.1)
    assert a["useful_kind"] == "lookup"
    assert a["root_task_id"] == "r1" and a["role"] == "worker"
    assert set(a) >= {
        "seq", "start_epoch", "end_epoch", "start_mono", "end_mono",
        "duration_s", "phase", "action", "source", "role", "target",
        "targets", "ok", "useful_kind", "root_task_id", "attempt_id",
        "child_id", "parent_action_id", "meta",
    }
    b = rec.record(phase="apply", action="edit", ok=True, target="a.py",
                   start_epoch=1000.3, start_mono=50.3,
                   end_epoch=1000.4, end_mono=50.4)
    assert b["useful_kind"] == "edit"
    assert rec.meta() == {
        "schema_version": action_log.SCHEMA_VERSION,
        "truncated": False, "dropped": 0, "complete": True,
    }
    fua = rec.first_useful_action()
    assert fua["observed"] and fua["kind"] == "lookup"
    assert fua["precision"] == "exact"
    assert fua["timestamp_epoch"] == pytest.approx(1000.1)
    assert fua["timestamp_mono"] == pytest.approx(50.1)
    assert fua["elapsed_s"] == pytest.approx(0.1)
    assert fua["epoch_lower"] == pytest.approx(1000.1)
    assert fua["epoch_upper"] == pytest.approx(1000.1)
    assert fua["action_seq"] == 1 and fua["missing_flags"] == []


def test_recorder_thread_safe_ordering_and_no_lost_entries():
    rec = action_log.ActionRecorder(root="/tmp/proj", root_task_id="r-thread")
    rec.set_task_start()
    barrier = threading.Barrier(12)
    errors = []

    def worker(i: int):
        try:
            barrier.wait()
            h = rec.begin(phase="gather", action="read",
                          target=f"f{i}.py")
            if i % 3 == 0:
                time.sleep(0.002)
            h.finish(ok=True)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,))
               for i in range(24)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    entries = rec.snapshot()
    assert len(entries) == 24
    assert len({e["seq"] for e in entries}) == 24
    keys = [(e["start_epoch"], e["start_mono"], e["seq"]) for e in entries]
    assert keys == sorted(keys)
    for e in entries:
        assert e["end_epoch"] >= e["start_epoch"]
        assert e["end_mono"] >= e["start_mono"]
        assert e["duration_s"] >= 0.0


def test_recorder_first_useful_orders_by_start_time_not_completion_seq():
    rec = action_log.ActionRecorder(root="/tmp/proj")
    rec.set_task_start(10.0, 1.0)
    # seq 1 starts later; seq 2 starts earlier and must win.
    rec.record(phase="gather", action="read", ok=True, target="late.py",
               start_epoch=10.5, start_mono=1.5,
               end_epoch=10.6, end_mono=1.6)
    rec.record(phase="apply", action="edit", ok=True, target="early.py",
               start_epoch=10.2, start_mono=1.2,
               end_epoch=10.9, end_mono=1.9)
    assert [e["target"] for e in rec.snapshot()] == ["early.py", "late.py"]
    fua = rec.first_useful_action()
    assert fua["kind"] == "edit" and fua["action_seq"] == 2


def test_recorder_bounds_truncation_and_first_useful_marker_preserved():
    rec = action_log.ActionRecorder(root="/tmp/proj", max_entries=4)
    rec.set_task_start(0.0, 0.0)
    for i in range(10):
        rec.record(phase="gather", action="setup", ok=True,
                   target=f"setup{i}.py",
                   start_epoch=1.0 + i, start_mono=1.0 + i,
                   end_epoch=1.1 + i, end_mono=1.1 + i)
    rec.record(phase="gather", action="read", ok=True, target="late.py",
               start_epoch=20.0, start_mono=20.0,
               end_epoch=20.1, end_mono=20.1)
    entries = rec.snapshot()
    assert len(entries) <= 4
    assert [e["target"] for e in entries] == [
        "setup0.py", "setup1.py", "setup2.py", "setup3.py"]
    meta = rec.meta()
    assert meta["truncated"] is True
    assert meta["dropped"] >= 7 and meta["complete"] is False
    # The first-useful marker is preserved even though its entry was dropped.
    fua = rec.first_useful_action()
    assert fua["observed"] is True and fua["kind"] == "lookup"
    assert fua["timestamp_epoch"] == pytest.approx(20.0)

    # Serialized cap is enforced too.
    rec2 = action_log.ActionRecorder(root="/tmp/proj",
                                     max_serialized_bytes=900)
    rec2.set_task_start()
    for i in range(50):
        rec2.record(phase="gather", action="read", ok=True,
                    target="long/" + ("x" * 200) + f"{i}.py")
    blob = json.dumps(rec2.snapshot(), separators=(",", ":"))
    assert len(blob.encode("utf-8")) <= 900
    assert rec2.meta()["truncated"] is True
    assert len(rec2.snapshot()) >= 1


def test_recorder_redaction_bounds_and_no_secret_or_raw_leakage():
    rec = action_log.ActionRecorder(root="/tmp/proj", root_task_id="r-sec")
    rec.set_task_start()
    secret = "sk-" + "A" * 32
    home_secret = "/home/alice/private/token.txt"
    rec.record(
        phase="gather", action="read", ok=False,
        target=f"../../etc/{secret} {home_secret}",
        meta={
            "prompt": "FULL PROMPT " + secret,
            "reasoning": "hidden chain of thought " + secret,
            "tool_output": "RAW TOOL OUTPUT " + secret,
            "diff": "+raw diff content " + secret,
            "env": "OPENAI_API_KEY=" + secret,
            "raw_reply": "full raw reply " + secret,
            "rejected": True,
            "note": secret + " at " + home_secret,
        })
    rec.record(phase="gather", action="read", ok=True,
               target="/home/alice/proj/a.py")
    rec.record_reply("x" * 5000 + " " + secret, task_kind="edit")
    entries = rec.snapshot()
    blob = json.dumps(entries)
    assert secret not in blob
    assert "/home/alice" not in blob
    assert "FULL PROMPT" not in blob
    assert "hidden chain of thought" not in blob
    assert "RAW TOOL OUTPUT" not in blob
    assert "raw diff content" not in blob
    assert "OPENAI_API_KEY" not in blob
    assert "full raw reply" not in blob
    for e in entries:
        for key in ("phase", "action", "source", "role", "target",
                    "root_task_id", "child_id", "parent_action_id"):
            if isinstance(e.get(key), str):
                assert len(e[key]) <= action_log.MAX_STRING
        for v in (e.get("meta") or {}).values():
            if isinstance(v, str):
                assert len(v) <= action_log.MAX_STRING
        assert len(e.get("targets") or []) <= action_log.MAX_TARGETS

    reply = "x" * (action_log.MAX_REPLY_PREVIEW + 500) + " " + secret
    rec2 = action_log.ActionRecorder(root="/tmp/proj")
    rec2.set_task_start()
    rec2.record_reply(reply, task_kind="edit")
    info = rec2.replies_list()[0]
    assert len(info["preview"]) <= action_log.MAX_REPLY_PREVIEW
    assert secret not in info["preview"]
    assert info["sha256"] == hashlib.sha256(reply.encode()).hexdigest()
    assert info["chars"] == len(reply)
    assert info["truncated"] is True


def test_recorder_pluggable_classifier_hook_and_missing_flags():
    calls = []

    def classifier(action, ctx):
        calls.append((action, ctx.get("phase"), ctx.get("target")))
        if action == "read" and ctx.get("target") == "important.py":
            return "edit"
        if action == "custom_lookup":
            return "lookup"
        return None

    rec = action_log.ActionRecorder(root="/tmp/proj",
                                    classifier=classifier)
    rec.set_task_start(100.0, 10.0)
    rec.record(phase="gather", action="read", ok=True,
               target="ignored.py",
               start_epoch=100.1, start_mono=10.1,
               end_epoch=100.2, end_mono=10.2)
    rec.record(phase="gather", action="read", ok=False,
               target="important.py", meta={"rejected": True},
               start_epoch=100.25, start_mono=10.25,
               end_epoch=100.26, end_mono=10.26)
    rec.record(phase="gather", action="read", ok=True,
               target="important.py",
               start_epoch=100.3, start_mono=10.3,
               end_epoch=100.4, end_mono=10.4)
    rec.record(phase="gather", action="custom_lookup", ok=True,
               target="z.py",
               start_epoch=100.5, start_mono=10.5,
               end_epoch=100.6, end_mono=10.6)
    assert calls
    entries = rec.snapshot()
    assert entries[0]["useful_kind"] is None
    assert entries[1]["useful_kind"] is None      # rejected never useful
    assert entries[2]["useful_kind"] == "edit"    # custom classifier
    assert entries[3]["useful_kind"] == "lookup"
    fua = rec.first_useful_action()
    assert fua["kind"] == "edit" and fua["action_seq"] == 3

    # Default classifier separates action -> useful_kind and blocks dry runs.
    rec2 = action_log.ActionRecorder(root="/tmp/proj")
    rec2.set_task_start()
    rec2.record(phase="apply", action="edit", ok=True, target="a.py",
                meta={"dry_run": True})
    rec2.record(phase="verify", action="run_test", ok=True, target="tests")
    rec2.record(phase="gather", action="malformed", ok=False,
                meta={"malformed": True})
    ks = [e["useful_kind"] for e in rec2.snapshot()]
    assert ks == [None, "test_repro", None]

    # Missing data is honest: no fabricated timestamps/bounds.
    empty = action_log.ActionRecorder()
    miss = empty.first_useful_action()
    assert miss["observed"] is False and miss["kind"] is None
    assert miss["timestamp_epoch"] is None and miss["timestamp_mono"] is None
    assert miss["epoch_lower"] is None and miss["epoch_upper"] is None
    assert miss["elapsed_s"] is None and miss["action_seq"] is None
    assert "no_useful_action" in miss["missing_flags"]
    no_start = action_log.ActionRecorder()
    no_start.record(phase="gather", action="read", ok=True,
                    target="a.py", start_epoch=5.0, start_mono=2.0,
                    end_epoch=5.1, end_mono=2.1)
    m2 = no_start.first_useful_action()
    assert m2["elapsed_s"] is None
    assert "missing_task_start" in m2["missing_flags"]


# ---------------------------------------------------------------------------
# 2. Two-phase (gather / answer / apply / verify) instrumentation
# ---------------------------------------------------------------------------
class _CaptureClient:
    stream_truncated = False
    step_truncated = False

    def __init__(self, step_replies, answer_reply):
        self.step_replies = list(step_replies)
        self.answer_reply = answer_reply
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "reasoning_tokens": 0, "cost": 0.0, "by_site": {}}
        self.requests = []

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        self.stats["calls"] += 1
        self.requests.append(("json", copy.deepcopy(messages),
                              copy.deepcopy(schema)))
        if self.step_replies:
            return self.step_replies.pop(0)
        return {"action": "done", "reasoning": "done"}

    def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
        self.stats["calls"] += 1
        self.requests.append(("chat", copy.deepcopy(messages),
                              copy.deepcopy(schema)))
        return self.answer_reply


def _make_phase_project(tmp: Path) -> tuple[Path, object, object]:
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "a.py").write_text("x = 1\n", encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.backup = True
    idx = index_mod.build([str(tmp)], cfg, client=None, summarise=False,
                          root=tmp, verbose=False)
    return tmp, idx, cfg


def test_two_phase_read_grep_edit_reply_actions_and_exact_timestamps(tmp_path):
    root, idx, cfg = _make_phase_project(tmp_path / "p")
    rec = action_log.ActionRecorder(root=root, root_task_id="task-two")
    rec.set_task_start()
    action_log.attach(cfg, rec)
    cfg._root_task_id = "task-two"
    client = _CaptureClient(
        [{"action": "grep", "pattern": "x = 1", "reasoning": "find"},
         {"action": "read", "file": "a.py", "start": 1, "end": 1,
          "reasoning": "read"},
         {"action": "done", "reasoning": "done"}],
        "--- FILE: a.py\n<<<<<<< SEARCH\nx = 1\n=======\n"
        "x = 2\n>>>>>>> REPLACE\n\nChanged a.py: line 1 now sets x = 2.")
    agent = Agent(idx, client, cfg)
    t_before = time.time()
    tr = loop.run_task(root, cfg, client, agent, idx,
                       "change x to 2 in a.py", apply=True)
    t_after = time.time()
    assert tr.applied and isinstance(tr.steps, list)
    assert all(isinstance(s, str) for s in tr.steps)
    entries = tr.action_log
    actions = [(e["phase"], e["action"], e["ok"], e["useful_kind"])
               for e in entries]
    assert ("gather", "grep", True, "lookup") in actions
    assert ("gather", "read", True, "lookup") in actions
    assert ("apply", "edit", True, "edit") in actions
    assert ("answer", "reply", True, "reply_citation") in actions
    by_action = {}
    for e in entries:
        by_action.setdefault(e["action"], []).append(e)
    read_e = by_action["read"][0]
    edit_e = by_action["edit"][0]
    for e in (read_e, edit_e):
        assert e["start_epoch"] <= e["end_epoch"]
        assert e["start_mono"] <= e["end_mono"]
        assert t_before <= e["start_epoch"] <= t_after
    assert edit_e["target"] == "a.py" and edit_e["phase"] == "apply"
    fua = tr.first_useful_action
    assert fua["observed"] and fua["kind"] == "lookup"
    assert fua["precision"] == "exact"
    grep_e = by_action["grep"][0]
    assert fua["timestamp_epoch"] == grep_e["start_epoch"]
    assert fua["action_seq"] == grep_e["seq"]
    assert tr.action_log_meta == rec.meta()
    assert tr.actions == tr.action_log
    assert tr.replies and tr.reply_sha256 and tr.reply_chars > 0
    assert "/home/" not in json.dumps(entries)
    # Compaction/log reset never happens: all actions stay in the ledger.
    assert len(entries) == len(rec.snapshot())


def test_two_phase_question_reply_citation_bounded_without_fake_point(tmp_path):
    root, idx, cfg = _make_phase_project(tmp_path / "q")
    rec = action_log.ActionRecorder(root=root, root_task_id="task-q")
    rec.set_task_start()
    action_log.attach(cfg, rec)
    cfg._root_task_id = "task-q"
    cfg._action_task_kind = "question"
    cfg._action_source_override = "explain"
    client = _CaptureClient(
        [{"action": "done", "reasoning": "no lookup"}],
        "TAX_RATE is applied in shop/pricing.py (line 8).")
    agent = Agent(idx, client, cfg)
    reply = agent.answer("where?", "")
    assert "pricing.py" in reply
    entries = rec.snapshot()
    assert len(entries) == 1
    e = entries[0]
    assert e["action"] == "reply" and e["phase"] == "answer"
    assert e["source"] == "explain" and e["useful_kind"] == "reply_citation"
    fua = rec.first_useful_action()
    assert fua["observed"] and fua["kind"] == "reply_citation"
    assert fua["precision"] == "bounded"
    assert fua["timestamp_epoch"] == pytest.approx(e["start_epoch"])
    assert fua["timestamp_mono"] == pytest.approx(e["start_mono"])
    assert fua["epoch_lower"] == pytest.approx(e["start_epoch"])
    assert fua["epoch_upper"] == pytest.approx(e["end_epoch"])
    assert fua["epoch_lower"] <= fua["epoch_upper"]
    assert fua["elapsed_s"] is not None and fua["elapsed_s"] >= 0.0


def test_two_phase_rejected_and_malformed_steps_are_not_useful(tmp_path):
    root, idx, cfg = _make_phase_project(tmp_path / "bad")
    rec = action_log.ActionRecorder(root=root, root_task_id="task-bad")
    rec.set_task_start()
    action_log.attach(cfg, rec)
    cfg._root_task_id = "task-bad"
    # read without a file/symbol is rejected before dispatch; a malformed
    # non-dict step ends gather; no useful action may be fabricated.
    client = _CaptureClient(
        [{"action": "read", "reasoning": "missing file"}, "not-an-object"],
        "No changes.")
    agent = Agent(idx, client, cfg)
    agent.gather("look at a.py", verbose=False)
    entries = rec.snapshot()
    assert entries
    assert all(e["useful_kind"] is None for e in entries)
    assert any(e["ok"] is False and e["action"] == "read" for e in entries)
    fua = rec.first_useful_action()
    assert fua["observed"] is False and fua["kind"] is None
    assert "no_useful_action" in fua["missing_flags"]


def test_evalrun_row_additive_fields_steps_int_log_events_false(tmp_path, strict_grader):
    from test_wp9309_eval_controls import (
        GOOD_REPLY, STEPS, ScriptedClient, _cfg, _tax_task)
    task = _tax_task()
    row = evalrun.run_task(
        task, ScriptedClient(GOOD_REPLY, STEPS), _cfg(), tmp_path)
    assert row["passed"] is True
    assert isinstance(row["steps"], int) and row["steps"] == 2
    assert row["action_log"] and row["action_log_meta"]["complete"] is True
    assert row["action_log_meta"]["schema_version"] == action_log.SCHEMA_VERSION
    assert row["reply"] and row["reply_chars"] == len(GOOD_REPLY)
    assert row["reply_sha256"] == hashlib.sha256(
        GOOD_REPLY.encode()).hexdigest()
    assert row["replies"] and row["replies"][0]["sha256"] == row["reply_sha256"]
    assert row["changed"] == ["shop/pricing.py"]
    ts = row["timestamps"]
    assert ts["task_started_epoch"] and ts["task_finished_epoch"]
    assert ts["task_finished_mono"] >= ts["task_started_mono"]
    fua = row["first_useful_action"]
    assert fua["observed"] and fua["kind"] == "lookup"
    assert fua["precision"] == "exact" and fua["elapsed_s"] >= 0
    assert any(e["action"] == "read" and e["target"] == "shop/pricing.py"
               for e in row["action_log"])
    assert any(e["action"] == "edit" and e["ok"] for e in row["action_log"])
    assert any(e["phase"] == "verify" and e["action"] == "run_test"
               for e in row["action_log"])
    # log_events=False above still allowed the in-memory row action log.
    assert not (tmp_path / ".pedacito" / "events").exists()


def test_evalrun_question_reply_preview_and_bounded_first_useful(tmp_path):
    from test_wp9309_eval_controls import ScriptedClient, _cfg
    task = next(t for t in evalrun.TASKS if t.id == "py-where-is-tax")

    class QClient(ScriptedClient):
        def chat_json(self, messages, schema, max_tokens=0, **kw):
            self.stats["calls"] += 1
            self.stats["prompt_tokens"] += 100
            return {"action": "done", "reasoning": "answer directly"}

    reply = "In shop/pricing.py, add_tax applies the rate (line 8). " + "z" * 3000
    row = evalrun.run_task(task, QClient(reply), _cfg(), tmp_path)
    assert row["passed"] is True
    assert row["reply_chars"] == len(reply)
    assert len(row["reply"]) <= action_log.MAX_REPLY_PREVIEW
    assert row["reply_sha256"] == hashlib.sha256(reply.encode()).hexdigest()
    fua = row["first_useful_action"]
    assert fua["observed"] and fua["kind"] == "reply_citation"
    assert fua["precision"] == "bounded"
    assert fua["epoch_lower"] <= fua["epoch_upper"]
    assert fua["timestamp_epoch"] == pytest.approx(fua["epoch_lower"])


# ---------------------------------------------------------------------------
# 3. Interleaved instrumentation, invariants, retries and compaction
# ---------------------------------------------------------------------------
@pytest.mark.skipif(ScriptedTools is None, reason="interleaved helpers missing")
def test_interleaved_read_edit_finish_and_parallel_ordering(tmp_path):
    rec = action_log.ActionRecorder(root=tmp_path / "proj",
                                    root_task_id="iv-task")
    rec.set_task_start()
    steps = [
        [("read", {"file": "pricing.py", "start": 1, "end": 5}),
         ("read", {"file": "calc.py", "start": 1, "end": 5})],
        [("edit_file", {"file": "pricing.py",
                        "search": "if quantity > 10:",
                        "replace": "if quantity >= 10:"})],
        [("finish", {"summary": "Fixed threshold in pricing.py."})],
    ]
    client = ScriptedTools(steps)
    root, agent = make_agent(tmp_path, client, cfg_attrs={})
    agent.cfg._action_recorder = rec
    res = interleaved.run_interleaved(agent, "fix threshold", apply=True)
    assert res.ok
    entries = rec.snapshot()
    names = [e["action"] for e in entries]
    assert names[:2] == ["read", "read"]
    assert "edit" in names and "finish" in names
    reads = [e for e in entries if e["action"] == "read"]
    assert reads[0]["target"] == "pricing.py"
    assert reads[1]["target"] == "calc.py"
    # Parallel batch starts are ordered and timestamps are real bounds.
    assert reads[0]["start_epoch"] <= reads[1]["start_epoch"]
    assert all(e["start_epoch"] <= e["end_epoch"] for e in entries)
    edit_e = next(e for e in entries if e["action"] == "edit")
    assert edit_e["useful_kind"] == "edit" and edit_e["target"] == "pricing.py"
    assert edit_e["meta"].get("staged") is True
    finish_e = next(e for e in entries if e["action"] == "finish")
    assert finish_e["useful_kind"] == "reply_citation"
    assert finish_e["target"] is None
    assert finish_e["meta"].get("tool") == "finish"
    assert rec.first_useful_action()["kind"] == "lookup"


@pytest.mark.skipif(ScriptedTools is None, reason="interleaved helpers missing")
def test_interleaved_json_protocol_and_prefix_identical_on_off(tmp_path):
    replies = [
        '{"tool": "read", "arguments": {"file": "calc.py"}}',
        '{"name": "edit_file", "arguments": {"file": "calc.py", '
        '"search": "return a + b", "replace": "return a * b"}}',
        '{"tool": "finish", "arguments": {"summary": "multiplied"}}',
    ]

    def run(tag, with_rec):
        client = JsonChat(list(replies))
        root, agent = make_agent(tmp_path / tag, client)
        rec = None
        if with_rec:
            rec = action_log.ActionRecorder(root=root, root_task_id=f"t-{tag}")
            rec.set_task_start()
            agent.cfg._action_recorder = rec
        res = interleaved.run_interleaved(agent, "x", apply=False)
        return client, res, rec

    c_off, r_off, _ = run("off", False)
    c_on, r_on, rec_on = run("on", True)
    assert r_off.ok and r_on.ok
    assert len(c_off.requests) == len(c_on.requests)
    for m_off, m_on in zip(c_off.requests, c_on.requests):
        assert m_off[0:2] == m_on[0:2]
        assert json.dumps(m_off[0:2], sort_keys=True) == \
            json.dumps(m_on[0:2], sort_keys=True)
    entries = rec_on.snapshot()
    assert {e["action"] for e in entries} >= {"read", "edit", "finish"}
    assert rec_on.first_useful_action()["kind"] == "lookup"


@pytest.mark.skipif(ScriptedTools is None, reason="interleaved helpers missing")
def test_interleaved_compaction_preserves_log_and_prefix(tmp_path):
    big = "\n".join(f"line {i:03d} " + "x" * 40 for i in range(1, 400)) + "\n"
    reads = [[("read", {"file": "big.txt", "start_line": 1 + 30 * i,
                        "end_line": 30 + 30 * i})] for i in range(10)]
    client = ScriptedTools(reads + [[("finish", {"summary": "s"})]])
    files = {"pricing.py": "def f():\n    return 1\n", "big.txt": big}
    root, agent = make_agent(tmp_path, client, files=files,
                             context_tokens=2600, reserve_tokens=200,
                             max_no_progress_steps=0, max_total_model_calls=50)
    rec = action_log.ActionRecorder(root=root, root_task_id="compact")
    rec.set_task_start()
    agent.cfg._action_recorder = rec
    res = interleaved.run_interleaved(agent, "x", apply=False)
    assert res.ok and res.folds >= 1
    reqs = client.requests
    sys0, user0 = reqs[0][0][0], reqs[0][0][1]
    for msgs, tools in reqs:
        assert msgs[0] == sys0 and msgs[1] == user0
        assert json.dumps(tools[:1], sort_keys=True) == \
            json.dumps(reqs[0][1][:1], sort_keys=True)
    entries = rec.snapshot()
    assert sum(1 for e in entries if e["action"] == "read") >= 10
    assert any(e["action"] == "compaction" and e["useful_kind"] is None
               for e in entries)
    assert rec.first_useful_action()["kind"] == "lookup"


@pytest.mark.skipif(ScriptedTools is None, reason="interleaved helpers missing")
def test_interleaved_retry_and_truncation_do_not_add_extra_useful_actions(tmp_path):
    # First turn is a truncated/aborted batch: no tool executes, one retry.
    class RetryClient(ScriptedTools):
        def __init__(self):
            super().__init__([
                [("read", {"file": "calc.py"})],
                [("finish", {"summary": "done"})],
            ])
            self.n = 0

        def chat_tools(self, messages, tools, max_tokens, **kw):
            self.requests.append((copy.deepcopy(messages),
                                  copy.deepcopy(tools)))
            n = len(self.requests)
            if n == 1:
                # Truncated tool call arguments -> aborted batch, no execution.
                return {"content": "", "finish_reason": "length",
                        "usage": {"completion_tokens": 10},
                        "tool_calls": [{"id": "bad_1", "type": "function",
                                        "function": {"name": "read",
                                                     "arguments": '{"file":'}}]}
            if n == 2:
                return {"content": "", "usage": {"completion_tokens": 10},
                        "tool_calls": [{"id": "call_1", "type": "function",
                                        "function": {"name": "read",
                                                     "arguments": '{"file":"calc.py"}'}}]}
            return {"content": "", "usage": {"completion_tokens": 10},
                    "tool_calls": [{"id": "call_2", "type": "function",
                                    "function": {"name": "finish",
                                                 "arguments": '{"summary":"done"}'}}]}

    client = RetryClient()
    root, agent = make_agent(tmp_path, client)
    rec = action_log.ActionRecorder(root=root, root_task_id="retry")
    rec.set_task_start()
    agent.cfg._action_recorder = rec
    res = interleaved.run_interleaved(agent, "x", apply=False)
    assert res.ok and res.stop_reason == "finish"
    entries = rec.snapshot()
    reads = [e for e in entries if e["action"] == "read" and e["ok"]]
    assert len(reads) == 1 and reads[0]["useful_kind"] == "lookup"
    assert sum(1 for e in entries if e["useful_kind"] == "lookup") == 1
    assert not any(e["action"] == "finish" and not e["ok"] for e in entries)


# ---------------------------------------------------------------------------
# 4. Delegation / subagent propagation
# ---------------------------------------------------------------------------
class _SubClient:
    stream_truncated = False
    step_truncated = False

    def __init__(self, steps, reply):
        self.steps = list(steps)
        self.reply = reply
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "reasoning_tokens": 0, "cost": 0.0, "by_site": {}}

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        self.stats["calls"] += 1
        if self.steps:
            return self.steps.pop(0)
        return {"action": "done", "reasoning": "done"}

    def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
        self.stats["calls"] += 1
        return self.reply


def test_delegation_child_actions_aggregate_root_with_scope_and_no_duplicates(tmp_path):
    root, idx, cfg = _make_phase_project(tmp_path / "del")
    cfg.allow_subagents = True
    rec = action_log.ActionRecorder(root=root, root_task_id="root-del")
    rec.set_task_start()
    action_log.attach(cfg, rec)
    cfg._root_task_id = "root-del"
    cfg._action_parent_action_id = "7"
    parent = Agent(idx, _SubClient([], ""), cfg)
    child_client = _SubClient(
        [{"action": "read", "file": "a.py", "start": 1, "end": 1,
          "reasoning": "read"}],
        "a.py:1 defines x = 1.")
    obs = subagent.tool_task(idx, cfg, child_client,
                             "read a.py and report line 1", parent=parent)
    assert "HELPER RESULT" in obs
    entries = rec.snapshot()
    assert entries
    child_actions = [e for e in entries if e["action"] == "read"]
    assert len(child_actions) == 1  # no duplicate child entry
    ce = child_actions[0]
    assert ce["source"] == "subagent" and ce["role"] == "explore"
    assert ce["child_id"] and ce["parent_action_id"] == "7"
    assert ce["root_task_id"] == "root-del"
    assert ce["useful_kind"] == "lookup"
    assert rec.first_useful_action()["kind"] == "lookup"
    # clone_config preserves the private recorder and scope attrs explicitly.
    cloned = session_ctx.clone_config(cfg)
    assert cloned._action_recorder is rec
    assert cloned._action_parent_action_id == "7"


def test_parallel_subagent_clone_shares_recorder_and_orders_children(tmp_path):
    root, idx, cfg = _make_phase_project(tmp_path / "par")
    rec = action_log.ActionRecorder(root=root, root_task_id="root-par")
    rec.set_task_start()
    action_log.attach(cfg, rec)
    cfg._root_task_id = "root-par"
    cfg._action_parent_action_id = "3"
    parent = session_ctx.SessionContext(root=root, cfg=cfg, idx=idx,
                                        mode="interactive")
    seen = []

    def runner(child_ctx, spec):
        ccfg = child_ctx.cfg
        assert ccfg is not cfg
        assert ccfg._action_recorder is rec
        assert ccfg._action_role == spec.role
        assert str(ccfg._action_child_id) == str(spec.child_id)
        assert ccfg._action_source == "subagent"
        # Record explicit start times out of completion order to verify the
        # ledger orders parallel children by start time.
        base = 100.0 + (10.0 if spec.child_id == "1" else 0.0)
        seen.append((spec.child_id, str(ccfg._action_child_id)))
        if spec.child_id == "1":
            time.sleep(0.02)
        action_log.record(
            ccfg, phase="gather", action="read", ok=True,
            target=f"{spec.child_id}.py",
            start_epoch=base, start_mono=base,
            end_epoch=base + 0.1, end_mono=base + 0.1)
        return subagent.SubagentOutcome(
            spec.role, child_ctx.session_id, True, f"done {spec.child_id}", [])

    specs = [subagent.SubagentSpec("explore", "left", ("a/**",),
                                   child_id="1"),
             subagent.SubagentSpec("explore", "right", ("b/**",),
                                   child_id="2")]
    outcomes = subagent.run_parallel_subagents(
        parent, specs, runner=runner, max_workers=2)
    assert len(outcomes) == 2 and all(o.ok for o in outcomes)
    entries = rec.snapshot()
    assert len(entries) == 2
    assert [e["target"] for e in entries] == ["2.py", "1.py"]
    assert all(e["source"] == "subagent" and e["role"] == "explore"
               for e in entries)
    assert {e["child_id"] for e in entries} == {"1", "2"}
    assert all(e["parent_action_id"] == "3" for e in entries)
    assert all(e["root_task_id"] == "root-par" for e in entries)
    assert len({e["seq"] for e in entries}) == 2
    assert seen and len(seen) == 2


# ---------------------------------------------------------------------------
# 5. Scaffold / build / rubric / old-row rendering
# ---------------------------------------------------------------------------
class _ScaffoldClient:
    def __init__(self, fail_plan: bool = False):
        self.fail_plan = fail_plan
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "cost": 0.0, "seconds": 0.0, "by_site": {}}

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        if self.fail_plan:
            raise RuntimeError("plan failed with sk-" + "A" * 32
                               + " at /home/alice/secret")
        schema_s = json.dumps(schema)
        if "project_name" in schema_s:
            return {"project_name": "demo", "summary": "demo",
                    "files": [{"path": "main.py", "purpose": "entry"}]}
        return {"files": [{"path": "main.py",
                           "code": "def main():\n    return 0\n"}]}

    def chat(self, messages, max_tokens=0, **kw):
        return ("--- FILE: main.py\n<<<<<<< SEARCH\n=======\n"
                "def main():\n    return 1\n>>>>>>> REPLACE\n")


def test_scaffold_phases_actions_edit_and_error_bounded_redacted(tmp_path):
    root = tmp_path / "scaf"
    root.mkdir()
    cfg = config.load(require_hardware=False)
    cfg.backup = False
    cfg.log_sessions = False
    cfg.log_events = False
    rec = action_log.ActionRecorder(root=root, root_task_id="build-1")
    rec.set_task_start()
    cfg._action_recorder = rec
    client = _ScaffoldClient()
    spec = scaffold.Spec("demo project")
    plan = scaffold.build_plan(spec, client, cfg, root, verbose=False)
    stubs = scaffold.build_interface(plan, client, cfg, verbose=False)
    scaffold.apply_skeleton(root, plan, dry_run=False, stubs=stubs,
                            verbose=False)
    idx = scaffold.skeleton_index(root, plan, cfg)
    summary = scaffold.build_project(client, cfg, idx, plan, verbose=False)
    assert summary["done"], summary
    entries = rec.snapshot()
    actions = [(e["phase"], e["action"], e["ok"], e["useful_kind"])
               for e in entries]
    assert ("scaffold_plan", "scaffold_plan", True, None) in actions
    assert ("scaffold_interface", "scaffold_interface", True, None) in actions
    assert any(p == "scaffold_build" and a == "edit" and ok
               and k == "edit" for p, a, ok, k in actions)
    fua = rec.first_useful_action()
    assert fua["observed"] and fua["kind"] == "edit"
    assert fua["precision"] == "exact"
    assert rec.replies_list()

    # Error path: failed plan action recorded, no secret/home path leaks.
    rec_err = action_log.ActionRecorder(root=root, root_task_id="build-err")
    rec_err.set_task_start()
    cfg2 = config.load(require_hardware=False)
    cfg2.log_events = False
    cfg2._action_recorder = rec_err
    with pytest.raises(RuntimeError):
        scaffold.build_plan(spec, _ScaffoldClient(fail_plan=True), cfg2, root,
                            verbose=False)
    err_blob = json.dumps(rec_err.snapshot())
    assert "sk-" not in err_blob and "/home/alice" not in err_blob
    assert any(e["action"] == "scaffold_plan" and not e["ok"]
               for e in rec_err.snapshot())


class _BenchClient:
    def __init__(self):
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "cost": 0.0, "seconds": 0.0, "by_site": {}}

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        if "project_name" in json.dumps(schema):
            return {"project_name": "calc", "summary": "calc",
                    "files": [{"path": "calc.py", "purpose": "calc"},
                              {"path": "test_calc.py",
                               "purpose": "tests"}]}
        return {"files": [
            {"path": "calc.py",
             "code": "def evaluate(expression, variables=None):\n"
                     "    return 0\n"},
            {"path": "test_calc.py",
             "code": "def test_ok():\n    assert True\n"},
        ]}

    def chat(self, messages, max_tokens=0, **kw):
        text = str(messages[-1].get("content") or "")
        m = re.search(r"YOUR FILE:\s*(\S+)", text)
        rel = m.group(1) if m else "calc.py"
        return ("--- FILE: " + rel + "\n<<<<<<< SEARCH\n=======\n"
                "def evaluate(expression, variables=None):\n"
                "    return 0\n\n\n"
                "def test_ok():\n    assert True\n>>>>>>> REPLACE\n")


def test_run_benchmark_result_exposes_bounded_action_telemetry(tmp_path):
    cfg = Config()
    cfg.model = "golden-test-model"
    cfg.active_profile = "golden"
    cfg.sources = {}
    cfg.log_events = False
    cfg.log_sessions = False
    client = _BenchClient()

    def generator(project: Path, run_cfg, cl):
        project.mkdir(parents=True, exist_ok=True)
        spec = scaffold.Spec(benchmarks.get_benchmark(
            "rpn_expression_calc").task)
        plan = scaffold.build_plan(spec, cl, run_cfg, project, verbose=False)
        stubs = scaffold.build_interface(plan, cl, run_cfg, verbose=False)
        scaffold.apply_skeleton(project, plan, dry_run=False, stubs=stubs,
                                verbose=False)
        idx = scaffold.skeleton_index(project, plan, run_cfg)
        scaffold.build_project(cl, run_cfg, idx, plan, verbose=False)
        return 0

    result = benchmarks.run_benchmark(
        "golden", "rpn_expression_calc", cfg=cfg, client=client,
        generator=generator, current_root=tmp_path / "projects" / "app",
        stamp="20260102_030409")
    actions = [e["action"] for e in result.action_log]
    assert "scaffold_plan" in actions
    assert "scaffold_interface" in actions
    assert "scaffold_build" in actions and "edit" in actions
    assert result.actions == result.action_log
    assert result.action_log_meta["schema_version"] == action_log.SCHEMA_VERSION
    assert result.timestamps["task_started_epoch"]
    assert result.first_useful_action["observed"]
    assert result.first_useful_action["kind"] == "edit"
    assert result.changed and all(not Path(p).is_absolute()
                                  for p in result.changed)
    assert result.replies and result.reply_sha256 and result.reply_chars
    data = result.to_dict()
    for key in ("action_log", "actions", "action_log_meta", "reply",
                "replies", "reply_sha256", "reply_chars", "changed",
                "timestamps", "first_useful_action", "score", "shortcomings"):
        assert key in data
    # Existing report/leaderboard keys are still present and unchanged.
    assert data["benchmark_id"] == "rpn_expression_calc"
    assert data["repair_rounds"] == result.repair_rounds
    assert data["model_tests"]["ok"] == result.model_tests.ok
    assert data["rubric"]["passed"] == result.rubric.passed
    # Run metadata file still loads; cfg was restored after the benchmark.
    assert not hasattr(cfg, "_action_recorder")


def test_rubric_question_and_edit_rows_preserve_existing_keys_and_scoring(tmp_path):
    class _EditClient:
        stream_truncated = False
        step_truncated = False

        def __init__(self, reply):
            self.reply = reply
            self.calls = 0
            self.stats = {"calls": 0, "prompt_tokens": 0,
                          "completion_tokens": 0, "cached_tokens": 0,
                          "cache_write_tokens": 0, "reasoning_tokens": 0,
                          "cost": 0.0, "by_site": {}}

        def chat_json(self, messages, schema, max_tokens=0, **kw):
            self.calls += 1
            self.stats["calls"] += 1
            if self.calls == 1:
                return {"action": "read", "file": "pricing.py",
                        "start": 1, "end": 20, "reasoning": "read"}
            return {"action": "done", "reasoning": "done"}

        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.calls += 1
            self.stats["calls"] += 1
            self.stats["prompt_tokens"] += 100
            self.stats["completion_tokens"] += 20
            return self.reply

    rubric = benchmarks.language_rubrics("python")[0]
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.show_telemetry = False
    good = ("--- FILE: pricing.py\n<<<<<<< SEARCH\n    if quantity > 10:\n"
            "=======\n    if quantity >= 10:\n>>>>>>> REPLACE\n")
    row = benchmarks.run_rubric_task(rubric, cfg, _EditClient(good),
                                     files=rubric.fixture)
    assert row["passed"] is True
    assert row["first_apply_clean"] is True
    assert row["error"] == ""
    for key in ("id", "passed", "first_apply_clean", "tokens", "seconds",
                "kv_cache_hit_pct", "repair_calls", "error", "criteria",
                "token_buckets"):
        assert key in row
    assert any(e["action"] == "edit" and e["ok"] for e in row["action_log"])
    assert row["first_useful_action"]["kind"] == "lookup"
    assert row["changed"] == ["pricing.py"]
    assert row["reply"] and row["reply_chars"] == len(good)

    # Question rubric path: same additive keys, existing scoring intact.
    class _QClient(_EditClient):
        def chat_json(self, messages, schema, max_tokens=0, **kw):
            self.calls += 1
            self.stats["calls"] += 1
            return {"action": "done", "reasoning": "answer"}

        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.stats["prompt_tokens"] += 100
            return "pricing.py defines bulk_discount and total."

    task = SimpleNamespace(
        id="q-rubric", root_task_id="q-root", prompt="what does pricing.py do?",
        expect={}, forbid={}, kind="question",
        answer_has=("pricing.py",), answer_lacks=("invented",), test_cmd="")
    qrow = benchmarks.run_rubric_task(
        task, cfg, _QClient(""), files={"pricing.py": "def f():\n    pass\n"})
    assert qrow["passed"] is True
    assert qrow["id"] == "q-rubric" and qrow["repair_calls"] == 0
    assert qrow["first_useful_action"]["kind"] == "reply_citation"
    assert qrow["first_useful_action"]["precision"] == "bounded"
    assert qrow["reply"] == "pricing.py defines bulk_discount and total."
    assert qrow["timestamps"]["task_started_epoch"]


def test_old_rows_without_action_fields_still_score_and_render():
    old_rows = [
        {"id": "a1", "root_task_id": "root-A", "tier_band": "<=14b",
         "model": "m1", "language": "python", "passed": True,
         "seconds": 10, "prompt_tokens": 100, "cached_tokens": 25,
         "cold_warm": "cold", "time_to_first_useful_action_s": 2.0,
         "corrective_interventions": 1, "redundant_calls": 2,
         "peak_vram_gb": 4.0},
    ]
    card = evalrun.lh7_scorecard(old_rows, elapsed_hours=1.0)
    assert card["accepted_root_tasks"] == 1
    assert card["verified_solves"] == 1
    built = scorecard.build_scorecard([
        {"tier": "4b-9b", "model": "m1", "language": "python",
         "passed": True, "tokens": 10, "seconds": 1.0},
    ], generated_at="2026-12-20T00:00:00Z")
    assert built["entries"][0]["tasks_passed"] == 1
    md = scorecard.render_scorecard_markdown(built)
    assert "python" in md and "m1" in md
    # Legacy eval row rendering path accepts old rows with no action keys.
    legacy = [{"id": "a1", "kind": "edit", "passed": True, "located": 1.0,
               "steps": 2, "calls": 3, "prompt_tokens": 100,
               "completion_tokens": 20, "cached_tokens": 0, "seconds": 1.0,
               "cache_hit": 0.0, "failure": "", "hard": False,
               "repair_calls": 0, "first_apply_clean": True,
               "tests_ok": True, "answer_blocks": 1, "gather_only": False,
               "fuzzy_applies": 0, "steps_to_gold": 1, "search_mismatches": 0,
               "edit_ok": True, "token_buckets": {}}]
    summary = evalrun.summarise(legacy)
    text = evalrun.render(legacy, summary)
    assert "a1" in text


def test_two_phase_prompts_and_tool_schemas_identical_with_recorder_off_on(tmp_path):
    def run(tag, with_rec):
        root, idx, cfg = _make_phase_project(tmp_path / tag)
        rec = None
        if with_rec:
            rec = action_log.ActionRecorder(root=root, root_task_id="inv")
            rec.set_task_start()
            action_log.attach(cfg, rec)
        client = _CaptureClient(
            [{"action": "read", "file": "a.py", "start": 1, "end": 1,
              "reasoning": "read"}],
            "Changed a.py: x = 2.")
        agent = Agent(idx, client, cfg)
        gathered = agent.gather("change x to 2 in a.py", verbose=False)
        reply = agent.answer("change x to 2 in a.py", gathered)
        return client.requests, rec, reply

    req_off, _, rep_off = run("off", False)
    req_on, rec_on, rep_on = run("on", True)
    assert rep_off == rep_on
    assert len(req_off) == len(req_on)
    for (k_off, m_off, s_off), (k_on, m_on, s_on) in zip(req_off, req_on):
        assert k_off == k_on and s_off == s_on
        assert json.dumps(m_off, sort_keys=True) == \
            json.dumps(m_on, sort_keys=True)
        # System + first user turn prefix bytes are identical.
        assert json.dumps(m_off[:2], sort_keys=True) == \
            json.dumps(m_on[:2], sort_keys=True)
    assert rec_on is not None and rec_on.snapshot()
    assert rec_on.first_useful_action()["kind"] == "lookup"


def test_action_log_module_is_stdlib_local_only():
    text = (Path(__file__).resolve().parents[1]
            / "pedacito" / "action_log.py").read_text(encoding="utf-8")
    for forbidden in ("import requests", "urllib", "socket", "subprocess",
                      "node ", "https://", "http://"):
        assert forbidden not in text
    assert action_log.SCHEMA_VERSION == "pedacito.actions.v1"


# ---------------------------------------------------------------------------
# Repair 1 regressions (F1-F4)
# ---------------------------------------------------------------------------
def test_f1_non_test_run_not_useful_but_test_run_is_test_repro(tmp_path, monkeypatch):
    import pedacito.agent as agent_mod

    root, idx, cfg = _make_phase_project(tmp_path / "runs")
    rec = action_log.ActionRecorder(root=root, root_task_id="task-run")
    rec.set_task_start()
    action_log.attach(cfg, rec)
    cfg._root_task_id = "task-run"
    cfg.allow_shell = True

    def fake_dispatch(index, cfg_, step, client=None, agent=None, parent=None):
        return "command output (redacted by test)"

    monkeypatch.setattr(agent_mod, "dispatch", fake_dispatch)
    client = _CaptureClient(
        [{"action": "run", "command": "echo hello", "reasoning": "probe"},
         {"action": "run", "command": "pytest -q", "reasoning": "test"},
         {"action": "done", "reasoning": "done"}],
        "done")
    agent = Agent(idx, client, cfg)
    agent.gather("run a command", verbose=False)
    entries = rec.snapshot()
    runs = [e for e in entries if e["action"] == "run"]
    assert len(runs) == 2
    by_target = {e["target"]: e for e in runs}
    echo = next(e for t, e in by_target.items() if "echo hello" in t)
    pytest_run = next(e for t, e in by_target.items() if "pytest -q" in t)
    assert echo["useful_kind"] is None
    assert echo["meta"].get("test_like") is not True
    assert pytest_run["useful_kind"] == "test_repro"
    assert pytest_run["meta"].get("test_like") is True
    fua = rec.first_useful_action()
    assert fua["observed"] and fua["kind"] == "test_repro"
    assert fua["action_seq"] == pytest_run["seq"]

    # Non-test run alone must not fabricate a first-useful action.
    rec2 = action_log.ActionRecorder(root=root, root_task_id="task-run2")
    rec2.set_task_start()
    cfg2 = copy.copy(cfg)
    action_log.attach(cfg2, rec2)
    cfg2._root_task_id = "task-run2"
    client2 = _CaptureClient(
        [{"action": "run", "command": "ls -la", "reasoning": "list"},
         {"action": "done", "reasoning": "done"}],
        "done")
    Agent(idx, client2, cfg2).gather("list files", verbose=False)
    assert all(e["useful_kind"] is None for e in rec2.snapshot())
    assert rec2.first_useful_action()["observed"] is False


def test_f2_first_useful_marker_updates_for_earlier_late_committing_action():
    rec = action_log.ActionRecorder(root="/tmp/proj", max_entries=1)
    rec.set_task_start(0.0, 0.0)
    rec.record(phase="gather", action="setup", ok=True, target="setup.py",
               start_epoch=0.0, start_mono=0.0,
               end_epoch=0.1, end_mono=0.1)
    rec.record(phase="gather", action="read", ok=True, target="read.py",
               start_epoch=10.0, start_mono=10.0,
               end_epoch=10.1, end_mono=10.1)
    assert rec.first_useful_action()["kind"] == "lookup"
    assert rec.first_useful_action()["timestamp_epoch"] == pytest.approx(10.0)
    # Earlier action committed later, after being dropped by max_entries:
    # the first-useful marker must move to the earlier start timestamp.
    rec.record(phase="apply", action="edit", ok=True, target="edit.py",
               start_epoch=5.0, start_mono=5.0,
               end_epoch=5.1, end_mono=5.1)
    fua = rec.first_useful_action()
    assert fua["observed"] and fua["kind"] == "edit"
    assert fua["timestamp_epoch"] == pytest.approx(5.0)
    assert fua["timestamp_mono"] == pytest.approx(5.0)
    assert fua["action_seq"] == 3
    # max_entries=1 kept the earliest non-useful entry, so the marker is the
    # only retained proof of the dropped useful edit.
    assert [e["action"] for e in rec.snapshot()] == ["setup"]


def test_f3_serialized_cap_measures_utf8_bytes_for_multibyte_targets():
    limit = 1600
    rec = action_log.ActionRecorder(root="/tmp/proj",
                                    max_serialized_bytes=limit)
    rec.set_task_start()
    target = "é" * 120 + ".py"
    for i in range(6):
        rec.record(phase="gather", action="read", ok=True,
                   target=target, start_epoch=float(i), start_mono=float(i),
                   end_epoch=float(i) + 0.1, end_mono=float(i) + 0.1)
    entries = rec.snapshot()
    blob = json.dumps(entries, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")
    assert len(blob) <= limit
    assert rec.meta()["truncated"] is True
    assert len(entries) < 6


def test_f4_benchmark_cfg_action_state_restored_on_exceptions(tmp_path,
                                                               monkeypatch):
    cfg = Config()
    cfg.model = "golden-test-model"
    cfg.active_profile = "golden"
    cfg.sources = {}
    cfg.log_events = False
    cfg.log_sessions = False
    cfg._action_role = "pre-existing-role"

    def generator(project: Path, run_cfg, cl):
        project.mkdir(parents=True, exist_ok=True)
        (project / "calc.py").write_text("def evaluate(e, variables=None):\n"
                                         "    return 0\n", encoding="utf-8")
        # The recorder is attached while the generator runs.
        assert getattr(run_cfg, "_action_recorder", None) is not None
        return 0

    def boom(*args, **kwargs):
        raise RuntimeError("model tests exploded")

    monkeypatch.setattr(benchmarks, "run_model_tests", boom)
    with pytest.raises(RuntimeError, match="model tests exploded"):
        benchmarks.run_benchmark(
            "golden", "rpn_expression_calc", cfg=cfg, client=_BenchClient(),
            generator=generator, current_root=tmp_path / "projects" / "app",
            stamp="20260102_030501")
    assert not hasattr(cfg, "_action_recorder")
    assert not hasattr(cfg, "_action_task_kind")
    assert not hasattr(cfg, "_action_source_override")
    assert cfg._action_role == "pre-existing-role"

    # KeyboardInterrupt during holdout also restores the cfg action state.
    cfg2 = Config()
    cfg2.model = "golden-test-model"
    cfg2.active_profile = "golden"
    cfg2.sources = {}
    cfg2.log_events = False
    cfg2.log_sessions = False
    monkeypatch.setattr(
        benchmarks, "run_model_tests",
        lambda *a, **k: SimpleNamespace(ok=True, passed=1, total=1))
    monkeypatch.setattr(benchmarks, "run_holdout",
                        lambda *a, **k: (_ for _ in ()).throw(
                            KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        benchmarks.run_benchmark(
            "golden", "rpn_expression_calc", cfg=cfg2, client=_BenchClient(),
            generator=generator, current_root=tmp_path / "projects" / "app2",
            stamp="20260102_030502")
    assert not hasattr(cfg2, "_action_recorder")
    assert not hasattr(cfg2, "_action_role")
    assert not hasattr(cfg2, "_action_task_kind")
    assert not hasattr(cfg2, "_action_source_override")
    assert not hasattr(cfg2, "_root_task_id")


def test_f4_run_new_cfg_action_state_restored_on_interrupt_and_return(
        tmp_path, monkeypatch):
    cfg = Config()
    cfg.log_events = False
    rec = action_log.ActionRecorder(root=tmp_path, root_task_id="new")
    spec = scaffold.Spec("demo")

    def interrupted(root, run_cfg, client, spec_, **kwargs):
        assert run_cfg._action_recorder is rec
        assert run_cfg._action_role == "worker"
        raise KeyboardInterrupt()

    monkeypatch.setattr(scaffold, "_run_new", interrupted)
    with pytest.raises(KeyboardInterrupt):
        scaffold.run_new(tmp_path, cfg, None, spec,
                         action_recorder=rec)
    for attr in ("_action_recorder", "_action_role",
                 "_action_task_kind", "_action_source_override"):
        assert not hasattr(cfg, attr)

    # Normal return also restores caller state, while actions still record.
    def ok_run(root, run_cfg, client, spec_, **kwargs):
        assert run_cfg._action_recorder is rec
        action_log.record(run_cfg, phase="scaffold_plan",
                          action="scaffold_plan", ok=True, source="scaffold")
        return 0

    monkeypatch.setattr(scaffold, "_run_new", ok_run)
    assert scaffold.run_new(tmp_path, cfg, None, spec,
                            action_recorder=rec) == 0
    assert rec.snapshot()
    for attr in ("_action_recorder", "_action_role",
                 "_action_task_kind", "_action_source_override"):
        assert not hasattr(cfg, attr)
