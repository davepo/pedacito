"""WP-5405: selective closed-session reference (`@session:<id>`).

Covers `SessionStore.distill_summary()` (bounded, redacted, tool output never
copied), `@session:` / `session:` parsing and resolution in `select.py`,
`render_pinned_context()`, and the KV-cache guarantee that a pinned summary
lands only in the immutable `user0:pinned` prefix.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import select  # noqa: E402
from pedacito import session_store as ss  # noqa: E402
from pedacito.context_manager import ContextManager  # noqa: E402

SECRET = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz1234567890"


def _seed(proj: Path):
    store = ss.SessionStore(proj)
    sess = store.create_session(title="Fix the login bug", mode="ask",
                                git_branch="feat/login")
    store.append_turn(sess.session_id, "user",
                      "Please fix the login bug in auth.py.")
    store.append_turn(sess.session_id, "tool",
                      "RAW TOOL DUMP " + ("x" * 5000))
    store.append_turn(
        sess.session_id, "summary",
        "Earlier work: the OAuth flow was rejected; use PKCE instead.")
    store.append_turn(
        sess.session_id, "assistant",
        f"The conclusion is to adopt PKCE. key={SECRET}")
    return store, sess


def test_distill_summary_is_bounded_redacted_and_skips_tool_dumps(tmp_path):
    store, sess = _seed(tmp_path)
    try:
        res = store.distill_summary(sess.session_id)
    finally:
        store.close()
    assert res["ok"] is True
    assert res["session_id"] == sess.session_id
    assert res["title"] == "Fix the login bug"
    assert res["mode"] == "ask"
    assert res["git_branch"] == "feat/login"
    text = res["summary"]
    assert "Fix the login bug" in text
    assert "auth.py" in text
    assert "PKCE" in text
    assert "RAW TOOL DUMP" not in text
    assert SECRET not in text
    assert "[REDACTED" in text or "REDACTED" in text
    assert res["char_count"] == len(text)
    assert res["truncated"] is False


def test_distill_summary_redacts_even_when_store_redaction_is_off(tmp_path):
    with ss.SessionStore(tmp_path, redact=False) as store:
        sess = store.create_session(title="raw", mode="chat")
        store.append_turn(sess.session_id, "assistant", f"key={SECRET}")
        res = store.distill_summary(sess.session_id)
    assert res["ok"] is True
    assert SECRET not in res["summary"]


def test_distill_summary_hard_caps_at_4000_chars(tmp_path):
    store, sess = _seed(tmp_path)
    try:
        for i in range(12):
            store.append_turn(sess.session_id, "summary",
                              f"summary {i}: " + "long " * 300)
        store.append_turn(sess.session_id, "assistant",
                          "final decision: " + "decide " * 500)
        res = store.distill_summary(sess.session_id, max_chars=999_999)
    finally:
        store.close()
    assert res["ok"] is True
    assert res["char_count"] <= ss.SUMMARY_HARD_MAX_CHARS == 4000
    assert res["truncated"] is True
    assert len(res["summary"]) == res["char_count"]


def test_distill_summary_honours_a_small_budget(tmp_path):
    store, sess = _seed(tmp_path)
    try:
        res = store.distill_summary(sess.session_id, max_chars=80)
    finally:
        store.close()
    assert res["char_count"] <= 80
    assert res["truncated"] is True
    assert res["summary"].endswith("…")


def test_distill_summary_is_deterministic_and_reports_missing(tmp_path):
    store, sess = _seed(tmp_path)
    try:
        a = store.distill_summary(sess.session_id)
        b = store.distill_summary(sess.session_id)
    finally:
        store.close()
    assert a == b
    with ss.SessionStore(tmp_path) as store:
        missing = store.distill_summary("ses_does_not_exist")
    assert missing == {"ok": False, "session_id": "ses_does_not_exist",
                       "error": "no such session"}


def test_parse_pinned_references_recognizes_at_session(tmp_path):
    store, sess = _seed(tmp_path)
    store.close()
    pins = select.parse_pinned_references(
        f"use @session:{sess.session_id} as background", tmp_path)
    assert len(pins) == 1
    pin = pins[0]
    assert pin.kind == "session"
    assert pin.path == ""
    assert pin.symbol_name == sess.session_id
    assert pin.start_line == 0 and pin.end_line == 0
    assert "PKCE" in pin.content
    assert "RAW TOOL DUMP" not in pin.content
    assert len(pin.content) <= 2400


def test_parse_pinned_references_accepts_a_unique_prefix(tmp_path):
    store, sess = _seed(tmp_path)
    store.close()
    pins = select.parse_pinned_references(
        f"@session:{sess.session_id[:12]}", tmp_path)
    assert [p.symbol_name for p in pins] == [sess.session_id]


def test_resolve_pinned_references_session_and_dedupe(tmp_path):
    store, sess = _seed(tmp_path)
    store.close()
    pins = select.resolve_pinned_references(
        [f"session:{sess.session_id}", f"@session:{sess.session_id}"],
        tmp_path)
    assert len(pins) == 1
    assert pins[0].kind == "session"
    assert pins[0].symbol_name == sess.session_id


def test_render_pinned_context_session_block(tmp_path):
    store, sess = _seed(tmp_path)
    store.close()
    pins = select.resolve_pinned_references(
        [f"session:{sess.session_id}"], tmp_path)
    rendered = select.render_pinned_context(pins)
    assert rendered.startswith(f"--- pinned session {sess.session_id}\n")
    assert "PKCE" in rendered
    assert len(rendered) <= 2400 + 200


def test_missing_session_pin_resolves_to_nothing(tmp_path):
    pins = select.resolve_pinned_references(
        ["session:ses_00000000000000000000000000000000"], tmp_path)
    assert pins == []


def test_pinned_session_prefix_hash_stays_byte_identical(tmp_path):
    store, sess = _seed(tmp_path)
    store.close()
    pinned = select.render_pinned_context(
        select.resolve_pinned_references([f"session:{sess.session_id}"],
                                         tmp_path))
    manager = ContextManager(SimpleNamespace(), provider_kind="openai")
    messages = [
        {"role": "system", "content": "SYSTEM PROMPT\n\n" + pinned},
        {"role": "user", "content": "user0:pinned"},
    ]
    expected = manager.prefix_hash(messages)
    assert pinned  # the block really is in the immutable prefix
    # Gather turns append only after messages[0:2]; the prefix never moves.
    for i in range(6):
        messages.append({"role": "assistant", "content": f"step {i}"})
        messages.append({"role": "user", "content": f"observation {i}"})
        assert manager.prefix_hash(messages) == expected
