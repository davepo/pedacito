"""WP-4202B: multi-channel notifications and the GUI Agent View.

Covers the notification channels (desktop argv, bell, GUI sink, SSRF-guarded
webhook), redaction on every channel, the config contract (defaults,
EXEC_FIELDS trust gate, starter template), the daemon and GUI wiring, the
Agent View routes and the static contract of the new page code. No test opens
a network connection: the webhook's DNS and HTTP are stubbed.
"""
from __future__ import annotations

import dataclasses
import io
import json
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pedacito import config as config_mod
from pedacito import daemon as daemon_mod
from pedacito import i18n, how_index, notify, security
from pedacito.config import Config, ConfigError
from pedacito.gui import server as server_mod
from pedacito.gui import settings as gui_settings

APP_JS = (ROOT / "pedacito" / "gui" / "static" / "app.js").read_text(encoding="utf-8")
AGENTS_JS = (ROOT / "pedacito" / "gui" / "static" / "views" / "agents.js"
             ).read_text(encoding="utf-8")
APP_CSS = (ROOT / "pedacito" / "gui" / "static" / "app.css").read_text(encoding="utf-8")
LOCALES = ROOT / "pedacito" / "locales"
NOTIFY_FIELDS = ("notify_desktop", "notify_bell", "notify_gui",
                 "notify_webhook_url", "notify_webhook_events")
FAKE_SECRET = "9f8e7d6c5b4a39281706"


def _cfg(**over):
    base = dict(notify_desktop=False, notify_bell=False, notify_gui=True,
                notify_webhook_url="", notify_webhook_events=[
                    "done", "failed", "permission", "budget"],
                fetch_allowed_hosts=())
    base.update(over)
    return SimpleNamespace(**base)


def _note(event="done", body="all good", **kw):
    return notify.make_notification(event, body, session_id="ses_abc123",
                                    project="demo", **kw)


# --------------------------------------------------------------- config contract

def test_notify_config_defaults_match_the_contract():
    cfg = Config()
    assert cfg.notify_desktop is False
    assert cfg.notify_bell is False
    assert cfg.notify_gui is True
    assert cfg.notify_webhook_url == ""
    assert cfg.notify_webhook_events == ["done", "failed", "permission", "budget"]


def test_webhook_fields_are_execution_fields():
    assert "notify_webhook_url" in config_mod.EXEC_FIELDS
    assert "notify_webhook_events" in config_mod.EXEC_FIELDS
    assert set(config_mod.NOTIFY_EVENTS) == {"done", "failed", "permission", "budget"}


def test_untrusted_project_config_cannot_set_the_webhook(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "_trust_path", lambda: tmp_path / "trust.json")
    project_cfg = tmp_path / ".pedacito.toml"
    project_cfg.write_text('notify_webhook_url = "https://evil.example"\n',
                           encoding="utf-8")
    kept = config_mod._drop_untrusted(
        project_cfg,
        {"notify_webhook_url": "https://evil.example",
         "notify_webhook_events": ["done"], "notify_gui": False},
        tmp_path, quiet=True)
    assert "notify_webhook_url" not in kept
    assert "notify_webhook_events" not in kept
    assert kept == {"notify_gui": False}


def test_starter_template_comments_the_webhook_lines():
    lines = config_mod.TEMPLATE.splitlines()
    assert any(line.strip().startswith("# notify_webhook_url") for line in lines)
    assert not any(line.startswith("notify_webhook_url") for line in lines)
    project = config_mod.project_template()
    assert "# notify_webhook_url" in project
    assert not any(line.startswith("notify_webhook_url") for line in project.splitlines())


@pytest.mark.parametrize("value", [["done", "bogus"], "done", [1]])
def test_webhook_events_validation_rejects_bad_values(value):
    with pytest.raises(ConfigError):
        config_mod._coerce("notify_webhook_events", value)


def test_webhook_events_validation_accepts_and_normalises():
    assert config_mod._coerce("notify_webhook_events", ["DONE", "failed", "done"]) \
        == ["done", "failed"]


def test_settings_schema_labels_the_notify_fields():
    for name in NOTIFY_FIELDS:
        assert name in gui_settings.FIELD_META
        assert gui_settings.FIELD_META[name].label


# ---------------------------------------------------------------- the event model

def test_notification_is_frozen_with_the_contract_fields():
    fields = [f.name for f in dataclasses.fields(notify.Notification)]
    assert fields == ["event", "title", "body", "session_id", "project",
                      "cost_usd", "timestamp"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        _note().event = "failed"


def test_notify_events_constant_matches_config():
    assert notify.NOTIFY_EVENTS == ("done", "failed", "permission", "budget")


def test_dispatch_with_defaults_sends_nothing():
    result = notify.dispatch(Config(), _note())
    assert result == {"desktop": "skipped", "bell": "skipped",
                      "gui": "skipped", "webhook": "skipped"}


def test_dispatch_never_raises_on_a_broken_config():
    result = notify.dispatch(object(), _note(event="nope"))
    assert set(result) == set(notify.CHANNELS)
    assert set(result.values()) == {"skipped"}


def test_gui_sink_receives_a_redacted_payload():
    seen: list[dict] = []
    secret = f'api_key = "{FAKE_SECRET}"'
    note = notify.make_notification("failed", f"boom: {secret}", session_id="s1",
                                    project="p")
    result = notify.dispatch(_cfg(), note, gui_sink=seen.append)
    assert result["gui"] == "sent"
    assert len(seen) == 1
    payload = seen[0]
    assert FAKE_SECRET not in json.dumps(payload)
    assert payload["event"] == "failed"
    assert payload["title"] == i18n.t("notify.failed")
    assert set(payload) == {"event", "title", "body", "session_id", "project",
                            "cost_usd", "timestamp"}
    assert payload["timestamp"] > 0


def test_gui_sink_failure_is_an_error_not_an_exception():
    def boom(_payload):
        raise RuntimeError("socket gone")
    assert notify.dispatch(_cfg(), _note(), gui_sink=boom)["gui"] == "error"


def test_gui_channel_can_be_switched_off():
    seen: list[dict] = []
    res = notify.dispatch(_cfg(notify_gui=False), _note(), gui_sink=seen.append)
    assert res["gui"] == "skipped" and seen == []


def test_bell_writes_bel_only_to_a_tty(monkeypatch):
    class Tty(io.StringIO):
        def isatty(self):
            return True
    tty = Tty()
    monkeypatch.setattr(sys, "stderr", tty)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert notify.dispatch(_cfg(notify_bell=True), _note())["bell"] == "sent"
    assert tty.getvalue() == "\a"

    pipe = io.StringIO()
    monkeypatch.setattr(sys, "stderr", pipe)
    monkeypatch.setattr(sys, "stdout", pipe)
    assert notify.dispatch(_cfg(notify_bell=True), _note())["bell"] == "skipped"
    assert pipe.getvalue() == ""


def test_desktop_is_skipped_on_a_headless_linux(monkeypatch):
    monkeypatch.setattr(notify.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    calls: list = []
    monkeypatch.setattr(notify.subprocess, "run", lambda *a, **k: calls.append(a))
    assert notify.dispatch(_cfg(notify_desktop=True), _note())["desktop"] == "skipped"
    assert calls == []


def test_linux_desktop_uses_an_argv_list_without_a_shell(monkeypatch):
    monkeypatch.setattr(notify.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(notify.shutil, "which",
                        lambda name: "/usr/bin/notify-send" if name == "notify-send" else None)
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(notify.subprocess, "run", fake_run)
    res = notify.dispatch(_cfg(notify_desktop=True), _note(body="$(rm -rf /) `x`"))
    assert res["desktop"] == "sent"
    assert isinstance(seen["argv"], list)
    assert seen["kwargs"]["shell"] is False
    assert "$(rm -rf /)" in seen["argv"][-1]          # passed as data, not run


def test_macos_desktop_passes_text_as_arguments(monkeypatch):
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    monkeypatch.setattr(notify.shutil, "which", lambda name: "/usr/bin/osascript")
    seen: dict = {}
    monkeypatch.setattr(notify.subprocess, "run",
                        lambda argv, **k: seen.update(argv=argv, kw=k)
                        or SimpleNamespace(returncode=0))
    assert notify.dispatch(_cfg(notify_desktop=True), _note())["desktop"] == "sent"
    argv = seen["argv"]
    assert argv[0] == "/usr/bin/osascript"
    assert "on run argv" in argv
    assert seen["kw"]["shell"] is False
    assert not any("display notification \"" in part for part in argv)


def test_windows_desktop_keeps_text_out_of_the_command_line(monkeypatch):
    monkeypatch.setattr(notify.sys, "platform", "win32")
    monkeypatch.setattr(notify.shutil, "which",
                        lambda name: r"C:\Windows\powershell.exe")
    seen: dict = {}

    class FakePopen:
        def __init__(self, argv, **kwargs):
            seen["argv"] = argv
            seen["env"] = kwargs.get("env") or {}
            seen["shell"] = kwargs.get("shell")
    monkeypatch.setattr(notify.subprocess, "Popen", FakePopen)
    note = _note(body="Hello; Remove-Item C:\\")
    assert notify.dispatch(_cfg(notify_desktop=True), note)["desktop"] == "sent"
    assert seen["shell"] is False
    assert "Remove-Item" not in " ".join(seen["argv"])
    assert "Remove-Item" in seen["env"]["PEDACITO_NOTIFY_BODY"]


def test_desktop_skipped_when_no_notifier_is_installed(monkeypatch):
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    monkeypatch.setattr(notify.shutil, "which", lambda name: None)
    assert notify.dispatch(_cfg(notify_desktop=True), _note())["desktop"] == "skipped"


# ------------------------------------------------------------------- the webhook

class _FakeResponse:
    def __init__(self, status):
        self.status_code = status

    def close(self):
        pass


def _stub_webhook_network(monkeypatch, ip="93.184.216.34", status=204):
    captured: dict = {}
    monkeypatch.setattr(security, "resolve_checked",
                        lambda host, allowed=(): ("", [ip]))

    def fake_post(self, url, data=None, **kwargs):
        captured.update(url=url, data=data, kwargs=kwargs)
        return _FakeResponse(status)
    import requests
    monkeypatch.setattr(requests.Session, "post", fake_post)
    return captured


def test_webhook_refuses_loopback_without_an_allowlist(monkeypatch):
    def must_not_post(*_a, **_k):
        raise AssertionError("network must not be touched")
    import requests
    monkeypatch.setattr(requests.Session, "post", must_not_post)
    cfg = _cfg(notify_webhook_url="http://127.0.0.1:9/hook")
    assert notify.dispatch(cfg, _note())["webhook"] == "error"


def test_webhook_refuses_metadata_and_private_hosts(monkeypatch):
    import requests

    def must_not_post(*_a, **_k):
        raise AssertionError("network must not be touched")
    monkeypatch.setattr(requests.Session, "post", must_not_post)
    for url in ("http://169.254.169.254/latest", "http://10.0.0.5/hook"):
        assert notify.dispatch(_cfg(notify_webhook_url=url), _note())["webhook"] == "error"


def test_webhook_refuses_a_name_that_resolves_private(monkeypatch):
    monkeypatch.setattr(security, "resolve_checked",
                        lambda host, allowed=(): ("hooks.example resolves to 10.1.1.1", []))
    cfg = _cfg(notify_webhook_url="https://hooks.example/notify")
    assert notify.dispatch(cfg, _note())["webhook"] == "error"


def test_webhook_respects_its_event_filter(monkeypatch):
    captured = _stub_webhook_network(monkeypatch)
    cfg = _cfg(notify_webhook_url="https://hooks.example/notify",
               notify_webhook_events=["failed"])
    assert notify.dispatch(cfg, _note(event="done"))["webhook"] == "skipped"
    assert captured == {}


def test_webhook_posts_redacted_json_with_timeout(monkeypatch):
    captured = _stub_webhook_network(monkeypatch)
    cfg = _cfg(notify_webhook_url="https://hooks.example/notify")
    note = notify.make_notification(
        "permission", f'token="{FAKE_SECRET}" please', session_id="ses_1",
        project="demo", cost_usd=0.25)
    assert notify.dispatch(cfg, note)["webhook"] == "sent"
    assert captured["url"] == "https://hooks.example/notify"
    assert captured["kwargs"]["timeout"] == notify.WEBHOOK_TIMEOUT_S == 5.0
    assert captured["kwargs"]["allow_redirects"] is False
    body = json.loads(captured["data"].decode("utf-8"))
    assert body["source"] == "pedacito"
    assert body["event"] == "permission"
    assert body["cost_usd"] == 0.25
    assert FAKE_SECRET not in captured["data"].decode("utf-8")


def test_webhook_error_status_is_reported(monkeypatch):
    _stub_webhook_network(monkeypatch, status=500)
    cfg = _cfg(notify_webhook_url="https://hooks.example/notify")
    assert notify.dispatch(cfg, _note())["webhook"] == "error"


def test_dispatch_async_returns_immediately_and_runs_off_thread(monkeypatch):
    gate = threading.Event()
    done = threading.Event()

    def slow(cfg, note, gui_sink=None):
        gate.wait(2.0)
        done.set()
        return {}
    monkeypatch.setattr(notify, "dispatch", slow)
    thread = notify.dispatch_async(_cfg(), _note())
    assert thread.daemon is True
    assert not done.is_set()
    gate.set()
    thread.join(2.0)
    assert done.is_set()


# ------------------------------------------------------------ redaction helpers

def test_clean_flattens_controls_and_truncates_after_redaction():
    raw = f"line one\x07\nline two api_key = \"{FAKE_SECRET}\" " + "x" * 500
    out = notify._clean(raw, 60)
    assert "\x07" not in out and "\n" not in out
    assert FAKE_SECRET not in out
    assert len(out) <= 60


def test_make_notification_localises_the_title():
    assert _note("budget").title == i18n.t("notify.budget")
    for code in ("en", "es"):
        for event in notify.NOTIFY_EVENTS:
            assert i18n.t(f"notify.{event}", code) != f"notify.{event}"


# ---------------------------------------------------------------- daemon wiring

def _bare_daemon():
    srv = daemon_mod.DaemonServer.__new__(daemon_mod.DaemonServer)
    srv._lock = threading.RLock()
    srv._sessions = {}
    return srv


def _ws(state="running", background=True):
    return SimpleNamespace(session_id="ses_w1", state=state, background=background,
                           project_root=Path("/tmp/demo"), ctx=SimpleNamespace(
                               root=Path("/tmp/demo"), cfg=Config()),
                           cost_usd=0.0, task="fix tests")


def test_permission_traffic_flags_waiting_state_and_notifies(monkeypatch):
    srv = _bare_daemon()
    ws = _ws()
    srv._sessions[ws.session_id] = ws
    sent: list = []
    monkeypatch.setattr(srv, "_notify", lambda w, event, detail: sent.append((event, detail)))
    srv._on_bus_event(ws.session_id, SimpleNamespace(
        kind="permission_request", payload={"action_summary": "Run pytest"}))
    assert ws.state == "waiting_permission"
    assert sent == [("permission", "Run pytest")]
    srv._on_bus_event(ws.session_id, SimpleNamespace(
        kind="permission_decision", payload={}))
    assert ws.state == "running"


def test_unrelated_bus_events_are_ignored(monkeypatch):
    srv = _bare_daemon()
    ws = _ws()
    srv._sessions[ws.session_id] = ws
    notified: list = []
    monkeypatch.setattr(srv, "_notify", lambda *a: notified.append(a))
    srv._on_bus_event(ws.session_id, SimpleNamespace(kind="tool_call", payload={}))
    srv._on_bus_event("ses_unknown", SimpleNamespace(kind="permission_request", payload={}))
    assert ws.state == "running"
    assert notified == []


def test_live_bus_events_advance_progress_tokens_and_cost():
    srv = _bare_daemon()
    ws = _ws()
    srv._sessions[ws.session_id] = ws
    srv._on_bus_event(ws.session_id, SimpleNamespace(
        kind="step", payload={"n": 3, "action": "read", "detail": "app.py"}))
    assert ws.progress["step"] == 3
    assert ws.progress["phase"] == "running"
    srv._on_bus_event(ws.session_id, SimpleNamespace(
        kind="call", payload={"prompt_tokens": 120, "completion_tokens": 30,
                              "cost": 0.0012}))
    assert ws.tokens == {"prompt": 120, "completion": 30, "total": 150}
    assert ws.cost_usd == pytest.approx(0.0012)
    assert ws.last_activity > 0
    # A second call accumulates; an unrelated event leaves the counters alone.
    srv._on_bus_event(ws.session_id, SimpleNamespace(
        kind="call", payload={"prompt_tokens": 10, "completion_tokens": 0,
                              "cost": 0.0}))
    assert ws.tokens["prompt"] == 130 and ws.tokens["completion"] == 30
    before = ws.tokens["total"]
    srv._on_bus_event(ws.session_id, SimpleNamespace(kind="tool_call", payload={}))
    assert ws.tokens["total"] == before


def test_exhausted_budget_reports_its_reason():
    class Ledger:
        def __init__(self, ok, reason=""):
            self._r = (ok, reason)

        def check(self):
            return self._r
    assert daemon_mod._exhausted_budget(SimpleNamespace(budget_ledger=Ledger(True))) == ""
    assert "budget" in daemon_mod._exhausted_budget(
        SimpleNamespace(budget_ledger=Ledger(False, "cost budget exceeded")))
    assert daemon_mod._exhausted_budget(SimpleNamespace()) == ""


# ------------------------------------------------------------- Agent View routes

def test_agent_session_ids_are_checked_before_use():
    assert server_mod._agent_sid_ok("ses_abc-123.x")
    assert not server_mod._agent_sid_ok("../etc")
    assert not server_mod._agent_sid_ok("has space")
    assert not server_mod._agent_sid_ok("")
    code, body = server_mod._agents_route("POST", "/api/agents/has%20space/cancel", {}, {})
    assert code == 400 and body["ok"] is False
    code, _ = server_mod._agents_route("GET", "/api/agents/bad..id/diff", {}, None)
    assert code == 400


def test_agent_rows_are_redacted_for_the_page(monkeypatch):
    row = {"session_id": "ses_1", "state": "failed", "background": True,
           "task": f'fix auth api_key = "{FAKE_SECRET}"',
           "error": f'token="{FAKE_SECRET}"',
           "changed_files": ["app.py", f'cfg token="{FAKE_SECRET}".py'],
           "cost_usd": 0.1, "tokens": {"total": 9}}
    monkeypatch.setattr(server_mod, "_daemon_sessions", lambda: [row])
    code, body = server_mod._agents_route("GET", "/api/agents", {}, None)
    assert code == 200 and body["ok"] is True
    text = json.dumps(body)
    assert FAKE_SECRET not in text
    assert body["agents"][0]["state"] == "failed"
    assert body["agents"][0]["tokens"] == {"total": 9}


def test_agent_diff_is_redacted_and_capped(monkeypatch):
    diff = "+++ b/app.py\n+password = \"" + FAKE_SECRET + "\"\n" + ("+x\n" * 80000)
    monkeypatch.setattr(server_mod, "_agent_call", lambda *a, **k: (200, {
        "ok": True, "session_id": "ses_1", "changed_files": ["app.py"], "diff": diff}))
    code, body = server_mod._agent_diff("ses_1")
    assert code == 200
    assert FAKE_SECRET not in body["diff"]
    assert body["diff"].startswith("+++ b/app.py\n")
    assert len(body["diff"]) <= server_mod._AGENT_DIFF_CAP
    assert body["truncated"] is True


def test_agent_actions_forward_to_the_daemon(monkeypatch):
    calls: list = []

    def fake_call(method, path, body=None):
        calls.append((method, path, body))
        if path.endswith("/steer"):
            return 200, {"session_id": "ses_1", "queued": True}
        if path.endswith("/cancel"):
            return 200, {"session_id": "ses_1"}
        return 200, {"session_id": "ses_1", "attached_clients": ["gui"]}
    monkeypatch.setattr(server_mod, "_agent_call", fake_call)
    code, _ = server_mod._agents_route("POST", "/api/agents/ses_1/steer", {}, {"message": "hi"})
    assert code == 200 and calls[-1] == ("POST", "/v1/sessions/ses_1/steer", {"message": "hi"})
    code, _ = server_mod._agents_route("POST", "/api/agents/ses_1/cancel", {}, {})
    assert code == 200 and calls[-1][1] == "/v1/sessions/ses_1/cancel"
    code, _ = server_mod._agents_route("POST", "/api/agents/ses_1/attach", {}, {})
    assert code == 200 and calls[-1][2] == {"session_id": "ses_1", "client_id": "gui"}
    code, _ = server_mod._agents_route("POST", "/api/agents/ses_1/steer", {}, {})
    assert code == 400


def test_agent_steer_requires_a_message(monkeypatch):
    monkeypatch.setattr(server_mod, "_agent_call", lambda *a, **k: (200, {}))
    assert server_mod._agent_steer("ses_1", {})[0] == 400


# ------------------------------------------------------------- GUI page contract

def _dialog_block() -> str:
    start = AGENTS_JS.index("function agentsDialog()")
    end = AGENTS_JS.index("\nexport {", start)
    return AGENTS_JS[start:end]


def test_agent_view_renders_text_only():
    block = _dialog_block()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert banned not in block
    assert "/api/agents" in block
    assert "/diff" in block
    assert "'attach'" in block and "'steer'" in block and "'cancel'" in block


def test_agent_view_is_wired_into_the_topbar_and_polls_only_when_open():
    assert 'id="agentsBtn"' in APP_JS
    assert "onClick=${() => agentsDialog()}" in APP_JS
    block = _dialog_block()
    assert "setInterval(poll" in block
    assert "onClose: stop" in block


def test_notify_events_reach_the_page():
    ws_js = (ROOT / "pedacito" / "gui" / "static" / "views" / "workspace.js").read_text(encoding="utf-8")
    combined = APP_JS + "\n" + ws_js
    assert "on('notify'" in combined
    assert "const title =" in combined
    assert "PDC.toast(e.body ? title" in combined


def test_agent_css_classes_exist():
    for cls in (".agent-card", ".agent-actions", ".agent-files",
                ".tag.agent-failed", ".tag.agent-waiting_permission"):
        assert cls in APP_CSS


def _catalog(name: str) -> dict:
    return json.loads((LOCALES / name).read_text(encoding="utf-8"))


def test_every_agent_view_string_is_localised_in_both_catalogs():
    block = _dialog_block()
    keys = {k for k in re.findall(r"PDC\.t\(\s*'([^']+)'", block)
            if not k.endswith(".")}
    keys |= {f"notify.{e}" for e in notify.NOTIFY_EVENTS}
    keys.add("gui.agents")
    keys.add("gui.agents_title")
    en, es = _catalog("en.json"), _catalog("es.json")
    missing_en = sorted(k for k in keys if k not in en)
    missing_es = sorted(k for k in keys if k not in es)
    assert missing_en == [] and missing_es == []


def test_placeholders_match_between_catalogs_for_agent_keys():
    en, es = _catalog("en.json"), _catalog("es.json")
    for key in en:
        if not key.startswith(("gui.agents", "notify.")):
            continue
        assert sorted(re.findall(r"\{(\w+)\}", en[key])) == \
            sorted(re.findall(r"\{(\w+)\}", es[key])), key


def test_how_cards_cover_agent_view_and_notifications():
    ids = {card["id"] for card in how_index.GUI_TOPICS}
    assert {"agent-view", "notifications"} <= ids
    for card in how_index.GUI_TOPICS:
        if card["id"] in ("agent-view", "notifications"):
            assert card["steps"] and card["keywords"]
            assert set(card.get("settings", ())) <= set(config_mod.Config.__dataclass_fields__) \
                | {"fetch_allowed_hosts"}
