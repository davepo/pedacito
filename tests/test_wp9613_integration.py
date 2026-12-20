"""WP-9613 application integration tests through CLI/client/campaign surfaces.

All hosted destinations are loopback priced mock HTTP servers. No paid probes,
no external network. Covers allow/deny/narrow/stale/restart/one-use consent/
pre-flight liability bound/local verification/local retry.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from pedacito import campaign_cockpit, hybrid_routing as rescue
from pedacito.campaign_gates import ProfilePolicyEnforcer
from pedacito.cli import dispatch
from pedacito.config import Config
from pedacito.llm import LLMClient
from pedacito.local_server import LocalHTTPServer

FILE_CANARY = "CANARY-FILE-9613-cli"
LOG_CANARY = "CANARY-LOG-9613-cli"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        self.server.captures.append({
            "path": self.path,
            "raw": raw,
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        body = json.dumps(self.server.body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


class _Server:
    def __init__(self):
        self.httpd = LocalHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.captures = []
        self.httpd.body = {
            "advice": "local patch suggestion: update src/app.py",
            "cost_usd": 0.01,
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
            "choices": [{"message": {"content": "local fix"},
                         "finish_reason": "stop"}],
        }
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    @property
    def endpoint(self) -> str:
        return f"{self.origin}/v1/chat/completions"

    @property
    def captures(self):
        return self.httpd.captures

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@pytest.fixture()
def server():
    srv = _Server()
    try:
        yield srv
    finally:
        srv.close()


def _config_toml(path: Path, origin: str, *, consent: bool = True) -> Path:
    path.write_text(f'''hybrid_consent = {"true" if consent else "false"}
hybrid_rescue_policy = "balanced"
hybrid_rescue_allowed_providers = ["provider-a"]
hybrid_rescue_allowed_endpoints = ["{origin}"]
hybrid_rescue_allowed_categories = ["file_content", "logs", "history"]
hybrid_rescue_max_cost_usd = 0.05
max_cost = 1.0
strict_cost_budget = true
max_tokens_answer = 512
price_input_per_mtok = 1.0
price_output_per_mtok = 2.0

[profiles.mock]
base_url = "{origin}/v1"
model = "model-a"
provider = "provider-a"
price_input_per_mtok = 1.0
price_output_per_mtok = 2.0
''', encoding="utf-8")
    return path


def _run(capsys, argv):
    code = dispatch.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def _spec(tmp_path: Path, server: _Server, name: str, data: dict) -> Path:
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _destination(server: _Server) -> dict:
    return {
        "provider": "provider-a",
        "endpoint": server.endpoint,
        "upstream": "upstream-a",
        "transport": "compatibility",
        "model": "model-a",
        "local": False,
    }


def _base_params(server: _Server) -> dict:
    return {
        "blocker": {"reason": "local verifier fails after 2 retries",
                    "local_model": "local-7b", "evidence": "unit check failed",
                    "attempts": 2},
        "destination": _destination(server),
        "segments": [
            {"id": "file:src/app.py", "kind": "file_content",
             "path": "src/app.py", "text": f"VALUE = '{FILE_CANARY}'\n"},
            {"id": "log:logs/run.log", "kind": "logs",
             "path": "logs/run.log", "text": f"run failed {LOG_CANARY}"},
        ],
        "max_cost_usd": 0.05,
        "project": "demo",
    }


def test_cli_loopback_narrow_restart_one_use_apply_verify_and_zero_egress_denials(
        tmp_path, server, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    cfg_path = _config_toml(tmp_path / "cfg.toml", server.origin)
    common = ["--root", str(tmp_path), "--config", str(cfg_path),
              "--profile", "mock", "--json"]

    # Permission denial / missing WP-9618 consent: zero hosted requests.
    denied_cfg = _config_toml(tmp_path / "denied.toml", server.origin,
                              consent=False)
    spec = _spec(tmp_path, server, "preview", _base_params(server))
    code, out, err = _run(capsys, [
        "campaign", "rescue", "preview", "--spec", str(spec),
        "--root", str(tmp_path), "--config", str(denied_cfg),
        "--profile", "mock", "--json"])
    assert code == 2
    assert server.captures == []
    assert "consent" in (out + err).lower() or "denied" in (out + err).lower()

    # Excess liability beyond max_cost denied BEFORE send (zero requests).
    over = _base_params(server)
    over["max_cost_usd"] = 0.00001
    over_spec = _spec(tmp_path, server, "over", over)
    code, out, err = _run(capsys, [
        "campaign", "rescue", "preview", "--spec", str(over_spec), *common])
    assert code == 2
    assert server.captures == []

    # Preview: shows exact payload/destination/liability, sends nothing.
    code, out, err = _run(capsys, [
        "campaign", "rescue", "preview", "--spec", str(spec), *common])
    assert code == 0, err
    preview = json.loads(out)["preview"]
    assert server.captures == []
    assert preview["destination"]["provider"] == "provider-a"
    assert preview["max_cost_usd"] == 0.05
    assert preview["estimated_upper_bound_usd"] is not None
    assert preview["estimated_upper_bound_usd"] <= preview["max_cost_usd"]
    payload = preview["canonical_payload_json"]
    assert FILE_CANARY in payload and LOG_CANARY in payload

    # Narrow context: only the file segment remains; consent bound to narrow.
    narrow_params = _base_params(server)
    narrow_params["preview_id"] = preview["preview_id"]
    narrow_params["keep_segment_ids"] = ["file:src/app.py"]
    narrow_spec = _spec(tmp_path, server, "narrow", narrow_params)
    code, out, err = _run(capsys, [
        "campaign", "rescue", "narrow", "--spec", str(narrow_spec), *common])
    assert code == 0, err
    narrowed = json.loads(out)["preview"]
    assert narrowed["payload_hash"] != preview["payload_hash"]
    assert FILE_CANARY in narrowed["canonical_payload_json"]
    assert LOG_CANARY not in narrowed["canonical_payload_json"]

    # Authorize durable one-use consent in one CLI process.
    auth_spec = _spec(tmp_path, server, "auth", {
        "preview_id": narrowed["preview_id"], "nonce": "cli-once-1"})
    code, out, err = _run(capsys, [
        "campaign", "rescue", "authorize", "--spec", str(auth_spec), *common])
    assert code == 0, err
    assert json.loads(out)["consent"]["used"] is False
    assert server.captures == []

    # Dispatch in a fresh process/session (restart): state reloaded from disk.
    dispatch_spec = _spec(tmp_path, server, "dispatch", {"nonce": "cli-once-1"})
    code, out, err = _run(capsys, [
        "campaign", "rescue", "dispatch", "--spec", str(dispatch_spec), *common])
    assert code == 0, err
    dispatched = json.loads(out)
    assert dispatched["outcome"]["status"] == "consulted"
    assert dispatched["outcome"]["cost_usd"] == 0.01
    assert len(server.captures) == 1
    raw = server.captures[0]["raw"].decode("utf-8")
    assert FILE_CANARY in raw and LOG_CANARY not in raw

    # Replay after restart/use is refused with zero new requests.
    code, out, err = _run(capsys, [
        "campaign", "rescue", "dispatch", "--spec", str(dispatch_spec), *common])
    assert code == 2
    assert len(server.captures) == 1
    assert "consent_replayed" in (out + err)

    # Apply only after local snapshot check + real local verification; the
    # other full preview (with logs) was declined and sends nothing.
    full_pv = rescue.rescue_workflow_action(
        _load_cfg(cfg_path, tmp_path), tmp_path, "preview",
        _base_params(server), transport=lambda env: pytest.fail("no egress"))
    declined = rescue.rescue_workflow_action(
        _load_cfg(cfg_path, tmp_path), tmp_path, "decline",
        {"preview_id": full_pv["preview"]["preview_id"]})
    assert declined["outcome"]["status"] == "declined"
    assert len(server.captures) == 1

    apply_spec = _spec(tmp_path, server, "apply", {
        "consultation_id": dispatched["consultation_id"],
        "verify_command": "test -s .pedacito/rescue/applied/" +
                          dispatched["consultation_id"] + ".txt",
    })
    code, out, err = _run(capsys, [
        "campaign", "rescue", "apply", "--spec", str(apply_spec), *common])
    assert code == 0, err
    applied = json.loads(out)["result"]
    assert applied["status"] == "verified"
    assert applied["applied"] is True and applied["verified"] is True

    # Local retry path uses a separate local-only loopback model server and
    # causes zero hosted requests.
    local_srv = _Server()
    try:
        local_params = _base_params(server)
        local_params["max_cost_usd"] = 0.05
        pv2 = rescue.rescue_workflow_action(
            _load_cfg(cfg_path, tmp_path), tmp_path, "preview", local_params)
        retry_res = rescue.rescue_workflow_action(
            _load_cfg(cfg_path, tmp_path), tmp_path, "local-retry", {
                "preview_id": pv2["preview"]["preview_id"],
                "model": "local-14b", "run_local": True,
                "max_tokens": 128,
                "destination": {
                    "provider": "local",
                    "endpoint": local_srv.origin + "/v1",
                    "transport": "compatibility",
                    "model": "local-14b", "local": True},
            })
        assert retry_res["result"]["executed"] is True
        assert retry_res["result"]["success"] is True
        assert retry_res["result"]["hosted_egress_bytes"] == 0
        assert len(local_srv.captures) == 1
        assert len(server.captures) == 1
    finally:
        local_srv.close()


def _load_cfg(path: Path, root: Path) -> Config:
    from pedacito.config.loader import load
    return load(root=root, explicit=str(path), profile="mock",
                require_hardware=False, warn_budgets=False)


def test_stale_advice_snapshot_mismatch_refused_preserves_changes(
        tmp_path, server, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    cfg_path = _config_toml(tmp_path / "cfg.toml", server.origin)
    source = tmp_path / "src" / "app.py"
    source.parent.mkdir(parents=True)
    source.write_text(f"VALUE = '{FILE_CANARY}'\n", encoding="utf-8")
    cfg = _load_cfg(cfg_path, tmp_path)
    params = _base_params(server)
    params.pop("segments")
    params["snapshot_paths"] = ["src/app.py"]
    params["files"] = [{"id": "file:src/app.py", "path": "src/app.py",
                        "text": f"VALUE = '{FILE_CANARY}'\n"}]
    pv = campaign_cockpit.rescue_action(tmp_path, cfg, "preview", params)
    consent = campaign_cockpit.rescue_action(
        tmp_path, cfg, "authorize",
        {"preview_id": pv["preview"]["preview_id"], "nonce": "stale-1"})
    assert consent["consent"]["nonce"] == "stale-1"
    out = campaign_cockpit.rescue_action(
        tmp_path, cfg, "dispatch", {"nonce": "stale-1"})
    assert out["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1

    source.write_text(f"VALUE = '{FILE_CANARY}'\n# local change preserved\n",
                      encoding="utf-8")
    with pytest.raises(campaign_cockpit.CockpitError) as excinfo:
        campaign_cockpit.rescue_action(tmp_path, cfg, "apply", {
            "consultation_id": out["consultation_id"],
            "snapshot_paths": ["src/app.py"],
            "verify_command": "true"})
    assert excinfo.value.status == 409
    assert "stale" in excinfo.value.detail
    assert "local change preserved" in source.read_text(encoding="utf-8")
    assert not (tmp_path / ".pedacito" / "rescue" / "applied").exists() or \
        not list((tmp_path / ".pedacito" / "rescue" / "applied").glob("*"))


def test_client_and_campaign_gate_share_durable_one_use_state(
        tmp_path, server):
    cfg_path = _config_toml(tmp_path / "cfg.toml", server.origin)
    cfg = _load_cfg(cfg_path, tmp_path)
    cfg._root = str(tmp_path)
    params = _base_params(server)
    params.pop("segments")
    params["segments"] = [{"id": "file:src/app.py", "kind": "file_content",
                           "path": "src/app.py",
                           "text": f"VALUE = '{FILE_CANARY}'\n"}]
    # Client path creates preview via its config and SendGate session.
    client = LLMClient(cfg)
    pv = client.rescue_action("preview", params, root=tmp_path)
    assert server.captures == []
    consent = client.rescue_action(
        "authorize", {"preview_id": pv["preview"]["preview_id"],
                      "nonce": "shared-once"}, root=tmp_path)
    assert consent["consent"]["nonce"] == "shared-once"
    assert server.captures == []

    # Campaign/gate factory opens the same durable state in a new session.
    session = ProfilePolicyEnforcer(cfg).scoped_rescue_context(tmp_path)
    outcome = session.dispatch("shared-once")
    assert outcome.status == "consulted"
    assert len(server.captures) == 1

    # Fresh client sees used=True on disk: replay refused after restart.
    client2 = LLMClient(cfg)
    session2 = client2.scoped_rescue_session(root=tmp_path)
    with pytest.raises(rescue.RescueConsentError) as replay:
        session2.dispatch("shared-once")
    assert "consent_replayed" in replay.value.reasons
    assert len(server.captures) == 1

    # Denied outbound policy/provider with zero requests through campaign path.
    bad = _base_params(server)
    bad["destination"] = {**_destination(server), "provider": "provider-z"}
    with pytest.raises(campaign_cockpit.CockpitError) as denied:
        campaign_cockpit.rescue_action(tmp_path, cfg, "preview", bad)
    assert denied.value.status == 403
    assert server.captures == [*server.captures][:1]
    assert len(server.captures) == 1


def test_pre_send_billing_headroom_blocks_before_egress(tmp_path, server):
    # A tiny global ledger headroom refuses the reservation before bytes.
    cfg_path = _config_toml(tmp_path / "cfg.toml", server.origin)
    cfg = _load_cfg(cfg_path, tmp_path)
    from pedacito import billing
    ledger = billing.create_task_ledger(
        "headroom-test", max_cost_usd=0.0005, strict=True,
        workspace_root=tmp_path)
    session = rescue.rescue_session_from_cfg(cfg, tmp_path,
                                             billing_ledger=ledger)
    pv = session.preview(
        rescue.RescueBlocker(reason="blocked", local_model="local-7b",
                             attempts=2),
        destination=rescue._coerce_destination(_destination(server)),
        segments=rescue._coerce_segments(_base_params(server)["segments"]),
        max_cost_usd=0.05, project="demo")
    assert pv.estimated_upper_bound_usd is not None
    consent = session.authorize(pv)
    with pytest.raises(rescue.RescueDenied) as refused:
        session.dispatch(consent)
    assert any("billing" in r or "max_cost" in r for r in refused.value.reasons)
    assert server.captures == []
    assert consent.used is False


def test_secret_canary_never_reaches_preview_state_audit_or_hosted_endpoint(
        tmp_path, server, monkeypatch, capsys):
    secret = "sk-ant-api03-Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2Jh1Gf0Dc"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    from pedacito.config.loader import load
    cfg_path = _config_toml(tmp_path / "cfg.toml", server.origin)
    text = cfg_path.read_text(encoding="utf-8").replace(
        '["file_content", "logs", "history"]',
        '["file_content", "logs", "history", "secret"]')
    cfg_path.write_text(text, encoding="utf-8")
    cfg = load(root=tmp_path, explicit=str(cfg_path), profile="mock",
               require_hardware=False, warn_budgets=False)
    params = _base_params(server)
    params["segments"] = [{
        "id": "file:src/app.py", "kind": "file_content",
        "path": "src/app.py", "text": f"API_KEY = '{secret}'\n"}]
    with pytest.raises(campaign_cockpit.CockpitError) as denied:
        campaign_cockpit.rescue_action(tmp_path, cfg, "preview", params)
    assert denied.value.status == 403
    assert server.captures == []
    for p in (tmp_path / ".pedacito").rglob("*") if (
            tmp_path / ".pedacito").exists() else ():
        if p.is_file():
            assert secret not in p.read_text(encoding="utf-8", errors="ignore")
