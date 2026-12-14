"""WP-9112: Clean session titles, compact subagent labels, readable markdown
session log filenames, parent linkage, and collapsible nested subagents.
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import config as config_mod  # noqa: E402
from pedacito import domcheck, session_store, sessions, workspace  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


# ------------------------------------------------ 1. session_store helpers ---

def test_clean_session_title_strips_boilerplate_and_wrappers():
    assert session_store.clean_session_title("   \n\t  ") == ""
    assert session_store.clean_session_title("  do   this\n   then that  ") == "do this then that"
    assert session_store.clean_session_title("You are auditing pedacito/diagnostics.py") == (
        "pedacito/diagnostics.py"
    )
    assert session_store.clean_session_title("Please fix the login redirect") == (
        "fix the login redirect"
    )
    assert session_store.clean_session_title("Can you help me debug the parser?") == (
        "debug the parser?"
    )
    assert session_store.clean_session_title("Could you check tests/test_foo.py") == (
        "check tests/test_foo.py"
    )
    assert session_store.clean_session_title("Please") == "Please"

    wrapped = (
        "ORIGINAL USER GOAL (background -- the CURRENT TASK below is the step to do now):\n"
        "# sensor_vault - 4-task specification\n\n"
        "CURRENT TASK:\n"
        "Please add timeout handling to client.py\n"
    )
    assert session_store.clean_session_title(wrapped) == "add timeout handling to client.py"

    wrapped_no_current = (
        "ORIGINAL USER GOAL (background):\n"
        "# sensor_vault - 4-task specification\n"
    )
    assert session_store.clean_session_title(wrapped_no_current) == (
        "sensor_vault - 4-task specification"
    )


def test_clean_session_title_truncates_at_word_boundary():
    long_text = "Investigate slow SQLite WAL checkpoint contention during parallel indexing runs"
    out = session_store.clean_session_title(long_text, max_len=48)
    assert len(out) <= 48
    assert out.endswith("…")
    # Must not chop mid-word ("indexing" / "during" etc.)
    prefix = out[:-1]
    assert long_text.startswith(prefix)
    assert long_text[len(prefix)] == " "

    single_word = "x" * 100
    out_single = session_store.clean_session_title(single_word, max_len=48)
    assert len(out_single) == 48
    assert out_single.endswith("…")


def test_short_model_tag_strips_gguf_quants_and_paths():
    assert session_store.short_model_tag("Qwopus3.5-9B-Coder-GGUF-Q6_K") == "Qwopus3.5-9B"
    assert session_store.short_model_tag("unsloth/Qwen3.5-27B-Instruct-UD-IQ4_XS.gguf") == (
        "Qwen3.5-27B"
    )
    assert session_store.short_model_tag("org/Inkling-2-Mini-Q4_K_M") == "Inkling-2-Mini"
    assert session_store.short_model_tag("models/Helper-7B-IQ3_S") == "Helper-7B"
    assert session_store.short_model_tag("", profile_name="fast-9b") == "fast-9b"
    assert session_store.short_model_tag("", "") == ""
    long_tag = session_store.short_model_tag("provider/very-long-model-name-super-ultra-v2-preview")
    assert 0 < len(long_tag) <= 16


def test_next_subagent_seq_and_format_subagent_title(tmp_path):
    with session_store.SessionStore(tmp_path) as store:
        parent = store.create_session(title="Diagnostics audit", mode="gui")
        other = store.create_session(title="Other session", mode="gui")
        assert session_store.next_subagent_seq(store, parent.session_id) == 1

        # Match via parent_store_id
        s1 = store.create_session(
            title="sub 1",
            mode="task",
            metadata={
                "subagent": True,
                "parent_store_id": parent.session_id,
                "role": "explore",
            },
        )
        assert session_store.next_subagent_seq(store, parent.session_id) == 2

        # Match via parent_session_id, including archived subagents
        s2 = store.create_session(
            title="sub 2",
            mode="task",
            metadata={
                "subagent": True,
                "parent_session_id": parent.session_id,
                "role": "verifier",
            },
        )
        store.set_archived(s2.session_id, True)
        # Unrelated subagent under `other` must not affect `parent`
        store.create_session(
            title="other sub",
            mode="task",
            metadata={
                "subagent": True,
                "parent_store_id": other.session_id,
                "role": "general",
            },
        )
        assert session_store.next_subagent_seq(store, parent.session_id) == 3
        assert session_store.next_subagent_seq(store, other.session_id) == 2
        assert s1.session_id != s2.session_id

    ts = datetime(2026, 12, 13, 13, 45).timestamp()
    t_scope = session_store.format_subagent_title(
        seq=1,
        role="explore",
        model_id="Qwopus3.5-9B-Coder-GGUF-Q6_K",
        brief="You are auditing pedacito/diagnostics.py",
        evidence_scope=("pedacito/diagnostics.py",),
        ts=ts,
    )
    assert t_scope == "[sub-01 · explore · Qwopus3.5-9B] pedacito/diagnostics.py · 1213-1345"

    t_brief = session_store.format_subagent_title(
        seq=2,
        role="general",
        profile_name="local-mini",
        brief="Please fix the failing parser test in tests/test_parser.py",
        ts=ts,
    )
    assert t_brief.startswith("[sub-02 · general · local-mini] ")
    assert t_brief.endswith(" · 1213-1345")
    assert "Please " not in t_brief

    t_nomodel = session_store.format_subagent_title(
        seq=3,
        role="verifier",
        brief="Check syntax",
        ts=ts,
    )
    assert t_nomodel == "[sub-03 · verifier] Check syntax · 1213-1345"


def test_create_session_preserves_custom_and_sanitizes_multiline(tmp_path):
    with session_store.SessionStore(tmp_path) as store:
        custom = store.create_session(title="Please keep my custom single-line title", mode="chat")
        assert custom.title == "Please keep my custom single-line title"
        multiline = store.create_session(title="Line one\n   line two\r\nline three", mode="chat")
        assert multiline.title == "Line one line two line three"


def test_session_slug_safe_ascii_and_empty_fallback():
    assert session_store.session_slug("Please audit diagnostics!") == "audit-diagnostics"
    assert session_store.session_slug("Café & résumé parser") == "cafe-resume-parser"
    assert session_store.session_slug("!!!   ???") == ""
    long_slug = session_store.session_slug("investigate-very-long-session-topic-name-for-files", max_len=24)
    assert re.fullmatch(r"[a-z0-9-]+", long_slug)
    assert len(long_slug) <= 24


# --------------------------------------- 2. workspace.py markdown filenames --

def test_workspace_write_session_slug_and_legacy_compat(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    # Live/auto stamp gets a readable slug suffix.
    live_when = workspace.stamp()
    p_live = workspace.write_session(
        tmp_path, "Please audit diagnostics", ["read diagnostics.py"], "ok", [], None, live_when,
    )
    assert p_live.name == f"{live_when}_audit-diagnostics.md"

    # Explicit slug=True with literal timestamp works too.
    p_slug = workspace.write_session(
        tmp_path, "Diagnostics audit", [], "ok", [], None, "20261213-135421", slug=True,
    )
    assert p_slug.name == "20261213-135421_diagnostics-audit.md"

    # Non-alnum task falls back to timestamp-only filename.
    p_fallback = workspace.write_session(
        tmp_path, "!!! ???", [], "ok", [], None, "20261213-135422", slug=True,
    )
    assert p_fallback.name == "20261213-135422.md"

    # Legacy literal timestamp without slug=True preserves exact YYYYMMDD-HHMMSS.md.
    p_legacy = workspace.write_session(
        tmp_path, "legacy task", [], "ok", [], None, "20261213-135420",
    )
    assert p_legacy.name == "20261213-135420.md"

    # Secrets in task text are scrubbed before generating filename slug.
    secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    p_sec = workspace.write_session(
        tmp_path, f"fix token {secret}", [], "ok", [], None, "20261213-135423", slug=True,
    )
    assert secret.lower() not in p_sec.name.lower()

    # Readers and pruner handle BOTH legacy and slugged filenames cleanly.
    found = [p.name for p in sessions.paths(tmp_path)]
    assert p_legacy.name in found
    assert p_slug.name in found
    assert p_fallback.name in found
    assert sessions._resolve(tmp_path, p_slug.name) == p_slug
    assert sessions._resolve(tmp_path, p_slug.stem) == p_slug
    assert sessions._resolve(tmp_path, p_legacy.name) == p_legacy
    recent_text = sessions.recent(tmp_path)
    assert p_slug.name in recent_text
    assert p_legacy.name in recent_text

    res = workspace.prune(tmp_path, keep_sessions=2)
    assert res["sessions"] == len(found) - 2
    assert len(list((tmp_path / ".pedacito" / "sessions").glob("*.md"))) == 2


# ------------------------------------ 3. GUI core + routes parent linkage ----

def test_gui_core_clean_title_and_cfg_parent_store_id(tmp_path):
    assert core.thread_title_from("You are auditing diagnostics.py") == "diagnostics.py"
    long_prompt = "Please investigate why the SQLite WAL file grows unbounded during parallel indexing"
    t_long = core.thread_title_from(long_prompt)
    assert not t_long.lower().startswith("please ")
    assert t_long.endswith("…") and len(t_long) <= core.THREAD_TITLE_CHARS + 1

    st = core.State(load_global_threads=False)
    st.cfg = config_mod.Config()
    st.set_root(tmp_path)
    assert st.active_thread_store_id == ""

    st.add_message("user", "Please audit pedacito/diagnostics.py")
    sid = st.active_thread_store_id
    assert sid.startswith("ses_")
    assert getattr(st.cfg, "_parent_store_id", "") == sid
    assert getattr(st.cfg, "_parent_tab_id", "") == st.session_id

    # Check stored GUI session gets clean title (boilerplate stripped) and gui_tab_id metadata.
    with session_store.SessionStore(tmp_path, read_only=True) as store:
        rec = store.get_session(sid)
        assert rec is not None
        assert rec.title == "audit pedacito/diagnostics.py"
        assert rec.metadata.get("gui_tab_id") == st.session_id

    # begin_job re-syncs cfg._parent_store_id even if cfg was replaced.
    st.cfg = config_mod.Config()
    job = st.begin_job("task", "Audit")
    assert job is not None
    try:
        assert getattr(st.cfg, "_parent_store_id", "") == sid
        assert getattr(st.cfg, "_parent_tab_id", "") == st.session_id
    finally:
        st.end_job(job)

    # Switching to a fresh thread clears _parent_store_id until mirrored.
    st.new_thread()
    assert st.active_thread_store_id == ""
    assert getattr(st.cfg, "_parent_store_id", "") == ""


def test_sessions_routes_expose_subagent_meta_and_resolve_legacy_parents(tmp_path, monkeypatch):
    with session_store.SessionStore(tmp_path) as store:
        parent = store.create_session(
            title="Diagnostics audit",
            mode="gui",
            metadata={"gui_tab_id": "gui-default"},
        )
        store.append_turn(parent.session_id, "user", "Audit diagnostics for leaks")

        # Modern subagent linked via parent_store_id
        sub1 = store.create_session(
            title="[sub-01 · explore · Qwopus3.5-9B] pedacito/diagnostics.py · 1213-1345",
            mode="task",
            metadata={
                "subagent": True,
                "parent_store_id": parent.session_id,
                "parent_tab_id": "gui-default",
                "role": "explore",
                "subagent_seq": 1,
                "model": "Qwopus3.5-9B-Coder-GGUF-Q6_K",
            },
        )
        store.append_turn(sub1.session_id, "user", "inspect diagnostics_needle_alpha")

        # Legacy subagent linked only via parent_session_id="gui-default"
        sub_legacy = store.create_session(
            title="Legacy subagent brief",
            mode="task",
            metadata={
                "subagent": True,
                "parent_session_id": "gui-default",
                "role": "verifier",
                "model": "Inkling-2-Mini-Q4_K_M",
            },
        )
        store.append_turn(sub_legacy.session_id, "user", "verify legacy_needle_beta")

    monkeypatch.setattr(gui_server, "_project_root", lambda: tmp_path)

    code, body = gui_server._sessions_route("GET", "/api/sessions", {}, None)
    assert code == 200 and body["ok"] is True
    by_id = {r["session_id"]: r for r in body["sessions"]}

    p_row = by_id[parent.session_id]
    assert p_row["is_subagent"] is False
    assert p_row["parent_session_id"] == ""
    assert p_row["subagent_role"] == ""
    assert p_row["subagent_seq"] == 0
    assert p_row["subagent_model"] == ""

    s1_row = by_id[sub1.session_id]
    assert s1_row["is_subagent"] is True
    assert s1_row["parent_session_id"] == parent.session_id
    assert s1_row["parent_tab_id"] == "gui-default"
    assert s1_row["subagent_role"] == "explore"
    assert s1_row["subagent_seq"] == 1
    assert s1_row["subagent_model"] == "Qwopus3.5-9B"

    leg_row = by_id[sub_legacy.session_id]
    assert leg_row["is_subagent"] is True
    # Legacy gui-default resolved to closest parent GUI session!
    assert leg_row["parent_session_id"] == parent.session_id
    assert leg_row["parent_tab_id"] == "gui-default"
    assert leg_row["subagent_role"] == "verifier"
    assert leg_row["subagent_model"] == "Inkling-2-Mini"

    # Search directly for a subagent hit -> orphan hit preserves subagent fields visibly!
    code_s, s_body = gui_server._sessions_route(
        "GET", "/api/sessions/search", {"q": ["diagnostics_needle_alpha"]}, None,
    )
    assert code_s == 200 and s_body["ok"] is True
    assert len(s_body["hits"]) == 1
    hit = s_body["hits"][0]
    assert hit["session_id"] == sub1.session_id
    assert hit["is_subagent"] is True
    assert hit["parent_session_id"] == parent.session_id
    assert hit["subagent_role"] == "explore"
    assert hit["subagent_seq"] == 1
    assert hit["subagent_model"] == "Qwopus3.5-9B"


def test_orphan_legacy_subagent_without_gui_parent_stays_visible(tmp_path, monkeypatch):
    with session_store.SessionStore(tmp_path) as store:
        orphan = store.create_session(
            title="Orphan subagent",
            mode="task",
            metadata={
                "subagent": True,
                "parent_session_id": "gui-default",
                "role": "explore",
                "model": "Qwen3.5-27B-Instruct-UD-IQ4_XS",
            },
        )
        store.append_turn(orphan.session_id, "user", "orphan work")

    monkeypatch.setattr(gui_server, "_project_root", lambda: tmp_path)
    code, body = gui_server._sessions_route("GET", "/api/sessions", {}, None)
    assert code == 200 and body["ok"] is True
    assert len(body["sessions"]) == 1
    row = body["sessions"][0]
    assert row["is_subagent"] is True
    assert row["parent_session_id"] == "gui-default"
    assert row["parent_tab_id"] == "gui-default"
    assert row["subagent_model"] == "Qwen3.5-27B"


# ---------------------------------- 4. Frontend assets & locale parity check -

def test_sessions_ui_assets_and_locales_carry_nested_subagent_support():
    js = (STATIC / "views" / "sessions.js").read_text(encoding="utf-8")
    for token in (
        "expandedSubagents",
        "sess-sub-toggle",
        "sess-children",
        "is-subagent",
        "sess-time",
        "gui.session.subagent_pill",
        "gui.session.subagents_count",
        "aria-expanded",
    ):
        assert token in js, token

    css = (STATIC / "app.css").read_text(encoding="utf-8")
    for selector in (
        ".sess-children",
        ".sess-sub-toggle",
        ".sess-row.is-subagent",
        ".sess-time",
    ):
        assert selector in css, selector

    for code in ("en", "es", "fr", "de", "pt-br", "ja", "zh"):
        data = json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))
        assert data.get("gui.session.subagent_pill"), code
        val = data.get("gui.session.subagents_count") or ""
        assert "{count}" in val, (code, val)


@requires_pw
def test_playwright_nested_subagents_collapse_expand_and_orphan_search(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    proj = tmp_path / "proj_nested_sub"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    st, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "vram_gb": "8",
    })
    assert st == 200
    core.STATE.set_root(proj)
    core.STATE.index_meta = {"indexed": True, "files": 1, "chunks": 1, "time": time.time()}

    with session_store.SessionStore(proj) as store:
        parent = store.create_session(
            title="Diagnostics audit",
            mode="gui",
            metadata={"gui_tab_id": "gui-default"},
        )
        store.append_turn(parent.session_id, "user", "Audit diagnostics")

        sub1 = store.create_session(
            title="[sub-01 · explore · Qwopus3.5-9B] pedacito/diagnostics.py · 1213-1345",
            mode="task",
            metadata={
                "subagent": True,
                "parent_store_id": parent.session_id,
                "parent_tab_id": "gui-default",
                "role": "explore",
                "subagent_seq": 1,
                "model": "Qwopus3.5-9B-Coder-GGUF-Q6_K",
            },
        )
        store.append_turn(sub1.session_id, "user", "unique_subagent_hit_token_9112")

        sub2 = store.create_session(
            title="[sub-02 · verifier · Inkling-2-Mini] check results · 1213-1346",
            mode="task",
            metadata={
                "subagent": True,
                "parent_session_id": "gui-default",
                "role": "verifier",
                "subagent_seq": 2,
                "model": "Inkling-2-Mini-Q4_K_M",
            },
        )
        store.append_turn(sub2.session_id, "user", "verify results")

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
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

            # Open Sessions sidebar -> parent visible, 2 subagents collapsed behind toggle.
            page.locator("#sessionsToggle").click()
            page.wait_for_selector("#sessionSide .sess-sub-toggle", state="visible", timeout=5000)
            assert page.locator("#sessionSide .sess-row").count() == 1
            assert page.locator("#sessionSide .sess-time").count() >= 1
            toggle = page.locator("#sessionSide .sess-sub-toggle")
            assert toggle.get_attribute("aria-expanded") == "false"
            assert "2" in (toggle.text_content() or "")
            assert page.locator("#sessionSide .sess-children").count() == 0

            # Click toggle -> expands indented nested subagent rows with role & model pills!
            toggle.click()
            page.wait_for_selector("#sessionSide .sess-children .sess-row.is-subagent", state="visible", timeout=5000)
            assert toggle.get_attribute("aria-expanded") == "true"
            sub_rows = page.locator("#sessionSide .sess-children .sess-row.is-subagent")
            assert sub_rows.count() == 2
            first_text = sub_rows.nth(0).text_content() or ""
            second_text = sub_rows.nth(1).text_content() or ""
            assert "explore" in first_text and "Qwopus3.5-9B" in first_text
            assert "verifier" in second_text and "Inkling-2-Mini" in second_text

            # Search directly for the subagent's unique turn -> orphan subagent stays visible with badge!
            page.locator("#sessionSearch").fill("unique_subagent_hit_token_9112")
            page.wait_for_selector("#sessionSide .sess-row.is-subagent.is-orphan", state="visible", timeout=5000)
            orphan_text = page.locator("#sessionSide .sess-row.is-subagent.is-orphan").first.text_content() or ""
            assert "subagent" in orphan_text.lower()
            assert "explore" in orphan_text
            page.close()
        finally:
            browser.close()
    assert errors == [], errors


def test_persist_child_session_turns_uses_serialized_title_and_parent_store_id(tmp_path):
    from types import SimpleNamespace
    from pedacito.tools import execution as exec_mod

    with session_store.SessionStore(tmp_path) as store:
        parent = store.create_session(title="Parent audit", mode="gui")

    cfg = SimpleNamespace(
        log_sessions=True,
        _parent_store_id=parent.session_id,
        _parent_tab_id="gui-default",
    )
    exec_mod._persist_child_session_turns(
        tmp_path,
        cfg,
        session_id="ses_child_alpha",
        is_followup=False,
        role="explore",
        profile_name="qwopus3_5-9b-coder-gguf-q6-k",
        model_id="Qwopus3.5-9B-Coder-GGUF-Q6_K",
        parent_session_id="gui-default",
        brief="You are auditing pedacito/diagnostics.py for broad exception handlers.",
        reply="Found 2 broad exception handlers.",
        evidence_scope=("pedacito/diagnostics.py",),
    )
    exec_mod._persist_child_session_turns(
        tmp_path,
        cfg,
        session_id="ses_child_beta",
        is_followup=False,
        role="verifier",
        profile_name="inkling-2-mini-gguf-iq4-nl",
        model_id="Inkling-2-Mini-GGUF-IQ4_NL",
        parent_session_id="gui-default",
        brief="Verify diagnostics.py edits and tests.",
        reply="All checks look good.",
        evidence_scope=("pedacito/diagnostics.py",),
    )

    with session_store.SessionStore(tmp_path) as store:
        c1 = store.get_session("ses_child_alpha")
        c2 = store.get_session("ses_child_beta")
    assert c1 is not None and c2 is not None
    assert c1.title.startswith("[sub-01 · explore · Qwopus3.5-9B] pedacito/diagnostics.py")
    assert c2.title.startswith("[sub-02 · verifier · Inkling-2-Mini] pedacito/diagnostics.py")
    assert c1.metadata["subagent"] is True
    assert c1.metadata["subagent_seq"] == 1
    assert c1.metadata["parent_store_id"] == parent.session_id
    assert c1.metadata["parent_tab_id"] == "gui-default"
    assert c2.metadata["subagent_seq"] == 2
    assert c2.metadata["parent_store_id"] == parent.session_id
