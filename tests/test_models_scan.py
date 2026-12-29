"""B3: `pedacito models scan` -- discovery, selection, profile writing, and
the calibration orchestration."""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, config_editor, discovery, modelcard, setup_wizard
from pedacito import config as config_mod
from pedacito.cli import cmd_tools
from pedacito.local_server import LocalHTTPServer


def _serve(routes, port=0):
    """Run a fake server; `routes` maps a path to (status_code, payload)."""

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            hit = routes.get(path)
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

    srv = LocalHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.delenv("PEDACITO_DISCOVERY_URLS", raising=False)
    servers = []

    def start(routes, port=0):
        srv = _serve(routes, port)
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    yield start
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def _lmstudio(models):
    return {
        "/api/v0/models": (200, {"data": [
            {"id": m["id"], "type": m.get("type", "llm"),
             "state": m.get("state", "loaded")} for m in models]}),
        "/v1/models": (200, {"data": models}),
    }


@pytest.mark.live_probe
def test_describe_models_filters_embedding_and_too_big(fake):
    gib = 1024 ** 3
    url = fake(_lmstudio([
        {"id": "model-a", "size_bytes": 1_000_000, "context_length": 4096},
        {"id": "text-embedding-small", "type": "embeddings",
         "size_bytes": 1_000_000},
        {"id": "huge-70b", "size_bytes": 70 * gib, "context_length": 32768},
    ]))
    base = url + "/v1"
    out = discovery.describe_models(base, vram_gb=8)
    assert [m["id"] for m in out] == ["model-a"]
    assert out[0]["loaded"] is True
    assert out[0]["size_bytes"] == 1_000_000


def test_scan_calibrate_skips_fresh_and_orders_loaded_first(monkeypatch):
    monkeypatch.setattr(modelcard, "load",
                        lambda cfg: "card" if cfg.model == "fresh" else None)
    calls: list[str] = []

    def fake_calibrate(client, cfg, verbose, quick):
        calls.append(cfg.model)
        return {"version": modelcard.CARD_VERSION, "key": "k", "ts": 0,
                "model": cfg.model, "url": cfg.base_url, "measured": {},
                "choices": {}, "notes": [], "repeats": 1, "seconds": 0.0}

    monkeypatch.setattr(modelcard, "calibrate", fake_calibrate)
    monkeypatch.setattr(modelcard, "save_card", lambda card: Path("x"))

    class FakeClient:
        def __init__(self, cfg):
            self.cfg = cfg

        def check(self):
            pass

        def warmup(self):
            pass

    monkeypatch.setattr(cli, "LLMClient", FakeClient)
    models = [
        {"id": "unloaded", "base_url": "http://x/v1", "vram_gb": 8},
        {"id": "fresh", "base_url": "http://x/v1", "vram_gb": 8, "loaded": True},
        {"id": "loaded", "base_url": "http://x/v1", "vram_gb": 8, "loaded": True},
    ]
    cli._scan_calibrate(models, quick=True)
    # 'fresh' has a card (skipped); 'loaded' (loaded) precedes 'unloaded'
    assert calls == ["loaded", "unloaded"]


def test_models_scan_writes_profiles(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(discovery, "DEFAULT_PORTS", ())       # no real ports
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "no-config.toml")
    gib = 1024 ** 3
    url = fake(_lmstudio([
        {"id": "model-a", "size_bytes": int(8.9 * gib), "context_length": 32768},
    ]))
    cfgfile = tmp_path / "config.toml"
    rc = cli.main(["models", "scan", "--yes", "--calibrate", "none",
                   "--url", url, "--config", str(cfgfile)])
    assert rc == 0
    text = cfgfile.read_text(encoding="utf-8")
    assert "[profiles.model-a]" in text
    assert f'base_url = "{url}/v1"' in text
    assert 'model = "model-a"' in text
    assert "# added by pedacito models scan," in text
    # the result is a valid, loadable config
    cfg = config_mod.load(explicit=cfgfile, use_env=False,
                          require_hardware=False, warn_budgets=False)
    assert "model-a" in cfg.profiles
    # identity only: the new profile never carries card-choice keys
    assert config_editor.profile_body(text, "model-a").get("prompt_pack") is None


def test_models_scan_is_idempotent(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(discovery, "DEFAULT_PORTS", ())
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "no-config.toml")
    gib = 1024 ** 3
    url = fake(_lmstudio([
        {"id": "model-a", "size_bytes": int(8.9 * gib), "context_length": 32768},
    ]))
    cfgfile = tmp_path / "config.toml"
    args = ["models", "scan", "--yes", "--calibrate", "none",
            "--url", url, "--config", str(cfgfile)]
    assert cli.main(args) == 0
    first = cfgfile.read_text(encoding="utf-8")
    assert cli.main(args) == 0
    # a re-scan appends nothing (and the backup keeps the prior file)
    assert cfgfile.read_text(encoding="utf-8") == first
    assert first.count("[profiles.model-a]") == 1


def test_models_scan_passes_per_origin_auth_and_writes_provider(
        tmp_path, monkeypatch):
    """`pedacito models scan` carries each profile's key to its own origin
    (plus STRATA_API_KEY/AVALON_API_KEY) and writes provider for the local-MoE
    / Lemonade runtimes so the profile classifies as its real daemon."""
    monkeypatch.setattr(discovery, "DEFAULT_PORTS", ())
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "user.toml")
    (tmp_path / "user.toml").write_text(
        '[profiles.strata]\n'
        'base_url = "http://127.0.0.1:8090/v1"\n'
        'model = "some-model-7b"\n'
        'provider = "strata"\n'
        'api_key = "sk-strata"\n',
        encoding="utf-8")
    seen = {}

    def fake_discover(*a, **k):
        seen["discover_auth"] = k.get("auth")
        return [("Strata", "http://127.0.0.1:8090/v1", ["some-model-7b"])]

    def fake_describe(base_url, *a, **k):
        seen["describe_auth"] = k.get("auth")
        return [{"id": "some-model-7b", "base_url": base_url, "loaded": True}]

    monkeypatch.setattr(discovery, "discover_servers", fake_discover)
    monkeypatch.setattr(discovery, "describe_models", fake_describe)
    cfgfile = tmp_path / "config.toml"
    rc = cli.main(["models", "scan", "--yes", "--calibrate", "none",
                   "--config", str(cfgfile)])
    assert rc == 0
    key = discovery.normalize_url("http://127.0.0.1:8090/v1")
    assert seen["discover_auth"][key] == {"Authorization": "Bearer sk-strata"}
    assert seen["describe_auth"][key] == {"Authorization": "Bearer sk-strata"}
    text = cfgfile.read_text(encoding="utf-8")
    assert 'provider = "strata"' in text
    assert 'tier = "local-moe"' in text


def _scan_fixture_models(base_url):
    gib = 1024 ** 3
    return [
        {"id": "DaisyRose-27B-GGUF-Q4_K_XL", "base_url": base_url,
         "loaded": None, "size_bytes": int(17.3 * gib),
         "context_length": 32768},
        {"id": "Qwen3.5-4B-3D-Coder-Q8_0", "base_url": base_url,
         "loaded": None, "size_bytes": int(4.8 * gib),
         "context_length": 32768},
    ]


def test_interactive_scan_default_is_safe_recommended_not_all(
        capsys, monkeypatch):
    base = "http://127.0.0.1:11434/v1"
    models = _scan_fixture_models(base)
    for m in models:
        discovery.annotate_model_record(m, installed=True, vram_gb=16,
                                        ram_gb=64)
    by_id = {m["id"]: m for m in models}
    assert by_id["DaisyRose-27B-GGUF-Q4_K_XL"]["fit_class"] == "too_large"
    assert by_id["DaisyRose-27B-GGUF-Q4_K_XL"]["fit_label"] == \
        "Too large for VRAM"
    assert by_id["Qwen3.5-4B-3D-Coder-Q8_0"]["fit_class"] == "fits"
    seen = {}

    def fake_ask(prompt, default=""):
        seen["prompt"] = prompt
        seen["default"] = default
        return default

    monkeypatch.setattr(cli, "_ask", fake_ask)
    picked = cli._interactive_pick("Lemonade", base, models)
    out = capsys.readouterr().out
    assert [m["id"] for m in picked] == ["Qwen3.5-4B-3D-Coder-Q8_0"]
    assert "recommended" in seen["prompt"].lower()
    assert seen["default"] != "all"
    assert "[recommended]" in out
    assert "[Too large for VRAM]" in out

    # Explicitly typing `all` remains opt-in and selects every fresh model.
    monkeypatch.setattr(cli, "_ask", lambda prompt, default="": "all")
    assert [m["id"] for m in cli._interactive_pick("Lemonade", base, models)] \
        == ["DaisyRose-27B-GGUF-Q4_K_XL", "Qwen3.5-4B-3D-Coder-Q8_0"]


def test_scan_enter_selects_safe_4b_and_default_profile_not_27b(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(discovery, "DEFAULT_PORTS", ())
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "no-config.toml")
    monkeypatch.setattr(discovery, "detected_hardware_memory",
                        lambda: {"ram_gb": 64.0, "vram_gb": 16.0})
    base = "http://127.0.0.1:11434/v1"
    monkeypatch.setattr(
        discovery, "discover_servers",
        lambda *a, **k: [("Lemonade", base,
                          [m["id"] for m in _scan_fixture_models(base)])])

    def fake_describe(url, *a, **k):
        rows = _scan_fixture_models(base)
        for rec in rows:
            discovery.annotate_model_record(
                rec, installed=True, vram_gb=k.get("vram_gb", 0),
                ram_gb=k.get("ram_gb", 0))
        return rows

    monkeypatch.setattr(discovery, "describe_models", fake_describe)
    # Simulate pressing Enter at every prompt (VRAM + model picker).
    monkeypatch.setattr(cli, "_ask", lambda prompt, default="": default)
    cfgfile = tmp_path / "config.toml"
    rc = cli.main(["models", "scan", "--calibrate", "none",
                   "--url", base, "--config", str(cfgfile)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[recommended]" in out
    assert "[Too large for VRAM]" in out
    text = cfgfile.read_text(encoding="utf-8")
    flat, profiles = config_editor.validate_text(text, str(cfgfile))
    assert "qwen3_5-4b-3d-coder-q8-0" in profiles
    assert "daisyrose-27b-gguf-q4-k-xl" not in profiles
    assert flat["default_profile"] == "qwen3_5-4b-3d-coder-q8-0"
    assert profiles["qwen3_5-4b-3d-coder-q8-0"]["model"] == \
        "Qwen3.5-4B-3D-Coder-Q8_0"


def test_fit_badge_is_honest_for_ram_fallback(monkeypatch):
    rec = {"id": "qwen3-14b", "size_bytes": int(8.9 * 1024 ** 3)}
    discovery.annotate_model_record(rec, installed=True, vram_gb=0,
                                    ram_gb=64)
    assert rec["fit_class"] == "fits"
    assert rec["fit_info"]["fit_basis"] == "ram"
    assert rec["fit_label"] != "Fits VRAM"
    assert rec["fit_label"] == "Fits RAM"
    assert rec["fit_info"]["fit_label"] == "Fits RAM"


def _scan_config_text(base_url):
    return (
        'default_profile = "daisyrose-27b-gguf-q4-k-xl"\n\n'
        '[profiles.daisyrose-27b-gguf-q4-k-xl]\n'
        f'base_url = "{base_url}"\n'
        'model = "DaisyRose-27B-GGUF-Q4_K_XL"\n'
        'tier = "large"\n'
        'provider = "lemonade"\n\n'
        '[profiles.qwen3_5-4b-3d-coder-q8-0]\n'
        f'base_url = "{base_url}"\n'
        'model = "Qwen3.5-4B-3D-Coder-Q8_0"\n'
        'tier = "tiny"\n'
        'provider = "lemonade"\n'
    )


def test_setup_updates_default_and_resolves_existing_profile_name(tmp_path):
    base = "http://127.0.0.1:11434/v1"
    target = tmp_path / "config.toml"
    target.write_text(_scan_config_text(base), encoding="utf-8")

    # Profile-name form (`--model <scanned profile>`) resolves to the real
    # server id, reuses the scanned profile, and updates default_profile.
    ok, name, err = setup_wizard._write_setup_config(
        target, base_url=base, model="qwen3_5-4b-3d-coder-q8-0",
        tier="tiny", vram_gb=16, runtime="lemonade")
    assert ok and not err
    assert name == "qwen3_5-4b-3d-coder-q8-0"
    flat, profiles = config_editor.validate_text(
        target.read_text(encoding="utf-8"), str(target))
    assert flat["default_profile"] == "qwen3_5-4b-3d-coder-q8-0"
    assert profiles["qwen3_5-4b-3d-coder-q8-0"]["model"] == \
        "Qwen3.5-4B-3D-Coder-Q8_0"
    assert "qwen3-5-4b-3d-coder-q8-0" not in profiles
    assert sorted(profiles) == ["daisyrose-27b-gguf-q4-k-xl",
                                "qwen3_5-4b-3d-coder-q8-0"]

    # Real model id also switches default away from the 27B profile.
    target.write_text(_scan_config_text(base), encoding="utf-8")
    ok, name, err = setup_wizard._write_setup_config(
        target, base_url=base, model="Qwen3.5-4B-3D-Coder-Q8_0",
        tier="tiny", vram_gb=16, runtime="lemonade")
    assert ok and not err and name == "qwen3_5-4b-3d-coder-q8-0"
    flat, profiles = config_editor.validate_text(
        target.read_text(encoding="utf-8"), str(target))
    assert flat["default_profile"] == "qwen3_5-4b-3d-coder-q8-0"


def test_setup_profile_name_resolves_before_calibration_and_doctor_probes_it(
        tmp_path, monkeypatch):
    base = "http://127.0.0.1:11434/v1"
    target = tmp_path / "config.toml"
    target.write_text(_scan_config_text(base), encoding="utf-8")
    hw = setup_wizard.HardwareProbe(
        "linux", "x86_64", 16.0, 16.0, "detected", 100.0, (),
        ({"label": "Lemonade", "runtime": "lemonade", "base_url": base,
          "models": ["Qwen3.5-4B-3D-Coder-Q8_0"]},))
    calibrated: list[str] = []

    def fake_cal(**kwargs):
        calibrated.append(str(kwargs.get("model") or ""))
        return ({"ok": True, "skipped": False},
                {"ok": True, "skipped": True})

    monkeypatch.setattr(setup_wizard, "probe_hardware", lambda **k: hw)
    monkeypatch.setattr(setup_wizard, "detect_installed_models", lambda: ())
    monkeypatch.setattr(setup_wizard, "router_cache_status", lambda: {})
    monkeypatch.setattr(setup_wizard, "_calibrate_and_smoke", fake_cal)
    res = setup_wizard.run_setup(
        non_interactive=True, yes=True, skip_smoke=True, practice=False,
        runtime="lemonade", model="qwen3_5-4b-3d-coder-q8-0",
        config_path=target)
    assert res["ok"] is True
    assert calibrated == ["Qwen3.5-4B-3D-Coder-Q8_0"]
    flat, profiles = config_editor.validate_text(
        target.read_text(encoding="utf-8"), str(target))
    assert flat["default_profile"] == "qwen3_5-4b-3d-coder-q8-0"
    assert profiles["qwen3_5-4b-3d-coder-q8-0"]["model"] == \
        "Qwen3.5-4B-3D-Coder-Q8_0"
    assert "qwen3-5-4b-3d-coder-q8-0" not in profiles

    # `pdc doctor` loads the updated default and probes that 4B model.
    cfg = config_mod.load(explicit=target, use_env=False,
                          require_hardware=False, warn_budgets=False,
                          upgrade_user_config=False)
    assert cfg.active_profile == "qwen3_5-4b-3d-coder-q8-0"
    assert cfg.model == "Qwen3.5-4B-3D-Coder-Q8_0"
    probed: list[str] = []

    class FakeClient:
        chars_per_token = 0.0

        def __init__(self, run_cfg):
            probed.append(str(run_cfg.model))

        def check(self, warn=False):
            return "Qwen3.5-4B-3D-Coder-Q8_0"

        def loaded_models(self):
            return {}

        def warmup(self):
            pass

        def probe_json_modes(self):
            return [("json_schema", True, "ok")]

        def model_info(self):
            return {}

        def doctor_prompt_cache(self):
            return "ok"

    monkeypatch.setattr(cmd_tools, "LLMClient", FakeClient)
    monkeypatch.setattr(modelcard, "apply", lambda _cfg: None)
    monkeypatch.setattr(modelcard, "load", lambda _cfg: None)
    from pedacito import deps as deps_mod
    monkeypatch.setattr(deps_mod, "missing_required_runtime_deps",
                        lambda: [])
    args = cli.build_parser().parse_args(
        ["config", "--doctor", "--config", str(target), str(tmp_path)])
    rc = cmd_tools._cmd_config(args, cfg)
    assert rc == 0
    assert probed == ["Qwen3.5-4B-3D-Coder-Q8_0"]
