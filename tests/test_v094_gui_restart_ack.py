"""GUI restart acknowledgement, scratchpad voice and passive server consent."""

import os

import pytest
from test_gui import gui  # noqa: F401

from pedacito import config, servers
from pedacito.gui import server


@pytest.mark.skipif(os.name != "posix", reason="POSIX process replacement")
def test_restart_ack_received_before_exec_and_failure_is_visible(gui, monkeypatch):  # noqa: F811
    server.STATE.update_run.update(ok=True, running=False)
    events = []

    def denied(*args):
        events.append("exec")
        raise OSError("replacement denied")

    monkeypatch.setattr(os, "execv", denied)
    path = "/api/update/restart"
    status, ack = gui.post(path, {"prepare": True})
    assert status == 200 and ack["ok"] and ack["confirm"]
    events.append("received")
    assert gui.post(path, {"confirm": "stale"})[0] == 409
    status, error = gui.post(path, {"confirm": ack["confirm"]})
    assert events == ["received", "exec"]
    assert status == 500 and not error["ok"]
    assert "replacement denied" in error["detail"]
    assert gui.get("/api/state")[0] == 200
    assert gui.post(path, {"confirm": ack["confirm"]})[0] == 409


def test_restart_invalid_preflight_never_acknowledged(gui, monkeypatch):  # noqa: F811
    server.STATE.update_run.update(ok=True, running=False)
    monkeypatch.setattr(server, "_restart_argv", lambda: ["bad\0path"])
    status, error = gui.post("/api/update/restart", {"prepare": True})
    assert status == 500 and not error["ok"] and "NUL" in error["detail"]
    assert "confirm" not in error


def test_scratchpad_voice_uses_user_settings(gui):  # noqa: F811
    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text('voice_backend = "off"\nvoice_model = "tiny"\n',
                            encoding="utf-8")
    assert server.STATE.root is None
    status, voice = gui.get("/api/voice/status")
    assert status == 200 and not voice["available"]
    assert voice["model"] == "tiny" and "disabled" in voice["detail"]


@pytest.mark.parametrize("selected", ["", "chosen"])
def test_passive_poll_never_probes_unselected_profiles(gui, monkeypatch, selected):  # noqa: F811
    chosen = "http://localhost:1234/v1"
    cfg = config.Config(active_profile=selected, profiles={
        "chosen": {"base_url": chosen},
        "imported": {"base_url": "http://localhost:9876/v1"},
    })
    monkeypatch.setattr(server.STATE, "global_config", lambda: cfg)
    contacts = []

    def probe(row, **kwargs):
        contacts.append(row["base_url"])
        return dict(row, online=False)

    monkeypatch.setattr(servers, "_probe_server", probe)
    status, payload = gui.get("/api/servers")
    assert status == 200 and payload["ok"]
    assert contacts == ([chosen] if selected else [])
    assert payload["profile_availability"]["imported"] == "unknown"
