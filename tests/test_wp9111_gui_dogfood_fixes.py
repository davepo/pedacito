"""WP-9111: GUI dogfood bug fixes regression suite.

Covers:
1. Bug #1 — Reactive `#sendBtn` driven by `S.ui.preflightBusy` (no imperative
   DOM mutations that concatenate Picard/Stop labels).
2. Bug #3 — Preview iframe lazy mount (`tab === 'preview'`), opaque-origin
   sandbox boot guard in `app.js`, and non-recursive `/preview/` guard for
   Pedacito's own `index.html` while keeping PySide6 static CORS intact.
3. Bug #4 — Zero-friction questions without manual index build: no client
   hard-block in `app.js` / `views/sessions.js`, and backend `run_explain`
   / `run_task` / `run_auto` call `_ensure_index(job)` on demand.
4. Bug #5 — Separate `Subagents` (`allow_subagents`) composer toggle beside
   `✦ Auto-delegate`, backend status/profile/settings wiring, and 7-locale
   key parity (`gui.subagents`, `gui.subagents_title`).
5. Bug #6 — `_prose`, `strip_tool_protocol_json`, and `_Feed` strip leaked
   `<tool_call>`, `<invoke>`, and `<function_calls>` XML blocks while
   preserving ordinary prose and legitimate JSON.
6. Bug #7 — `SessionRegistry.create_session()` loads saved project threads
   for history/switching and opens a fresh empty active thread so Tab 2
   never copies or overwrites Tab 1's conversation.
"""
from __future__ import annotations

import http.client
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# ruff: noqa: F811
from test_gui import gui  # noqa: F401, E402

from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs  # noqa: E402
from pedacito.gui.routes import settings as settings_routes  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
LOCALES = ROOT / "pedacito" / "locales"
LANGS = ("en", "es", "fr", "de", "pt-br", "ja", "zh")


def _read_static(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. Bug #1: Reactive #sendBtn without imperative DOM mutations
# --------------------------------------------------------------------------- #

def test_bug1_send_btn_is_purely_reactive_no_imperative_dom_mutation():
    app_js = _read_static("app.js")
    chat_js = _read_static("views/chat.js")

    # app.js must drive preflightBusy via store + emit(), never touch $('sendBtn')
    assert "S.ui.preflightBusy = true;\n  emit();" in app_js
    assert "S.ui.preflightBusy = false;\n    emit();" in app_js
    assert "$('sendBtn')" not in app_js
    assert "sendBtn.textContent" not in app_js
    assert "sendBtn.classList" not in app_js
    assert "sendBtn.setAttribute('aria-busy'" not in app_js

    # views/chat.js must drive label, class, aria-busy, disabled from S.ui.preflightBusy
    assert "const preflightBusy = !jChat && !!S.ui.preflightBusy;" in chat_js
    assert "aria-busy=${preflightBusy ? 'true' : null}" in chat_js
    assert "disabled=${preflightBusy || bootJob || !!(jChat && jChat.cancelled && !forceStopReady)}" in chat_js
    assert "(preflightBusy ? ' busy' : '')" in chat_js
    assert "const usePicard = !jChat && !preflightBusy;" in chat_js


# --------------------------------------------------------------------------- #
# 2. Bug #3: Lazy Preview mount, opaque-origin boot guard, recursive preview guard
# --------------------------------------------------------------------------- #

def test_bug3_preview_tab_mounts_lazily_and_sandbox_bails_out():
    app_js = _read_static("app.js")

    # Layer (a): WorkspacePreviewTab only mounted when tab === 'preview'
    assert "${tab === 'preview' ? html`<${WorkspacePreviewTab} />` : null}" in app_js
    assert '<div class="ws-body" id="wsPreview" hidden=${tab !== \'preview\'}>\n        <${WorkspacePreviewTab} />' not in app_js

    # Layer (b): opaque-origin / /preview/ iframe guard skips boot & polling
    assert "IS_OPAQUE_PREVIEW_SANDBOX" in app_js
    assert "window.origin === 'null'" in app_js
    assert "startsWith('/preview/')" in app_js
    assert "if (!IS_OPAQUE_PREVIEW_SANDBOX)" in app_js


def test_bug3_server_blocks_recursive_gui_preview_and_preserves_static_cors(gui):  # noqa: F811
    prev_root = core.STATE.root
    core.STATE.root = ROOT
    try:
        # Previewing Pedacito's own GUI index.html returns a safe placeholder,
        # never loading app.js recursively inside a sandboxed iframe.
        conn = http.client.HTTPConnection("127.0.0.1", gui.port, timeout=10)
        conn.request(
            "GET",
            "/preview/pedacito/gui/static/index.html",
            headers={"Origin": "null"},
        )
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()

        assert resp.status == 200
        assert "/static/app.js" not in body
        assert "cannot be previewed inside itself" in body
        assert headers.get("access-control-allow-origin") == "null"

        # Static ES-module CORS for PySide6 desktop stays green.
        conn2 = http.client.HTTPConnection("127.0.0.1", gui.port, timeout=10)
        conn2.request("GET", "/app.js", headers={"Origin": "null"})
        resp2 = conn2.getresponse()
        resp2.read()
        headers2 = {k.lower(): v for k, v in resp2.getheaders()}
        conn2.close()
        assert resp2.status == 200
        assert headers2.get("access-control-allow-origin") == "null"
    finally:
        core.STATE.root = prev_root


# --------------------------------------------------------------------------- #
# 3. Bug #4: Zero-friction questions without manual index build
# --------------------------------------------------------------------------- #

def test_bug4_no_client_build_index_first_block():
    app_js = _read_static("app.js")
    sessions_js = _read_static("views/sessions.js")
    assert "Build the index first." not in app_js
    assert "Build the index first." not in sessions_js


def test_bug4_run_explain_calls_ensure_index_when_project_is_unindexed(
    tmp_path, monkeypatch,
):
    st = core.State(load_global_threads=False)
    st.root = tmp_path
    st.cfg = Config()
    st.client = SimpleNamespace(
        warmup=lambda: None,
        site="answer",
        stats={"calls": 1, "completion_tokens": 10, "prompt_tokens": 20},
    )
    st.agent = None
    st.idx = None

    ensure_calls: list[str] = []

    def fake_ensure(job):
        ensure_calls.append(job.kind)
        st.idx = SimpleNamespace(files={})
        st.agent = SimpleNamespace(index=st.idx)

    lease_released: list[bool] = []

    class _DummyLease:
        def release(self):
            lease_released.append(True)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.release()
            return False

    class _DummyFeed:
        def finish(self, text, **kw):
            return 1

        def end_stream(self):
            return None

    class _DummySession:
        def __init__(self, p, job, **kw):
            self.feed = _DummyFeed()

        def __enter__(self):
            return self.feed

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(jobs, "STATE", st)
    monkeypatch.setattr(jobs, "_ensure_index", fake_ensure)
    monkeypatch.setattr(jobs, "_evict_other_servers", lambda cfg: None)
    monkeypatch.setattr(jobs, "_attach_conversation_context", lambda *a, **kw: None)
    monkeypatch.setattr(jobs, "session", _DummySession)
    monkeypatch.setattr(jobs.explain_mod, "answer", lambda *a, **kw: "Indexed answer.")

    from pedacito import leases as leases_mod
    monkeypatch.setattr(
        leases_mod,
        "default_lease_manager",
        lambda: SimpleNamespace(acquire=lambda *a, **kw: _DummyLease()),
    )

    job = st.begin_job("explain", "answering")
    try:
        jobs.run_explain(job, {"text": "What does this repo do?"})
    finally:
        st.end_job(job)

    assert ensure_calls == ["explain"]
    assert lease_released == [True]


# --------------------------------------------------------------------------- #
# 4. Bug #5: Separate Subagents (allow_subagents) toggle + 7-locale parity
# --------------------------------------------------------------------------- #

def test_bug5_subagents_toggle_ui_and_locale_parity():
    chat_js = _read_static("views/chat.js")
    workspace_js = _read_static("views/workspace.js")
    app_js = _read_static("app.js")

    # Both Auto-delegate AND Subagents toggles exist in composer row
    assert 'id="autoRouteChip"' in chat_js
    assert 'id="subagentsChip"' in chat_js
    assert "checked=${!!s.allow_subagents}" in chat_js
    assert "setAllowSubagents(e.target.checked)" in chat_js

    assert "function setAllowSubagents(on)" in workspace_js
    assert "allow_subagents: !!on" in workspace_js
    assert "setAllowSubagents" in app_js

    # Exact key parity across all 7 locale JSON files
    key_sets = {}
    for lang in LANGS:
        data = json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))
        assert data.get("gui.subagents"), f"missing gui.subagents in {lang}.json"
        assert data.get("gui.subagents_title"), f"missing gui.subagents_title in {lang}.json"
        key_sets[lang] = set(data.keys())

    en_keys = key_sets["en"]
    for lang, keys in key_sets.items():
        assert keys == en_keys, f"locale key mismatch in {lang}.json: {keys ^ en_keys}"


def test_bug5_allow_subagents_exposed_in_status_and_profile_route(monkeypatch):
    cfg = Config()
    cfg.allow_subagents = True
    st = core.State(load_global_threads=False)
    st.cfg = cfg

    status = st.status(lite=True)
    assert status["allow_subagents"] is True

    cfg.allow_subagents = False
    status2 = st.status(lite=True)
    assert status2["allow_subagents"] is False

    # POST /api/profile (no project) accepts allow_subagents toggle and echoes it
    applied: list[dict] = []
    fake_cfg = Config()
    fake_cfg.allow_subagents = False

    def fake_apply(scope, root, changes, removes):
        applied.append(dict(changes))
        if "allow_subagents" in changes:
            fake_cfg.allow_subagents = bool(changes["allow_subagents"])

    default_state = core.REGISTRY.resolve()
    prev_root = default_state.root
    default_state.root = None
    monkeypatch.setattr(default_state, "global_config", lambda profile=None: fake_cfg)
    monkeypatch.setattr(settings_routes.settings_api, "apply_changes", fake_apply)
    try:
        code, resp = settings_routes._profile_switch({}, {"allow_subagents": True})
    finally:
        default_state.root = prev_root

    assert code == 200 and resp["ok"] is True
    assert applied == [{"allow_subagents": True}]
    assert resp["allow_subagents"] is True


# --------------------------------------------------------------------------- #
# 5. Bug #6: Strip leaked <tool_call> / <invoke> / <function_calls> XML
# --------------------------------------------------------------------------- #

def test_bug6_prose_and_feed_strip_leaked_tool_xml(gui):  # noqa: F811
    raw = (
        "Here is what I found.\n\n"
        "<tool_call><function=read><parameter=file>app.py</parameter></function></tool_call>\n\n"
        '<invoke name="grep"><parameter name="pattern">foo</parameter></invoke>\n\n'
        '<function_calls><invoke name="list"><parameter name="dir">.</parameter></invoke></function_calls>\n\n'
        '<minimax:tool_call><invoke name="read"/></minimax:tool_call>\n\n'
        "```xml\n<invoke name=\"read\"><parameter name=\"file\">a.py</parameter></invoke>\n```\n\n"
        "Summary: everything looks good.\n"
        '<tool_call><function=read><parameter=file>truncated.py'
    )
    cleaned = jobs._prose(raw)
    assert "Here is what I found." in cleaned
    assert "Summary: everything looks good." in cleaned
    assert "<tool_call" not in cleaned
    assert "<invoke" not in cleaned
    assert "<function_calls" not in cleaned
    assert "truncated.py" not in cleaned
    assert "```xml" not in cleaned

    # Legitimate prose mentioning a tag name without an XML call stays intact
    prose_only = "The `<tool_call>` format is handled by the parser, and config is `{\"port\": 8080}`."
    assert jobs._prose(prose_only) == prose_only

    # Live _Feed streaming strips <invoke> and <function_calls> too
    job = core.STATE.begin_job("task", "test xml stream filter")
    client = SimpleNamespace(site="answer")
    feed = jobs._Feed(client, job)
    for chunk in (
        "Reading file.\n",
        '<invoke name="read">',
        '<parameter name="file">x.py</parameter></invoke>\n',
        '<function_calls><invoke name="glob"></invoke></function_calls>\n',
        "Finished check.",
    ):
        feed.token(chunk)
    mid = feed.finish("")
    try:
        streamed = core.STATE.message_text(mid)
    finally:
        core.STATE.end_job(job)

    assert "Reading file." in streamed
    assert "Finished check." in streamed
    assert "<invoke" not in streamed
    assert "<function_calls" not in streamed


# --------------------------------------------------------------------------- #
# 6. Bug #7: New session tab starts a fresh empty thread while keeping history
# --------------------------------------------------------------------------- #

def test_bug7_create_session_loads_history_and_starts_fresh_empty_thread(tmp_path):
    st = core.State(load_global_threads=False)
    st.set_root(tmp_path)
    st.add_message("user", "Tab 1 message")
    tab1_tid = st.thread_id
    prev_root = core.STATE.root
    core.STATE.root = tmp_path
    tab2 = None
    try:
        tab2 = core.REGISTRY.create_session(title="Tab 2")
        assert tab2.root == tmp_path
        # Saved Tab 1 thread is visible in Tab 2's history list
        assert tab1_tid in tab2.threads
        # Tab 2 starts on its own brand-new empty active thread
        assert tab2.thread_id != tab1_tid
        assert tab2.thread_id in tab2.threads
        assert tab2.messages == []

        # Writing to Tab 2 does not touch Tab 1's saved messages
        tab2.add_message("user", "Tab 2 isolated message")
        assert [m["text"] for m in tab2.messages] == ["Tab 2 isolated message"]
        assert [m["text"] for m in tab2.threads[tab1_tid]["messages"]] == ["Tab 1 message"]
        assert [m["text"] for m in st.messages] == ["Tab 1 message"]
    finally:
        if tab2 is not None:
            tab2.delete_thread(tab2.thread_id)
            core.REGISTRY.remove(tab2.session_id)
        core.STATE.root = prev_root
        st.delete_thread(tab1_tid)
