"""WP-9701 Slice 1B: pre-dispatch failure UX + policy indicator.

Covers the shared classifier (pedacito/predispatch.py), the GUI task-result
path (`_post_task_result` must never turn a blocked-before-dispatch refusal
into an info "No files were changed." result card), the GUI/TUI/CLI error
banner wiring, the dynamic-vs-explicit header indicator, and the 7-locale
key parity of the new strings.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import i18n, predispatch  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CHAT_JS = ROOT / "pedacito/gui/static/views/chat.js"
APP_JS = ROOT / "pedacito/gui/static/app.js"
COMPONENTS_CSS = ROOT / "pedacito/gui/static/styles/components.css"
STATE_ROUTE = ROOT / "pedacito/gui/routes/jobs.py"


# ------------------------------------------------------- classifier ----

def test_predispatch_classifies_policy_budget_and_credential_refusals():
    assert predispatch.is_predispatch_text(
        "No files were changed.\n\n[ModelPolicyError: model policy route "
        "endpoint 'http://127.0.0.1:11434/v1' does not match bound client "
        "endpoint 'https://generativelanguage.googleapis.com/v1beta']")
    assert predispatch.is_predispatch_text(
        "Strict budget ceiling refused this run: cost budget exhausted")
    assert predispatch.is_predispatch_text(
        "ModelPolicyError: unknown policy mode 'balanced'")
    assert predispatch.is_predispatch_text(
        "No API key configured for profile 'gemini-4-neon'")
    assert predispatch.is_predispatch_failure(
        ValueError("model policy changed before dispatch"))


def test_predispatch_does_not_classify_post_dispatch_failures():
    # Real network/HTTP failures happen AFTER dispatch and must keep their
    # own telemetry, so they never match.
    assert not predispatch.is_predispatch_text(
        "HTTP 401 Unauthorized from https://api.example.com/v1")
    assert not predispatch.is_predispatch_text("connection reset by peer")
    assert not predispatch.is_predispatch_text("timed out after 30s")
    assert not predispatch.is_predispatch_text("")
    assert not predispatch.is_predispatch_text("No files were changed.")


def test_predispatch_ignores_distant_credential_and_qualifier_words_in_prose():
    # Regression for v0.9.7 owner-trial bug: a normal roadmap review reply
    # containing "credential" in one section and "no "/"invalid" elsewhere must
    # never be misclassified as a pre-dispatch credential refusal.
    roadmap_excerpt = (
        "## WP-9806 — Credentials & Pricing Hygiene\n\n"
        "- Allow operators to change credential destinations cleanly without "
        "breaking existing profiles.\n"
        "- Tighten model-catalog matching so there are no fuzzy family "
        "matches when exact IDs exist.\n"
        "- Reject stale/invalid rates during offline catalog validation.\n"
    )
    assert not predispatch.is_predispatch_text(roadmap_excerpt)
    # Even a long (>1200 char) prose reply that discusses strict cost cap or
    # missing API key handling is normal assistant prose, not a refusal banner.
    long_prose = (
        "# v0.9.8 Roadmap Review\n\n"
        + ("Paragraph discussing architecture and strict cost cap design "
           "plus how missing API key errors should behave.\n\n" * 20)
        + roadmap_excerpt
    )
    assert len(long_prose) > 1200
    assert not predispatch.is_predispatch_text(long_prose)
    # Genuine adjacent credential refusals still match.
    for msg in (
        "No API key configured for profile 'deepseek-flash'",
        "Missing credentials for hosted provider",
        "api_key not set for profile 'openai'",
        "Access token expired",
        "Invalid credentials",
    ):
        assert predispatch.is_predispatch_text(msg), msg


def test_predispatch_telemetry_is_zeroed_and_localized():
    en = predispatch.telemetry_text(lang="en")
    assert "0" in en and "$0.00" in en, en
    es = predispatch.telemetry_text(lang="es")
    assert es and es != en
    stats = predispatch.zeroed_stats()
    assert stats["calls"] == 0 and stats["cost"] == 0.0
    assert stats["predispatch"] is True
    fields = predispatch.banner_fields(lang="en")
    assert fields["predispatch"] is True
    assert fields["stats"]["calls"] == 0


# --------------------------------------------------- GUI task result ----

class _RecordingState:
    def __init__(self):
        self.calls = []

    def add_message(self, role, text="", **extra):
        self.calls.append((role, text, extra))


def _tr(reply="", results=(), applied=False, stats=None):
    return SimpleNamespace(results=list(results), reply=reply,
                           applied=applied, stats=stats or {})


def test_post_task_result_policy_refusal_is_error_banner_with_zeroed_stats(
        monkeypatch):
    from pedacito.gui import jobs
    rec = _RecordingState()
    monkeypatch.setattr(jobs, "STATE", rec)
    tr = _tr(reply="No files were changed.\n\n[ModelPolicyError: model "
                  "policy route endpoint 'http://127.0.0.1:11434/v1' does "
                  "not match bound client endpoint "
                  "'https://generativelanguage.googleapis.com/v1beta']")
    jobs._post_task_result(tr, None, False, {})
    assert len(rec.calls) == 1
    role, text, extra = rec.calls[0]
    assert role == "error"
    assert "ModelPolicyError" in text
    assert "No files were changed" not in text
    assert extra["predispatch"] is True
    assert extra["stats"]["calls"] == 0
    assert extra["stats"]["cost"] == 0.0
    assert "0" in extra["predispatch_telemetry"]


def test_post_task_result_success_path_unchanged(monkeypatch):
    from pedacito.gui import jobs
    rec = _RecordingState()
    monkeypatch.setattr(jobs, "STATE", rec)
    tr = _tr(reply="Changed 1 file(s): a.py.",
             results=[SimpleNamespace(file="a.py", ok=True,
                                      message="applied")],
             applied=True, stats={"calls": 2, "cost": 0.01})
    jobs._post_task_result(tr, None, False, {})
    assert len(rec.calls) == 1
    role, text, extra = rec.calls[0]
    assert role == "assistant"
    assert extra["kind"] == "result"
    assert "predispatch" not in extra


def test_post_task_result_zero_edit_without_refusal_stays_result(monkeypatch):
    from pedacito.gui import jobs
    rec = _RecordingState()
    monkeypatch.setattr(jobs, "STATE", rec)
    jobs._post_task_result(_tr(reply="No files were changed."), None,
                           False, {})
    role, _text, extra = rec.calls[0]
    assert role == "assistant"
    assert "predispatch" not in extra


def test_post_task_result_long_roadmap_reply_stays_assistant_result(
        monkeypatch):
    """Owner-trial regression: a successful read-only roadmap review whose
    prose mentions credentials, 'no ...', and 'invalid' must render as an
    assistant result (mirrorable to SessionStore), never as a predispatch
    error banner."""
    from pedacito.gui import jobs
    roadmap_reply = (
        "# v0.9.8 Roadmap Review\n\n"
        "## Summary\n"
        "The plan is well-scoped across six work packages.\n\n"
        + ("## Detailed Notes\n"
           "Reviewed config loading, strict cost cap invariants, and model "
           "catalog matching with no fuzzy family matches.\n\n" * 12)
        + "## WP-9806\n"
        "- Do not silently change credential destinations during migration.\n"
        "- Flag stale/invalid rates explicitly instead of guessing.\n"
    )
    assert len(roadmap_reply) > 1200

    # Case 1: completed run with real dispatch stats + ok=True (real GUI path).
    rec = _RecordingState()
    monkeypatch.setattr(jobs, "STATE", rec)
    tr = SimpleNamespace(
        results=[], reply=roadmap_reply, applied=False, ok=True,
        stats={"calls": 9, "tokens_in": 12400, "tokens_out": 1850,
               "cost": 0.004})
    jobs._post_task_result(tr, None, False, {})
    assert len(rec.calls) == 1
    role, text, extra = rec.calls[0]
    assert role == "assistant"
    assert extra["kind"] == "result"
    assert "predispatch" not in extra
    assert "change credential destinations" in text

    # Case 2: even without stats/ok fields, long multi-section prose is never
    # hijacked as a pre-dispatch refusal.
    rec2 = _RecordingState()
    monkeypatch.setattr(jobs, "STATE", rec2)
    jobs._post_task_result(_tr(reply=roadmap_reply), None, False, {})
    assert len(rec2.calls) == 1
    role2, text2, extra2 = rec2.calls[0]
    assert role2 == "assistant"
    assert extra2["kind"] == "result"
    assert "predispatch" not in extra2
    assert "WP-9806" in text2

    # Control: genuine adapted credential refusal still renders as error banner.
    rec3 = _RecordingState()
    monkeypatch.setattr(jobs, "STATE", rec3)
    tr_refusal = SimpleNamespace(
        results=[], applied=False, ok=False, stats={"calls": 0, "cost": 0.0},
        reply="No files were changed.\n\n"
              "[No API key configured for profile 'deepseek-flash']")
    jobs._post_task_result(tr_refusal, None, False, {})
    assert len(rec3.calls) == 1
    role3, text3, extra3 = rec3.calls[0]
    assert role3 == "error"
    assert extra3["predispatch"] is True
    assert extra3["stats"]["calls"] == 0
    assert "No API key configured" in text3


# ----------------------------------------------------- static wiring ----

def test_gui_error_banner_and_indicator_are_wired():
    chat = CHAT_JS.read_text(encoding="utf-8")
    assert "isPreDispatchFailureMsg" in chat
    assert "PreDispatchNote" in chat
    assert "wp9701.predispatch.telemetry" in chat
    assert "gui.error.predispatch_settings" in chat
    assert "model_policy_mode" in chat
    app = APP_JS.read_text(encoding="utf-8")
    assert "PolicyIndicatorChip" in app
    assert "gui.header.dynamic_routing" in app
    assert "gui.header.explicit_profile" in app
    css = COMPONENTS_CSS.read_text(encoding="utf-8")
    assert ".predispatch-note" in css
    route = STATE_ROUTE.read_text(encoding="utf-8")
    assert "model_policy_mode" in route and "explicit_profile" in route


def test_tui_and_cli_predispatch_wiring():
    tui_session = (ROOT / "pedacito/tui/session.py").read_text(encoding="utf-8")
    assert "is_predispatch_text" in tui_session
    assert "telemetry_text" in tui_session
    tui_commands = (ROOT / "pedacito/tui/commands.py").read_text(
        encoding="utf-8")
    assert "is_predispatch_failure" in tui_commands
    tui_render = (ROOT / "pedacito/tui/render.py").read_text(encoding="utf-8")
    assert "tui.header.dynamic_routing" in tui_render
    assert "tui.header.explicit_profile" in tui_render
    dispatch = (ROOT / "pedacito/cli/dispatch.py").read_text(encoding="utf-8")
    assert "_predispatch_cli_lines" in dispatch


@pytest.mark.parametrize("rel", [
    "gui/static/app.js", "gui/static/views/chat.js",
])
def test_changed_js_parses(rel):
    node = __import__("shutil").which("node")
    if not node:
        pytest.skip("node unavailable")
    out = subprocess.run([node, "--check", str(ROOT / "pedacito" / rel)],
                         capture_output=True, text=True, encoding="utf-8",
                         timeout=30)
    assert out.returncode == 0, out.stderr


# ------------------------------------------------ route refusal (400) ----

def test_profile_switch_refusal_is_clean_400_with_predispatch(monkeypatch,
                                                              tmp_path):
    """A hard-invariant-denied profile switch (e.g. local_only selecting a
    hosted profile -> ModelPolicyError) must return a clean 400 with
    predispatch metadata -- never a 500 traceback, never a silent success."""
    from pedacito import model_policy as mp
    from pedacito.gui import jobs as jobs_mod
    from pedacito.gui.routes import settings as route_settings
    import threading

    monkeypatch.setattr(route_settings.STATE, "status",
                        lambda *a, **k: {}, raising=False)
    monkeypatch.setattr(route_settings.STATE, "messages_count", lambda: 0,
                        raising=False)
    monkeypatch.setattr(route_settings.STATE, "messages_snapshot", lambda: [],
                        raising=False)
    monkeypatch.setattr(route_settings, "plan_payload", lambda: {},
                        raising=False)
    monkeypatch.setattr(route_settings.STATE, "lock",
                        threading.RLock(), raising=False)
    monkeypatch.setattr(route_settings.STATE, "root", tmp_path, raising=False)
    cfg = SimpleNamespace(
        profiles={"hosted-x": {"model": "m", "tier": "hosted"}},
        active_profile="local-a", auto_route_specialties=False,
        allow_subagents=False)
    monkeypatch.setattr(route_settings.STATE, "cfg", cfg, raising=False)
    monkeypatch.setattr(route_settings.STATE, "profile_availability", {},
                        raising=False)

    def _refuse(profile):
        raise mp.ModelPolicyError(
            "model policy denied dispatch: local_only, explicit_profile_refused")

    monkeypatch.setattr(jobs_mod, "switch_profile", _refuse)
    status, body = route_settings._profile_switch({}, {"profile": "hosted-x"})
    assert status == 400
    assert body["ok"] is False
    # local_only / hard invariant still refuses: no silent success.
    assert "local_only" in body["detail"]
    assert body["predispatch"] is True
    assert body["stats"]["calls"] == 0 and body["stats"]["cost"] == 0.0
    assert "0" in body["predispatch_telemetry"]
    assert body["predispatch_hint"]


def test_profile_switch_config_error_is_clean_400(monkeypatch, tmp_path):
    """The pre-existing ConfigError refusals (job running, no profile) stay
    clean 400s through the same switch call."""
    from pedacito.gui import jobs as jobs_mod
    from pedacito.gui.routes import settings as route_settings
    import threading

    monkeypatch.setattr(route_settings.STATE, "status",
                        lambda *a, **k: {}, raising=False)
    monkeypatch.setattr(route_settings.STATE, "messages_count", lambda: 0,
                        raising=False)
    monkeypatch.setattr(route_settings.STATE, "messages_snapshot", lambda: [],
                        raising=False)
    monkeypatch.setattr(route_settings, "plan_payload", lambda: {},
                        raising=False)
    monkeypatch.setattr(route_settings.STATE, "lock",
                        threading.RLock(), raising=False)
    monkeypatch.setattr(route_settings.STATE, "root", tmp_path, raising=False)
    cfg = SimpleNamespace(profiles={"x": {}}, active_profile="x",
                          auto_route_specialties=False, allow_subagents=False)
    monkeypatch.setattr(route_settings.STATE, "cfg", cfg, raising=False)
    monkeypatch.setattr(route_settings.STATE, "profile_availability", {},
                        raising=False)

    def _busy(profile):
        raise jobs_mod.ConfigError(
            "A job is running. Stop it before switching profiles.")

    monkeypatch.setattr(jobs_mod, "switch_profile", _busy)
    status, body = route_settings._profile_switch({}, {"profile": "x"})
    assert status == 400
    assert body["ok"] is False and "job is running" in body["detail"]
    assert "predispatch" not in body


# ---------------------------------------- job-wrapper exception path ----

def test_job_wrapper_attaches_predispatch_fields_for_policy_refusal():
    """The generic job-wrapper exception handlers attach predispatch /
    zeroed-stats fields for blocked-before-dispatch refusals, and nothing for
    post-dispatch failures."""
    from pedacito import model_policy as mp
    from pedacito.gui import jobs

    exc = mp.ModelPolicyError(
        "model policy denied dispatch: local_only, explicit_profile_refused")
    fields = jobs._predispatch_error_fields(
        exc, f"ModelPolicyError: {exc}")
    assert fields["predispatch"] is True
    assert fields["stats"]["calls"] == 0
    assert fields["stats"]["cost"] == 0.0
    assert "0" in fields["predispatch_telemetry"]
    assert fields["predispatch_hint"]

    # A budget refusal text (interleaved-adapted) also classifies.
    fields = jobs._predispatch_error_fields(
        RuntimeError("x"), "Strict budget ceiling refused this run: cap")
    assert fields["predispatch"] is True
    assert fields["stats"]["calls"] == 0

    # Post-dispatch failures keep their real telemetry ({} -> no pill data).
    from pedacito.llm import LLMError
    assert jobs._predispatch_error_fields(
        LLMError("HTTP 502 Bad Gateway from endpoint"),
        "HTTP 502 Bad Gateway from endpoint") == {}
    assert jobs._predispatch_error_fields(
        ValueError("connection reset by peer"), "") == {}


# -------------------------------------------------------- indicators ----

def test_state_route_policy_fields_reflect_cfg(monkeypatch):
    """`/api/state` exposes read-only model_policy_mode / explicit_profile.

    An explicit user selection is authoritative over model_policy_mode:
    balanced + explicit marker -> explicit_profile set (Explicit profile
    indicator); balanced + no marker -> dynamic routing controls."""
    from pedacito.gui.routes import jobs as route_jobs

    def _cfg(**attrs):
        base = {"model_policy_mode": "", "active_profile": "gemini-4-neon",
                "profiles": {"gemini-4-neon": {"model": "gemini-4-neon"}},
                # Defensive: the REAL server.plan_payload reads
                # STATE.cfg.auto_plan_file; give the stub cfg that field so a
                # bound _state can never AttributeError even if plan_payload
                # is not fully stubbed.
                "auto_plan_file": "PLAN.md"}
        base.update(attrs)
        return SimpleNamespace(**base)

    monkeypatch.setattr(route_jobs.STATE, "status",
                        lambda *a, **k: {"profile": "gemini-4-neon"},
                        raising=False)
    monkeypatch.setattr(route_jobs.STATE, "messages_count", lambda: 0,
                        raising=False)
    monkeypatch.setattr(route_jobs.STATE, "messages_snapshot", lambda: [],
                        raising=False)
    monkeypatch.setattr(route_jobs, "plan_payload", lambda: {}, raising=False)
    # bind_routes() rebinds route functions' __globals__ to server.py's
    # namespace, so the bound _state resolves plan_payload from THERE, not from
    # route_jobs. Patch it in the globals the function actually uses: that is
    # server's namespace once bound, or route_jobs' own dict when unbound.
    # Patching route_jobs alone misses the bound case and lets the real
    # server.plan_payload run -> it reads STATE.cfg.auto_plan_file and raises.
    monkeypatch.setitem(route_jobs._state.__globals__, "plan_payload",
                        lambda: {})
    # Belt-and-braces: with plan_path/root None the real plan_payload returns
    # the empty payload without touching cfg.auto_plan_file at all.
    monkeypatch.setattr(route_jobs.STATE, "plan_path", None, raising=False)
    monkeypatch.setattr(route_jobs.STATE, "root", None, raising=False)

    # S1 state: balanced mode + explicit gemini-4-neon -> explicit control.
    cfg = _cfg(model_policy_mode="balanced", _explicit_profile="gemini-4-neon",
               _explicit_profile_selection=True)
    monkeypatch.setattr(route_jobs.STATE, "cfg", cfg, raising=False)
    status, payload = route_jobs._state({})
    assert status == 200
    assert payload["model_policy_mode"] == "balanced"
    assert payload["explicit_profile"] == "gemini-4-neon"

    # Balanced mode with NO explicit marker -> dynamic routing controls.
    cfg = _cfg(model_policy_mode="balanced")
    monkeypatch.setattr(route_jobs.STATE, "cfg", cfg, raising=False)
    status, payload = route_jobs._state({})
    assert payload["model_policy_mode"] == "balanced"
    assert payload["explicit_profile"] == ""

    # No mode, no marker -> no dynamic label, no explicit name.
    cfg = _cfg()
    monkeypatch.setattr(route_jobs.STATE, "cfg", cfg, raising=False)
    status, payload = route_jobs._state({})
    assert payload["model_policy_mode"] == ""
    assert payload["explicit_profile"] == ""


def test_header_indicator_keys_are_localized():
    en_dyn = i18n.t("gui.header.dynamic_routing", lang="en", mode="balanced")
    assert en_dyn == "Dynamic routing: balanced"
    es_dyn = i18n.t("gui.header.dynamic_routing", lang="es", mode="balanced")
    assert es_dyn != en_dyn and "balanced" in es_dyn
    assert i18n.t("gui.header.explicit_profile", lang="en",
                  name="gemini") == "Explicit profile: gemini"
    assert "Explicit profile" in i18n.t("tui.header.explicit_profile",
                                        lang="en")
