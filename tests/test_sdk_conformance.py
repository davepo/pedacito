"""Versioned protocol conformance for the Python SDK (offline, no model).

The fixture ``tests/fixtures/rpc_conformance_v052.json`` is replayed against an
offline fake server that speaks the same JSONL wire as ``python -m pedacito
rpc``: hello/status/ask/explain/steer/permission_reply/cancel/consolidate/
switch_profile, invalid JSON, an unknown method and the EOF flush. The sync and
asyncio clients are then driven through their typed API.

No test needs Node.js; the JS SDK is checked structurally only.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import rpc  # noqa: E402
from pedacito.sdk import (  # noqa: E402
    PROTOCOL_VERSION,
    AsyncPedacitoClient,
    PedacitoClient,
    RpcEvent,
    build_argv,
    check_protocol,
)
from pedacito.sdk import conformance  # noqa: E402
from pedacito.sdk.types import (  # noqa: E402
    AskResult,
    PermissionRequest,
    ProtocolMismatchError,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "rpc_conformance_v052.json"


@pytest.fixture(scope="module")
def fixture() -> dict:
    return conformance.load_fixture(FIXTURE_PATH)


def _fake(tmp_path: Path, version: str | None = None) -> list[str]:
    script = conformance.write_fake_server(tmp_path / "fake_rpc.py")
    return conformance.fake_server_argv(script, version)


# --------------------------------------------------------------------------
# fixture and protocol version
# --------------------------------------------------------------------------

def test_fixture_is_valid_and_pinned_to_the_server_version(fixture):
    assert conformance.validate_fixture(fixture) == []
    assert fixture["protocol_version"] == rpc.PROTOCOL_VERSION == "0.5.2"
    assert PROTOCOL_VERSION == rpc.PROTOCOL_VERSION
    assert "sdk_conformance" in fixture["capabilities"]


def test_fixture_covers_every_documented_method(fixture):
    methods = {case.get("request", {}).get("method")
               for case in fixture["cases"] if case.get("request")}
    for method in ("hello", "status", "ask", "explain", "steer",
                   "permission_reply", "cancel", "consolidate",
                   "switch_profile"):
        if method == "permission_reply":
            assert any(case.get("permission") for case in fixture["cases"])
        else:
            assert method in methods, method
    kinds = {kind for case in fixture["cases"]
             for kind in (case.get("expect_kinds") or [])}
    assert {"permission_request", "result", "rpc_response"} <= kinds


def test_wire_replay_passes_against_the_offline_server(tmp_path, fixture):
    report = conformance.run_fixture(fixture, argv=_fake(tmp_path),
                                     cwd=tmp_path, timeout=30.0)
    assert report["ok"], report["errors"]
    assert report["returncode"] == 0
    assert len(report["cases"]) == len(fixture["cases"])
    assert {case["name"] for case in report["cases"]} >= {
        "hello", "ask-stream", "ask-permission", "eof-flush",
        "invalid-json", "unknown-method"}


def test_wire_replay_detects_a_wrong_protocol_version(tmp_path, fixture):
    report = conformance.run_fixture(fixture, argv=_fake(tmp_path, "9.0.0"),
                                     cwd=tmp_path, timeout=30.0)
    assert not report["ok"]
    assert any("protocol_version" in error for error in report["errors"])


def test_compare_frames_is_a_subset_match():
    assert conformance.compare_frames({"a": 1}, {"a": 1, "b": 2})
    assert conformance.compare_frames([1, 2], [1, 2])
    assert not conformance.compare_frames({"a": 1}, {"a": 2})
    assert not conformance.compare_frames([1], [1, 2])


def test_check_protocol_accepts_same_major_minors_and_rejects_major_or_malformed():
    # W043: additive same-major minors are accepted in both directions.
    for version in ("0.5.2", "0.4.0", "0.6.0"):
        check_protocol(version)
    for version in ("1.0.0", "0.5.2-beta", "0.5.foo", "0.5.2.1",
                    "0x.5", "0.6.0-extra", "v0.5.2", "", "nonsense"):
        with pytest.raises(ProtocolMismatchError):
            check_protocol(version)


def test_build_argv_is_argv_only_and_targets_pedacito_rpc():
    argv = build_argv(".", profile="fast", config_path="cfg.toml",
                      python_exe="python3")
    assert argv[:5] == ["python3", "-m", "pedacito", "rpc", "."]
    assert "--profile" in argv and "fast" in argv
    assert "--config" in argv and "cfg.toml" in argv


# --------------------------------------------------------------------------
# synchronous client
# --------------------------------------------------------------------------

def test_sync_client_matches_the_fixture(tmp_path, fixture):
    client = PedacitoClient(tmp_path, argv=_fake(tmp_path),
                            timeout_s=15.0)
    try:
        report = conformance.run_client_conformance(client, fixture)
        assert report["ok"], report["errors"]
        assert report["seen"]["ask_reply"] == fixture["sdk"]["ask_reply"]
    finally:
        client.close()
        client.close()          # idempotent


def test_sync_client_answers_permissions_through_the_callback(tmp_path, fixture):
    seen: list[PermissionRequest] = []

    def on_permission(request: PermissionRequest) -> str:
        seen.append(request)
        return "allow_once"

    events: list[RpcEvent] = []
    client = PedacitoClient(tmp_path, argv=_fake(tmp_path), timeout_s=15.0,
                            on_permission=on_permission,
                            on_event=events.append)
    try:
        result = client.ask(fixture["sdk"]["permission_task"], events=False)
        assert isinstance(result, AskResult)
        assert result.reply == fixture["sdk"]["permission_reply"]
        assert len(seen) == 1
        assert seen[0].category == "shell" and seen[0].key == "ls"
        assert "allow_once" in seen[0].decision_vocabulary
        assert any(event.kind == "permission_request" for event in events)
    finally:
        client.close()


def test_sync_client_denies_without_a_callback(tmp_path, fixture):
    client = PedacitoClient(tmp_path, argv=_fake(tmp_path), timeout_s=15.0)
    try:
        result = client.ask(fixture["sdk"]["permission_task"], events=False)
        # The fake server reports the decision it received; no callback = deny.
        assert result.reply == "permission:deny"
    finally:
        client.close()


def test_sync_client_rejects_an_incompatible_server(tmp_path):
    client = PedacitoClient(tmp_path, argv=_fake(tmp_path, "9.0.0"),
                            timeout_s=15.0)
    try:
        with pytest.raises(ProtocolMismatchError):
            client.start()
    finally:
        client.close()


# --------------------------------------------------------------------------
# asyncio client
# --------------------------------------------------------------------------

def test_async_client_and_stream(tmp_path, fixture):
    async def scenario() -> dict:
        client = AsyncPedacitoClient(tmp_path, argv=_fake(tmp_path),
                                     timeout_s=15.0)
        try:
            hello = await client.start()
            assert hello["protocol_version"] == "0.5.2"
            status = await client.status()
            assert status["busy"] is False
            ask = await client.ask(fixture["sdk"]["ask_task"])
            assert ask.reply == fixture["sdk"]["ask_reply"]
            kinds = []
            async for event in client.ask_stream(fixture["sdk"]["ask_task"]):
                assert isinstance(event, RpcEvent)
                kinds.append(event.kind)
            assert "step" in kinds and kinds[-1] == "rpc_response"
            assert await client.explain("auth") == "about auth"
            assert (await client.steer("focus"))["queued"] is True
            assert (await client.switch_profile("fast"))["profile"] == "fast"
            assert (await client.consolidate())["summary"] == "handoff"
            assert (await client.cancel())["cancelled"] is True
            return {"kinds": kinds}
        finally:
            await client.close()
            await client.close()

    result = asyncio.run(scenario())
    assert result["kinds"]


def test_async_client_permission_callback_can_await(tmp_path, fixture):
    seen: list[str] = []

    async def on_permission(request: PermissionRequest) -> str:
        seen.append(request.request_id)
        return "allow_run"

    async def scenario():
        client = AsyncPedacitoClient(tmp_path, argv=_fake(tmp_path),
                                     timeout_s=15.0,
                                     on_permission=on_permission)
        try:
            result = await client.ask(fixture["sdk"]["permission_task"],
                                      events=False)
            return result
        finally:
            await client.close()

    result = asyncio.run(scenario())
    assert result.reply == "permission:allow_run"
    assert seen == ["perm-1"]


# --------------------------------------------------------------------------
# packaging and the external JS SDK
# --------------------------------------------------------------------------

def test_python_package_does_not_depend_on_node_or_sdks_js():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"pedacito.sdk"' in pyproject
    assert "sdks/js" not in pyproject
    for source in (ROOT / "pedacito" / "sdk").glob("*.py"):
        text = source.read_text(encoding="utf-8")
        assert "node:" not in text, source
        assert "from sdks" not in text and "import sdks" not in text, source


def test_external_js_sdk_exposes_the_same_surface():
    js_root = ROOT / "sdks" / "js"
    package = json.loads((js_root / "package.json").read_text(encoding="utf-8"))
    assert package["type"] == "module"
    assert package["dependencies"] == {}
    assert package.get("devDependencies") == {}
    index = (js_root / "src" / "index.mjs").read_text(encoding="utf-8")
    assert 'PROTOCOL_VERSION = "0.5.2"' in index
    for method in ("start", "hello", "status", "ask", "explain", "steer",
                   "permissionReply", "cancel", "consolidate", "switchProfile",
                   "close"):
        assert method in index, method
    types = (js_root / "src" / "index.d.ts").read_text(encoding="utf-8")
    assert "PedacitoClient" in types and "AskResult" in types
    test_file = js_root / "test" / "conformance.test.mjs"
    assert test_file.is_file()
    assert "rpc_conformance_v052.json" in test_file.read_text(encoding="utf-8")
    assert (js_root / "README.md").is_file()
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert fixture["protocol_version"] == "0.5.2"


def test_sync_client_reports_fresh_pid_after_worker_crash(tmp_path):
    """R09 TRAN-8: after the worker dies, the next request recovers on a new
    process and `status()` reports that real fresh pid (not None)."""
    import threading
    from http.server import BaseHTTPRequestHandler
    from pedacito.local_server import LocalHTTPServer

    class _Models(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            body = json.dumps({"object": "list",
                               "data": [{"id": "fake-model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = json.dumps({
                "choices": [{"message": {"content": "ok"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = LocalHTTPServer(("127.0.0.1", 0), _Models)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    client = None
    try:
        config = tmp_path / "mock.toml"
        config.write_text("[universal]\nvram_gb = 16\n", encoding="utf-8")
        argv = [sys.executable, "-m", "pedacito", "rpc", str(tmp_path),
                "--config", str(config),
                "--url", f"http://127.0.0.1:{port}/v1",
                "--model", "fake-model"]
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(ROOT), env.get("PYTHONPATH", "")) if p)
        client = PedacitoClient(tmp_path, argv=argv, timeout_s=20.0,
                                env=env)
        client.start()
        pid1 = client.status()["pid"]
        assert pid1 == client._proc.pid
        client._proc.kill()
        client._proc.wait(timeout=5)
        pid2 = client.status()["pid"]
        assert isinstance(pid2, int) and pid2 != pid1
        assert pid2 == client._proc.pid
    finally:
        if client is not None:
            client.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)
