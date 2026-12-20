"""WP-9621 production TUI cutover journeys and accessible rendering."""
from __future__ import annotations

import io

import pytest

from pedacito import billing
from pedacito import session_cutover as sc
from pedacito.session_store import SessionStore
from pedacito.tui import run_tui
from pedacito.tui.common import _SLASH_COMMANDS, _display_width
from tests.test_wp9621_visual_common import (
    POLICY, billing_bytes, cfg_for, forbid_model, policy_json, project,
    stored_session, transcript, tui_session,
)


def _save(session, *, action="save", policy=None, expected=None, stage=None):
    command = f"/cutover {action} {policy_json(policy)}"
    if expected is not None:
        command += f" --expected-revision {expected}"
    if stage is not None:
        command += f" --stage {stage}"
    session.handle_line(command)
    session.handle_line("/cutover confirm")


def _ledger_for(root, sid):
    with SessionStore(root, read_only=True) as store:
        ref = store.load_cutover_ref(sid)
    assert ref and ref.get("ledger_path")
    return billing.BillingLedger(ref["ledger_path"])


def test_start_preview_cancel_confirm_status_and_zero_inference(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root)
    session = tui_session(root, cfg, sid)
    forbid_model(monkeypatch)
    try:
        before = billing_bytes(root)
        session.handle_line("/cutover status")
        assert "No session cutover chain is enabled" in transcript(session)
        session.handle_line("/cutover preview " + policy_json())
        shown = transcript(session)
        assert "Policy preview: valid" in shown
        assert "credential ready: True" in shown
        assert "context 400000" in shown
        assert "Handoff cost for astra: unknown until" in shown
        assert "Permitted data: only the approved wp9621.handoff.v1" in shown
        assert "Inference calls: 0" in shown
        assert billing_bytes(root) == before
        session.handle_line("/cutover cancel")
        assert session._cutover_draft is None
        assert "no state changed" in transcript(session)
        assert billing_bytes(root) == before

        _save(session)
        shown = transcript(session)
        assert "Cutover policy saved: revision 1, stage 0 on route astra" in shown
        assert "Current stage: 0" in shown
        assert "cumulative_input_tokens: 0 [evidence=exact" in shown
        assert "Next trigger: rule ctx" in shown
        assert "Independent caps" in shown
        assert "viewing/refresh is zero inference" in shown
        session.handle_line("/cutover refresh")
        assert "active" in transcript(session)
        assert "route: astra" in transcript(session)
        with SessionStore(root, read_only=True) as store:
            ref = store.load_cutover_ref(sid)
        assert ref["policy_revision"] == 1
        assert ref["session_id"] == sid
    finally:
        session.close()


def test_mid_session_edit_disable_stale_and_pause_resume(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root)
    session = tui_session(root, cfg, sid)
    forbid_model(monkeypatch)
    try:
        _save(session)
        _save(session, action="edit", expected=1, stage=1)
        shown = transcript(session)
        assert "Cutover policy edited: revision 2, resulting stage 1 on route neon" in shown

        _save(session, action="edit", expected=1, stage=0)
        assert "stale_decision" in transcript(session)
        status = session._cutover_status(session._cutover_authority({}), refresh=True)
        assert status["policy_revision"] == 2
        assert status["stage"] == 1

        session.handle_line("/cutover disable --expected-revision 2")
        assert "nothing changed yet" in transcript(session)
        session.handle_line("/cutover confirm")
        assert "Cutover chain disabled at revision 3" in transcript(session)
        session.handle_line("/cutover resume")
        assert "policy_disabled" in transcript(session)

        _save(session, action="edit", policy={**POLICY, "enabled": True},
              expected=3, stage=1)
        assert "revision 4" in transcript(session)
        ledger = _ledger_for(root, sid)
        paused = sc.record_pause(ledger, {
            "reason_code": "unknown_next_input",
            "blocking_reasons": ["no_assembled_request"],
            "resumable": True,
            "message": "Assemble the next request before routing.",
        }, expected_policy_revision=4)
        assert paused["ok"] is True
        session.handle_line("/cutover refresh")
        shown = transcript(session)
        assert "unknown_next_input" in shown
        assert "Assemble the next request before routing." in shown
        assert "resumable: True" in shown
        session.handle_line("/cutover resume --resume-stage 1")
        shown = transcript(session)
        assert "Cutover resumed: stage 1 on route neon" in shown
        status = session._cutover_status(session._cutover_authority({}), refresh=True)
        assert status["pending_pause"] is None
    finally:
        session.close()


@pytest.mark.parametrize("flag,code", [
    ("--delegated", "delegated_not_owner"),
    ("--read-only", "read_only"),
    ("--project-controlled", "project_controlled_not_owner"),
    ("--actor delegated", "owner_required"),
])
def test_owner_only_fail_closed_even_without_chain(tmp_path, monkeypatch, flag, code):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root)
    session = tui_session(root, cfg, sid)
    forbid_model(monkeypatch)
    try:
        before = billing_bytes(root)
        session.handle_line("/cutover status " + flag)
        assert code in transcript(session)
        session.handle_line("/cutover preview " + policy_json() + " " + flag)
        assert code in transcript(session)
        assert billing_bytes(root) == before
        assert session._cutover_draft is None if hasattr(session, "_cutover_draft") else True
    finally:
        session.close()


def test_status_cache_refresh_is_read_only_and_zero_inference(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root)
    session = tui_session(root, cfg, sid)
    forbid_model(monkeypatch)
    calls = 0
    real = sc.get_status

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(sc, "get_status", counting)
    try:
        _save(session)
        before = billing_bytes(root)
        calls = 0
        authority = session._cutover_authority({})
        first = session._cutover_status(authority, refresh=True)
        second = session._cutover_status(authority)
        assert first["cached"] is False
        assert second["cached"] is True
        assert calls == 1
        third = session._cutover_status(authority, refresh=True)
        assert third["cached"] is False
        assert calls == 2
        assert billing_bytes(root) == before
    finally:
        session.close()


def test_same_session_reconnect_and_fresh_session_no_inheritance(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root, "owner")
    other = stored_session(root, "fresh")
    first = tui_session(root, cfg, sid)
    forbid_model(monkeypatch)
    try:
        _save(first)
        reconnected = tui_session(root, cfg, sid)
        fresh = tui_session(root, cfg, other)
        try:
            reconnected.handle_line("/cutover status")
            fresh.handle_line("/cutover status")
            assert "policy revision 1" in transcript(reconnected)
            assert "No session cutover chain is enabled" in transcript(fresh)
            assert "policy revision 1" not in transcript(fresh)
        finally:
            reconnected.close()
            fresh.close()
    finally:
        first.close()


def test_narrow_screen_reader_high_contrast_and_keyboard_registration(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root)
    session = tui_session(root, cfg, sid, width=40, screen_reader=True)
    forbid_model(monkeypatch)
    try:
        assert "/cutover" in _SLASH_COMMANDS
        session.theme_name = "high_contrast_dark"
        assert session._is_high_contrast() is True
        session.handle_line("/cutover preview " + policy_json())
        preview = session._cutover_draft["preview"]
        rendered = session._cutover_preview_text(preview, width=40)
        assert rendered
        assert all(_display_width(line) <= 40 for line in rendered.splitlines())
        assert "\x1b" not in rendered
        assert not any("\u2500" <= char <= "\u257f" for char in rendered)
        _save(session)
        status = session._cutover_status(session._cutover_authority({}), refresh=True)
        rendered_status = session._cutover_status_text(status, width=40)
        assert all(_display_width(line) <= 40 for line in rendered_status.splitlines())
        assert "evidence=exact" in rendered_status
    finally:
        session.close()

    out = io.StringIO()
    code = run_tui(root, cfg, headless=True, screen_reader=True,
                   stdin=io.StringIO("/cutover status\n/help\n/quit\n"), stdout=out)
    assert code == 0
    text = out.getvalue()
    assert "[STATUS]" in text
    assert "Pedacito TUI commands" in text
    assert "TRANSCRIPT" not in text
    assert "\x1b" not in text


def test_existing_help_and_unknown_command_behavior_preserved(tmp_path, monkeypatch):
    root = project(tmp_path, ledger=False)
    cfg = cfg_for(root)
    sid = stored_session(root)
    session = tui_session(root, cfg, sid)
    forbid_model(monkeypatch)
    try:
        session.handle_line("/help")
        session.handle_line("/not-a-wp9621-command")
        shown = transcript(session)
        assert "Pedacito TUI commands" in shown
        assert "Unknown command" in shown
        assert "/cutover" in shown
    finally:
        session.close()
