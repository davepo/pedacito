"""R05 CLI regressions: `how --lang es` model synthesis and `models scan`
against a Lemonade server whose /api/v0/models omits the per-model state."""

from __future__ import annotations

import argparse
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, discovery, how  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402

_SPANISH_SYNTH = (
    "**En la interfaz gráfica (GUI)**\nElige una opción.\n\n"
    "**En la terminal (CLI)**\nEjecuta `pdc init`.\n\n"
    "**Configuración relevante**\n`language = \"es\"`.")


def _serve(routes):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            hit = routes.get(self.path.split("?")[0])
            if hit is None:
                self.send_response(404)
                self.end_headers()
                return
            code, payload = hit
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = LocalHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_r05_how_lang_es_synthesis_and_models_scan_lists_all(
        tmp_path, monkeypatch, capsys):
    # 1. `how init --lang es` through the CLI model-synthesis path: the
    #    explicit CLI language must reach the synthesis prompt even though the
    #    loaded Config still carries its default `language = "en"`.
    cfg = Config(base_url="http://127.0.0.1:9/v1", model="test-model",
                 api_key="x")
    systems: list[str] = []

    class FakeClient:
        def __init__(self, _cfg):
            pass

        def chat(self, messages, **kwargs):
            systems.append(messages[0]["content"])
            return _SPANISH_SYNTH

    monkeypatch.setattr(how, "config_from_args", lambda args, quiet=False: cfg)
    monkeypatch.setattr(how, "cached_corpus", lambda *a, **k: ([], False))
    monkeypatch.setattr(how, "_server_models", lambda _cfg, timeout=1.5: [
        "test-model"])
    monkeypatch.setattr(how, "LLMClient", FakeClient)
    args = argparse.Namespace(
        lang="es", question=["init"], offline=False, no_model=False,
        fast=False, json=True, url=None, api_key=None, model=None,
        profile=None, safe_mode=False)
    assert how.run_cli(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lang"] == "es"
    assert payload["used_model"] is True
    assert "En la interfaz gráfica" in payload["answer"]
    assert systems and "Latin American Spanish" in systems[0]

    # 2. `models scan` on a Lemonade-shaped server with 11 models where
    #    /api/v0/models entries omit `state` (unknown, not unloaded).
    monkeypatch.delenv("PEDACITO_DISCOVERY_URLS", raising=False)
    monkeypatch.setattr(discovery, "DEFAULT_PORTS", ())
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "user.toml")
    monkeypatch.setattr(cli, "_ask", lambda prompt, default="": "all")
    model_ids = [f"model-{i}" for i in range(1, 12)]
    entries = [{
        "id": mid, "object": "model", "owned_by": "lemonade",
        "recipe": "llamacpp", "labels": ["chat"], "size": 4.0,
        "context_length": 8192,
    } for mid in model_ids]
    srv = _serve({
        "/api/v1/health": (200, {"status": "ok", "all_models_loaded": []}),
        "/v1/models": (200, {"data": entries}),
        "/api/v0/models": (200, {"data": [{k: v for k, v in e.items()
                                           if k != "state"} for e in entries]}),
    })
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        assert discovery.discover_servers(urls=[url], ports=())[0][0] == "Lemonade"
        described = discovery.describe_models(url + "/v1", vram_gb=0)
        assert [m["id"] for m in described] == model_ids
        assert all(m["loaded"] is None for m in described)

        cfgfile = tmp_path / "config.toml"
        rc = cli.main([
            "models", "scan", "--calibrate", "none", "--url", url,
            "--config", str(cfgfile), "--vram-gb", "0"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "(11 model(s))" in out
        assert "(0 model(s))" not in out
        text = cfgfile.read_text(encoding="utf-8")
        assert all(f"[profiles.{mid}]" in text for mid in model_ids)
    finally:
        srv.shutdown()
        srv.server_close()
