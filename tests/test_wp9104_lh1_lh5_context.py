"""WP-9104 Task 4C wire-capture tests for LH1, LH5, and P2.

Proves at the actual transport payload boundary:
1. LH1 (Conversation continuity):
   - Scratchpad Ask: zero duplicate current prompt (both `_echoed=True` and
     direct calls), intentional identical second user message works,
     multimodal images attached once, no cancelled/private-reasoning bleed.
   - Project Ask (`explain.py`), `two_phase` (`loop/gather.py`), and
     `interleaved` (`interleaved.py`): unique constraint from Turn 1 survives
     Ask -> compaction -> fork/reopen -> Task in BOTH loops, zero sibling
     branch bleed, zero private reasoning bleed, token-budgeted for 4B-14B
     small models, subordinate-to-policy framing.
2. LH5 (Unambiguous `@` pins & explicit unpin):
   - `@"src/mi módulo.py"`, `@docs/設計.md`, `@.editorconfig`, duplicate
     basenames resolved by exact relative path without fuzzy substitution,
     ambiguous/unresolved/sensitive reporting, explicit unpin removing forced
     inclusion in both loops with retrieval disclosure, and typed vs
     UI-inserted token distinction.
3. P2 (Attachment size honesty):
   - 150 KB CSV refuses silent 60k clipping by default with exact retained
     range disclosure; explicit `allow_truncate=True` discloses retained
     range inside the model-bound prompt.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import (
    conversation_ctx,
    explain as explain_mod,
    interleaved as interleaved_mod,
    select as select_mod,
    session_store,
)
from pedacito.agent import Agent
from pedacito.chunker import chunk_source
from pedacito.config import Config, ConfigError
from pedacito.gui import core as gui_core, jobs as gui_jobs
from pedacito.index import Index


# ---------------------------------------------------------------------------
# Helpers: wire-capturing fake LLM clients & tiny indexed project
# ---------------------------------------------------------------------------

class WireCaptureClient:
    """Captures every transport payload sent via `chat()` and `chat_tools()`."""

    def __init__(self, cfg: Config, *, scripted_chat: list[str] | None = None,
                 scripted_tools: list[dict] | None = None):
        self.cfg = cfg
        self.chat_payloads: list[list[dict]] = []
        self.tool_payloads: list[list[dict]] = []
        self._chat_replies = list(scripted_chat or [])
        self._tool_replies = list(scripted_tools or [])
        self.stats = {
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost": 0.0,
            "seconds": 0.0,
        }
        self.stream_callback = None
        self.echo_stream = False
        self.cancel_event = None
        self.site = "answer"
        self.chars_per_token = 3.6
        self.fewshot = []

    def warmup(self) -> None:
        return None

    def close(self) -> None:
        return None

    def estimate_tokens(self, text: str) -> int:
        return max(1, int(len(str(text or "")) / 3.6)) if text else 0

    def chat(self, messages, max_tokens: int = 512, **kwargs) -> str:
        # Deep-copy the wire payload so later mutations cannot hide bugs.
        self.chat_payloads.append([dict(m) for m in messages])
        self.stats["calls"] += 1
        if self._chat_replies:
            return self._chat_replies.pop(0)
        return "Acknowledged."

    def chat_json(self, messages, schema, max_tokens: int = 512, **kwargs) -> dict:
        self.chat_payloads.append([dict(m) for m in messages])
        self.stats["calls"] += 1
        if self._chat_replies and self._chat_replies[0].lstrip().startswith("{"):
            return json.loads(self._chat_replies.pop(0))
        return {"action": "done", "reasoning": "enough"}

    def chat_tools(self, messages, tools, max_tokens: int = 512, **kwargs) -> dict:
        self.tool_payloads.append([dict(m) for m in messages])
        self.stats["calls"] += 1
        if self._tool_replies:
            return self._tool_replies.pop(0)
        return {
            "content": "Completed with constraints.",
            "tool_calls": [],
            "finish_reason": "stop",
            "usage": {"completion_tokens": 12},
        }


def _make_project(tmp_path: Path) -> tuple[Path, Index]:
    (tmp_path / "src").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "pkg_a").mkdir()
    (tmp_path / "pkg_b").mkdir()

    files = {
        "src/app.py": "def run():\n    return 'ok'\n",
        "src/mi módulo.py": "def saludo():\n    return 'hola módulo'\n",
        "docs/設計.md": "# 設計\nUnicode architecture notes.\n",
        ".editorconfig": "root = true\nindent_style = space\n",
        ".env": "API_KEY=super-secret-value\n",
        "pkg_a/util.py": "def helper_a():\n    return 'A'\n",
        "pkg_b/util.py": "def helper_b():\n    return 'B'\n",
    }
    for rel, body in files.items():
        (tmp_path / rel).write_text(body, encoding="utf-8")

    chunks = []
    for rel in ("src/app.py", "src/mi módulo.py", "pkg_a/util.py", "pkg_b/util.py"):
        chunks.extend(chunk_source(rel, files[rel]))
    return tmp_path, Index(tmp_path, chunks)


def _fresh_gui_state(tmp_path: Path, monkeypatch) -> gui_core.State:
    from pedacito import config as config_mod

    state_dir = tmp_path / "gui_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state_dir)
    state = gui_core.State()
    state.root = None
    state.cfg = Config()
    state.idx = None
    state.agent = None
    return state


# ---------------------------------------------------------------------------
# LH1: Scratchpad double-append fix & turn-ID deduplication
# ---------------------------------------------------------------------------

def test_lh1_scratchpad_no_duplicate_prompt_and_identical_second_message_works(
    tmp_path, monkeypatch
):
    state = _fresh_gui_state(tmp_path, monkeypatch)
    monkeypatch.setattr(gui_jobs, "STATE", state)

    cfg = Config()
    cfg.context_tokens = 8192
    cfg.reserve_tokens = 1024
    captured: list[WireCaptureClient] = []

    def _fake_global_project(profile: str = ""):
        client = WireCaptureClient(cfg, scripted_chat=["First reply", "Second reply"])
        captured.append(client)
        return SimpleNamespace(root=None, args=None, cfg=cfg, client=client,
                               idx=None, agent=None)

    monkeypatch.setattr(gui_jobs, "_global_project", _fake_global_project)
    monkeypatch.setattr(gui_jobs, "_evict_other_servers", lambda _c: None)
    monkeypatch.setattr(gui_jobs, "_isolated_client", lambda client, cfg=None: client)

    # Turn 1: simulate `/api/run` calling `echo_submission` synchronously BEFORE
    # the worker runs `run_explain` with `_echoed=True`.
    job1 = state.begin_job("explain", "Turn 1")
    gui_jobs.echo_submission("explain", {"text": "Continue"})
    gui_jobs.run_explain(job1, {"text": "Continue", "_echoed": True})
    state.end_job(job1)

    assert len(captured) == 1
    wire1 = captured[0].chat_payloads[0]
    user_msgs_1 = [m for m in wire1 if m["role"] == "user"]
    assert len(user_msgs_1) == 1, f"Duplicate current prompt on Turn 1: {wire1}"
    assert user_msgs_1[0]["content"] == "Continue"

    # Inject a cancelled partial turn and private reasoning metadata into UI
    # transcript; neither may bleed into Turn 2.
    state.add_message("assistant", "PARTIAL_ABORTED_TEXT", kind="cancelled",
                      cancelled=True)
    state.add_message("assistant", "<think>SECRET_CHAIN_OF_THOUGHT</think>Clean note",
                      reasoning_text="HIDDEN_REASONING_META")

    # Turn 2: intentional IDENTICAL second user message ("Continue") with an
    # image attachment. Turn 1's "Continue" must stay in history, Turn 2's
    # "Continue" must appear ONCE at the tail with the image.
    img = {"name": "pic.png", "mime": "image/png", "data_b64": "AAAA"}
    job2 = state.begin_job("explain", "Turn 2")
    gui_jobs.echo_submission("explain", {"text": "Continue", "images": [img]})
    gui_jobs.run_explain(job2, {"text": "Continue", "images": [img], "_echoed": True})
    state.end_job(job2)

    wire2 = captured[1].chat_payloads[0]
    rendered = json.dumps(wire2, ensure_ascii=False)
    assert "PARTIAL_ABORTED_TEXT" not in rendered
    assert "SECRET_CHAIN_OF_THOUGHT" not in rendered
    assert "HIDDEN_REASONING_META" not in rendered
    assert "Clean note" in rendered

    user_msgs_2 = [m for m in wire2 if m["role"] == "user"]
    # Exactly 2 user messages: Turn 1 ("Continue") and Turn 2 ("Continue" + img)
    assert len(user_msgs_2) == 2, f"Expected 2 distinct user turns, got: {user_msgs_2}"
    assert user_msgs_2[0]["content"] == "Continue"
    # Current turn is multimodal and attached ONCE.
    assert isinstance(user_msgs_2[1]["content"], list)
    text_parts = [p["text"] for p in user_msgs_2[1]["content"] if p.get("type") == "text"]
    img_parts = [p for p in user_msgs_2[1]["content"] if p.get("type") == "image_url"]
    assert text_parts == ["Continue"]
    assert len(img_parts) == 1


# ---------------------------------------------------------------------------
# LH1: Ask -> compaction -> fork/reopen -> Task in BOTH two_phase & interleaved
# ---------------------------------------------------------------------------

def test_lh1_constraint_survives_compaction_fork_reopen_in_both_loops(tmp_path):
    root, idx = _make_project(tmp_path)

    # 1. Build a durable SessionStore conversation with:
    #    - Turn 1 (Ask): unique constraint absent from disk
    #    - Turn 2 (Assistant): two designs
    #    - Compaction archive on active branch
    #    - Sibling branch with poison text & private reasoning
    #    - Cancelled partial turn on active branch
    with session_store.SessionStore(root) as store:
        sess = store.create_session(title="Design continuity", mode="gui")
        sid = sess.session_id
        t1 = store.append_turn(
            sid, "user",
            "Propose two designs. CONSTRAINT_ZEBRA_42: never use global "
            "mutable caches and keep pure functions.",
            metadata={"mode": "ask"},
        )
        t2 = store.append_turn(
            sid, "assistant",
            "<think>PRIVATE_REASONING_777</think>"
            "Design 1 uses a class registry. Design 2 uses a pure functional "
            "pipeline satisfying CONSTRAINT_ZEBRA_42.",
            metadata={"mode": "ask", "reasoning_text": "HIDDEN_META_888"},
        )
        # Archive compaction segment on main branch (simulating forced compaction).
        store.archive_compaction_segment(
            sid, branch_name="main", regime="eocc", pre_turn_id=t2.turn_id,
            tokens_before=3800, tokens_after=900,
            handoff_brief=(
                "User requires CONSTRAINT_ZEBRA_42 (pure functions, no global "
                "mutable caches). User chose Design 2 and wants tests."
            ),
        )
        # Fork a sibling branch off t1 and add sibling-only content that MUST
        # NOT bleed into main.
        store.fork_branch(sid, "sibling-exp", from_turn_id=t1.turn_id)
        store.append_turn(
            sid, "user",
            "SIBLING_BLEED_MARKER_999: switch to Redis global cache.",
            branch_name="sibling-exp",
        )
        # Switch back to main and add a cancelled partial turn + follow-up.
        store.switch_branch(sid, "main")
        store.append_turn(
            sid, "assistant", "CANCELLED_PARTIAL_666",
            metadata={"cancelled": True},
        )
        t3 = store.append_turn(
            sid, "user",
            "Use the second one, keep CONSTRAINT_ZEBRA_42, and add tests.",
            metadata={"mode": "task"},
        )
        t4 = store.append_turn(
            sid, "assistant",
            "Approved plan: implement Design 2 with unit tests.",
            metadata={"mode": "task"},
        )

    # 2. Reopen SessionStore from disk (simulating thread reopen / restart)
    #    with a tight 4B-class 4096-token window.
    cfg = Config()
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 1024
    cfg.max_steps = 2

    with session_store.SessionStore(root, read_only=True) as reopened:
        ctx = conversation_ctx.build_context(
            store=reopened,
            session_id=sid,
            branch_name="main",
            cfg=cfg,
            purpose="prompt",
        )

    assert ctx.branch_name == "main"
    assert ctx.token_estimate <= ctx.token_budget
    assert ctx.token_budget <= 1200  # 4B-14B small-model Gate 4 cap
    assert "CONSTRAINT_ZEBRA_42" in ctx.prompt_block
    assert "subordinate to current policy" in ctx.prompt_block.lower()
    assert "SIBLING_BLEED_MARKER_999" not in ctx.prompt_block
    assert "PRIVATE_REASONING_777" not in ctx.prompt_block
    assert "HIDDEN_META_888" not in ctx.prompt_block
    assert "CANCELLED_PARTIAL_666" not in ctx.prompt_block

    # 3. Wire-capture Project Ask (`explain.py`)
    cfg._conversation_context = ctx.prompt_block
    ask_client = WireCaptureClient(
        cfg,
        scripted_chat=[
            json.dumps({"action": "done", "reasoning": "enough"}),
            "Design 2 preserves CONSTRAINT_ZEBRA_42.",
        ],
    )
    ask_agent = Agent(idx, ask_client, cfg)
    reply_ask = explain_mod.answer(
        ask_agent, "Explain how our chosen design satisfies the constraint.",
        verbose=False, conversation_context=ctx.prompt_block,
    )
    assert "CONSTRAINT_ZEBRA_42" in reply_ask
    assert len(ask_client.chat_payloads) >= 2
    gather_wire = json.dumps(ask_client.chat_payloads[0], ensure_ascii=False)
    answer_wire = json.dumps(ask_client.chat_payloads[-1], ensure_ascii=False)
    for payload in (gather_wire, answer_wire):
        assert "CONSTRAINT_ZEBRA_42" in payload
        assert "SIBLING_BLEED_MARKER_999" not in payload
        assert "PRIVATE_REASONING_777" not in payload
        assert "CANCELLED_PARTIAL_666" not in payload

    # 4. Wire-capture `two_phase` Task loop (`Agent.gather` + `Agent.answer`)
    tp_client = WireCaptureClient(
        cfg,
        scripted_chat=[
            json.dumps({"action": "done", "reasoning": "ready"}),
            "Implemented Design 2 respecting CONSTRAINT_ZEBRA_42.",
        ],
    )
    tp_agent = Agent(idx, tp_client, cfg)
    gathered = tp_agent.gather("Implement the chosen design and add tests.", verbose=False)
    tp_agent.answer("Implement the chosen design and add tests.", gathered, stream=False)
    assert len(tp_client.chat_payloads) >= 2
    tp_wire = json.dumps(tp_client.chat_payloads[0], ensure_ascii=False)
    assert "CONSTRAINT_ZEBRA_42" in tp_wire
    assert "SIBLING_BLEED_MARKER_999" not in tp_wire
    assert "PRIVATE_REASONING_777" not in tp_wire

    # 5. Wire-capture `interleaved` loop (`run_interleaved`)
    il_client = WireCaptureClient(
        cfg,
        scripted_tools=[
            {
                "content": "Implemented Design 2 with CONSTRAINT_ZEBRA_42.",
                "tool_calls": [],
                "finish_reason": "stop",
                "usage": {"completion_tokens": 15},
            },
            {
                "content": "Final: implemented Design 2 with CONSTRAINT_ZEBRA_42.",
                "tool_calls": [],
                "finish_reason": "stop",
                "usage": {"completion_tokens": 15},
            },
        ],
    )
    il_agent = Agent(idx, il_client, cfg)
    il_res = interleaved_mod.run_interleaved(
        il_agent, "Implement the chosen design and add tests.", apply=False
    )
    assert il_client.tool_payloads, f"No interleaved wire payloads: {il_res.error}"
    il_wire = json.dumps(il_client.tool_payloads[0], ensure_ascii=False)
    assert "CONSTRAINT_ZEBRA_42" in il_wire
    assert "SIBLING_BLEED_MARKER_999" not in il_wire
    assert "PRIVATE_REASONING_777" not in il_wire
    assert "CANCELLED_PARTIAL_666" not in il_wire


def test_lh1_token_budget_compacts_older_turns_without_fixed_count(tmp_path):
    cfg = Config()
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 1024

    # 20 verbose turns; must budget by tokens (not a fixed 12-message count)
    # and still retain Turn 1's unique constraint in the continuity digest.
    msgs = [
        {"id": 1, "role": "user",
         "text": "Always keep UNIQUE_CONSTRAINT_ALPHA: no network calls."},
        {"id": 2, "role": "assistant", "text": "Understood, zero network calls."},
    ]
    for i in range(3, 25):
        role = "user" if i % 2 else "assistant"
        msgs.append({
            "id": i, "role": role,
            "text": f"Turn {i} filler details " + ("lorem ipsum dolor sit amet " * 25),
        })

    ctx = conversation_ctx.build_context(
        prior_messages=msgs, cfg=cfg, purpose="prompt", token_budget=350
    )
    assert ctx.compacted is True
    assert ctx.token_estimate <= 350
    assert "UNIQUE_CONSTRAINT_ALPHA" in ctx.prompt_block


# ---------------------------------------------------------------------------
# LH5: Unambiguous `@` pin syntax, duplicate basenames, explicit unpin
# ---------------------------------------------------------------------------

def test_lh5_unambiguous_mentions_spaces_unicode_leading_dot_and_duplicates(tmp_path):
    root, idx = _make_project(tmp_path)

    prompt = (
        'Review @"src/mi módulo.py", @docs/設計.md, @.editorconfig, '
        'and @pkg_a/util.py (not @util.py, not @missing_file.py, not @.env).'
    )
    res = select_mod.resolve_prompt_pins(prompt, idx)
    resolved_paths = [p.path for p in res.pins]

    assert "src/mi módulo.py" in resolved_paths
    assert "docs/設計.md" in resolved_paths
    assert ".editorconfig" in resolved_paths
    assert "pkg_a/util.py" in resolved_paths
    assert "pkg_b/util.py" not in resolved_paths
    assert ".env" not in resolved_paths

    # Verify exact content was loaded for spaces, Unicode, and leading dot.
    by_path = {p.path: p for p in res.pins}
    assert "hola módulo" in by_path["src/mi módulo.py"].content
    assert "Unicode architecture notes" in by_path["docs/設計.md"].content
    assert "indent_style = space" in by_path[".editorconfig"].content

    # Ambiguous duplicate basename, unresolved ref, and sensitive file reported cleanly.
    issues_by_reason = {i.reason: i for i in res.issues}
    assert "ambiguous" in issues_by_reason
    assert set(issues_by_reason["ambiguous"].candidates) == {
        "pkg_a/util.py", "pkg_b/util.py"
    }
    assert "unresolved" in issues_by_reason
    assert "missing_file.py" in issues_by_reason["unresolved"].token
    assert "sensitive" in issues_by_reason
    assert ".env" in issues_by_reason["sensitive"].token

    # No accidental fuzzy substitution for near-miss filenames.
    fuzzy_res = select_mod.resolve_prompt_pins("Check @ap.py and @utilx.py", idx)
    assert fuzzy_res.pins == []
    assert len(fuzzy_res.issues) == 2
    assert all(i.reason == "unresolved" for i in fuzzy_res.issues)

    # Canonical formatting helper wraps spaces in quotes and keeps clean paths unquoted.
    assert select_mod.format_pin_token("src/mi módulo.py") == '@"src/mi módulo.py"'
    assert select_mod.format_pin_token("docs/設計.md") == "@docs/設計.md"
    assert select_mod.format_pin_token(".editorconfig") == "@.editorconfig"


def test_lh5_explicit_unpin_removes_forced_inclusion_in_both_loops(tmp_path):
    root, idx = _make_project(tmp_path)
    cfg = Config()
    cfg.max_steps = 1

    # Prompt contains both a UI-inserted pin token for `src/mi módulo.py` and
    # an intentionally typed reference `@docs/設計.md`. The user removes the
    # pill for `src/mi módulo.py` (unpinned).
    task = 'Compare @"src/mi módulo.py" with @docs/設計.md'
    cfg._pinned_refs = ["docs/設計.md"]
    cfg._inserted_pin_refs = ["src/mi módulo.py"]
    cfg._unpinned_refs = ["src/mi módulo.py"]

    res = select_mod.resolve_prompt_pins(
        task, idx,
        explicit_refs=cfg._pinned_refs,
        unpinned_refs=cfg._unpinned_refs,
        inserted_refs=cfg._inserted_pin_refs,
    )
    assert [p.path for p in res.pins] == ["docs/設計.md"]
    assert res.pins[0].source == "typed"
    assert "src/mi módulo.py" in res.unpinned
    assert "ordinary authorized retrieval" in res.disclosure.lower()

    # 1. Verify two_phase gather wire payload excludes unpinned file's forced content.
    tp_client = WireCaptureClient(
        cfg, scripted_chat=[json.dumps({"action": "done", "reasoning": "ok"})]
    )
    tp_agent = Agent(idx, tp_client, cfg)
    tp_agent.gather(task, verbose=False)
    tp_wire = json.dumps(tp_client.chat_payloads[0], ensure_ascii=False)
    assert "Unicode architecture notes" in tp_wire
    assert "hola módulo" not in tp_wire
    assert "src/mi módulo.py" in tp_agent.pin_unpinned

    # 2. Verify interleaved wire payload also excludes unpinned file's forced content.
    il_client = WireCaptureClient(
        cfg,
        scripted_tools=[
            {"content": "Done.", "tool_calls": [], "finish_reason": "stop"},
            {"content": "Done.", "tool_calls": [], "finish_reason": "stop"},
        ],
    )
    il_agent = Agent(idx, il_client, cfg)
    interleaved_mod.run_interleaved(il_agent, task, apply=False)
    il_wire = json.dumps(il_client.tool_payloads[0], ensure_ascii=False)
    assert "Unicode architecture notes" in il_wire
    assert "hola módulo" not in il_wire
    assert "src/mi módulo.py" in il_agent.pin_unpinned


# ---------------------------------------------------------------------------
# P2: Attachment size honesty (no silent 60k clipping)
# ---------------------------------------------------------------------------

def test_p2_large_csv_refuses_silent_clipping_and_discloses_retained_range(
    tmp_path, monkeypatch
):
    state = _fresh_gui_state(tmp_path, monkeypatch)
    monkeypatch.setattr(gui_jobs, "STATE", state)

    # Build a ~155 KB ASCII CSV whose final row changes the conclusion.
    rows = ["id,category,amount"] + [
        f"{i},normal,10" for i in range(1, 10500)
    ] + ["10500,FINAL_ROW_SENTINEL,999999999"]
    csv_body = "\n".join(rows)
    assert len(csv_body) > 150_000

    attachments = [{"name": "ledger.csv", "text": csv_body}]

    # Default compose MUST refuse silent truncation rather than clipping to 60k.
    with pytest.raises(ConfigError) as exc_info:
        gui_jobs.compose("Compute the total amount across all rows.", attachments)
    msg = str(exc_info.value)
    assert "60,000" in msg
    assert "ledger.csv" in msg
    assert "1-" in msg  # retained range disclosed
    assert "allow_truncate=True" in msg

    # Explicitly confirmed lossy send clips cleanly AND discloses the retained
    # range directly inside the prompt so the model never treats it as whole.
    composed = gui_jobs.compose(
        "Preview the schema.", attachments, allow_truncate=True
    )
    assert len(composed) <= gui_jobs.MAX_TEXT_CHARS + 400
    assert "[ATTACHMENT TRUNCATED:" in composed
    assert "ledger.csv" in composed
    assert "Do NOT treat this prefix as the complete file" in composed
    assert "FINAL_ROW_SENTINEL" not in composed
    sys_msgs = [m["text"] for m in state.messages_snapshot() if m["role"] == "system"]
    assert any("[ATTACHMENT TRUNCATED:" in t for t in sys_msgs)


# ---------------------------------------------------------------------------
# P0 / 4C LH1: Project mirror returns the durable `trn_...` turn_id so the
# current submission is excluded by its real id (zero duplicate on the wire).
# ---------------------------------------------------------------------------

def test_project_mirror_assigns_durable_turn_id_and_context_excludes_current(
    tmp_path, monkeypatch
):
    root, idx = _make_project(tmp_path)
    state = _fresh_gui_state(tmp_path, monkeypatch)
    state.root = root
    cfg = Config()
    cfg.context_tokens = 8192
    cfg.reserve_tokens = 1024
    state.cfg = cfg
    state.idx = idx
    monkeypatch.setattr(gui_jobs, "STATE", state)

    # `add_message` mirrors a project thread's turn into SessionStore and must
    # return the post-mirror snapshot carrying the durable `trn_...` turn_id.
    msg = state.add_message("user", "PROJECT_MIRROR_MARKER_123")
    tid = str(msg.get("turn_id") or "")
    assert tid.startswith("trn_"), f"expected mirrored trn_ turn_id: {msg!r}"

    # A submission echo surfaces that same trn_... id (never the stale msg:<id>).
    echo_tid = gui_jobs.echo_submission(
        "explain", {"text": "PROJECT_ECHO_MARKER_456"})
    assert echo_tid.startswith("trn_"), echo_tid
    assert echo_tid != tid  # a distinct turn gets a distinct id

    sid, branch = gui_jobs._active_session_store_ref()
    assert sid, "no session store id after mirroring"
    assert branch == "main", branch

    # The bounded context must exclude the just-submitted turn by its trn_ id.
    with session_store.SessionStore(root, read_only=True) as store:
        ctx = conversation_ctx.build_context(
            store=store, session_id=sid, branch_name=branch,
            current_turn_id=echo_tid, cfg=cfg)
    assert "PROJECT_ECHO_MARKER_456" not in ctx.prompt_block
    assert "PROJECT_MIRROR_MARKER_123" in ctx.prompt_block


def test_project_ask_wire_has_current_prompt_exactly_once(tmp_path, monkeypatch):
    """Real Project Ask: the mirrored trn_ id keeps the current prompt out of
    the conversation context, so the transport wire carries it exactly once."""
    root, idx = _make_project(tmp_path)
    state = _fresh_gui_state(tmp_path, monkeypatch)
    state.root = root
    cfg = Config()
    cfg.context_tokens = 8192
    cfg.reserve_tokens = 1024
    state.cfg = cfg
    state.idx = idx
    client = WireCaptureClient(cfg, scripted_chat=[
        json.dumps({"action": "done", "reasoning": "enough"}),
        "Project reply.",
    ])
    state.client = client
    state.agent = Agent(idx, client, cfg)
    monkeypatch.setattr(gui_jobs, "STATE", state)
    monkeypatch.setattr(gui_jobs, "_evict_other_servers", lambda _c: None)
    monkeypatch.setattr(gui_jobs, "_isolated_client",
                        lambda client, cfg=None: client)

    marker = "UNIQUE_PROJECT_Q_777"
    job = state.begin_job("explain", "Project Ask")
    turn_id = gui_jobs.echo_submission("explain", {"text": marker})
    assert turn_id.startswith("trn_"), turn_id
    gui_jobs.run_explain(job, {"text": marker, "_echoed": True})
    state.end_job(job)

    assert client.chat_payloads, "no wire payloads captured"
    for payload in client.chat_payloads:
        rendered = json.dumps(payload, ensure_ascii=False)
        assert rendered.count(marker) == 1, (
            f"current prompt duplicated on wire: {rendered}")


# ---------------------------------------------------------------------------
# P0 / 4D LH1: `_active_session_store_ref` reads `session_store_branch`, so a
# fork never bleeds sibling-branch turns into the original "main" thread.
# ---------------------------------------------------------------------------

def test_active_session_store_ref_uses_session_store_branch_after_fork(
    tmp_path, monkeypatch
):
    root, idx = _make_project(tmp_path)
    state = _fresh_gui_state(tmp_path, monkeypatch)
    state.root = root
    state.cfg = Config()
    state.idx = idx
    monkeypatch.setattr(gui_jobs, "STATE", state)

    state.add_message("user", "hello main")
    state.add_message("assistant", "got it")
    sid, branch = gui_jobs._active_session_store_ref()
    assert sid and branch == "main"

    # Fork the store to a sibling and flip the *store session's* active branch,
    # exactly as a fork leaves it; the GUI thread stays bound to "main".
    with session_store.SessionStore(root) as store:
        store.fork_branch(sid, "fork-alt")
        store.switch_branch(sid, "fork-alt")
        sess = store.get_session(sid)
        assert sess.active_branch == "fork-alt"

    sid2, branch2 = gui_jobs._active_session_store_ref()
    assert branch2 == "main", f"bled sibling branch: {branch2!r}"


# ---------------------------------------------------------------------------
# P0 / 4B: `acknowledge_truncation` (the real GUI's confirm field) is honoured
# by run_task / run_explain / run_auto alongside allow_truncate/confirm_truncate.
# ---------------------------------------------------------------------------

def test_acknowledge_truncation_honored_by_run_task_explain_auto(
    tmp_path, monkeypatch
):
    state = _fresh_gui_state(tmp_path, monkeypatch)
    monkeypatch.setattr(gui_jobs, "STATE", state)

    class _Stop(Exception):
        pass

    captured = {"allow_truncate": None}

    def _compose(text, attachments, *, allow_truncate=False, max_chars=None):
        captured["allow_truncate"] = allow_truncate
        raise _Stop()

    monkeypatch.setattr(gui_jobs, "compose", _compose)
    monkeypatch.setattr(gui_jobs, "_ensure_index", lambda job: None)
    fake_project = SimpleNamespace(cfg=Config(), client=None, root=tmp_path,
                                   idx=None, agent=None)
    monkeypatch.setattr(gui_jobs, "_project", lambda need_index=True: fake_project)

    job = state.begin_job("task", "t")
    with pytest.raises(_Stop):
        gui_jobs.run_task(job, {"text": "x", "acknowledge_truncation": True})
    assert captured["allow_truncate"] is True
    state.end_job(job)

    captured["allow_truncate"] = None
    job = state.begin_job("explain", "e")
    with pytest.raises(_Stop):
        gui_jobs.run_explain(job, {"text": "x", "acknowledge_truncation": True})
    assert captured["allow_truncate"] is True
    state.end_job(job)

    captured["allow_truncate"] = None
    job = state.begin_job("auto", "a")
    with pytest.raises(_Stop):
        gui_jobs.run_auto(job, {"text": "x", "acknowledge_truncation": True})
    assert captured["allow_truncate"] is True
    state.end_job(job)


# ---------------------------------------------------------------------------
# P1 / 4B W100: server-side idempotency_key dedup on the run endpoint.
# ---------------------------------------------------------------------------

def test_run_endpoint_dedups_idempotency_key(tmp_path, monkeypatch):
    from pedacito.gui import jobs as gui_jobs
    from pedacito.gui.routes import jobs as routes_jobs

    with routes_jobs._IDEMPOTENCY_LOCK:
        routes_jobs._IDEMPOTENCY.clear()

    spawned = []

    class _FakeJob:
        id = "job-abc"
        active = True

    def fake_spawn(mode, title, fn, *, echo=None, _target_state=None):
        spawned.append(mode)
        return _FakeJob()

    monkeypatch.setattr(gui_jobs, "spawn", fake_spawn)
    monkeypatch.setattr(routes_jobs, "STATE",
                        SimpleNamespace(session_id="s-idem"))

    body = {"mode": "explain", "text": "hello", "idempotency_key": "gui-dup-1"}

    r1 = routes_jobs._run_impl({}, dict(body))
    r2 = routes_jobs._run_impl({}, dict(body))

    assert r1[0] == 202 and r1[1]["job"] == "job-abc"
    assert r2 == r1, "duplicate idempotency_key returned a different response"
    assert len(spawned) == 1, "duplicate idempotency_key spawned a second job"

    # A different key still spawns (no over-deduplication).
    routes_jobs._run_impl({}, {**body, "idempotency_key": "gui-dup-2"})
    assert len(spawned) == 2
