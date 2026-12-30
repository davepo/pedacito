"""WP-9903 Slice 4D: on-demand visual debugging controls + the six Pedacito
self-hosting harness regressions.

Covers:
A. Visual debugging: viewport parsing/plumbing, origin+policy gates, union
   canary redaction (DOM/console/network/replay/outbound preview), the
   one-use consent gate (0 calls on decline/replay/mismatch/expiry), the
   backend routes, the `pdc visual` CLI, the TUI `/visual` slash command and
   a REAL Playwright responsive-defect capture+repair replay at 320x640.
B. Self-hosting regressions: the static CLI gate false-failure fix, bounded
   verification runners exempt from the idle kill, Linux sandbox git/env
   defaults + safe KEY=VAL stripping, the coordinator never ticking [x] on
   aborted tasks, synthetic-canary classification (Invariant 5 intact),
   subagent telemetry/user-stopped sessions.db persistence and the
   <profile>-high effort alias + Turn-1 multi-model delegation wiring.
C. Full 7-locale parity for every `gui.visual.*`, `gui.palette.visual_debug*`,
   `gui.menu.visual_debug*` and `tui.visual.*` key actually used by the
   shipped GUI/TUI sources.

No network egress: every browser/HTTP target is loopback or a fake double.
"""
from __future__ import annotations

import base64
import io
import json
import re
import socket
import sys
import threading
import types
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from pedacito import (  # noqa: E402
    config as config_mod,
    i18n,
    security,
    visual_debug as vd,
)
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from pedacito.visual_debug import VisualDebugDenied  # noqa: E402

LOCALES = REPO / "pedacito" / "locales"
UI_CODES = ("en", "es", "de", "fr", "ja", "pt-br", "zh")
COMMUNITY_CODES = ("fr", "de", "pt-br", "ja", "zh")
PLACEHOLDER = re.compile(r"\{([^{}]+)\}")

# A clearly synthetic, non-real canary token the union redactor recognizes
# (sk-* pattern) but that is NOT a real credential.
CANARY = "sk-canary-TESTONLY-0000000000000000"
CANARY2 = "sk-test-canary-PLACEHOLDER9876543210"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ===========================================================================
# A.1  viewport parsing + real plumbing
# ===========================================================================

def test_parse_viewport_strings_dicts_sequences_and_defaults():
    assert vd.parse_viewport("320x640") == {"width": 320, "height": 640}
    assert vd.parse_viewport("320X640") == {"width": 320, "height": 640}
    assert vd.parse_viewport(" 375 x 667 ") == {"width": 375, "height": 667}
    assert vd.parse_viewport("320\u00d7640") == {"width": 320, "height": 640}
    assert vd.parse_viewport({"width": 320, "height": 640}) == {
        "width": 320, "height": 640}
    assert vd.parse_viewport({"w": 480, "h": 900}) == {
        "width": 480, "height": 900}
    assert vd.parse_viewport((768, 1024)) == {"width": 768, "height": 1024}
    assert vd.parse_viewport(None) == {"width": 1280, "height": 800}
    assert vd.parse_viewport(None, default="375x667") == {
        "width": 375, "height": 667}
    # Whole float dimensions coerce to ints inside a mapping.
    assert vd.parse_viewport({"width": 320.0, "height": 640.0}) == {
        "width": 320, "height": 640}
    # browser.py carries its own compatible parser with the same contract.
    from pedacito import browser as browser_mod
    assert browser_mod.parse_viewport("320x640") == {
        "width": 320, "height": 640}
    assert browser_mod.parse_viewport(None) == {"width": 1280, "height": 800}


def test_parse_viewport_rejects_invalid_values():
    for bad in ("", "abc", "320", "320x", "x640", "320x640x1",
                {"width": 0, "height": 640}, {"width": 320, "height": -1},
                {"width": True, "height": 640}, (320.5, 640), "0x0",
                "10001x640", 320, 320.0, object()):
        with pytest.raises(ValueError):
            vd.parse_viewport(bad)
    with pytest.raises(ValueError):
        vd.parse_viewport({"width": 320, "height": 10001})


def test_browser_worker_gets_real_viewport_not_hardcoded(monkeypatch):
    """`browser.run(viewport=..., selector=..., extract_element=...)` must
    plumb the requested viewport through the worker argv (never a hardcoded
    1280x800) -- the Playwright worker child receives --viewport WxH."""
    from pedacito import browser as browser_mod
    captured = {}

    # Hermetic: CI "test-fast" shards ship without the browser extras, so
    # pin the backend decision and inject a fake `playwright` module WITH a
    # real __file__: `_run_playwright` then takes the subprocess-worker path
    # through the monkeypatched `proc.run` (no Playwright install needed).
    fake_playwright = types.ModuleType("playwright")
    fake_playwright.__file__ = "/fake/playwright/__init__.py"
    monkeypatch.setattr(browser_mod, "available", lambda: True)
    monkeypatch.setitem(sys.modules, "playwright", fake_playwright)

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        info = {"url": "http://127.0.0.1:9/page", "title": "t",
                "text": "", "console": [], "network_errors": []}
        return 0, browser_mod._WORKER_MARK + json.dumps(
            {"ok": True, "info": info}), False, 0.1

    monkeypatch.setattr(browser_mod.proc, "run", fake_run)
    ok, info = browser_mod.run("http://127.0.0.1:9/page",
                               viewport="320x640", selector="#wide",
                               extract_element=True, headless=True)
    assert ok is True
    cmd = captured["cmd"]
    assert "--viewport" in cmd
    assert cmd[cmd.index("--viewport") + 1] == "320x640"
    assert "--selector" in cmd
    assert cmd[cmd.index("--selector") + 1] == "#wide"
    assert "--extract-element" in cmd
    assert "1280x800" not in cmd


def test_browser_run_rejects_invalid_viewport_before_launch(monkeypatch):
    from pedacito import browser as browser_mod

    def boom(*a, **k):  # pragma: no cover - must never be reached
        raise AssertionError("browser worker launched with invalid viewport")

    monkeypatch.setattr(browser_mod.proc, "run", boom)
    ok, info = browser_mod.run("http://127.0.0.1:9/page",
                               viewport="not-a-viewport")
    assert ok is False
    assert "invalid viewport" in str(info)


# ===========================================================================
# A.2  origin / policy safety
# ===========================================================================

def test_origin_gates_loopback_allowed_external_refused():
    assert vd.check_origin_allowed("http://127.0.0.1:8123/page") == ""
    assert vd.check_origin_allowed("http://localhost:8000/page") == ""
    assert vd.origin_allowed("http://127.0.0.1:9/x") is True
    refusal = vd.check_origin_allowed("http://evil.example/page")
    assert refusal, "external origin must be refused by default"
    assert "external origin" in refusal
    assert vd.origin_allowed("http://evil.example/page") is False
    # Explicit allowlist admits the external host.
    assert vd.check_origin_allowed(
        "http://examples.com/page", allowed_hosts=["examples.com"]) == ""
    assert vd.origin_allowed(
        "https://examples.com:8443/x", allowed_hosts=("examples.com",)) is True
    # Non-http schemes never pass.
    assert vd.check_origin_allowed("file:///etc/passwd")
    assert vd.check_origin_allowed("javascript:alert(1)")


def test_capture_visual_refuses_external_origin_before_browser(monkeypatch):
    from pedacito import browser as browser_mod

    def boom(*a, **k):  # pragma: no cover - the gate must fire first
        raise AssertionError("browser launched for a refused origin")

    monkeypatch.setattr(browser_mod, "run", boom)
    result = vd.capture_visual("http://evil.example/page", selector="#x")
    assert result["ok"] is False
    assert result.get("denied") is True
    assert "external origin" in str(result.get("error"))


def test_capture_visual_refuses_redirect_to_disallowed_origin(monkeypatch):
    """A page that redirects off-loopback must be refused post-navigation
    (no captured material leaks past the pre-launch gate)."""
    from pedacito import browser as browser_mod

    calls = []

    def fake_runner(url, **kwargs):
        calls.append(url)
        # The worker "lands" on an external origin after a redirect.
        return True, {"url": "http://evil.example/final",
                      "final_url": "http://evil.example/final",
                      "title": "leak", "text": "secret material",
                      "console": [], "network_errors": [],
                      "element": {"selector": "#x", "outer_html": "<div/>",
                                  "computed_styles": {}, "bounding_box": {},
                                  "found": True}}

    monkeypatch.setattr(browser_mod, "run", fake_runner)
    # Legacy runner mode raises the typed denial.
    with pytest.raises(VisualDebugDenied):
        vd.capture_visual("http://127.0.0.1:9/page", selector="#x",
                          runner=fake_runner)
    # Default (non-runner) mode returns an honest denied result.
    result = vd.capture_visual("http://127.0.0.1:9/page", selector="#x",
                               runner=None)
    assert result["ok"] is False
    assert result.get("denied") is True
    assert "redirect" in str(result.get("error")).lower() or \
        "external origin" in str(result.get("error"))
    assert "secret material" not in json.dumps(result.to_dict())


def test_replay_gates_baseline_origin_before_browser():
    result = vd.replay_visual_capture(
        {"url": "http://evil.example/page",
         "element": {"selector": "#x", "bounding_box": {}}})
    assert result["ok"] is False
    assert result.get("denied") is True


# ===========================================================================
# A.3  union canary redaction (DOM text / outerHTML / console / network /
#      replay artifacts / outbound preview)
# ===========================================================================

def _canary_capture() -> dict:
    return {
        "url": f"http://127.0.0.1:8123/page?token={CANARY}",
        "final_url": f"http://127.0.0.1:8123/page?token={CANARY}",
        "origin": "http://127.0.0.1:8123",
        "title": f"dashboard {CANARY2}",
        "selector": "#secret-box",
        "element": {
            "selector": "#secret-box",
            "outer_html": (
                f'<div id="secret-box" data-api-key="{CANARY}">'
                f'<span>token {CANARY}</span></div>'),
            "text": f"Bearer {CANARY}",
            "computed_styles": {"color": f"{CANARY}", "width": "480px"},
            "bounding_box": {"x": 0, "y": 0, "width": 480, "height": 40},
            "found": True,
        },
        "viewport": {"width": 320, "height": 640},
        "viewport_geometry": {"width": 320, "height": 640},
        "overflow": {"horizontal": True, "vertical": False, "amount": 160,
                     "clipped": False, "metrics": {}},
        "console_errors": [f"error: fetch failed for {CANARY}"],
        "network_errors": [
            f"404 GET http://127.0.0.1:8123/asset.js?sig={CANARY2}"],
        "replay": {
            "url": f"http://127.0.0.1:8123/page?token={CANARY}",
            "viewport": {"width": 320, "height": 640},
            "selector": "#secret-box",
            "actions": [f"set-value #token {CANARY}"],
            "actions_spec": f"set-value #token {CANARY}",
            "wait": 0.5, "timeout": 20,
        },
        "screenshot": {"png_base64": "", "mime": "image/png",
                       "sha256": "", "bytes": 0, "non_blank": False,
                       "path": ""},
        "redacted": False,
        "redaction_notice": "",
    }


def test_union_redaction_scrubs_dom_console_network_and_replay():
    capture = _canary_capture()
    redacted = vd.redact_visual_capture(capture)
    blob = json.dumps(redacted, ensure_ascii=False, default=str)
    assert CANARY not in blob
    assert CANARY2 not in blob
    assert redacted["redacted"] is True
    assert redacted["redaction_notice"], "redaction notice must be set"
    # The original input is not mutated in place.
    assert CANARY in json.dumps(capture)
    # Non-sensitive capture data survives (styles/geometry untouched).
    assert redacted["element"]["computed_styles"]["width"] == "480px"
    assert redacted["viewport"] == {"width": 320, "height": 640}
    assert redacted["overflow"]["horizontal"] is True


def test_redact_visual_artifact_redacts_flat_and_nested_shapes():
    # Flat legacy CaptureArtifact shape (public __all__ container).
    artifact = vd.CaptureArtifact(
        url=f"http://127.0.0.1:8123/page?token={CANARY}",
        title=f"dash {CANARY2}",
        selector="#secret-box",
        outer_html=f'<div id="secret-box" data-k="{CANARY}">x</div>',
        computed_styles={"color": CANARY},
        console_errors=[f"error {CANARY}"],
        network_errors=[f"404 GET /a?sig={CANARY2}"],
        replay_steps=[{"url": "http://127.0.0.1:8123/p",
                       "actions": f"set-value #t {CANARY}"}])
    out = vd.redact_visual_artifact(artifact)
    blob = json.dumps(out, ensure_ascii=False, default=str)
    assert CANARY not in blob and CANARY2 not in blob
    assert out["redacted"] is True
    # Nested capture-dict shape with top-level legacy replay_steps.
    nested = {"url": f"http://127.0.0.1:9/p?k={CANARY}",
              "element": {"outer_html": f"<b>{CANARY}</b>",
                          "computed_styles": {}, "bounding_box": {}},
              "console_errors": [], "network_errors": [],
              "replay_steps": [{"actions": f"click {CANARY2}"}]}
    out2 = vd.redact_visual_artifact(nested)
    blob2 = json.dumps(out2, ensure_ascii=False, default=str)
    assert CANARY not in blob2 and CANARY2 not in blob2
    assert out2["redaction_notice"]


def test_preview_visual_outbound_redacts_payload_and_tokens():
    vd._reset_visual_outbound_tokens()
    result = vd.preview_visual_outbound(_canary_capture())
    assert result["ok"] is True
    preview = result["preview"]
    blob = json.dumps(preview, ensure_ascii=False, default=str)
    assert CANARY not in blob and CANARY2 not in blob
    assert preview["redacted"] is True
    assert preview["token"]
    assert re.fullmatch(r"[0-9a-f]{64}", preview["payload_sha256"])
    assert preview["bytes"] > 0
    assert preview["expires_at"] > preview["created_at"]
    assert preview["dispatch_mode"] == "local_artifact"
    assert result["notice"]
    # The stored server-side payload is redacted too (dispatch sends it).
    with vd._VISUAL_OUTBOUND_LOCK:
        entry = vd._VISUAL_OUTBOUND_TOKENS[preview["token"]]
    assert CANARY not in json.dumps(entry["payload"])


# ===========================================================================
# A.4  outbound consent gate: 0 calls on decline/replay/mismatch/expiry
# ===========================================================================

def _sender_spy():
    calls = []

    def sender(payload):
        calls.append(payload)
        return {"delivered": True}

    return sender, calls


def test_outbound_consent_gate_matrix():
    vd._reset_visual_outbound_tokens()
    sender, calls = _sender_spy()
    preview = vd.preview_visual_outbound(_canary_capture())
    token = preview["preview"]["token"]
    sha = preview["preview"]["payload_sha256"]

    # Missing / false / junk consent: refused BEFORE touching token or sender.
    for consent in (False, None, "", "no", "0", "off"):
        out = vd.dispatch_visual_outbound(token, consent=consent,
                                          sender=sender)
        assert out["ok"] is False
        assert out["dispatched"] is False
        assert out["calls"] == 0
        assert out["token_consumed"] is False
    assert calls == []
    # consent omitted entirely behaves as declined.
    out = vd.dispatch_visual_outbound(token, sender=sender)
    assert out["ok"] is False and out["calls"] == 0
    assert calls == []

    # Unknown token refused.
    out = vd.dispatch_visual_outbound("no-such-token", consent=True,
                                      sender=sender)
    assert out["ok"] is False and out["calls"] == 0
    assert calls == []

    # Tampered payload_sha256 refused, 0 sender calls.
    out = vd.dispatch_visual_outbound(token, consent=True,
                                      payload_sha256="deadbeef" * 8,
                                      sender=sender)
    assert out["ok"] is False and out["calls"] == 0
    assert "mismatch" in out["error"]
    assert calls == []

    # Tampered payload body refused (hash computed from the body).
    out = vd.dispatch_visual_outbound(token, consent=True,
                                      payload={"schema": "evil",
                                               "url": "http://evil.example"},
                                      sender=sender)
    assert out["ok"] is False and out["calls"] == 0
    assert calls == []

    # Valid consent: the injected sender is invoked exactly once.
    out = vd.dispatch_visual_outbound(token, consent=True,
                                      payload_sha256=sha, sender=sender)
    assert out["ok"] is True
    assert out["dispatched"] is True
    assert out["calls"] == 1
    assert out["token_consumed"] is True
    assert len(calls) == 1
    assert CANARY not in json.dumps(calls[0])

    # One-use: replaying the same token is refused with 0 further calls.
    out = vd.dispatch_visual_outbound(token, consent=True, sender=sender)
    assert out["ok"] is False
    assert out["calls"] == 0
    assert "already used" in out["error"]
    assert len(calls) == 1

    # Expired token refused (injected now beyond the 300s TTL).
    vd._reset_visual_outbound_tokens()
    preview2 = vd.preview_visual_outbound(_canary_capture(), now=1000.0)
    token2 = preview2["preview"]["token"]
    out = vd.dispatch_visual_outbound(token2, consent=True, now=1000.0 + 301,
                                      sender=sender)
    assert out["ok"] is False
    assert out["calls"] == 0
    assert "expired" in out["error"]
    assert len(calls) == 1  # no extra sender call
    vd._reset_visual_outbound_tokens()


def test_outbound_local_artifact_dispatch_writes_project_file(tmp_path):
    vd._reset_visual_outbound_tokens()
    preview = vd.preview_visual_outbound(_canary_capture())
    token = preview["preview"]["token"]
    out = vd.dispatch_visual_outbound(token, consent=True, root=tmp_path)
    assert out["ok"] is True
    assert out["mode"] == "local_artifact"
    path = Path(out["result"]["path"])
    assert path.is_file()
    assert path.parent == tmp_path / ".pedacito" / "visual_outbound"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["consent"] is True
    assert record["token"] == token
    assert record["payload_sha256"] == preview["preview"]["payload_sha256"]
    assert CANARY not in json.dumps(record)
    vd._reset_visual_outbound_tokens()


# ===========================================================================
# A.5  backend routes (/api/visual/*) through the GUI POST_ROUTES registry
# ===========================================================================

@pytest.fixture
def gui_project(tmp_path, monkeypatch):
    """An open-project GUI STATE for direct POST_ROUTES invocations."""
    from pedacito.gui import core, server
    with core.STATE.lock:
        old_root = core.STATE.root
        old_cfg = core.STATE.cfg
        core.STATE.root = tmp_path
        core.STATE.cfg = None
    yield tmp_path, server
    with core.STATE.lock:
        core.STATE.root = old_root
        core.STATE.cfg = old_cfg


def test_visual_routes_are_registered(gui_project):
    _tmp, server = gui_project
    for path in ("/api/visual/capture", "/api/visual/replay",
                 "/api/visual/outbound/preview",
                 "/api/visual/outbound/dispatch"):
        assert path in server.POST_ROUTES, path


def test_visual_capture_route_requires_project_and_url(gui_project,
                                                       monkeypatch):
    tmp, server = gui_project
    from pedacito.gui import core
    monkeypatch.setattr(vd, "capture_visual", lambda url, **kwargs: (
        vd.CaptureResult(ok=True, capture={
            "url": url, "selector": "#x",
            "viewport": {"width": 1280, "height": 800},
            "element": {"selector": "#x", "outer_html": "",
                        "computed_styles": {}, "bounding_box": {}},
            "overflow": {}, "console_errors": [], "network_errors": [],
            "screenshot": {}, "redacted": True})))
    code, body = server.POST_ROUTES["/api/visual/capture"](
        {}, {"url": "http://127.0.0.1:9/p"})
    assert code == 200 and body["ok"] is True
    with core.STATE.lock:
        core.STATE.root = None
    code, body = server.POST_ROUTES["/api/visual/capture"](
        {}, {"url": "http://127.0.0.1:9/p"})
    assert code == 400 and body["ok"] is False
    with core.STATE.lock:
        core.STATE.root = tmp
    code, body = server.POST_ROUTES["/api/visual/capture"]({}, {})
    assert code == 400 and "url" in body["detail"]


def test_visual_capture_route_success_and_denied(gui_project, monkeypatch):
    tmp, server = gui_project
    fake_capture = {
        "url": "http://127.0.0.1:9/page", "selector": "#x",
        "viewport": {"width": 320, "height": 640},
        "element": {"selector": "#x", "outer_html": "<div/>",
                    "computed_styles": {}, "bounding_box": {}},
        "overflow": {"horizontal": True, "vertical": False, "amount": 160,
                     "clipped": False, "metrics": {}},
        "console_errors": [], "network_errors": [],
        "screenshot": {"png_base64": "", "mime": "image/png", "sha256": "",
                       "bytes": 0, "non_blank": False, "path": ""},
        "redacted": True, "redaction_notice": "",
    }
    seen = {}

    def fake_capture_visual(url, **kwargs):
        seen["url"] = url
        seen.update(kwargs)
        return vd.CaptureResult(ok=True, capture=dict(fake_capture))

    monkeypatch.setattr(vd, "capture_visual", fake_capture_visual)
    code, body = server.POST_ROUTES["/api/visual/capture"](
        {}, {"url": "http://127.0.0.1:9/page", "selector": "#x",
             "viewport": "320x640"})
    assert code == 200 and body["ok"] is True
    assert body["capture"]["viewport"] == {"width": 320, "height": 640}
    assert body["capture_id"].startswith("vis_")
    assert seen["viewport"] == "320x640"
    assert seen["selector"] == "#x"

    # External origin: the route relays the typed denial as 403.
    def denied_capture(url, **kwargs):
        return vd.CaptureResult(ok=False, error="external origin refused",
                                denied=True)

    monkeypatch.setattr(vd, "capture_visual", denied_capture)
    code, body = server.POST_ROUTES["/api/visual/capture"](
        {}, {"url": "http://evil.example/page"})
    assert code == 403 and body["ok"] is False and body["denied"] is True


def test_visual_replay_and_outbound_routes(gui_project, monkeypatch):
    tmp, server = gui_project
    # --- replay: stored capture id path (monkeypatched engine) ------------
    fake_capture = {"url": "http://127.0.0.1:9/page",
                    "element": {"selector": "#x", "bounding_box": {}},
                    "viewport": {"width": 320, "height": 640},
                    "overflow": {"horizontal": True, "amount": 160,
                                 "metrics": {}},
                    "console_errors": [], "network_errors": [],
                    "screenshot": {"png_base64": "", "sha256": "",
                                   "bytes": 0, "non_blank": False,
                                   "path": ""},
                    "redacted": True}
    from pedacito.gui.routes import preview as preview_routes
    stored_id = preview_routes._visual_store_capture(fake_capture)
    replay_seen = {}

    def fake_replay(before, after=None, **kwargs):
        replay_seen["before_url"] = (before or {}).get("url")
        replay_seen["after"] = after
        return {"ok": True, "status": "resolved",
                "comparison": {"overflow_resolved": True}}

    monkeypatch.setattr(vd, "replay_visual_capture", fake_replay)
    code, body = server.POST_ROUTES["/api/visual/replay"](
        {}, {"capture_id": stored_id, "viewport": "320x640"})
    assert code == 200 and body["ok"] is True
    assert replay_seen["before_url"] == "http://127.0.0.1:9/page"
    assert replay_seen["after"] is None

    code, body = server.POST_ROUTES["/api/visual/replay"]({}, {})
    assert code == 400 and "before" in body["detail"]

    # --- outbound preview: real redaction + one-use token -----------------
    vd._reset_visual_outbound_tokens()
    code, body = server.POST_ROUTES["/api/visual/outbound/preview"](
        {}, {"capture": _canary_capture()})
    assert code == 200 and body["ok"] is True
    token = body["token"]
    preview_sha = body["payload_sha256"]
    assert token and preview_sha
    assert CANARY not in json.dumps(body)
    code, body = server.POST_ROUTES["/api/visual/outbound/preview"]({}, {})
    assert code == 400

    # --- dispatch: decline 403 with zero sends -----------------------------
    real_dispatch = vd.dispatch_visual_outbound
    sends = []

    def fake_dispatch_refused(token, **kwargs):
        sends.append((token, kwargs))
        return {"ok": False, "error": "explicit consent required",
                "dispatched": False, "calls": 0}

    monkeypatch.setattr(vd, "dispatch_visual_outbound", fake_dispatch_refused)
    code, body = server.POST_ROUTES["/api/visual/outbound/dispatch"](
        {}, {"token": token, "consent": False})
    assert code == 403 and body["ok"] is False
    assert body["dispatched"] is False and body["calls"] == 0
    assert len(sends) == 1  # exactly one (refused) gate evaluation

    # --- dispatch: consent 200 + local artifact under the project ---------
    monkeypatch.setattr(vd, "dispatch_visual_outbound", real_dispatch)
    code, body = server.POST_ROUTES["/api/visual/outbound/dispatch"](
        {}, {"token": token, "consent": True,
             "payload_sha256": preview_sha})
    assert code == 200 and body["ok"] is True
    art = Path(body["result"]["path"])
    assert art.is_file()
    assert art.parent == tmp / ".pedacito" / "visual_outbound"
    assert CANARY not in art.read_text(encoding="utf-8")
    vd._reset_visual_outbound_tokens()


# ===========================================================================
# A.6  CLI `pdc visual capture|replay`
# ===========================================================================

def test_visual_cli_registered_and_light():
    from pedacito.cli import registry
    assert registry.COMMAND_HANDLERS["visual"] == ("cmd_tools", "_cmd_visual")
    assert "visual" in registry.LIGHT_COMMANDS
    from pedacito.cli.cmd_tools import _cmd_visual
    assert callable(_cmd_visual)


def test_visual_cli_parser_capture_and_replay():
    from pedacito.cli import build_parser
    parser = build_parser()
    ns = parser.parse_args([
        "visual", "capture", "http://127.0.0.1:9/page",
        "--selector", "#app", "--viewport", "320x640", "--json"])
    assert ns.cmd == "visual"
    assert ns.visual_action == "capture"
    assert ns.url == "http://127.0.0.1:9/page"
    assert ns.viewport == "320x640"
    # The --selector alias lands on the same attribute the handler reads.
    assert ns.selector == "#app"
    ns2 = parser.parse_args([
        "visual", "capture", "http://127.0.0.1:9/page", "#pos-selector"])
    assert ns2.selector == "#pos-selector"
    ns3 = parser.parse_args(["visual", "replay", "cap.json",
                             "--viewport", "375x667"])
    assert ns3.visual_action == "replay"
    assert ns3.capture_json == "cap.json"
    assert ns3.viewport == "375x667"
    with pytest.raises(SystemExit):
        parser.parse_args(["visual"])  # action required


def test_visual_cli_capture_handler_mocked(tmp_path, monkeypatch, capsys):
    from pedacito.cli import build_parser
    from pedacito.cli import cmd_tools
    parser = build_parser()
    ns = parser.parse_args([
        "visual", "capture", "http://127.0.0.1:9/page", "--selector", "#wide",
        "--viewport", "320x640", "--root", str(tmp_path), "--save", "cap.json",
        "--json"])
    monkeypatch.setattr(cmd_tools, "_light_config",
                        lambda args: config_mod.Config())
    seen = {}

    def fake_capture(url, **kwargs):
        seen["url"] = url
        seen.update(kwargs)
        capture = {"url": url, "selector": "#wide",
                   "viewport": {"width": 320, "height": 640},
                   "element": {"selector": "#wide", "outer_html": "<div/>",
                               "computed_styles": {}, "bounding_box": {}},
                   "overflow": {"horizontal": True, "vertical": False,
                                "amount": 160, "clipped": False,
                                "metrics": {}},
                   "console_errors": [], "network_errors": [],
                   "screenshot": {"path": "", "sha256": "", "bytes": 0,
                                  "non_blank": False, "png_base64": ""},
                   "redacted": True, "redaction_notice": ""}
        return vd.CaptureResult(ok=True, capture=capture)

    monkeypatch.setattr(vd, "capture_visual", fake_capture)
    rc = cmd_tools._cmd_visual(ns)
    out = capsys.readouterr().out
    assert rc == 0
    assert seen["viewport"] == {"width": 320, "height": 640}
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["capture"]["viewport"] == {"width": 320, "height": 640}
    saved = tmp_path / "cap.json"
    assert saved.is_file()
    assert json.loads(saved.read_text(encoding="utf-8"))["viewport"] == {
        "width": 320, "height": 640}


def test_visual_cli_invalid_viewport_exits_2(tmp_path, monkeypatch, capsys):
    from pedacito.cli import build_parser
    from pedacito.cli import cmd_tools
    parser = build_parser()
    ns = parser.parse_args(["visual", "capture", "http://127.0.0.1:9/page",
                           "--viewport", "banana", "--root", str(tmp_path)])
    monkeypatch.setattr(cmd_tools, "_light_config",
                        lambda args: config_mod.Config())
    rc = cmd_tools._cmd_visual(ns)
    assert rc == 2
    assert "viewport" in capsys.readouterr().err


def test_visual_cli_replay_compare_mode_no_browser(tmp_path, monkeypatch,
                                                   capsys):
    from pedacito.cli import build_parser
    from pedacito.cli import cmd_tools
    before = {"url": "http://127.0.0.1:9/page",
              "element": {"selector": "#wide",
                          "bounding_box": {"x": 0, "y": 0, "width": 480,
                                           "height": 40}},
              "viewport": {"width": 320, "height": 640},
              "overflow": {"horizontal": True, "vertical": False,
                           "amount": 160, "clipped": False, "metrics": {}},
              "console_errors": [], "network_errors": [],
              "screenshot": {"png_base64": "", "sha256": "", "bytes": 0,
                             "non_blank": False, "path": ""},
              "redacted": True}
    after = json.loads(json.dumps(before))
    after["overflow"] = {"horizontal": False, "vertical": False, "amount": 0,
                         "clipped": False, "metrics": {}}
    after["element"]["bounding_box"] = {"x": 0, "y": 0, "width": 320,
                                        "height": 40}
    (tmp_path / "before.json").write_text(json.dumps(before), encoding="utf-8")
    (tmp_path / "after.json").write_text(json.dumps(after), encoding="utf-8")
    parser = build_parser()
    ns = parser.parse_args(["visual", "replay", str(tmp_path / "before.json"),
                            "--after", str(tmp_path / "after.json"),
                            "--root", str(tmp_path), "--json"])
    monkeypatch.setattr(cmd_tools, "_light_config",
                        lambda args: config_mod.Config())
    # The compare path must never launch a browser.
    def boom(*a, **k):  # pragma: no cover
        raise AssertionError("replay compare launched a browser")

    monkeypatch.setattr(vd, "capture_visual", boom)
    rc = cmd_tools._cmd_visual(ns)
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["comparison"]["overflow_resolved"] is True
    assert "overflow" in payload["changed_areas"]


# ===========================================================================
# A.7  TUI /visual slash command
# ===========================================================================

def _tui_session(tmp_path, *, lang="en"):
    from pedacito import tui
    stdout = io.StringIO()
    session = tui.TuiSession(
        tmp_path, config_mod.Config(), headless=True, stdin=io.StringIO(""),
        stdout=stdout, width=110, height=30, lang=lang)
    # Deterministic headless worker: run `work` inline and hand the holder
    # back exactly like the real runner's blocking join does.
    session._run_in_worker = lambda work: {"result": work(), "error": None,
                                           "done": True, "cancelled": False}
    return session, stdout


def _drive_tui(tmp_path, commands, *, lang="en"):
    session, stdout = _tui_session(tmp_path, lang=lang)
    try:
        for line in commands:
            session.handle_line(line)
            session._redraw(force=True)
    finally:
        session.close()
        i18n.set_current_lang("en")
    return stdout.getvalue()


def test_tui_visual_slash_command_registered():
    from pedacito.tui import common
    assert "/visual" in common._SLASH_COMMANDS


def test_tui_visual_help_and_usage(tmp_path):
    text = _drive_tui(tmp_path, ["/visual", "/visual help"])
    assert "/visual capture URL" in text
    assert "/visual send [TOKEN] --consent" in text
    # Unknown subcommand shows usage, not a crash.
    text2 = _drive_tui(tmp_path, ["/visual bogus"])
    assert "/visual capture URL" in text2


def test_tui_visual_help_spanish(tmp_path):
    text = _drive_tui(tmp_path, ["/visual help"], lang="es")
    assert "Uso:" in text
    assert "Depuraci\u00f3n visual" in text


def test_tui_visual_capture_replay_send(tmp_path, monkeypatch):
    from pedacito import visual_debug as vdm

    capture = {
        "url": "http://127.0.0.1:9/page", "final_url": "http://127.0.0.1:9/page",
        "selector": "#wide",
        "viewport": {"width": 320, "height": 640},
        "element": {"selector": "#wide",
                    "bounding_box": {"x": 0, "y": 0, "width": 480,
                                     "height": 40}},
        "overflow": {"horizontal": True, "vertical": False, "amount": 160,
                     "clipped": False, "metrics": {}},
        "console_errors": [], "network_errors": [],
        "screenshot": {"path": "", "sha256": "abc123", "bytes": 0,
                       "non_blank": True, "png_base64": ""},
        "redacted": True, "redaction_notice": "redacted for test",
    }
    seen = {}

    def fake_capture(url, **kwargs):
        seen["capture"] = (url, kwargs)
        return {"ok": True, "capture": capture}

    def fake_replay(payload, after=None, **kwargs):
        seen["replay"] = (payload, kwargs)
        return {"ok": True, "status": "resolved",
                "comparison": {"overflow_resolved": True,
                               "geometry": {"changed": True},
                               "overflow": {"before": {"horizontal": True},
                                            "after": {"horizontal": False}}},
                "before": capture, "after": capture}

    dispatch_calls = []

    def fake_dispatch(token, **kwargs):
        dispatch_calls.append((token, kwargs))
        return {"ok": True, "dispatched": True, "calls": 1}

    monkeypatch.setattr(vdm, "capture_visual", fake_capture)
    monkeypatch.setattr(vdm, "replay_visual_capture", fake_replay)
    monkeypatch.setattr(vdm, "dispatch_visual_outbound", fake_dispatch)

    text = _drive_tui(tmp_path, [
        "/visual capture http://127.0.0.1:9/page --selector #wide "
        "--viewport 320x640",
        "/visual replay",
        "/visual send tok123",                    # no --consent: refused
    ])
    # capture ran with the parsed real viewport
    url, kwargs = seen["capture"]
    assert url == "http://127.0.0.1:9/page"
    assert kwargs["viewport"] == {"width": 320, "height": 640}
    assert kwargs["selector"] == "#wide"
    assert "Captured http://127.0.0.1:9/page" in text
    # replay reused the stored last capture (the full result is stored).
    replay_payload, replay_kwargs = seen["replay"]
    assert replay_payload.get("capture") is capture
    assert "overflow_resolved: yes" in text
    # decline made ZERO dispatch calls.
    assert "Declined" in text and "Consent required" in text
    assert dispatch_calls == []

    # Explicit consent dispatches exactly once.
    text2 = _drive_tui(tmp_path, ["/visual send tok123 --consent"])
    assert len(dispatch_calls) == 1
    assert dispatch_calls[0][0] == "tok123"
    assert dispatch_calls[0][1]["consent"] is True
    assert "Dispatched with explicit consent (token tok123)" in text2


def test_tui_visual_capture_failure_reports_honestly(tmp_path, monkeypatch):
    from pedacito import visual_debug as vdm

    def fake_capture(url, **kwargs):
        return {"ok": False, "error": "external origin refused",
                "denied": True}

    monkeypatch.setattr(vdm, "capture_visual", fake_capture)
    text = _drive_tui(tmp_path, [
        "/visual capture http://evil.example/page --selector #x"])
    assert "Visual capture failed" in text
    assert "external origin refused" in text


# ===========================================================================
# A.8  REAL Playwright responsive defect replay at 320x640
# ===========================================================================

BROKEN_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Responsive defect</title>
<style>
  html, body { margin: 0; padding: 0; }
  #wide { width: 480px; height: 120px; background: #1450a0; color: #fff;
          font: 16px monospace; overflow: hidden; }
</style></head>
<body>
  <div id="wide">FIXED-WIDTH PANEL token=__CANARY__</div>
  <img src="/missing-asset?sig=__CANARY2__" alt="">
  <script>console.error("panel auth failed for __CANARY__");</script>
</body></html>
"""

REPAIRED_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Responsive defect</title>
<style>
  html, body { margin: 0; padding: 0; }
  #wide { width: 100%; max-width: 100%; box-sizing: border-box;
          height: 120px; background: #1450a0; color: #fff;
          font: 16px monospace; }
</style></head>
<body>
  <div id="wide">FIXED-WIDTH PANEL token=__CANARY__</div>
  <img src="/missing-asset?sig=__CANARY2__" alt="">
</body></html>
"""


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return False
    try:
        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(headless=True)
            browser.close()
        finally:
            pw.stop()
        return True
    except Exception:
        return False


requires_chromium = pytest.mark.skipif(
    not _chromium_available(),
    reason="Playwright/Chromium browser not available in this environment")


@requires_chromium
def test_real_playwright_responsive_defect_capture_and_replay(tmp_path):
    """Real Chromium: a 480px fixed element overflows at a 320x640 viewport;
    capture proves the requested viewport really rendered, then the CSS
    repair + replay proves the overflow resolved with non-blank PNGs."""
    site = tmp_path / "site"
    site.mkdir()
    page_file = site / "page.html"
    page_file.write_text(
        BROKEN_PAGE.replace("__CANARY__", CANARY)
        .replace("__CANARY2__", CANARY2), encoding="utf-8")

    port = _free_port()
    handler = partial(SimpleHTTPRequestHandler, directory=str(site))
    httpd = LocalHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/page.html"
    try:
        # --- BEFORE: capture at the requested mobile viewport -------------
        result = vd.capture_visual(url, selector="#wide",
                                   viewport="320x640", root=tmp_path,
                                   wait=0.3, timeout=30)
        assert result["ok"] is True, result.get("error")
        capture = result["capture"]
        assert capture["viewport"] == {"width": 320, "height": 640}
        geometry = capture.get("viewport_geometry") or {}
        assert geometry.get("inner_width") == 320, \
            "the page must really render at 320px, not a hardcoded default"
        overflow = capture.get("overflow") or {}
        assert overflow.get("horizontal") is True
        assert int(overflow.get("amount") or 0) >= 100
        shot = capture.get("screenshot") or {}
        assert shot.get("non_blank") is True
        png = base64.b64decode(shot.get("png_base64") or "")
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        assert shot.get("sha256")
        # The union redactor scrubbed the synthetic canaries end-to-end.
        blob = json.dumps(capture, ensure_ascii=False, default=str)
        assert CANARY not in blob and CANARY2 not in blob
        assert capture.get("redaction_notice")
        # Console error from the page was captured (and redacted).
        assert any("panel auth failed" in e
                   for e in capture.get("console_errors") or [])
        # The 404 asset produced a network error entry (redacted).
        assert any("missing-asset" in e
                   for e in capture.get("network_errors") or [])

        # --- REPAIR: swap in the responsive CSS ----------------------------
        page_file.write_text(
            REPAIRED_PAGE.replace("__CANARY__", CANARY)
            .replace("__CANARY2__", CANARY2), encoding="utf-8")

        # --- AFTER: replay the same capture step ---------------------------
        replay = vd.replay_visual_capture(result, root=tmp_path,
                                          wait=0.3, timeout=30)
        assert replay.get("ok") is True, replay.get("error")
        comparison = replay.get("comparison") or {}
        assert comparison.get("overflow_resolved") is True
        ov = comparison.get("overflow") or {}
        assert ov.get("before", {}).get("horizontal") is True
        assert ov.get("after", {}).get("horizontal") is False
        shots = comparison.get("screenshots") or {}
        assert shots.get("before_non_blank") is True
        assert shots.get("after_non_blank") is True
        assert shots.get("before_sha256") and shots.get("after_sha256")
        assert shots.get("changed") is True
        before_png = base64.b64decode(shots.get("before_png_base64") or "")
        after_png = base64.b64decode(shots.get("after_png_base64") or "")
        assert before_png[:8] == b"\x89PNG\r\n\x1a\n"
        assert after_png[:8] == b"\x89PNG\r\n\x1a\n"
        assert replay.get("replayed") is True
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


# ===========================================================================
# B.1  static CLI gate: bare filenames / package modules never false-fail
# ===========================================================================

def test_cli_gate_bare_browser_py_never_false_fails(tmp_path):
    from pedacito.loop import answer as answer_mod
    (tmp_path / "pedacito").mkdir()
    (tmp_path / "pedacito" / "browser.py").write_text(
        "def run(url, *, actions='', wait=3.0):\n"
        "    return True, {}\n", encoding="utf-8")
    task = ("Keep the CLI behavior working: the `browser.py` script referenced "
            "in the docs must still run after editing pedacito/browser.py; "
            "the CLI command prints usage.")
    files = ["pedacito/browser.py"]
    failures = answer_mod.validate_requested_cli_behavior(
        tmp_path, task, files, cfg=config_mod.Config())
    assert failures == []
    assert not any("does not exist after the edit" in p for _f, p in failures)


def test_cli_gate_static_js_css_json_assets_skipped(tmp_path):
    from pedacito.loop import answer as answer_mod
    view_dir = tmp_path / "pedacito" / "gui" / "static" / "views"
    view_dir.mkdir(parents=True)
    (view_dir / "visual_debug.js").write_text(
        "export function openVisualDebugModal() {}\n", encoding="utf-8")
    task = ("The CLI assets `views/visual_debug.js` and `styles/app.css` and "
            "`locales/en.json` must keep loading; the CLI command prints usage.")
    files = ["pedacito/gui/static/views/visual_debug.js"]
    failures = answer_mod.validate_requested_cli_behavior(
        tmp_path, task, files, cfg=config_mod.Config())
    assert failures == []


def test_cli_gate_missing_standalone_cli_script_still_fails(tmp_path):
    from pedacito.loop import answer as answer_mod
    tools = tmp_path / "tools"
    tools.mkdir()
    script = tools / "mycli.py"
    script.write_text(
        "import argparse\n"
        "def main():\n"
        "    argparse.ArgumentParser()\n"
        "if __name__ == '__main__':\n"
        "    main()\n", encoding="utf-8")
    task = "Run `python tools/mycli.py --help` after the edit; the CLI must print help."
    script.unlink()  # the edit deleted the genuine standalone CLI script
    failures = answer_mod.validate_requested_cli_behavior(
        tmp_path, task, ["tools/mycli.py"], cfg=config_mod.Config())
    assert len(failures) == 1
    rel, problem = failures[0]
    assert rel == "tools/mycli.py"
    assert "does not exist after the edit" in problem


def test_cli_gate_package_library_classification():
    from pedacito.loop import answer as answer_mod
    assert answer_mod._is_package_library_script("pedacito/browser.py")
    assert answer_mod._is_package_library_script(
        "pedacito/gui/routes/preview.py")
    assert not answer_mod._is_package_library_script("pedacito/__main__.py")
    assert not answer_mod._is_package_library_script("tools/run.py")
    assert not answer_mod._is_package_library_script("views/app.js")
    assert not answer_mod._is_package_library_script("")
    # A genuine standalone CLI script (main guard) is still recognized even
    # outside the package; a library module with CLI-ish prose is not.
    genuine = "import argparse\nif __name__ == '__main__':\n    argparse.ArgumentParser()\n"
    assert answer_mod._is_genuine_cli_script(
        Path("/nowhere"), "tools/x.py", genuine)
    assert not answer_mod._is_genuine_cli_script(
        Path("/nowhere"), "pedacito/browser.py", genuine)
    assert not answer_mod._is_genuine_cli_script(
        Path("/nowhere"), "views/x.js", "export const x = 1;\n")


# ===========================================================================
# B.2  bounded verification runners exempt from the idle kill
# ===========================================================================

@pytest.mark.parametrize("cmd,argv,expected", [
    ("bash scripts/run_local_full_pytest.sh --prepush",
     ["bash", "scripts/run_local_full_pytest.sh", "--prepush"], True),
    ("scripts/run_local_full_pytest.sh --prepush",
     ["scripts/run_local_full_pytest.sh", "--prepush"], True),
    ("pytest -q", ["pytest", "-q"], True),
    ("python -m pytest -q", ["python", "-m", "pytest", "-q"], True),
    ("python3.12 -m pytest", ["python3.12", "-m", "pytest"], True),
    ("python -m unittest discover", ["python", "-m", "unittest", "discover"],
     True),
    ("ruff check .", ["ruff", "check", "."], True),
    ("python scripts/quality_gate.py",
     ["python", "scripts/quality_gate.py"], True),
    ("python ci_preflight.py", ["python", "ci_preflight.py"], True),
    ("node --check app.js", ["node", "--check", "app.js"], True),
    # Dev servers and long-lived processes keep the idle kill.
    ("npm run dev", ["npm", "run", "dev"], False),
    ("python -m http.server 8080",
     ["python", "-m", "http.server", "8080"], False),
    ("flask run", ["flask", "run"], False),
    ("python app.py", ["python", "app.py"], False),
    ("node server.js", ["node", "server.js"], False),
    ("python -m mypackage.cli", ["python", "-m", "mypackage.cli"], False),
    ("", [], False),
])
def test_is_bounded_verification_command(cmd, argv, expected):
    from pedacito.tools import execution
    assert execution._is_bounded_verification_command(cmd, argv) is expected


def _run_tool_run(monkeypatch, tmp_path, command, *, box=""):
    """Drive execution.tool_run far enough to observe the idle_timeout and
    env handed to proc.run, with every approval/sandbox layer stubbed."""
    from pedacito.tools import execution
    cfg = config_mod.Config()
    cfg.allow_shell = True
    captured = {}

    def fake_approve(cfg_, cmd_, root, **kw):
        argv, _env = execution._strip_safe_env_prefix(
            execution._split_command(cmd_))
        return argv, ""

    monkeypatch.setattr(execution, "_approve_command", fake_approve)
    monkeypatch.setattr(execution.security,
                        "approve_local_service_command",
                        lambda cfg_, root, argv, cmd: ((), ""))
    monkeypatch.setattr(execution.security,
                        "select_command_external_rw_paths",
                        lambda argv, roots, cwd=None: ())
    monkeypatch.setattr(execution.sandbox, "wrap",
                        lambda argv, cfg_, root, **kw: (argv, box))
    from pedacito import confinement as _confinement_mod
    monkeypatch.setattr(_confinement_mod, "is_strict_context",
                        lambda cfg_: False)

    def fake_proc_run(run_argv, **kwargs):
        captured["argv"] = list(run_argv)
        captured.update(kwargs)
        return 0, "ok", False, 0.1

    monkeypatch.setattr(execution.proc, "run", fake_proc_run)
    index = types.SimpleNamespace(root=tmp_path)
    out = execution.tool_run(index, cfg, command)
    assert isinstance(out, str)
    return captured


def test_tool_run_bounded_runners_get_idle_timeout_zero(monkeypatch,
                                                        tmp_path):
    for cmd in ("python -m pytest -q", "pytest", "ruff check .",
                "bash scripts/run_local_full_pytest.sh --prepush",
                "node --check app.js"):
        captured = _run_tool_run(monkeypatch, tmp_path, cmd)
        assert captured["idle_timeout"] == 0, cmd


def test_tool_run_dev_servers_keep_idle_kill(monkeypatch, tmp_path):
    cfg_default_idle = config_mod.Config().shell_idle_seconds
    assert cfg_default_idle == 10
    for cmd in ("python -m http.server 8080", "npm run dev", "flask run"):
        captured = _run_tool_run(monkeypatch, tmp_path, cmd)
        assert captured["idle_timeout"] == cfg_default_idle, cmd


def test_tool_run_strips_safe_env_prefix_and_injects_git_defaults(
        monkeypatch, tmp_path):
    # Safe KEY=VAL prefixes are environment, never argv[0] for execvp.
    captured = _run_tool_run(
        monkeypatch, tmp_path,
        "PYTHONIOENCODING=cp1252 python -m pytest -q", box="sandbox")
    assert captured["argv"] == ["python", "-m", "pytest", "-q"]
    assert captured["env"].get("PYTHONIOENCODING") == "cp1252"
    # Linux sandboxed commands get the git env defaults; other platforms do
    # not inject them (production gates on sys.platform.startswith("linux")).
    if sys.platform.startswith("linux"):
        assert captured["env"].get("GIT_CONFIG_NOSYSTEM") == "1"
        assert captured["env"].get("GIT_CONFIG_GLOBAL") == "/dev/null"
    # An explicit safe prefix wins over the sandbox default.
    captured2 = _run_tool_run(
        monkeypatch, tmp_path,
        "GIT_CONFIG_GLOBAL=/custom/gitconfig git status --porcelain",
        box="sandbox")
    assert captured2["argv"] == ["git", "status", "--porcelain"]
    assert captured2["env"].get("GIT_CONFIG_GLOBAL") == "/custom/gitconfig"
    if sys.platform.startswith("linux"):
        assert captured2["env"].get("GIT_CONFIG_NOSYSTEM") == "1"


# ===========================================================================
# B.3  Linux sandbox git env defaults + KEY=VAL parsing
# ===========================================================================

def test_strip_safe_env_prefix_allowlist():
    from pedacito.tools import execution
    argv, env = execution._strip_safe_env_prefix([
        "PYTHONIOENCODING=cp1252", "GIT_CONFIG_GLOBAL=/dev/null",
        "git", "status", "--porcelain"])
    assert argv == ["git", "status", "--porcelain"]
    assert env == {"PYTHONIOENCODING": "cp1252",
                   "GIT_CONFIG_GLOBAL": "/dev/null"}
    # Unsafe / secret-exfil keys are NEVER stripped: they stay in argv so
    # PolicyEngine/allowlist validation still sees the real command.
    for unsafe in ("LD_PRELOAD=/tmp/evil.so pytest",
                   "PYTHONPATH=/tmp/evil python -m pytest",
                   "PATH=/tmp/evil pytest",
                   "API_SECRET_KEY=abc pytest",
                   "NODE_OPTIONS=--require /tmp/x pytest"):
        head, _env = unsafe.split(" ", 1)
        argv2, env2 = execution._strip_safe_env_prefix([head, *_env.split()])
        assert argv2[0] == head, unsafe
        assert env2 == {}


def test_sandbox_git_env_defaults_and_explicit_wins():
    from pedacito.tools import execution
    env = execution._sandbox_git_env_defaults({}, None)
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    # Explicit per-command env wins (tool_run merges cmd_env into env first,
    # then calls the defaults helper -- mirror that contract here).
    cmd_env = {"GIT_CONFIG_GLOBAL": "/custom"}
    env2 = execution._sandbox_git_env_defaults(dict(cmd_env), cmd_env)
    assert env2["GIT_CONFIG_GLOBAL"] == "/custom"
    assert env2["GIT_CONFIG_NOSYSTEM"] == "1"
    # Ambient user values win over the defaults.
    import os as _os
    old = _os.environ.get("GIT_CONFIG_NOSYSTEM")
    _os.environ["GIT_CONFIG_NOSYSTEM"] = "0"
    try:
        env3 = execution._sandbox_git_env_defaults({}, None)
        assert env3["GIT_CONFIG_NOSYSTEM"] == "0"
    finally:
        if old is None:
            _os.environ.pop("GIT_CONFIG_NOSYSTEM", None)
        else:
            _os.environ["GIT_CONFIG_NOSYSTEM"] = old


def test_sandbox_linux_main_injects_git_defaults(monkeypatch):
    from pedacito import sandbox_linux
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)

    class _Stop(Exception):
        pass

    def _boom(argv):
        raise _Stop()

    monkeypatch.setattr(sandbox_linux, "_parse_argv", _boom)
    import os
    with pytest.raises(_Stop):
        sandbox_linux.main(["--mode", "read-only"])
    assert os.environ.get("GIT_CONFIG_NOSYSTEM") == "1"
    assert os.environ.get("GIT_CONFIG_GLOBAL") == "/dev/null"


def test_sandbox_git_commands_succeed_with_defaults_env(tmp_path):
    """git itself works with the injected defaults even when a global config
    is unreadable (the Landlock ~/.gitconfig permission-denied failure)."""
    import os
    import subprocess
    env = dict(os.environ)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["HOME"] = str(tmp_path)
    (tmp_path / ".gitconfig").write_text("[user]\n\tname = x\n",
                                         encoding="utf-8")
    try:
        os.chmod(tmp_path / ".gitconfig", 0o000)
    except OSError:
        pytest.skip("cannot make .gitconfig unreadable in this environment")
    try:
        rc = subprocess.run(["git", "status", "--porcelain"], cwd=str(tmp_path),
                            env=env, capture_output=True, timeout=20)
        assert rc.returncode in (0, 128)  # 128 only if not a repo; no config
        # The real check: git does not fail with the config permission error.
        assert b"Permission denied" not in rc.stderr
        rc2 = subprocess.run(["git", "worktree", "list"], cwd=str(tmp_path),
                             env=env, capture_output=True, timeout=20)
        assert b"Permission denied" not in rc2.stderr
    finally:
        try:
            os.chmod(tmp_path / ".gitconfig", 0o644)
        except OSError:
            pass


# ===========================================================================
# B.4  coordinator never ticks [x] on failed/aborted tasks
# ===========================================================================

def _coordinator_cfg():
    cfg = config_mod.Config()
    cfg.log_sessions = cfg.log_events = False
    cfg.static_gate = cfg.frontend_contracts = cfg.interface_lock = False
    cfg.use_memory = cfg.backup = False
    return cfg


def _drive_coordinator(tmp_path, monkeypatch, make_result, tasks=("task A",)):
    from pedacito import loop as loop_mod
    plan_path = tmp_path / "PLAN.md"
    loop_mod.write_plan(plan_path, "goal", list(tasks))
    idx = types.SimpleNamespace(root=tmp_path)
    (tmp_path / "a.py").write_text("GOOD = 1\n", encoding="utf-8")

    def fake_run_task(root, cfg_, client, agent, idx_, task, apply=True,
                      review=False, answer_system=None, is_repair=False):
        return make_result(idx_, task)

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)
    code = loop_mod.run_loop(tmp_path, _coordinator_cfg(), None, idx,
                             plan_path, apply=True, stop_on_fail=False)
    return code, plan_path.read_text(encoding="utf-8")


def _ok_result(idx, task, **kw):
    from pedacito import loop as loop_mod
    from pedacito.edits import Result
    defaults = dict(tests_ok=True, tests_preexisting_only=False, findings=[],
                    applied=True, changed=["a.py"],
                    results=[Result(True, "a.py", "applied")])
    defaults.update(kw)
    return loop_mod.TaskResult(
        defaults["results"], "done", defaults["applied"],
        defaults["changed"], idx, tests_ok=defaults["tests_ok"],
        tests_preexisting_only=defaults["tests_preexisting_only"],
        findings=defaults["findings"], ok=defaults.get("ok"))


def test_coordinator_ticks_successful_task_done(tmp_path, monkeypatch):
    _code, plan_text = _drive_coordinator(
        tmp_path, monkeypatch, lambda idx, task: _ok_result(idx, task))
    assert "[x] task A" in plan_text
    assert "[!] task A" not in plan_text


def test_coordinator_never_ticks_done_on_ok_false(tmp_path, monkeypatch):
    def make(idx, task):
        from pedacito import loop as loop_mod
        return loop_mod.TaskResult([], "refused", False, [], idx, ok=False)

    _code, plan_text = _drive_coordinator(tmp_path, monkeypatch, make)
    assert "[x] task A" not in plan_text
    assert "[!] task A" in plan_text


def test_coordinator_never_ticks_done_on_secret_scanner_abort(
        tmp_path, monkeypatch):
    def make(idx, task):
        from pedacito import loop as loop_mod
        tr = loop_mod.TaskResult([], "abort", False, [], idx, ok=None)
        tr.terminal_error = ("Secrets were detected in the outbound prompt; "
                             "the request was blocked")
        return tr

    _code, plan_text = _drive_coordinator(tmp_path, monkeypatch, make)
    assert "[x] task A" not in plan_text
    assert "[!] task A" in plan_text


def test_coordinator_never_ticks_done_on_token_cap_incomplete(
        tmp_path, monkeypatch):
    def make(idx, task):
        from pedacito import loop as loop_mod
        return loop_mod.TaskResult(
            [], "partial edits", False, [], idx, ok=None,
            budget_hit=True,
            budget_reason="max_task_completion_tokens reached")

    _code, plan_text = _drive_coordinator(tmp_path, monkeypatch, make)
    assert "[x] task A" not in plan_text
    assert "[!] task A" in plan_text


# ===========================================================================
# B.5  synthetic canary classification (Invariant 5 intact) + outbound guard
# ===========================================================================

def test_synthetic_canary_classifier():
    def finding(secret, start=0):
        return types.SimpleNamespace(secret=secret, raw_match=secret,
                                     start=start, fingerprint="fp")

    # Explicit synthetic markers inside the token -> synthetic.
    assert security.is_synthetic_canary_finding(
        finding("sk-test-canary-AbCdEf123456"), "unrelated",
        test_context=False)
    assert security.is_synthetic_canary_finding(
        finding("AKIAIOSFODNN7EXAMPLE"), "", test_context=False)
    # A real provider-shaped token WITHOUT any synthetic marker is never
    # synthetic -- even inside a test-file context (Invariant 5).
    real = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    assert not security.is_synthetic_canary_finding(
        finding(real), f"pytest tests/test_x.py asserts {real}",
        test_context=True)
    assert not security.is_synthetic_canary_finding(
        finding(real), "deploy this key to production", test_context=False)
    # Placeholder padding in a test context is synthetic.
    padded = "sk-" + "a" * 40
    assert security.is_synthetic_canary_finding(
        finding(padded), "tests/test_redaction.py fixture", test_context=True)
    assert not security.is_synthetic_canary_finding(
        finding(padded), "production deploy", test_context=False)


def test_redact_messages_only_findings_restriction():
    real = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    synth = "sk-test-canary-PLACEHOLDER9876543210"
    messages = [{"role": "user",
                 "content": f"canary {synth} and real {real}"}]
    # Scan through the same message scanner the outbound guard uses, so the
    # fingerprints match what redact_messages recomputes internally.
    findings = security.scan_messages_for_secrets(messages, None)
    assert len(findings) >= 2
    body = messages[0]["content"]
    synth_fps = {f.fingerprint for f in findings
                 if f.secret == synth
                 and security.is_synthetic_canary_finding(f, body,
                                                          test_context=True)}
    assert synth_fps, "the synthetic canary must classify as synthetic"
    redacted, count, _found = security.redact_messages(
        messages, None,
        only_findings=[f for f in findings if f.fingerprint in synth_fps])
    assert count == 1
    assert synth not in redacted[0]["content"]
    # The real credential stays untouched when only the canary is redacted.
    assert real in redacted[0]["content"]


def _outbound_client():
    from pedacito.llm import LLMClient
    cfg = config_mod.Config()
    cfg.base_url = "https://api.openai.com/v1"
    cfg.model = "gpt-test"
    return LLMClient(cfg)


def test_outbound_guard_auto_redacts_synthetic_canary_only():
    client = _outbound_client()
    messages = [{"role": "user",
                 "content": f"test fixture: use {CANARY} in tests/test_x.py"}]
    payload = client._apply_outbound_guard({"messages": messages})
    text = payload["messages"][0]["content"]
    assert CANARY not in text
    assert "REDACTED" in text.upper() or "[REDACTED]" in text


def test_outbound_guard_blocks_real_secret_with_broker(monkeypatch):
    client = _outbound_client()
    real = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    messages = [{"role": "user",
                 "content": f"deploy with {real} to production"}]
    monkeypatch.setattr(security, "permission_broker_active", lambda: True)
    from pedacito.llm.errors import SecretConfirmationRequired
    with pytest.raises(SecretConfirmationRequired):
        client._apply_outbound_guard({"messages": messages})


def test_outbound_guard_noninteractive_warn_redacts_real_secret(monkeypatch):
    client = _outbound_client()
    real = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    messages = [{"role": "user",
                 "content": f"deploy with {real} to production"}]
    monkeypatch.setattr(security, "permission_broker_active", lambda: False)
    payload = client._apply_outbound_guard({"messages": messages})
    assert real not in payload["messages"][0]["content"]


# ===========================================================================
# B.6  subagent telemetry + user-stopped sessions.db persistence
# ===========================================================================

def test_subagent_finished_uses_ledger_cost_and_canonical_child_id(
        monkeypatch):
    from pedacito import subagent
    from pedacito import billing

    class FakeBus:
        def __init__(self):
            self.events = []

        def emit(self, kind, **fields):
            self.events.append((kind, fields))

    cfg = config_mod.Config()
    bus = FakeBus()
    parent_ctx = types.SimpleNamespace(cfg=cfg, session_id="ses_parent",
                                       event_bus=bus)
    fake_self = types.SimpleNamespace(
        emit_events=True,
        _targets={"child-42": {"profile": "glm-5_3-flash",
                               "model": "glm-5.3-flash", "is_hosted": True}},
        parent_ctx=parent_ctx, run_id="run_1")
    spec = subagent.SubagentSpec(role="general", brief="build it",
                                 child_id="child-42")
    # A metered child whose runner did not echo cost on the outcome.
    outcome = subagent.SubagentOutcome(
        "general", "ses_child", True, "digest", [], child_id="child-42",
        cost_usd=0.0, status="done")

    class FakeLedger:
        def usage_for_child(self, child_id, *, root_task_id=""):
            assert child_id == "child-42"
            return {"matched": True, "cost_usd": 0.42, "tokens_in": 100,
                    "tokens_out": 50}

    monkeypatch.setattr(billing, "current_ledger", lambda cfg_: FakeLedger())
    subagent.SubagentScheduler._emit_finished(fake_self, spec, outcome)
    finished = [f for kind, f in bus.events if kind == "subagent_finished"]
    assert len(finished) == 1
    event = finished[0]
    # Real settled cost, never 0.0 for a metered child.
    assert event["cost_usd"] == pytest.approx(0.42)
    # Canonical child_id matches the spec (== subagent_step / ledger.by_child).
    assert event["child_id"] == "child-42"
    assert event["role"] == "general"
    assert event["profile"] == "glm-5_3-flash"


def test_subagent_finished_prefers_outcome_cost(monkeypatch):
    from pedacito import subagent, billing

    class FakeBus:
        def __init__(self):
            self.events = []

        def emit(self, kind, **fields):
            self.events.append((kind, fields))

    bus = FakeBus()
    parent_ctx = types.SimpleNamespace(cfg=config_mod.Config(),
                                       session_id="ses_p", event_bus=bus)
    fake_self = types.SimpleNamespace(
        emit_events=True, _targets={"c1": {}}, parent_ctx=parent_ctx,
        run_id="run_1")
    spec = subagent.SubagentSpec(role="explore", brief="b", child_id="c1")
    outcome = subagent.SubagentOutcome("explore", "ses_c", True, "d", [],
                                       child_id="c1", cost_usd=1.5)
    monkeypatch.setattr(billing, "current_ledger",
                        lambda cfg_: pytest.fail("ledger must not be probed "
                                                 "when the outcome carries cost"))
    subagent.SubagentScheduler._emit_finished(fake_self, spec, outcome)
    event = [f for kind, f in bus.events if kind == "subagent_finished"][0]
    assert event["cost_usd"] == pytest.approx(1.5)


def test_answer_truncated_emitted_once_per_turn():
    from pedacito.loop import answer as answer_mod

    class FakeAgent:
        def __init__(self):
            self.events = []
            self._answer_turn_token = 1
            self._answer_truncated_token = None
            self.client = types.SimpleNamespace(
                stream_truncated=True, last_finish_reason="")

        def _emit(self, kind, **fields):
            self.events.append((kind, fields))

    agent = FakeAgent()
    reply = "I will now edit the file...\n"
    answer_mod._mark_truncated_prose_if_needed(agent, reply, False)
    answer_mod._mark_truncated_prose_if_needed(agent, reply, False)
    answer_mod._mark_truncated_prose_if_needed(agent, reply, False)
    truncated = [e for e in agent.events if e[0] == "answer_truncated"]
    assert len(truncated) == 1, "one turn emits answer_truncated exactly once"
    # The next turn (fresh token) emits again.
    agent._answer_turn_token = 2
    agent._answer_truncated_token = None
    answer_mod._mark_truncated_prose_if_needed(agent, reply, False)
    truncated = [e for e in agent.events if e[0] == "answer_truncated"]
    assert len(truncated) == 2


def test_user_stopped_run_persists_partial_assistant_turn(tmp_path):
    from pedacito.gui import core, jobs
    from pedacito import session_store

    state = core.State()
    state.set_root(tmp_path)
    try:
        state.add_message("user", "build the responsive layout")
        client = types.SimpleNamespace(
            stats={"calls": 1, "prompt_tokens": 1200,
                   "completion_tokens": 340, "cost": 0.0123,
                   "seconds": 4.2},
            partial_text="partial assistant reply before the stop",
            _stats_lock=None, _wp9619_usage_report=None)
        job = types.SimpleNamespace(
            client=client, stop_reason="Stopped by user", _feed=None,
            _state=state, kind="task", cancelled=True,
            _aborted_assistant_mid=0, reasoning_text="",
            reasoning_elapsed_ms=0, tool_timeline=[], subagents=[])
        mid = jobs._finalize_user_stopped_assistant(state, job)
        assert mid
        msg = next(m for m in state.messages_snapshot() if m["id"] == mid)
        assert msg["role"] == "assistant"
        assert msg["stop_reason"] == "Stopped by user"
        assert msg["text"] == "partial assistant reply before the stop"
        stats = msg["stats"]
        assert stats["tokens_in"] == 1200
        assert stats["tokens_out"] == 340
        assert stats["cost_usd"] == pytest.approx(0.0123)
        # The durable sessions.db mirror carries the same row.
        with session_store.SessionStore(tmp_path) as store:
            rec = state.threads[state.thread_id]
            sess = store.get_session(rec["session_store_id"])
            assert sess is not None
            turns = store.list_turns(sess.session_id)
            assistant = [t for t in turns if t.role == "assistant"]
            assert assistant, "partial assistant turn must persist"
            turn = assistant[-1]
            assert turn.stop_reason == "Stopped by user"
            assert turn.tokens_in == 1200
            assert turn.tokens_out == 340
            assert turn.cost_usd == pytest.approx(0.0123)
    finally:
        try:
            state.delete_thread(state.thread_id)
        except Exception:
            pass


# ===========================================================================
# B.7  profile-effort aliasing + Auto Turn-1 multi-model delegation
# ===========================================================================

def test_split_profile_effort_alias():
    from pedacito.config.profile_alias import split_profile_effort_alias
    profiles = {"glm-5_3-flash": {"model": "glm-5.3-flash"},
                "deepseek-flash": {"model": "ds"},
                "team-high": {"model": "t"}}
    assert split_profile_effort_alias("glm-5_3-flash-high", profiles) == (
        "glm-5_3-flash", "high")
    assert split_profile_effort_alias("glm-5_3-flash-medium", profiles) == (
        "glm-5_3-flash", "medium")
    assert split_profile_effort_alias("deepseek-flash-low", profiles) == (
        "deepseek-flash", "low")
    # An exact configured profile wins, even when it literally ends -high.
    assert split_profile_effort_alias("team-high", profiles) == (
        "team-high", "")
    # Unknown bases are returned unchanged (callers keep their clear errors).
    assert split_profile_effort_alias("nope-high", profiles) == ("nope-high", "")
    assert split_profile_effort_alias("", profiles) == ("", "")
    # Case-insensitive base resolution.
    assert split_profile_effort_alias("GLM-5_3-FLASH-HIGH", profiles) == (
        "glm-5_3-flash", "high")


def test_apply_profile_effort_alias_does_not_mutate_base():
    from pedacito.config.profile_alias import apply_profile_effort_alias
    cfg = config_mod.Config()
    cfg.profiles = {"glm-5_3-flash": {"model": "glm-5.3-flash",
                                      "thinking_level": "off"}}
    cfg.reasoning_effort = ""
    cfg.thinking_level = ""
    apply_profile_effort_alias(cfg, "high", source="test alias")
    assert cfg.reasoning_effort == "high"
    assert cfg.thinking_level == "high"
    # The base profile body is untouched.
    assert cfg.profiles["glm-5_3-flash"]["thinking_level"] == "off"


def test_roles_derive_config_resolves_effort_alias():
    from pedacito import roles
    cfg = config_mod.Config()
    cfg.profiles = {"glm-5_3-flash": {"model": "glm-5.3-flash",
                                      "base_url": "http://127.0.0.1:8001/v1"}}
    derived = roles.derive_config(cfg, "glm-5_3-flash-high")
    assert derived is not None
    assert derived.active_profile == "glm-5_3-flash"
    assert derived.thinking_level == "high"
    assert getattr(derived, "reasoning_effort", "") == "high"
    # Base profile body untouched.
    assert cfg.profiles["glm-5_3-flash"].get("thinking_level") != "high"


def test_resolve_profile_ref_accepts_effort_alias():
    from pedacito import delegation_plan as dp
    cfg = config_mod.Config()
    cfg.profiles = {"glm-5_3-flash": {"model": "glm-5.3-flash",
                                      "base_url": "http://127.0.0.1:8001/v1"}}
    res, issues = dp.resolve_profile_ref(cfg, "glm-5_3-flash-high")
    assert res is not None, issues
    assert res.profile_name == "glm-5_3-flash"
    assert res.thinking_effort == "high"
    assert not any(i.code == "unsupported_thinking_effort" for i in issues)


def test_config_load_resolves_profile_effort_alias(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('''\
vram_gb = 24
auto_fit = false
base_url = "http://127.0.0.1:11434/v1"
model = "qwen2.5-coder-14b"

[profiles.glm-5_3-flash]
base_url = "http://127.0.0.1:11434/v1"
model = "glm-5.3-flash"
''', encoding="utf-8")
    cfg = config_mod.load(root=tmp_path, explicit=cfg_path,
                          profile="glm-5_3-flash-high",
                          require_hardware=False, warn_budgets=False)
    assert cfg.active_profile == "glm-5_3-flash"
    assert cfg.thinking_level == "high"
    assert getattr(cfg, "reasoning_effort", "") == "high"
    # The base profile body on disk is not mutated by the alias.
    again = config_mod.load(root=tmp_path, explicit=cfg_path,
                            require_hardware=False, warn_budgets=False)
    assert again.thinking_level != "high"
    # An unknown alias base keeps the loader's clear ConfigError.
    with pytest.raises(config_mod.ConfigError):
        config_mod.load(root=tmp_path, explicit=cfg_path,
                        profile="nope-high",
                        require_hardware=False, warn_budgets=False)


def test_auto_turn1_delegation_prompt_detection():
    from pedacito.gui import jobs
    assert jobs._prompt_requests_turn1_delegation(
        "Spawn the assigned workers in parallel with multi-model Turn-1 "
        "delegation across profiles.")
    assert jobs._prompt_requests_turn1_delegation(
        "delegate to subagents: slice A and slice B in parallel")
    assert not jobs._prompt_requests_turn1_delegation(
        "fix the typo in the README")
    assert not jobs._prompt_requests_turn1_delegation("")


def test_delegation_turn_rule_only_when_active():
    from pedacito import prompts
    cfg = config_mod.Config()
    cfg.allow_subagents = True
    cfg._task_text = ("spawn the assigned workers in parallel with "
                      "multi-model Turn-1 delegation")
    rule = prompts.delegation_turn_rule(cfg)
    assert "TURN-1 MULTI-MODEL DELEGATION" in rule
    assert "general" in rule and "write-capable" in rule
    cfg.allow_subagents = False
    assert prompts.delegation_turn_rule(cfg) == ""
    cfg.allow_subagents = True
    cfg._task_text = "fix the typo in the README"
    assert prompts.delegation_turn_rule(cfg) == ""


def test_task_schema_supports_model_and_role_aliases():
    from pedacito.tools import schema as schema_mod
    task_schema = schema_mod.task_tool_schema(extended=True)
    props = task_schema["function"]["parameters"]["properties"]
    assert "model" in props
    assert "profile" in props
    assert "role" in props
    norm = schema_mod.normalize_task_step_args(
        {"role": "general", "model": "openrouter/z-ai/glm-5.3-flash",
         "content": "do it"})
    assert norm["role"] == "general"
    assert norm["profile"] == "openrouter/z-ai/glm-5.3-flash"
    assert norm["model"] == "openrouter/z-ai/glm-5.3-flash"
    norm2 = schema_mod.normalize_task_step_args(
        {"agent": "general", "profile": "glm-5_3-flash-high"})
    assert norm2["role"] == "general"
    assert norm2["profile"] == "glm-5_3-flash-high"
    # The compact default schema stays byte-minimal (content only).
    compact = schema_mod.task_tool_schema(extended=False)
    assert set(compact["function"]["parameters"]["properties"]) == {"content"}


def test_planner_mentions_effort_alias_profiles():
    from pedacito.loop import planner
    cfg = config_mod.Config()
    cfg.profiles = {"glm-5_3-flash": {"model": "glm-5.3-flash"},
                    "deepseek-flash": {"model": "ds"}}
    text = ("Run slice A on glm-5_3-flash-high and slice B on deepseek-flash "
            "in parallel.")
    refs = planner._mentioned_profile_refs(text, cfg)
    assert "glm-5_3-flash-high" in refs or "glm-5_3-flash" in refs
    assert "deepseek-flash" in refs


def test_maybe_attach_delegation_plan_for_explicit_multi_model_prompt():
    from pedacito.loop import planner
    cfg = config_mod.Config()
    cfg.profiles = {"glm-5_3-flash": {"model": "glm-5.3-flash",
                                      "base_url": "http://127.0.0.1:8001/v1"},
                    "deepseek-flash": {"model": "ds",
                                       "base_url": "http://127.0.0.1:8002/v1"}}
    cfg.active_profile = "glm-5_3-flash"
    cfg.allow_subagents = True
    cfg.allow_write = True
    text = ("Delegate implementation: slice A on glm-5_3-flash-high edits "
            "src/a.py, slice B on deepseek-flash edits src/b.py, in parallel.")
    plan = planner.maybe_attach_delegation_plan(text, cfg)
    assert plan is not None
    workers = list(getattr(plan, "workers", ()) or ())
    assert len(workers) >= 2
    roles = {str(getattr(w, "role", "")) for w in workers}
    assert "general" in roles
    profiles = {str(getattr(w, "profile", "")) for w in workers}
    assert any("glm-5_3-flash" in p for p in profiles)


def test_interleaved_prompt_includes_delegation_rule_when_granted():
    from pedacito import interleaved
    cfg = config_mod.Config()
    cfg.allow_subagents = True
    cfg._task_text = ("spawn the assigned workers in parallel with "
                      "multi-model Turn-1 delegation")
    schemas = [{"function": {"name": "task", "description": "delegate",
                             "parameters": {"type": "object",
                                            "properties": {}}}}]
    text = interleaved.build_system_prompt(cfg, schemas, native=False)
    assert "Delegation (`task`)" in text
    assert "TURN-1 MULTI-MODEL DELEGATION" in text
    # Without allow_subagents the default prompt stays delegation-free.
    cfg.allow_subagents = False
    text2 = interleaved.build_system_prompt(cfg, schemas, native=False)
    assert "TURN-1 MULTI-MODEL DELEGATION" not in text2


# ===========================================================================
# C.  7-locale parity for every visual-debugging key the sources actually use
# ===========================================================================

def _used_visual_keys() -> set[str]:
    """Every `gui.visual.*` / `gui.palette.visual_debug*` /
    `gui.menu.visual_debug*` / `tui.visual.*` key the shipped sources use."""
    static = REPO / "pedacito" / "gui" / "static"
    used: set[str] = set()
    js = (static / "views" / "visual_debug.js").read_text(encoding="utf-8")
    # The view wraps PDC.t with a `gui.visual.` prefix helper: local t('x')
    # calls resolve to gui.visual.x (the helper's own prefix-concat line is
    # dynamic and carries no literal key).
    for m in re.finditer(r"(?<![.\w])t\('([a-z_]+)'", js):
        used.add("gui.visual." + m.group(1))
    for m in re.finditer(r"PDC\.t\('((?:gui|tui)\.[A-Za-z_.]+?)'", js):
        key = m.group(1)
        if not key.endswith("."):
            used.add(key)
    for name in ("views/palette.js", "app.js"):
        text = (static / name).read_text(encoding="utf-8")
        for m in re.finditer(
                r"PDC\.t\('(gui\.(?:palette|menu)\.visual_debug[a-z_]*)'",
                text):
            used.add(m.group(1))
    tui = (REPO / "pedacito" / "tui" / "commands.py").read_text(
        encoding="utf-8")
    block = tui.split("_TUI_VISUAL_FALLBACKS = {", 1)[1].split("\n}", 1)[0]
    for m in re.finditer(r'^\s*"([a-z_]+)":', block, re.MULTILINE):
        used.add("tui.visual." + m.group(1))
    return used


def _catalog(code: str) -> dict:
    return json.loads((LOCALES / f"{code}.json").read_bytes()
                      .decode("utf-8"))


def test_every_used_visual_key_exists_in_all_seven_locales():
    used = _used_visual_keys()
    # The contract list is fully covered by the sources + contract keys.
    assert used, "no visual-debugging i18n keys found in the sources"
    catalogs = {code: _catalog(code) for code in UI_CODES}
    en = catalogs["en"]
    missing_per_locale = {
        code: sorted(k for k in used if k not in catalogs[code])
        for code in UI_CODES
    }
    assert all(not missing for missing in missing_per_locale.values()), \
        missing_per_locale
    # Contract keys explicitly required by Plan 04 exist in EN too.
    contract = {
        "gui.palette.visual_debug", "gui.palette.visual_debug_hint",
        "gui.menu.visual_debug", "gui.menu.visual_debug_title",
        "gui.visual.title", "gui.visual.desc", "gui.visual.url",
        "gui.visual.url_placeholder", "gui.visual.selector",
        "gui.visual.selector_placeholder", "gui.visual.viewport",
        "gui.visual.viewport_desktop", "gui.visual.viewport_mobile",
        "gui.visual.actions", "gui.visual.capture", "gui.visual.capturing",
        "gui.visual.replay", "gui.visual.replaying", "gui.visual.element",
        "gui.visual.styles", "gui.visual.console", "gui.visual.network",
        "gui.visual.screenshot", "gui.visual.geometry",
        "gui.visual.outer_html", "gui.visual.preview_outbound",
        "gui.visual.previewing", "gui.visual.preview_title",
        "gui.visual.preview_desc", "gui.visual.consent",
        "gui.visual.consent_hint", "gui.visual.send", "gui.visual.sending",
        "gui.visual.sent", "gui.visual.declined", "gui.visual.before",
        "gui.visual.after", "gui.visual.comparison", "gui.visual.overflow",
        "gui.visual.overflow_resolved", "gui.visual.overflow_unresolved",
        "gui.visual.no_errors", "gui.visual.redaction_notice",
        "gui.visual.outbound_error", "gui.visual.error",
        "gui.visual.close", "gui.visual.need_project",
        "gui.visual.need_url", "gui.visual.need_selector",
        "gui.visual.preview_first",
        "tui.visual.help", "tui.visual.usage", "tui.visual.captured",
        "tui.visual.replayed", "tui.visual.capture_failed",
        "tui.visual.replay_failed", "tui.visual.preview",
        "tui.visual.sent", "tui.visual.declined",
        "tui.visual.consent_required",
    }
    assert contract <= set(en), sorted(contract - set(en))
    for code in UI_CODES[1:]:
        assert contract <= set(catalogs[code]), \
            (code, sorted(contract - set(catalogs[code])))


def test_visual_locale_values_are_non_empty_and_placeholders_parity():
    en = _catalog("en")
    visual_keys = sorted(k for k in en
                         if k.startswith("gui.visual.")
                         or k.startswith("tui.visual.")
                         or "visual_debug" in k)
    assert len(visual_keys) >= 60
    for code in UI_CODES:
        catalog = _catalog(code)
        for key in visual_keys:
            value = catalog.get(key)
            assert isinstance(value, str) and value.strip(), (code, key)
            assert sorted(set(PLACEHOLDER.findall(en[key]))) == \
                sorted(set(PLACEHOLDER.findall(value))), (code, key)


def test_community_locales_are_translated_not_english_copies():
    en = _catalog("en")
    visual_keys = [k for k in en
                   if k.startswith("gui.visual.") or k.startswith("tui.visual.")]
    # Technical tokens that legitimately stay identical across languages.
    technical = {"gui.visual.url", "gui.visual.url_placeholder",
                 "gui.visual.selector_placeholder", "gui.visual.viewport",
                 "gui.visual.viewport_desktop", "gui.visual.viewport_mobile",
                 "gui.visual.screenshot"}
    for code in COMMUNITY_CODES:
        catalog = _catalog(code)
        same = [k for k in visual_keys if catalog.get(k) == en[k]]
        unexpected = [k for k in same if k not in technical]
        assert not unexpected, (code, unexpected)
    # Spanish is mandatory-real: the bulk of the visual catalog differs.
    es = _catalog("es")
    es_same = [k for k in visual_keys if es.get(k) == en[k]]
    assert len(es_same) <= len(visual_keys) // 2, es_same


def test_i18n_lookup_returns_catalog_values_for_visual_keys():
    for code in UI_CODES:
        assert i18n.t("gui.visual.declined", lang=code) != \
            "gui.visual.declined"
        assert i18n.t("tui.visual.consent_required", lang=code) != \
            "tui.visual.consent_required"
        assert i18n.t("gui.palette.visual_debug", lang=code) != \
            "gui.palette.visual_debug"
    # Spot-check the authentic Spanish values.
    assert i18n.t("gui.visual.declined", lang="es") == \
        "Rechazado \u2014 no se envi\u00f3 nada."
    assert i18n.t("gui.menu.visual_debug", lang="de").startswith("Visuelles")
    assert i18n.t("gui.visual.capture", lang="fr") == "Capturer l'\u00e9l\u00e9ment"
    assert "\u30ad\u30e3\u30d7\u30c1\u30e3" in i18n.t("gui.visual.capture", lang="ja")
    assert i18n.t("gui.visual.send", lang="pt-br") == "Enviar"
    assert i18n.t("gui.visual.close", lang="zh") == "\u5173\u95ed"
