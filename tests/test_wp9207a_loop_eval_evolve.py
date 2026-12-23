"""WP-9207-A real-boundary regressions (Section 1a).

Covers:
1. R4-NEW-01: 4B/9B delegation schema + approved roster execution.
2. R1-NEW-02/03: successful read evidence + persisted error observation text
   and TUI expandable card rendering.
3. R1-NEW-05: injected CREATE-NEW-FILE GUIDANCE / Fix This Crash tracebacks
   excluded from requirement extraction.
4. R5-NEW-04 / R5-NEW-03: interleaved prose repetition abort + dry-run
   external-write honesty.
5. R12-NEW-02/03/04: offline TS/JS lang gate, evol promotion gate + CLI
   refusal, and the passable py-tax-rate-config eval fixture.
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import delegation_plan as dp
from pedacito import env_resolve, evalrun, evolve, interleaved, lang_gates, verify
from pedacito import index as index_mod
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.tools import schema as schema_mod
from pedacito.tui.session import TuiSession


# ----------------------------------------------------------------- helpers
def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _cfg(**attrs) -> Config:
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    for key, value in attrs.items():
        setattr(cfg, key, value)
    return cfg


def _project(tmp_path: Path, files: dict[str, str], **cfg_attrs):
    root = tmp_path / "proj"
    for rel, text in files.items():
        _write(root, rel, text)
    cfg = _cfg(**cfg_attrs)
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


class StepClient:
    """Minimal deterministic chat_json double for the real gather loop."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.i = 0
        self.n = 0
        self.stats = {"calls": 0, "prompt_tokens": 0,
                      "completion_tokens": 0}
        self.stream_truncated = False
        self.step_truncated = False
        self.truncated_field = ""
        self.last_finish_reason = ""

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        self.n += 1
        self.stats["calls"] += 1
        if self.i < len(self.steps):
            step = self.steps[self.i]
            self.i += 1
        else:
            step = {"action": "done"}
        return step

    def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
        return ""


def _multi_profile_cfg(prompt_pack: str, model: str) -> Config:
    cfg = _cfg(prompt_pack=prompt_pack, active_profile="w4b",
               base_url="http://127.0.0.1:8080/v1", model=model,
               allow_subagents=True, allow_write=True, allow_shell=True)
    cfg.profiles = {
        "w4b": {"model": "Qwen3.5-4B", "base_url": "http://127.0.0.1:8080/v1",
                "provider": "openai", "server": "strata"},
        "w9b": {"model": "Qwen3.5-9B", "base_url": "http://127.0.0.1:8080/v1",
                "provider": "openai", "server": "strata"},
    }
    return cfg


# ------------------------------------------------- 1. delegation on 4B/9B
def test_4b_9b_schema_exposes_delegation_with_grant_or_plan():
    for pack, model in (("tiny", "Qwen3.5-4B"), ("small", "Qwen3.5-9B")):
        plain = _multi_profile_cfg(pack, model)
        plain.allow_subagents = False
        plain_schema = schema_mod.schema_for(plain)
        for field in ("role", "profile", "evidence_scope", "tasks",
                      "session_id"):
            assert field not in plain_schema["properties"]

        granted = _multi_profile_cfg(pack, model)
        schema = schema_mod.schema_for(granted)
        for field in ("role", "profile", "evidence_scope", "tasks",
                      "session_id"):
            assert field in schema["properties"]
        assert "task" in schema["properties"]["action"]["enum"]
        fn = schema_mod.task_tool_schema(granted)
        assert {"role", "profile", "evidence_scope", "tasks"} <= set(
            fn["function"]["parameters"]["properties"])

        planned = _multi_profile_cfg(pack, model)
        planned.allow_subagents = False
        planned._delegation_plan = object()
        planned_schema = schema_mod.schema_for(planned)
        for field in ("role", "profile", "evidence_scope", "tasks",
                      "session_id"):
            assert field in planned_schema["properties"]
        assert "task" in planned_schema["properties"]["action"]["enum"]


def test_approved_plan_workers_execute_via_gather_on_4b(tmp_path, monkeypatch):
    cfg = _multi_profile_cfg("tiny", "Qwen3.5-4B")
    plan = dp.build_delegation_plan(
        cfg, "Fix the bug in a.py", parent_ref="w4b",
        workers=[{"profile": "w9b", "role": "general",
                  "brief": "apply the fix in a.py",
                  "evidence_scope": ["a.py"]}],
        available_profiles={"w4b": True, "w9b": True})
    assert plan.valid, plan.issues
    root = tmp_path / "proj"
    _write(root, "a.py", "VALUE = 1\n")
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    cfg._delegation_plan = plan
    cfg._delegation_plan_executed = False

    seen: list[dict] = []

    def fake_dispatch(index, config, client, step, **kw):
        seen.append(dict(step))
        return "SUBAGENT RESULT (role=general): fixed a.py"

    import pedacito.tools.execution as execution_mod
    monkeypatch.setattr(execution_mod, "tool_task_dispatch", fake_dispatch)

    agent = Agent(idx, StepClient([{"action": "done"}]), cfg)
    gathered = agent.gather("Fix the bug in a.py", verbose=False)
    assert len(seen) == 1
    call = seen[0]
    assert call["action"] == "task" and call["role"] == "general"
    assert call["profile"] == "w9b"
    assert call["content"] == "apply the fix in a.py"
    assert tuple(call["evidence_scope"]) == ("a.py",)
    assert "SUBAGENT RESULT" in gathered
    assert any("approved-roster" in line for line in agent.steps_log)

    # The roster executes once per approved plan, not on every later gather.
    agent2 = Agent(idx, StepClient([{"action": "done"}]), cfg)
    agent2.gather("Fix the bug in a.py", verbose=False)
    assert len(seen) == 1


# ---------------------------------------- 2. read evidence + observations
def test_successful_reads_satisfy_file_requirements_without_looping(tmp_path):
    root, idx, cfg = _project(tmp_path, {
        "todo.py": "def load():\n    return []\n",
        "test_todo.py": "def test_load():\n    assert True\n",
    })
    client = StepClient([
        {"action": "read", "file": "todo.py", "start": 1, "end": 2,
         "reasoning": "read todo"},
        {"action": "read", "file": "test_todo.py", "start": 1, "end": 2,
         "reasoning": "read test"},
        {"action": "done", "reasoning": "read both"},
    ])
    agent = Agent(idx, client, cfg)
    task = "Fix the bugs in todo.py and test_todo.py"
    agent.gather(task, verbose=False)
    assert client.n == 3, "successful reads still triggered a read nudge"
    assert agent._compute_unread(task) == []
    assert set(agent._read_spans) == {"todo.py", "test_todo.py"}
    assert all(req.state == verify.REQ_READ
               for req in agent.requirements.items if req.kind == "edit")

    # A pasted crash task's generic clause ("Fix this crash") is also READ
    # once a task target file is read successfully.
    client2 = StepClient([
        {"action": "read", "file": "todo.py", "start": 1, "end": 2,
         "reasoning": "read target"},
        {"action": "done"},
    ])
    agent2 = Agent(idx, client2, cfg)
    crash_task = (
        "Fix this crash.\n\nCommand: python -m pytest\nExit code: 1\n\n"
        "Output:\n"
        "============================= test session starts ==============================\n"
        "FAILED test_todo.py::test_load - AssertionError\n"
        "todo.py:10: NameError: name 'todos_path' is not defined\n"
        "\n\nReproduce the failing command, find the cause, and fix it. "
        "Re-run the command afterwards and report the result."
    )
    agent2.gather(crash_task, verbose=False)
    assert agent2.requirements.items[0].state == verify.REQ_READ


def test_error_observation_text_is_persisted_and_rendered_in_tui(tmp_path):
    root, idx, cfg = _project(tmp_path, {"todo.py": "VALUE = 1\n"})
    cfg.log_events = True
    agent = Agent(idx, StepClient([
        {"action": "write", "file": "todo.py", "content": "VALUE = 2\n",
         "reasoning": "try write"},
        {"action": "done"},
    ]), cfg)
    agent.gather("Update todo.py", verbose=False)
    event_files = list((root / ".pedacito" / "events").glob("*.jsonl"))
    assert event_files
    steps = []
    for line in event_files[0].read_text(encoding="utf-8").splitlines():
        rec = json.loads(line)
        if rec.get("kind") == "step":
            steps.append(rec)
    failed = [s for s in steps if s.get("error")]
    assert failed
    preview = failed[0].get("preview") or ""
    assert preview.startswith("ERROR:") and len(preview) > 33
    assert "write" in preview.lower()

    session = TuiSession(tmp_path, _cfg(), headless=True, width=110,
                         height=28, stdout=io.StringIO())
    try:
        session._apply_event("step", {
            "n": 1, "action": "write", "detail": "todo.py",
            "error": True, "obs_chars": len(preview), "preview": preview,
        })
        assert len(session.tool_cards) == 1
        card = session.tool_cards[0]
        assert card["ok"] is False and card["output"] == preview
        assert preview not in session.render_frame()  # collapsed by default
        session.handle_key("CTRL_O")
        rendered = session._render_tool_card_text(card)
        assert preview.splitlines()[0] in rendered
        assert "\u2502" in rendered
    finally:
        session.close()


# ------------------------------------------- 3. requirement contamination
def test_requirements_exclude_guidance_and_crash_tracebacks():
    guidance_task = (
        "Create todos.json and implement the add subcommand with argparse.\n\n"
        "CREATE-NEW-FILE GUIDANCE\n"
        "This task creates new file(s): `todos.json`. A brand-new file is "
        "created with an EMPTY SEARCH section (nothing between "
        "`<<<<<<< SEARCH` and `=======`) and the full contents in REPLACE, "
        "or with the `write` tool. Never fabricate SEARCH text for a path "
        "that does not exist yet."
    )
    reqs = verify._requirements_from_task(guidance_task)
    joined = "\n".join(r.text for r in reqs)
    assert "CREATE-NEW-FILE GUIDANCE" not in joined
    assert "brand-new file" not in joined
    assert any("Create todos.json" in r.text for r in reqs)
    assert "CREATE-NEW-FILE GUIDANCE" not in verify.clean_task_for_coverage(
        guidance_task)

    crash_task = (
        "Fix this crash.\n\n"
        "Command: python -m pytest\n"
        "Exit code: 1\n\n"
        "Output:\n"
        "============================= test session starts ==============================\n"
        "collected 3 items\n"
        "FAILED test_todo.py::TestList::test_list_shows_tasks - "
        "NameError: name 'todos_path' is not defined\n"
        "/tmp/pytest-of-dave/pytest-0/test_list_shows_tasks0\n"
        "\n\nReproduce the failing command, find the cause, and fix it. "
        "Re-run the command afterwards and report the result."
    )
    crash_reqs = verify._requirements_from_task(crash_task)
    crash_text = "\n".join(r.text for r in crash_reqs)
    for marker in ("Command: python -m pytest", "Exit code: 1",
                   "/tmp/pytest-of-dave", "FAILED test_todo.py",
                   "test session starts"):
        assert marker not in crash_text
    assert any(r.text.startswith("Fix this crash") for r in crash_reqs)
    cleaned = verify.clean_task_for_coverage(crash_task)
    assert "Command: python -m pytest" not in cleaned
    assert "/tmp/pytest-of-dave" not in cleaned


# ------------------------- 4. interleaved prose loop + external dry-run
def test_interleaved_aborts_repeated_prose_tool_description(tmp_path):
    para = (
        "The user wants me to continue with tool calls. I should provide one "
        "JSON with tool calls to create both files and run tests. Need be "
        "concise, no extra prose. Let's create palindrome.py and "
        "test_palindrome.py.")

    class RepeatProseClient:
        def __init__(self):
            self.calls = 0
            self.last_finish_reason = "length"

        def chat(self, messages, max_tokens, **kw):
            self.calls += 1
            return para

    root, idx, cfg = _project(tmp_path, {"README.md": "demo\n"})
    agent = Agent(idx, RepeatProseClient(), cfg)
    client = agent.client
    res = interleaved.run_interleaved(
        agent, "Create palindrome.py and test_palindrome.py and run the "
               "tests", apply=True)
    assert client.calls <= 2
    assert not res.ok and res.stop_reason == "error"
    assert "repeated" in res.error.lower()
    assert res.changed_files == []
    assert not (root / "palindrome.py").exists()


def test_interleaved_dry_run_external_write_is_not_ok(tmp_path):
    root, idx, cfg = _project(tmp_path, {"app.py": "x = 1\n"})
    outside = tmp_path / "outside.txt"
    outside.write_text("original\n", encoding="utf-8")

    def make_client():
        class JsonClient:
            def __init__(self):
                self.n = 0
                self.last_finish_reason = "stop"

            def chat(self, messages, max_tokens, **kw):
                self.n += 1
                if self.n == 1:
                    return json.dumps({
                        "tool": "write_file",
                        "arguments": {"file": str(outside),
                                      "content": "changed\n"},
                    })
                return '{"tool": "finish", "arguments": {"summary": "done"}}'
        return JsonClient()

    events: list[tuple[str, dict]] = []
    agent = Agent(idx, make_client(), cfg)
    res = interleaved.run_interleaved(
        agent, "write external file", apply=False,
        on_event=lambda kind, fields: events.append((kind, fields)))
    assert res.applied is False
    results = [f for k, f in events if k == "tool_result"
               and f.get("name") == "write_file"]
    assert results and results[0]["ok"] is False
    assert results[0]["preview"].startswith("NOT WRITTEN")
    assert outside.read_text(encoding="utf-8") == "original\n"


# ---------------------------------------------- 5. eval / lang gate / evolve
def test_tax_rate_eval_fixture_is_solvable(tmp_path, strict_grader):
    task = next(t for t in evalrun.TASKS if t.id == "py-tax-rate-config")
    assert task.test_cmd == "tests/test_tax.py"
    root = tmp_path / "pyshop"
    evalrun.write_fixture(root, "pyshop")
    assert evalrun._run_tests(root, task) is False  # baseline lacks rate=
    pricing = root / "shop" / "pricing.py"
    text = pricing.read_text(encoding="utf-8")
    old = "def add_tax(price):\n    \"\"\"Return `price` with the sales tax added, rounded to cents.\"\"\"\n    return round(price * (1 + TAX_RATE), 2)"
    new = ("def add_tax(price, rate=None):\n"
           "    \"\"\"Return `price` with the sales tax added, rounded to cents.\"\"\"\n"
           "    rate = TAX_RATE if rate is None else rate\n"
           "    return round(price * (1 + rate), 2)")
    assert old in text
    pricing.write_text(text.replace(old, new), encoding="utf-8")
    assert evalrun._run_tests(root, task) is True


def test_ts_lang_gate_is_offline_fast_without_npx(tmp_path, monkeypatch):
    _write(tmp_path, "package.json", '{"name": "tsapp"}\n')
    _write(tmp_path, "src/app.ts", "export const x = 1;\n")
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    marker = tmp_path / "npx_called"
    npx = fake_bin / "npx"
    npx.write_text(
        "#!/bin/sh\n"
        f"echo called > {marker}\n"
        "sleep 5\n"
        "exit 1\n", encoding="utf-8")
    npx.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep
                       + os.environ.get("PATH", ""))
    env = env_resolve.resolve_environment(tmp_path)
    t0 = time.monotonic()
    results = lang_gates.run_ts_gate(tmp_path, ["src/app.ts"],
                                     environment=env)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"TS gate stalled {elapsed:.2f}s"
    assert not marker.exists(), "npx was invoked"
    assert results and results[0].tool == "eslint"
    assert results[0].status == "unavailable"

    # A project-local node_modules/.bin/eslint is used directly offline.
    local_bin = tmp_path / "node_modules" / ".bin"
    local_bin.mkdir(parents=True)
    if sys.platform == "win32":
        local = local_bin / "eslint.cmd"
        local.write_text("@echo off\n@echo []\n", encoding="utf-8")
    else:
        local = local_bin / "eslint"
        local.write_text(
            "#!/bin/sh\n"
            "printf '[]'\n", encoding="utf-8")
        local.chmod(0o755)
    env2 = env_resolve.resolve_environment(tmp_path)
    t0 = time.monotonic()
    results2 = lang_gates.run_ts_gate(tmp_path, ["src/app.ts"],
                                      environment=env2)
    elapsed2 = time.monotonic() - t0
    assert elapsed2 < 1.0
    assert results2[0].status == "passed"
    assert not marker.exists()


def test_evolve_promote_gate_and_cli_refusals(tmp_path, monkeypatch, capsys):
    root = tmp_path / "repo"
    _write(root, "pedacito/select.py",
           "def select(candidates):\n    return candidates\n")
    archive = evolve.EvolutionArchive(root)
    archive.init_run("retrieval", {"pooled_criterion_pass_rate": 0.5})
    archive.record_candidate(
        "cand-negative", parent_id="baseline", mechanism="retrieval-order",
        changed_files=["pedacito/select.py"], diff_text="",
        file_snapshots={"pedacito/select.py": "def select(c):\n    return []\n"},
        scores={"pooled_criterion_pass_rate": 0.2},
        status="evaluated", promoted=False,
        comparison={"promoted": False, "delta": -0.3, "min_delta": 0.02,
                    "reason": "not promoted: delta below min_delta",
                    "hallucination_blocked": False})
    archive.record_candidate(
        "cand-halluc", parent_id="baseline", mechanism="retrieval-order",
        changed_files=["pedacito/select.py"], diff_text="",
        file_snapshots={"pedacito/select.py": "def select(c):\n    return []\n"},
        scores={"pooled_criterion_pass_rate": 0.9},
        status="rejected_hallucination", promoted=False,
        comparison={"promoted": False, "delta": 0.4, "min_delta": 0.02,
                    "reason": "blocked: hallucination-gated regression",
                    "hallucination_blocked": True})
    original = (root / "pedacito" / "select.py").read_text(encoding="utf-8")
    for cid in ("cand-negative", "cand-halluc"):
        result = evolve.promote_candidate(root, archive.run_id, cid,
                                          dry_run=False)
        assert result["ok"] is False
        assert result["reason"]
        assert (root / "pedacito" / "select.py").read_text(
            encoding="utf-8") == original

    # Real CLI refusal on a rejected candidate -- nonzero exit, no traceback.
    from pedacito.cli import dispatch
    monkeypatch.chdir(root)
    code = dispatch.main(["evolve", "promote", "cand-negative",
                          "--root", str(root), "--apply", "--json"])
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert code != 0 and payload["ok"] is False
    assert (root / "pedacito" / "select.py").read_text(
        encoding="utf-8") == original

    # Missing/nonexistent candidate ID: actionable JSON error, nonzero exit.
    code2 = dispatch.main(["evolve", "promote", "cand-does-not-exist",
                           "--root", str(root), "--apply", "--json"])
    out2 = capsys.readouterr()
    payload2 = json.loads(out2.out)
    assert code2 != 0 and payload2["ok"] is False
    assert "not found" in payload2["reason"].lower()
    assert "Traceback" not in out2.err
