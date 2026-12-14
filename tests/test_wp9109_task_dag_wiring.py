"""WP-9109 Task 9E tests: real `task` (two_phase + interleaved) and `workflow_dag`
subagent wiring across explore/general/verifier roles, profile routing, visible
failures, hosted isolation, cross-project session_id refusal, and W085
narrowed permissions on follow-up."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import events as events_mod  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito import interleaved, policy as policy_mod, sandbox, session_ctx, session_store, subagent, tools, workflow_dag  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import LLMError  # noqa: E402
from pedacito.tools import execution as exec_tools  # noqa: E402


class TwoPhaseDouble:
    """Scripted two-phase model double (chat_json + chat)."""

    step_truncated = False
    stream_truncated = False

    def __init__(self, steps=(), replies=("done",)):
        self.steps = list(steps)
        self.replies = list(replies)
        self.json_calls: list[list[dict]] = []
        self.chat_calls: list[list[dict]] = []
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        self.site = ""

    def chat_json(self, messages, schema, max_tokens, **kw):
        self.json_calls.append([dict(m) for m in messages])
        step = self.steps.pop(0) if self.steps else {"action": "done"}
        return {"reasoning": "r", **step}

    def chat(self, messages, max_tokens, stream=False, **kw):
        self.chat_calls.append([dict(m) for m in messages])
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


class NativeToolsDouble:
    """Scripted native-tool model double (chat_tools)."""

    def __init__(self, steps=(), *, check_rep=None, served_model=""):
        self.steps = list(steps)
        self.requests: list[tuple[list, list]] = []
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        self.site = ""
        self._check_rep = check_rep
        if served_model:
            self._last_warmup_served_model = served_model

    def check_readiness(self, *, probe_generation=True, force=False):
        if self._check_rep is not None:
            return dict(self._check_rep)
        return {"status": "generation_verified", "ok": True}

    def chat_tools(self, messages, tools_list, max_tokens, **kw):
        n = len(self.requests)
        self.requests.append(([dict(m) for m in messages], list(tools_list)))
        step = self.steps[n] if n < len(self.steps) else [("finish", {"summary": "done"})]
        if callable(step):
            step = step(messages, self)
        content = ""
        if isinstance(step, dict):
            content = step.get("content", "")
            step = step.get("calls", [])
        return {
            "content": content,
            "usage": {"completion_tokens": 12},
            "tool_calls": [
                {
                    "id": f"call_{n}_{i}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
                for i, (name, args) in enumerate(step)
            ],
        }


def _make_proj(tmp_path: Path, files: dict[str, str] | None = None, **cfg_attrs):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    base_files = files or {
        "src/a.py": "def alpha(x):\n    return x + 1\n",
        "src/b.py": "def beta(y):\n    return y * 2\n",
        "tests/test_sample.py": "def test_ok():\n    assert 1 + 1 == 2\n",
    }
    for rel, text in base_files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    cfg = Config()
    cfg.backup = False
    cfg.log_events = False
    cfg.log_sessions = True
    cfg.sources = {}
    cfg.active_profile = "qwen27_local"
    cfg.base_url = "http://127.0.0.1:8080/v1"
    cfg.model = "Qwen3-27B"
    cfg.profiles = {
        "qwen27_local": {
            "model": "Qwen3-27B",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
        },
        "qwen9_local": {
            "model": "Qwen3-9B",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "tier": "small",
        },
        "deepseek_local": {
            "model": "DeepSeek-Flash",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
        },
        "gemini_hosted": {
            "model": "gemini-4-hydrogen",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "provider": "gemini",
            "api_key": "test-key",
        },
    }
    for k, v in cfg_attrs.items():
        setattr(cfg, k, v)
    cfg._root = str(root)
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False, root=root, verbose=False)
    return root, idx, cfg


def _init_git(root: Path) -> None:
    if not shutil.which("git"):
        pytest.skip("git is not available")
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "t@example.com"],
        ["git", "config", "user.name", "t"],
        ["git", "add", "."],
        ["git", "commit", "-q", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=str(root), check=True, capture_output=True, env=env)


# --------------------------------------------------------------------------- #
# 1. Backwards-compatible single-string `task` (two_phase + interleaved)
# --------------------------------------------------------------------------- #


def test_single_string_task_backwards_compatible_two_phase_and_interleaved(tmp_path):
    root, idx, cfg = _make_proj(tmp_path, prompt_pack="tiny", active_tier="tiny")
    # Tiny/default schema keeps extended fields out
    s = tools.schema_for(cfg)
    for ext in ("role", "profile", "evidence_scope", "tasks", "session_id"):
        assert ext not in s["properties"]

    client_tp = TwoPhaseDouble(
        steps=[{"action": "read", "file": "src/a.py", "start": 1, "end": 2}, {"action": "done"}],
        replies=["src/a.py:1 defines alpha."],
    )
    parent_tp = Agent(idx, client_tp, cfg)
    obs_tp = tools.dispatch(
        idx, cfg, {"action": "task", "content": "where is alpha defined?"},
        client=client_tp, parent=parent_tp,
    )
    assert obs_tp.startswith("HELPER RESULT")
    assert "src/a.py:1 defines alpha." in obs_tp

    # Interleaved parent calling single-string `task`
    cfg_iv = session_ctx.clone_config(cfg)
    cfg_iv.allow_subagents = True
    cfg_iv.execution_mode = "interleaved"
    # Parent uses NativeToolsDouble that invokes task then finishes
    # Intercept child client creation if needed, or let parent_iv_client serve child too
    # when no profile is passed: run a separate child sequence via callable step!
    call_seq = {"n": 0}

    def _mux(messages, tools_list):
        call_seq["n"] += 1
        sys_text = messages[0]["content"]
        if "HELPER" in sys_text or any(m.get("role") == "user" and "what does alpha do?" in m.get("content", "") for m in messages):
            return [("finish", {"summary": "alpha returns x + 1"})]
        if call_seq["n"] == 1:
            return [("task", {"content": "what does alpha do?"})]
        return [("finish", {"summary": "done"})]

    mux_client = NativeToolsDouble(steps=[_mux, _mux, _mux])
    parent_iv = Agent(idx, mux_client, cfg_iv)
    res = interleaved.run_interleaved(parent_iv, "check alpha", apply=False)
    assert res.ok
    task_msgs = [m["content"] for m in res.transcript if m["role"] == "tool" and m.get("name") == "task"]
    assert task_msgs and "HELPER RESULT" in task_msgs[0]
    assert "alpha returns x + 1" in task_msgs[0]


# --------------------------------------------------------------------------- #
# 2. Multi-role authority, read-only enforcement & no parent-fallback honesty
# --------------------------------------------------------------------------- #


def test_role_authority_narrowing_and_nested_delegation_refusal(tmp_path):
    root, idx, cfg = _make_proj(tmp_path, allow_subagents=False, permission_mode="ask")
    client = TwoPhaseDouble()

    # `general` refused when allow_subagents=False
    err = exec_tools.tool_task_dispatch(
        idx, cfg, client, {"role": "general", "content": "edit src/a.py"},
    )
    assert err.startswith("ERROR:") and "allow_subagents" in err

    # `general` refused in permission_mode="plan" even with allow_subagents=True
    cfg.allow_subagents = True
    cfg.permission_mode = "plan"
    err_plan = exec_tools.tool_task_dispatch(
        idx, cfg, client, {"role": "general", "content": "edit src/a.py"},
    )
    assert err_plan.startswith("ERROR:") and "plan" in err_plan

    # `explore` STILL works in permission_mode="plan" (read-only)
    ok_exp = exec_tools.tool_task_dispatch(
        idx, cfg, client, {"role": "explore", "content": "inspect src/a.py"},
    )
    assert ok_exp.startswith("HELPER RESULT")

    # `general` refused in safe_mode
    cfg.permission_mode = "workspace-write"
    cfg.safe_mode = True
    err_safe = exec_tools.tool_task_dispatch(
        idx, cfg, client, {"role": "general", "content": "edit src/a.py"},
    )
    assert err_safe.startswith("ERROR:") and "safe_mode" in err_safe

    # Nested delegation (_depth >= 1) always refused for all roles
    cfg.safe_mode = False
    cfg._depth = 1
    err_nested = exec_tools.tool_task_dispatch(
        idx, cfg, client, {"role": "explore", "content": "nested"},
    )
    assert err_nested.startswith("ERROR:") and "Nested delegation" in err_nested


def test_verifier_honesty_never_labels_parent_fallback_independent(tmp_path, monkeypatch):
    root, idx, cfg = _make_proj(tmp_path, allow_subagents=True, auto_route_allow_hosted=True)
    parent_client = TwoPhaseDouble(steps=[{"action": "done"}], replies=["looks fine"])

    # 1. Verifier running without distinct profile (parent fallback) -> NOT independent!
    obs_self = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "verifier", "content": "verify src/a.py"},
    )
    assert "VERIFIER RESULT" in obs_self
    assert "independent_verification=False" in obs_self
    assert "NOT independent" in obs_self

    # 2. Same-family profile (qwen9_local vs qwen27_local) -> NOT independent!
    qwen9_client = TwoPhaseDouble(steps=[{"action": "done"}], replies=["same family check"])
    monkeypatch.setattr(exec_tools, "_create_profile_client", lambda c, parent_client=None: qwen9_client)
    obs_same_fam = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "verifier", "profile": "qwen9_local", "content": "verify src/a.py"},
    )
    assert "independent_verification=False" in obs_same_fam
    assert "cross_family=False" in obs_same_fam

    # 3. Cross-family profile (deepseek_local vs qwen27_local) -> independent_verification=True!
    ds_client = NativeToolsDouble(
        steps=[[("finish", {"summary": "verified independently"})]],
    )
    monkeypatch.setattr(exec_tools, "_create_profile_client", lambda c, parent_client=None: ds_client)
    obs_cross = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "verifier", "profile": "deepseek_local", "content": "verify src/a.py"},
    )
    assert "independent_verification=True" in obs_cross
    assert "cross_family=True" in obs_cross


def test_verifier_sees_staged_edits_in_interleaved_dry_run(tmp_path, monkeypatch):
    root, idx, cfg = _make_proj(tmp_path, allow_subagents=True, execution_mode="interleaved")
    seen_in_verifier: list[str] = []

    def _child_factory(derived_cfg, parent_client=None):
        def _ver_step(messages, _c):
            if len(messages) == 2:
                return [("read", {"file": "src/a.py"})]
            seen_in_verifier.append(messages[-1]["content"])
            return [("finish", {"summary": "saw staged edit"})]
        return NativeToolsDouble(steps=[_ver_step, _ver_step])

    monkeypatch.setattr(exec_tools, "_create_profile_client", _child_factory)

    def _parent_step(messages, _c):
        if len(messages) == 2:
            return [("edit_file", {"file": "src/a.py", "search": "return x + 1", "replace": "return x + 99"})]
        if len(messages) == 4:
            return [("task", {"role": "verifier", "profile": "deepseek_local", "content": "check src/a.py"})]
        return [("finish", {"summary": "done"})]

    parent_client = NativeToolsDouble(steps=[_parent_step, _parent_step, _parent_step])
    agent = Agent(idx, parent_client, cfg)
    res = interleaved.run_interleaved(agent, "edit and verify", apply=False)
    assert res.ok
    assert seen_in_verifier and "x + 99" in seen_in_verifier[0]
    # Disk remained untouched because apply=False
    assert "x + 1" in (root / "src/a.py").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 3. General role real coding execution & interleaved schema exposure
# --------------------------------------------------------------------------- #


def test_interleaved_exposes_extended_task_schema_and_executes_general_role(tmp_path, monkeypatch):
    root, idx, cfg = _make_proj(
        tmp_path,
        allow_subagents=True,
        allow_write=True,
        permission_mode="workspace-write",
        execution_mode="interleaved",
    )
    _init_git(root)

    schemas = interleaved.build_tool_schemas(cfg)
    task_schema = next(s for s in schemas if s["function"]["name"] == "task")
    props = task_schema["function"]["parameters"]["properties"]
    assert {"content", "role", "profile", "evidence_scope", "tasks", "session_id"} <= set(props)

    child_roots: list[Path] = []

    def _general_step(messages, _c):
        if len(messages) == 2:
            return [("edit_file", {"file": "src/a.py", "search": "return x + 1", "replace": "return x + 42"})]
        return [("finish", {"summary": "updated alpha to x + 42"})]

    child_client = NativeToolsDouble(steps=[_general_step, _general_step])
    monkeypatch.setattr(exec_tools, "_create_profile_client", lambda c, parent_client=None: child_client)

    orig_run_prepared = exec_tools._run_prepared_child

    def _spy_run(prep, **kw):
        child_roots.append(Path(kw["child_root"]))
        return orig_run_prepared(prep, **kw)

    monkeypatch.setattr(exec_tools, "_run_prepared_child", _spy_run)

    parent_client = NativeToolsDouble(
        steps=[
            [("task", {
                "role": "general",
                "profile": "qwen9_local",
                "evidence_scope": ["src/a.py"],
                "content": "change alpha to x + 42",
            })],
            [("finish", {"summary": "delegated edit complete"})],
        ],
    )
    agent = Agent(idx, parent_client, cfg)
    res = interleaved.run_interleaved(agent, "delegate alpha edit", apply=True)
    assert res.ok
    task_out = [m["content"] for m in res.transcript if m["role"] == "tool" and m.get("name") == "task"][0]
    assert "SUBAGENT RESULT" in task_out
    assert "role=general" in task_out
    assert "worktree_branch=pedacito/sub-1-" in task_out
    assert "updated alpha to x + 42" in task_out
    # Ran in isolated worktree root, not parent root
    assert child_roots and child_roots[0].resolve() != root.resolve()


# --------------------------------------------------------------------------- #
# 4. Batched `tasks` via `subagent.run_parallel_subagents()` + events
# --------------------------------------------------------------------------- #


def test_batched_tasks_dispatch_via_run_parallel_subagents_and_emit_events(tmp_path, monkeypatch):
    root, idx, cfg = _make_proj(
        tmp_path,
        allow_subagents=True,
        allow_write=True,
        permission_mode="workspace-write",
        log_events=True,
    )
    log = events_mod.EventLog(root, enabled=False)
    captured_events: list[tuple[str, dict]] = []
    log.listeners.append(lambda kind, fields: captured_events.append((kind, fields)))
    bus = events_mod.SessionEventBus("ses_parent_batch", sink=log)

    spy_calls: list[list[subagent.SubagentSpec]] = []
    real_run_parallel = subagent.run_parallel_subagents

    def _spy_parallel(parent_ctx, specs, **kw):
        spy_calls.append(list(specs))
        return real_run_parallel(parent_ctx, specs, **kw)

    monkeypatch.setattr(subagent, "run_parallel_subagents", _spy_parallel)

    def _client_for_prof(derived_cfg, parent_client=None):
        if "9B" in derived_cfg.model:
            return TwoPhaseDouble(steps=[{"action": "done"}], replies=["explored a.py"])
        return NativeToolsDouble(steps=[[("finish", {"summary": "verified batch"})]])

    monkeypatch.setattr(exec_tools, "_create_profile_client", _client_for_prof)

    parent_client = TwoPhaseDouble(steps=[{"action": "done"}], replies=["ok"])
    parent_ctx = session_ctx.SessionContext(
        session_id="ses_parent_batch", root=root, cfg=cfg, idx=idx,
        client=parent_client, event_bus=bus, mode="interactive",
    )
    with session_ctx.use_session(parent_ctx):
        obs = tools.dispatch(
            idx, cfg,
            {
                "action": "task",
                "tasks": [
                    {"role": "explore", "profile": "qwen9_local", "evidence_scope": ["src/a.py"], "content": "check a"},
                    {"role": "explore", "profile": "qwen9_local", "evidence_scope": ["src/b.py"], "content": "check b"},
                    {"role": "verifier", "profile": "deepseek_local", "content": "verify findings"},
                ],
            },
            client=parent_client,
        )

    assert len(spy_calls) == 1
    assert [(s.role, s.profile, s.evidence_scope) for s in spy_calls[0]] == [
        ("explore", "qwen9_local", ("src/a.py",)),
        ("explore", "qwen9_local", ("src/b.py",)),
        ("verifier", "deepseek_local", ()),
    ]
    assert "[1] role=explore" in obs and "explored a.py" in obs
    assert "[2] role=explore" in obs
    assert "[3] role=verifier" in obs and "independent_verification=True" in obs
    kinds = [k for k, _ in captured_events]
    assert "subagent_start" in kinds
    assert "subagent_finished" in kinds

    # Overlapping scopes in batched `tasks` are refused before launching!
    spy_calls.clear()
    err_overlap = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {
            "tasks": [
                {"role": "explore", "evidence_scope": ["src/"], "content": "one"},
                {"role": "explore", "evidence_scope": ["src/a.py"], "content": "two"},
            ],
        },
    )
    assert err_overlap.startswith("ERROR:") and "overlapping" in err_overlap
    assert spy_calls == []


# --------------------------------------------------------------------------- #
# 5. Visible failures: missing client, unavailable profile, wrong served model
# --------------------------------------------------------------------------- #


def test_visible_failures_on_missing_client_unavailable_profile_and_wrong_model(tmp_path, monkeypatch):
    root, idx, cfg = _make_proj(tmp_path, allow_subagents=True, auto_route_allow_hosted=True)

    # 1. Missing client MUST fail visibly (never ok=True)
    err_missing_client = exec_tools.tool_task_dispatch(
        idx, cfg, None, {"role": "explore", "content": "read src/a.py"},
    )
    assert err_missing_client.startswith("ERROR:") and "client" in err_missing_client.lower()

    # 2. Unknown profile -> visible failure (never falls back to parent)
    parent_client = TwoPhaseDouble(steps=[{"action": "done"}], replies=["parent"])
    err_unknown_prof = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "verifier", "profile": "nonexistent_99b", "content": "verify"},
    )
    assert err_unknown_prof.startswith("ERROR:") and "nonexistent_99b" in err_unknown_prof

    # 3. Unavailable profile via check_readiness(ok=False) -> visible failure
    unavail_client = NativeToolsDouble(
        check_rep={"status": "inaccessible", "ok": False, "evidence": "connection refused"},
    )
    monkeypatch.setattr(exec_tools, "_create_profile_client", lambda c, parent_client=None: unavail_client)
    err_unavail = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "explore", "profile": "qwen9_local", "content": "check"},
    )
    assert err_unavail.startswith("ERROR:") and "unavailable" in err_unavail

    # 4. Unavailable profile via check()/warmup() raising LLMError -> visible failure
    class FailingCheckClient:
        def check(self, warn=False):
            raise LLMError("server down")

    monkeypatch.setattr(exec_tools, "_create_profile_client", lambda c, parent_client=None: FailingCheckClient())
    err_check = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "explore", "profile": "qwen9_local", "content": "check"},
    )
    assert err_check.startswith("ERROR:") and "server down" in err_check

    # 5. Wrong served model via check_readiness -> visible failure
    wrong_client = NativeToolsDouble(
        check_rep={
            "status": "wrong_served_model",
            "ok": False,
            "evidence": "Requested 'Qwen3-9B', but server responded with 'Other-Model-1B'.",
        },
    )
    monkeypatch.setattr(exec_tools, "_create_profile_client", lambda c, parent_client=None: wrong_client)
    err_wrong = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "verifier", "profile": "qwen9_local", "content": "verify"},
    )
    assert err_wrong.startswith("ERROR:") and "wrong_served_model" in err_wrong


# --------------------------------------------------------------------------- #
# 6. auto_route_allow_hosted = False / local_only = True refusal
# --------------------------------------------------------------------------- #


def test_auto_route_allow_hosted_false_refuses_hosted_allows_local_named_cloud(tmp_path, monkeypatch):
    root, idx, cfg = _make_proj(
        tmp_path,
        allow_subagents=True,
        auto_route_allow_hosted=False,
    )
    parent_client = TwoPhaseDouble(steps=[{"action": "done"}], replies=["ok"])

    # Hosted profile refused pre-launch with zero client construction
    created: list[str] = []
    monkeypatch.setattr(
        exec_tools, "_create_profile_client",
        lambda c, parent_client=None: created.append(c.model) or NativeToolsDouble(),
    )
    err_hosted = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "verifier", "profile": "gemini_hosted", "content": "review"},
    )
    assert err_hosted.startswith("ERROR:") and "auto_route_allow_hosted" in err_hosted
    assert created == []

    # Local endpoint named like a cloud model ("DeepSeek-Flash" on 127.0.0.1) is ALLOWED!
    obs_local = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "verifier", "profile": "deepseek_local", "content": "review"},
    )
    assert "VERIFIER RESULT" in obs_local
    assert "independent_verification=True" in obs_local


# --------------------------------------------------------------------------- #
# 7. Cross-project session_id refusal & W085 narrowed follow-up permissions
# --------------------------------------------------------------------------- #


def test_cross_project_session_id_refused_and_w085_narrowed_followup(tmp_path, monkeypatch):
    root_a, idx_a, cfg_a = _make_proj(
        tmp_path / "proj_a",
        allow_subagents=True,
        allow_write=True,
        allow_shell=True,
        permission_mode="workspace-write",
    )
    root_b, idx_b, cfg_b = _make_proj(
        tmp_path / "proj_b",
        allow_subagents=True,
        allow_write=True,
        permission_mode="workspace-write",
    )

    # Step 1: Run a `general` child in Project A with full permissions
    seen_child_cfgs: list[Config] = []
    orig_build = exec_tools._build_child_cfg

    def _capture_child_cfg(*a, **kw):
        c = orig_build(*a, **kw)
        seen_child_cfgs.append(c)
        return c

    monkeypatch.setattr(exec_tools, "_build_child_cfg", _capture_child_cfg)

    gen_client = NativeToolsDouble(
        steps=[[("finish", {"summary": "analyzed auth module and prepared edit"})]],
    )
    obs1 = exec_tools.tool_task_dispatch(
        idx_a, cfg_a, gen_client,
        {"role": "general", "content": "inspect and prepare auth edit"},
    )
    assert "SUBAGENT RESULT" in obs1
    assert "session_id=" in obs1
    # Extract persisted child session_id
    sid = obs1.split("session_id=")[1].split(")")[0].split(",")[0].strip()
    assert sid.startswith("ses_")
    assert seen_child_cfgs[-1].allow_write is True
    assert seen_child_cfgs[-1].allow_shell is True

    # Verify child history persisted in Project A's SessionStore
    with session_store.SessionStore(root_a, read_only=True) as store_a:
        rec = store_a.get_session(sid)
        assert rec is not None
        assert len(store_a.lineage(sid)) == 2

    # Step 2: Cross-project continuation from Project B MUST be refused!
    err_cross = exec_tools.tool_task_dispatch(
        idx_b, cfg_b, TwoPhaseDouble(),
        {"role": "explore", "session_id": sid, "content": "follow up"},
    )
    assert err_cross.startswith("ERROR:") and "session_id" in err_cross

    # Also test forged project_root inside Project A's own store -> refused!
    with session_store.SessionStore(root_a) as store_a:
        store_a._conn.execute(
            "INSERT INTO sessions(session_id, project_root, title, mode, active_branch, "
            "head_turn_id, created_at, updated_at, metadata_json) "
            "VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)",
            ("ses_foreign", str(root_b), "foreign", "task", "main", 1.0, 1.0, "{}"),
        )
        store_a._conn.commit()
    err_foreign = exec_tools.tool_task_dispatch(
        idx_a, cfg_a, TwoPhaseDouble(),
        {"role": "explore", "session_id": "ses_foreign", "content": "follow up"},
    )
    assert err_foreign.startswith("ERROR:") and "cross-project" in err_foreign

    # Step 3 (W085): Project A narrows permissions (`permission_mode = "plan"`,
    # `allow_write = False`, `allow_shell = False`, `allow_subagents = False`).
    cfg_a_narrow = session_ctx.clone_config(cfg_a)
    cfg_a_narrow.permission_mode = "plan"
    cfg_a_narrow.allow_write = False
    cfg_a_narrow.allow_shell = False
    cfg_a_narrow.allow_subagents = False
    cfg_a_narrow.policy = policy_mod.PolicyEngine(cfg_a_narrow, root=root_a)

    # 3a. Follow-up requesting `general` is REFUSED (old grants NOT restored)
    err_w085_gen = exec_tools.tool_task_dispatch(
        idx_a, cfg_a_narrow, TwoPhaseDouble(),
        {"role": "general", "session_id": sid, "content": "now write the edit"},
    )
    assert err_w085_gen.startswith("ERROR:")

    # 3b. Follow-up as `explore` reloads bounded history WITHOUT restoring write/shell/subagent grants!
    followup_client = NativeToolsDouble(
        steps=[[("finish", {"summary": "answered from prior history read-only"})]],
    )
    obs_w085_exp = exec_tools.tool_task_dispatch(
        idx_a, cfg_a_narrow, followup_client,
        {"role": "explore", "session_id": sid, "content": "what did you find earlier?"},
    )
    assert obs_w085_exp.startswith("HELPER RESULT")
    assert "answered from prior history read-only" in obs_w085_exp
    follow_cfg = seen_child_cfgs[-1]
    assert follow_cfg.allow_write is False
    assert follow_cfg.allow_shell is False
    assert follow_cfg.allow_subagents is False
    assert follow_cfg.policy.mode == "plan"
    # Bounded history was injected into _conversation_context and sent to child
    assert "analyzed auth module and prepared edit" in getattr(follow_cfg, "_conversation_context", "")
    user_msg = followup_client.requests[0][0][1]["content"]
    assert "analyzed auth module and prepared edit" in user_msg
    # Mutating tools omitted from read-only follow-up child schema
    offered_tools = {t["function"]["name"] for t in followup_client.requests[0][1]}
    assert not ({"edit_file", "write_file", "delete_file", "move", "task"} & offered_tools)


# --------------------------------------------------------------------------- #
# 8. Native `interleaved` vs `two_phase` selection per child profile capability
# --------------------------------------------------------------------------- #


def test_child_profile_selects_interleaved_vs_two_phase(tmp_path, monkeypatch):
    root, idx, cfg = _make_proj(
        tmp_path,
        allow_subagents=True,
        auto_route_allow_hosted=True,
        execution_mode="auto",
    )
    parent_client = TwoPhaseDouble()

    # 1. Hosted child profile (gemini_hosted) -> auto selects interleaved
    hosted_child = NativeToolsDouble(
        steps=[[("finish", {"summary": "interleaved hosted done"})]],
    )
    monkeypatch.setattr(exec_tools, "_create_profile_client", lambda c, parent_client=None: hosted_child)
    obs_hosted = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "verifier", "profile": "gemini_hosted", "content": "review"},
    )
    assert "interleaved hosted done" in obs_hosted
    assert len(hosted_child.requests) == 1  # used chat_tools (interleaved)

    # 2. Small 4B-14B child profile (qwen9_local, tier="small") -> auto selects two_phase
    small_child = TwoPhaseDouble(
        steps=[{"action": "read", "file": "src/a.py", "start": 1, "end": 2}, {"action": "done"}],
        replies=["two_phase small done"],
    )
    monkeypatch.setattr(exec_tools, "_create_profile_client", lambda c, parent_client=None: small_child)
    obs_small = exec_tools.tool_task_dispatch(
        idx, cfg, parent_client,
        {"role": "explore", "profile": "qwen9_local", "content": "read src/a.py"},
    )
    assert "two_phase small done" in obs_small
    assert len(small_child.json_calls) == 2 and len(small_child.chat_calls) == 1


# --------------------------------------------------------------------------- #
# 9. workflow_dag.py `subagent_parallel` wiring through run_parallel_subagents
# --------------------------------------------------------------------------- #


def test_workflow_dag_subagent_parallel_uses_run_parallel_subagents_with_roles_profiles_scopes(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(sandbox, "enforce_unattended_gate", lambda *a, **k: None)
    root, idx, cfg = _make_proj(
        tmp_path,
        allow_subagents=True,
        allow_write=True,
        auto_route_allow_hosted=False,
        permission_mode="workspace-write",
    )
    cfg._workflow_index = idx
    cfg._workflow_client = TwoPhaseDouble()

    # Ensure raw subagent.tool_task is NEVER called by workflow_dag!
    def _forbid_raw_tool_task(*a, **kw):
        raise AssertionError("workflow_dag must use run_parallel_subagents, not raw tool_task")

    monkeypatch.setattr(subagent, "tool_task", _forbid_raw_tool_task)

    spy_waves: list[list[subagent.SubagentSpec]] = []
    real_parallel = subagent.run_parallel_subagents

    def _spy_parallel(parent_ctx, specs, **kw):
        spy_waves.append(list(specs))
        return real_parallel(parent_ctx, specs, **kw)

    monkeypatch.setattr(subagent, "run_parallel_subagents", _spy_parallel)

    def _prof_client(derived_cfg, parent_client=None):
        if "9B" in derived_cfg.model:
            return TwoPhaseDouble(steps=[{"action": "done"}], replies=[f"explored on {derived_cfg.model}"])
        return NativeToolsDouble(steps=[[("finish", {"summary": f"verified on {derived_cfg.model}"})]])

    monkeypatch.setattr(exec_tools, "_create_profile_client", _prof_client)

    node = workflow_dag.WorkflowNode(
        id="fanout",
        kind="subagent_parallel",
        subagents=(
            {
                "id": "exp_a",
                "role": "explore",
                "profile": "qwen9_local",
                "evidence_scope": ("src/a.py",),
                "brief": "inspect a.py",
                "depends_on": (),
            },
            {
                "id": "exp_b",
                "role": "explore",
                "profile": "qwen9_local",
                "evidence_scope": ("src/b.py",),
                "brief": "inspect b.py",
                "depends_on": (),
            },
            {
                "id": "ver",
                "role": "verifier",
                "profile": "deepseek_local",
                "evidence_scope": (),
                "brief": "verify a and b",
                "depends_on": ("exp_a", "exp_b"),
            },
        ),
    )
    spec = workflow_dag.WorkflowSpec(name="wf-sub", description="", nodes=(node,), max_parallel=2)
    run = workflow_dag.run_workflow(spec, root, cfg)
    assert run.status == "done"
    assert run.nodes["fanout"].status == "done"
    assert len(spy_waves) == 2
    assert [(s.role, s.profile, s.evidence_scope) for s in spy_waves[0]] == [
        ("explore", "qwen9_local", ("src/a.py",)),
        ("explore", "qwen9_local", ("src/b.py",)),
    ]
    assert [(s.role, s.profile) for s in spy_waves[1]] == [
        ("verifier", "deepseek_local"),
    ]
    assert "verified on DeepSeek-Flash" in run.nodes["fanout"].summary


def test_workflow_dag_subagent_parallel_honors_cancel_failure_missing_client_and_hosted_policy(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(sandbox, "enforce_unattended_gate", lambda *a, **k: None)
    root, idx, cfg = _make_proj(
        tmp_path,
        allow_subagents=True,
        auto_route_allow_hosted=False,
    )
    cfg._workflow_index = idx

    # 1. Missing client fails visibly (not "done")
    cfg_no_cli = session_ctx.clone_config(cfg)
    cfg_no_cli._workflow_client = None
    spec_one = workflow_dag.WorkflowSpec(
        name="wf-noclient",
        description="",
        nodes=(workflow_dag.WorkflowNode(id="p", kind="subagent_parallel", prompt="check a", max_retries=0),),
    )
    run_noclient = workflow_dag.run_workflow(spec_one, root, cfg_no_cli)
    assert run_noclient.status == "failed"
    assert "missing model client" in run_noclient.nodes["p"].error

    # 2. Hosted profile blocked when auto_route_allow_hosted=False
    cfg._workflow_client = TwoPhaseDouble()
    spec_hosted = workflow_dag.WorkflowSpec(
        name="wf-hosted",
        description="",
        nodes=(
            workflow_dag.WorkflowNode(
                id="p",
                kind="subagent_parallel",
                role="verifier",
                profile="gemini_hosted",
                prompt="review",
                max_retries=0,
            ),
        ),
    )
    run_hosted = workflow_dag.run_workflow(spec_hosted, root, cfg)
    assert run_hosted.status == "failed"
    assert "auto_route_allow_hosted" in run_hosted.nodes["p"].error

    # 3. Upstream intra-node failure skips dependent verifier
    def _fail_first(derived_cfg, parent_client=None):
        if "9B" in derived_cfg.model:
            return NativeToolsDouble(check_rep={"status": "inaccessible", "ok": False, "evidence": "down"})
        return NativeToolsDouble(steps=[[("finish", {"summary": "should not run"})]])

    monkeypatch.setattr(exec_tools, "_create_profile_client", _fail_first)
    ran_ver: list[str] = []
    real_parallel = subagent.run_parallel_subagents

    def _track_parallel(parent_ctx, specs, **kw):
        for s in specs:
            if s.role == "verifier":
                ran_ver.append(s.brief)
        return real_parallel(parent_ctx, specs, **kw)

    monkeypatch.setattr(subagent, "run_parallel_subagents", _track_parallel)

    # Set up a runner where wave 1 fails at runtime (not preflight) so wave 2 is skipped
    class RuntimeFailClient:
        def chat_json(self, *a, **k):
            raise RuntimeError("boom in wave 1")

        def chat(self, *a, **k):
            raise RuntimeError("boom in wave 1")

    monkeypatch.setattr(exec_tools, "_create_profile_client", lambda c, parent_client=None: RuntimeFailClient())
    spec_dep = workflow_dag.WorkflowSpec(
        name="wf-dep",
        description="",
        nodes=(
            workflow_dag.WorkflowNode(
                id="p",
                kind="subagent_parallel",
                max_retries=0,
                subagents=(
                    {"id": "s1", "role": "explore", "profile": "qwen9_local", "brief": "step 1"},
                    {"id": "s2", "role": "verifier", "profile": "deepseek_local", "brief": "step 2", "depends_on": ("s1",)},
                ),
            ),
        ),
    )
    run_dep = workflow_dag.run_workflow(spec_dep, root, cfg)
    assert run_dep.status == "failed"
    assert ran_ver == []  # dependent verifier never ran!

    # 4. Cancellation mid-wave stops before launching dependent wave
    cancel = threading.Event()
    monkeypatch.setattr(
        exec_tools,
        "_create_profile_client",
        lambda c, parent_client=None: NativeToolsDouble(
            steps=[lambda m, cl: cancel.set() or [("finish", {"summary": "wave 1 done"})]],
        ),
    )
    run_cancel = workflow_dag.run_workflow(spec_dep, root, cfg, cancel_event=cancel)
    assert run_cancel.status == "cancelled"
    assert ran_ver == []


# --------------------------------------------------------------------------- #
# 10. Gate G (9E) Regressions: Rank 1->4 probe deferral & scheduler routing
# --------------------------------------------------------------------------- #


def test_gate_g_9e_defers_child_probe_until_after_parent_unload(tmp_path, monkeypatch):
    """_prepare_child_plan_item must NEVER probe/warmup child models before
    run_parallel_subagents suspends and unloads the parent (Rank 1->4)."""
    from pedacito import leases

    root, idx, cfg = _make_proj(
        tmp_path,
        allow_subagents=True,
        allow_write=True,
        permission_mode="workspace-write",
    )
    _init_git(root)

    events_order: list[tuple[str, str]] = []

    class _TrackingParentClient:
        def __init__(self, c):
            self.cfg = c
            self.site = ""

        def warmup(self):
            events_order.append(("parent_reload", self.cfg.model))

        def unload(self):
            events_order.append(("parent_unload", self.cfg.model))
            return True

        def chat_json(self, *a, **k):
            return {"action": "done"}

        def chat(self, *a, **k):
            return "parent"

    class _TrackingChildClient:
        def __init__(self, c):
            self.cfg = c
            self.site = ""
            self.usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, cost_usd=0.0)

        def check_readiness(self, *, probe_generation=True, force=False):
            events_order.append(("child_probe", f"{self.cfg.model}:gen={probe_generation}"))
            return {"status": "generation_verified", "ok": True}

        def chat_tools(self, messages, tools_list, max_tokens, **kw):
            events_order.append(("child_chat_tools", self.cfg.model))
            return {
                "content": "",
                "usage": {"completion_tokens": 5},
                "tool_calls": [{
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "finish", "arguments": json.dumps({"summary": "child ok"})},
                }],
            }

    parent_client = _TrackingParentClient(cfg)

    def _fake_create_child(derived_cfg, parent_client=None):
        events_order.append(("child_create", derived_cfg.model))
        return _TrackingChildClient(derived_cfg)

    monkeypatch.setattr(exec_tools, "_create_profile_client", _fake_create_child)

    def _fake_unload(self, client):
        model = getattr(getattr(client, "cfg", None), "model", "")
        if client is parent_client:
            events_order.append(("parent_unload", model))
        else:
            events_order.append(("child_unload", model))
        return {"ok": True, "model": model}

    monkeypatch.setattr(subagent.SubagentScheduler, "_unload_model", _fake_unload)

    mgr = leases.ModelLeaseManager(cross_process=False)
    monkeypatch.setattr(leases, "default_lease_manager", lambda: mgr)
    parent_lease = mgr.acquire("ses_rank14", cfg.base_url, cfg.model, cfg=cfg)
    parent_ctx = session_ctx.SessionContext(
        session_id="ses_rank14", root=root, cfg=cfg, idx=idx,
        client=parent_client, model_lease=parent_lease, mode="interactive",
    )

    # 1. _prepare_child_plan_item alone must emit ZERO child creations or probes
    prep, err = exec_tools._prepare_child_plan_item(
        idx, cfg, parent_client,
        {"role": "general", "profile": "qwen9_local", "content": "inspect src/a.py"},
        parent_policy=None, root=root,
    )
    assert err == "" and prep is not None
    assert events_order == []

    # 2. Full tool_task_dispatch must unload parent BEFORE child_create / child_probe
    try:
        with session_ctx.use_session(parent_ctx):
            obs = exec_tools.tool_task_dispatch(
                idx, cfg, parent_client,
                {"role": "general", "profile": "qwen9_local", "content": "inspect src/a.py"},
            )
    finally:
        if getattr(parent_ctx, "model_lease", None) is not None:
            parent_ctx.model_lease.release()

    assert "SUBAGENT RESULT" in obs
    assert events_order[0] == ("parent_unload", "Qwen3-27B")
    assert events_order.index(("parent_unload", "Qwen3-27B")) < events_order.index(("child_create", "Qwen3-9B"))
    assert events_order.index(("child_create", "Qwen3-9B")) < events_order.index(("child_probe", "Qwen3-9B:gen=True"))
    assert events_order.index(("child_probe", "Qwen3-9B:gen=True")) < events_order.index(("child_chat_tools", "Qwen3-9B"))
    assert events_order[-1] == ("parent_reload", "Qwen3-27B")
    # Child probe ran exactly once (not duplicated inside runner)
    assert events_order.count(("child_probe", "Qwen3-9B:gen=True")) == 1


def test_gate_g_9e_routes_implicit_role_verifier_and_non_git_general_through_scheduler(
    tmp_path, monkeypatch,
):
    """Implicit cfg.roles['verifier'] (profile_ref=='') and non-git general
    must route through run_parallel_subagents() instead of bypassing the scheduler."""
    from pedacito import leases

    # Non-git directory!
    root, idx, cfg = _make_proj(
        tmp_path,
        allow_subagents=True,
        allow_write=True,
        permission_mode="workspace-write",
        roles={"verifier": "deepseek_local"},
    )
    assert not (root / ".git").exists()

    spy_specs: list[list[subagent.SubagentSpec]] = []
    real_parallel = subagent.run_parallel_subagents

    def _spy_parallel(parent_ctx, specs, **kw):
        spy_specs.append(list(specs))
        return real_parallel(parent_ctx, specs, **kw)

    monkeypatch.setattr(subagent, "run_parallel_subagents", _spy_parallel)

    events_order: list[tuple[str, str]] = []

    class _ParentCli:
        def __init__(self, c):
            self.cfg = c
            self.site = ""

        def warmup(self):
            events_order.append(("parent_reload", self.cfg.model))

        def chat_json(self, *a, **k):
            return {"action": "done"}

        def chat(self, *a, **k):
            return "parent"

    class _ChildVerifierCli:
        def __init__(self, c):
            self.cfg = c
            self.site = ""
            self.usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, cost_usd=0.0)

        def check_readiness(self, *, probe_generation=True, force=False):
            events_order.append(("child_probe", f"{self.cfg.model}:gen={probe_generation}"))
            return {"status": "generation_verified", "ok": True}

        def chat_tools(self, messages, tools_list, max_tokens, **kw):
            events_order.append(("child_chat_tools", self.cfg.model))
            return {
                "content": "",
                "usage": {"completion_tokens": 5},
                "tool_calls": [{
                    "id": "v1",
                    "type": "function",
                    "function": {"name": "finish", "arguments": json.dumps({"summary": "verified ok"})},
                }],
            }

    parent_client = _ParentCli(cfg)
    monkeypatch.setattr(
        exec_tools, "_create_profile_client",
        lambda c, parent_client=None: _ChildVerifierCli(c),
    )
    monkeypatch.setattr(
        subagent.SubagentScheduler, "_unload_model",
        lambda self, cli: (events_order.append(("unload", getattr(getattr(cli, "cfg", None), "model", ""))), {"ok": True})[1],
    )

    mgr = leases.ModelLeaseManager(cross_process=False)
    monkeypatch.setattr(leases, "default_lease_manager", lambda: mgr)
    parent_lease = mgr.acquire("ses_implicit_ver", cfg.base_url, cfg.model, cfg=cfg)
    parent_ctx = session_ctx.SessionContext(
        session_id="ses_implicit_ver", root=root, cfg=cfg, idx=idx,
        client=parent_client, model_lease=parent_lease, mode="interactive",
    )

    try:
        with session_ctx.use_session(parent_ctx):
            # 1. Implicit cfg.roles["verifier"] with NO explicit profile
            obs_ver = exec_tools.tool_task_dispatch(
                idx, cfg, parent_client,
                {"role": "verifier", "content": "verify src/a.py"},
            )
            assert "VERIFIER RESULT" in obs_ver
            assert "independent_verification=True" in obs_ver
            assert len(spy_specs) == 1
            assert spy_specs[0][0].role == "verifier"
            assert spy_specs[0][0].profile == "deepseek_local"
            assert events_order.index(("unload", "Qwen3-27B")) < events_order.index(("child_probe", "DeepSeek-Flash:gen=True"))

            # 2. Non-git `general` must ALSO enter run_parallel_subagents()
            spy_specs.clear()
            obs_gen = exec_tools.tool_task_dispatch(
                idx, cfg, parent_client,
                {"role": "general", "profile": "qwen9_local", "content": "inspect src/a.py"},
            )
            assert "SUBAGENT RESULT" in obs_gen
            assert len(spy_specs) == 1
            assert spy_specs[0][0].role == "general"
            assert spy_specs[0][0].profile == "qwen9_local"
    finally:
        if getattr(parent_ctx, "model_lease", None) is not None:
            parent_ctx.model_lease.release()
