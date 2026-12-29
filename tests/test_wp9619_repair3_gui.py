"""WP-9619 G6a C4 repair3: shutdown response ordering regressions."""
from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.gui import server as gui_server  # noqa: E402


def test_shutdown_response_flushed_before_shutdown_callback(monkeypatch):
    events: list[dict] = []
    state = {"write_started": False, "sent": False, "body": b""}
    done = threading.Event()

    orig_send = gui_server._Handler._send

    def tracked_send(self, code, body, ctype, cors_origin=None):
        state["write_started"] = True
        result = orig_send(self, code, body, ctype, cors_origin)
        state["sent"] = True
        state["body"] = bytes(body)
        return result

    monkeypatch.setattr(gui_server._Handler, "_send", tracked_send)

    def fake_shutdown():
        events.append({
            "write_started": state["write_started"],
            "sent": state["sent"],
        })
        done.set()

    monkeypatch.setattr(gui_server, "shutdown_server", fake_shutdown)

    class _SyncThread:
        """Deterministically run a route-spawned shutdown thread inline."""

        def __init__(self, target=None, daemon=None, name=None, **kwargs):
            self.target = target
            self.daemon = daemon
            self.name = name

        def start(self):
            if self.target is not None:
                self.target()

    class _SyncThreading:
        Thread = _SyncThread

    # Route functions are rebound into the server namespace, so replacing its
    # threading reference makes the old eager-thread mutant fail deterministically
    # without touching socketserver's own handler-thread machinery.
    monkeypatch.setattr(gui_server, "threading", _SyncThreading())

    old_server = gui_server._SERVER
    srv = gui_server.create_server(0)
    port = srv.server_address[1]
    serve_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    serve_thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            conn.request("POST", "/api/shutdown", body=b"{}",
                         headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            body = response.read()
            status = response.status
            content_length = response.getheader("Content-Length")
        finally:
            conn.close()
        # post-response work runs after _send returns on the handler (or its
        # shutdown thread); wait so state/events are populated before asserts.
        assert done.wait(5.0), "shutdown callback did not run"
    finally:
        srv.shutdown()
        serve_thread.join(timeout=5.0)
        srv.server_close()
        gui_server._SERVER = old_server

    assert status == 200
    assert json.loads(body) == {"ok": True}
    assert content_length == str(len(body)) == str(len(state["body"]))
    assert body == state["body"]
    assert events == [{"write_started": True, "sent": True}]


def test_shutdown_server_preserves_native_close_ordering(monkeypatch):
    from pedacito.gui import desktop

    events: list[str] = []

    class _Bus:
        def close(self):
            events.append("bus_close")

    class _Server:
        def shutdown(self):
            events.append("server_shutdown")

    monkeypatch.setattr(gui_server, "STATE", type("S", (), {"bus": _Bus()})())
    monkeypatch.setattr(gui_server, "DESKTOP_ACTIVE", True)
    monkeypatch.setattr(gui_server.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(desktop, "close_windows",
                        lambda: (events.append("close_windows"), 1)[1])
    monkeypatch.setattr(gui_server, "_SERVER", _Server())

    gui_server.shutdown_server()
    assert events == ["bus_close", "close_windows", "server_shutdown"]


def test_deferred_callbacks_only_run_for_delivered_successful_responses(monkeypatch):
    from pedacito.config import ConfigError

    events: list[str] = []
    ok_event = threading.Event()
    config_event = threading.Event()
    error_event = threading.Event()

    def ok_route(q, body):
        def callback():
            events.append("ok")
            ok_event.set()
        gui_server.defer_after_response(callback)
        return 200, {"ok": True}

    def config_fail_route(q, body):
        def callback():
            events.append("config_fail")
            config_event.set()
        gui_server.defer_after_response(callback)
        raise ConfigError("bad config")

    def error_fail_route(q, body):
        def callback():
            events.append("error_fail")
            error_event.set()
        gui_server.defer_after_response(callback)
        raise RuntimeError("boom")

    routes = {
        "/api/__test_defer_ok": ok_route,
        "/api/__test_defer_config": config_fail_route,
        "/api/__test_defer_error": error_fail_route,
    }
    for path, handler in routes.items():
        monkeypatch.setitem(gui_server.POST_ROUTES, path, handler)

    old_server = gui_server._SERVER
    srv = gui_server.create_server(0)
    port = srv.server_address[1]
    serve_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    serve_thread.start()

    def post(path):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            conn.request("POST", path, body=b"{}",
                         headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            body = json.loads(response.read())
            return response.status, body
        finally:
            conn.close()

    try:
        status, body = post("/api/__test_defer_config")
        assert status == 400 and body["ok"] is False
        assert not config_event.wait(0.2)
        assert events == []

        status, body = post("/api/__test_defer_error")
        assert status == 500 and body["ok"] is False
        assert not error_event.wait(0.2)
        assert events == []

        status, body = post("/api/__test_defer_ok")
        assert status == 200 and body == {"ok": True}
        assert ok_event.wait(5.0), "successful response callback did not run"
        assert events == ["ok"]

        # A later error must not inherit or run the previous request's callback,
        # and a later success runs only its own callback.
        ok_event.clear()
        status, _body = post("/api/__test_defer_config")
        assert status == 400
        assert not config_event.wait(0.2)
        assert events == ["ok"]
        status, body = post("/api/__test_defer_ok")
        assert status == 200 and body == {"ok": True}
        assert ok_event.wait(5.0), "second successful response callback did not run"
        assert events == ["ok", "ok"]
    finally:
        srv.shutdown()
        serve_thread.join(timeout=5.0)
        srv.server_close()
        gui_server._SERVER = old_server
