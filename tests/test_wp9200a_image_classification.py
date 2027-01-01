"""WP-9200.1: authoritative image-model classification, metadata forwarding,
config hygiene, VRAM eviction, and image-card fingerprint invalidation.

Real-boundary regressions: a loopback Lemonade-shaped HTTP server serves
`/v1/models` metadata (`labels`/`recipe`), real TOML files live on disk, and
the real CLI HTTP/route/scan/import paths are exercised.
"""
from __future__ import annotations

import base64
import json
import sys
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import cli, config_editor, discovery, imagegen, modelcard, servers
from pedacito.config import Config
from pedacito.gui import core
from pedacito.local_server import LocalHTTPServer
from test_gui import gui as _shared_gui  # noqa: F401


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui

PNG = b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" \
    + (64).to_bytes(4, "big") + (64).to_bytes(4, "big") \
    + bytes([8, 2, 0, 0, 0]) + b"\x00\x00\x00\x00"
PNG_B64 = base64.b64encode(PNG).decode("ascii")

FLUX = "FLUX-3-Image-Klein-pup-Uncensored-GGUF-Q8_0"
QWEN21 = "Qwen-Image-2.1-Turbo-GGUF-modelscope-Q8_0"
QWEN_IMG = "Qwen-Image-2512-GGUF"
TEXT = "qwen3-8b"

MODELS = [
    {"id": QWEN_IMG, "object": "model", "owned_by": "lemonade",
     "labels": ["image"], "recipe": "sd-cpp",
     "size_bytes": 18_000_000_000, "context_length": 32768},
    {"id": FLUX, "object": "model", "owned_by": "lemonade",
     "labels": ["chat", "custom", "vision", "tool-calling"],
     "recipe": "llamacpp", "size_bytes": 8_000_000_000,
     "context_length": 8192},
    {"id": QWEN21, "object": "model", "owned_by": "lemonade",
     "labels": ["chat", "custom"], "recipe": "llamacpp",
     "size_bytes": 12_000_000_000, "context_length": 8192},
    {"id": TEXT, "object": "model", "owned_by": "lemonade",
     "labels": ["chat"], "recipe": "llamacpp",
     "size_bytes": 5_000_000_000, "context_length": 32768},
]


class LemonadeFake:
    """A real loopback HTTP server with Lemonade-style metadata."""

    def __init__(self, models=None, loaded=None):
        self.models = list(models if models is not None else MODELS)
        self.loaded = list(loaded if loaded is not None
                           else [FLUX, QWEN21, QWEN_IMG, TEXT])
        self.unloaded: list[str] = []
        self.image_ok = True
        parent = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split("?")[0]
                if path in ("/v1/models", "/api/v1/models"):
                    self._send(200, {"object": "list", "data": parent.models})
                    return
                if path in ("/api/v1/health", "/v1/health", "/health"):
                    self._send(200, {
                        "status": "ok",
                        "all_models_loaded": [
                            {"model_name": m, "pinned": False}
                            for m in parent.loaded
                        ],
                    })
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    body = {}
                path = self.path.split("?")[0]
                if path.endswith("/images/generations"):
                    if not parent.image_ok:
                        self._send(500, {"error": {
                            "type": "unsupported_operation",
                            "message": "Image generation not supported by gpu"}})
                        return
                    self._send(200, {"data": [{"b64_json": PNG_B64}]})
                    return
                if path in ("/v1/unload", "/api/v1/unload"):
                    name = str(body.get("model_name") or body.get("model") or "")
                    parent.unloaded.append(name)
                    if name in parent.loaded:
                        parent.loaded.remove(name)
                    self._send(200, {"ok": True})
                    return
                if path.endswith("/chat/completions"):
                    self._send(200, {
                        "id": "cmpl-1", "model": body.get("model", TEXT),
                        "choices": [{
                            "index": 0, "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "ok"},
                        }],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 1,
                                  "total_tokens": 6},
                    })
                    return
                self._send(404, {"error": "not found"})

        self._srv = LocalHTTPServer(("127.0.0.1", 0), H)
        self.port = self._srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.v1 = self.base + "/v1"
        self._thread = threading.Thread(target=self._srv.serve_forever,
                                        daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


# ------------------------------------------------------- classification ------

def test_metadata_is_authoritative_over_name_markers():
    assert imagegen.is_image_model(
        FLUX, labels=["chat", "vision", "tool-calling"],
        recipe="llamacpp") is False
    assert imagegen.is_image_model(
        QWEN21, labels=["chat", "custom"], recipe="llamacpp") is False
    assert imagegen.is_image_model(
        "flux-with-text-labels", labels=["text"]) is False
    assert imagegen.is_image_model(
        "flux-with-ollama-recipe", recipe="ollama") is False
    assert imagegen.is_image_model(
        "flux-with-vllm-recipe", recipe="vllm") is False
    assert imagegen.is_image_model(
        "flux-with-mlx-recipe", recipe="mlx") is False
    assert imagegen.is_image_model(QWEN_IMG, labels=["image"],
                                   recipe="sd-cpp") is True
    assert imagegen.is_image_model("custom-gen", labels=["image"]) is True
    assert imagegen.is_image_model("custom-gen", recipe="sd-cpp") is True
    # Metadata-free endpoints are the only place the name heuristic runs.
    assert imagegen.is_image_model("flux-schnell") is True
    assert imagegen.is_image_model("qwen-vl-max") is False
    # Explicit modality still wins first.
    assert imagegen.is_image_model(
        FLUX, labels=["chat"], recipe="llamacpp", modality="image") is True
    assert imagegen.is_image_model(
        QWEN_IMG, labels=["image"], recipe="sd-cpp", modality="text") is False


def test_profile_catalog_has_no_unconditional_image_name_fallback():
    cfg = Config()
    cfg.active_profile = "one"
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.model = "model-x"
    cfg.profiles = {
        "one": {"base_url": cfg.base_url, "model": "custom-image-model"},
        "two": {"base_url": cfg.base_url, "model": "custom-image-model",
                "modality": "image"},
    }
    details = {p["name"]: p for p in core.profile_catalog(cfg, {})}
    assert details["one"]["is_image_model"] is False
    assert details["two"]["is_image_model"] is True


def test_calibration_chat_only_metadata_outranks_image_name(home,
                                                            monkeypatch):
    """R10-F05: an image-named chat-only model must be calibrated as text and
    never receive an image probe or image_generation card, while a genuine
    image generator with metadata-free profile config stays image."""
    mimic = "qwen-image-mimic-TEXT-ONLY"
    models = [
        {"id": mimic, "object": "model", "owned_by": "lemonade",
         "labels": ["chat", "custom", "tool-calling"], "recipe": "llamacpp",
         "size_bytes": 5_000_000_000, "context_length": 32768},
        {"id": QWEN_IMG, "object": "model", "owned_by": "lemonade",
         "labels": ["image"], "recipe": "sd-cpp",
         "size_bytes": 18_000_000_000, "context_length": 32768},
    ]
    with LemonadeFake(models=models, loaded=[mimic]) as fake:
        cfg = Config()
        cfg.base_url = fake.v1
        cfg.model = mimic
        cfg.active_profile = "default"
        cfg.profiles = {"default": {"base_url": fake.v1, "model": mimic}}
        cfg.auto_refresh_model_catalog = False
        cfg.auto_evict_servers = False
        cfg.auto_fit = False
        cfg.auto_detect_context = False
        cfg.sources = {}
        assert imagegen.profile_is_image_model(
            cfg, probe_server=True) is False

        class _ChatOnlyClient:
            chars_per_token = 3.2
            stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                     "cached_tokens": 0, "cache_write_tokens": 0,
                     "seconds": 0.0, "cost": 0.0, "by_site": {}}

            def chat_json(self, messages, schema, max_tokens, **kw):
                return {"action": "done", "reasoning": "r"}

            def chat(self, messages, max_tokens, **kw):
                return "ok"

            def model_info(self):
                return {}

        image_probes: list = []
        monkeypatch.setattr(
            imagegen, "generate_image",
            lambda *a, **kw: image_probes.append((a, kw)) or {
                "ok": True, "format": "png", "width": 1, "height": 1,
                "elapsed_s": 0.0})
        card = modelcard.calibrate(_ChatOnlyClient(), cfg, verbose=False,
                                   quick=True)
        assert image_probes == []
        assert card.get("modality") != "image"
        assert "image_generation" not in (
            card.get("measured") or {}).get("specialties", [])
        assert card.get("labels") == ["chat", "custom", "tool-calling"]
        assert card.get("recipe") == "llamacpp"

        img_cfg = Config()
        img_cfg.base_url = fake.v1
        img_cfg.model = QWEN_IMG
        img_cfg.active_profile = "img"
        img_cfg.profiles = {"img": {"base_url": fake.v1, "model": QWEN_IMG}}
        assert imagegen.profile_is_image_model(
            img_cfg, probe_server=True) is True


# ------------------------------------------------- scan/import forwarding ----

def test_scan_and_import_forward_metadata_and_persist_text(gui):
    with LemonadeFake() as fake:
        status, j = gui.post("/api/models/scan", {"urls": [fake.v1],
                                                  "vram_gb": 24})
        assert status == 200 and j["ok"], j
        rows = {r["model_id"]: r for r in j["models"]
                if r["server_url"] == fake.v1}
        assert rows[FLUX]["is_image_model"] is False
        assert rows[FLUX]["modality"] == "text"
        assert rows[FLUX]["labels"] == ["chat", "custom", "vision",
                                        "tool-calling"]
        assert rows[FLUX]["recipe"] == "llamacpp"
        assert rows[QWEN_IMG]["is_image_model"] is True
        assert rows[QWEN_IMG]["modality"] == "image"
        assert rows[QWEN_IMG]["labels"] == ["image"]
        assert rows[QWEN_IMG]["recipe"] == "sd-cpp"
        assert rows[QWEN21]["is_image_model"] is False
        assert rows[QWEN21]["recipe"] == "llamacpp"

        payload = []
        for key, name in ((QWEN_IMG, "qwen_img"), (FLUX, "flux_vision"),
                          (QWEN21, "qwen21"), (TEXT, "qwen_text")):
            r = rows[key]
            payload.append({
                "profile_name": name, "provider": r.get("provider", ""),
                "base_url": r["server_url"], "model": r["model_id"],
                "context_length": r["context_length"], "vram_gb": 16,
                "is_image_model": r["is_image_model"],
                "modality": r["modality"], "labels": r["labels"],
                "recipe": r["recipe"],
            })
        # A caller that lies about is_image_model still obeys server metadata.
        payload[1]["is_image_model"] = True
        payload[1]["modality"] = "image"
        status, j = gui.post("/api/models/import", {"models": payload})
        assert status == 200 and j["ok"], j
        data = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
        profiles = data["profiles"]
        assert profiles["qwen_img"]["modality"] == "image"
        assert profiles["flux_vision"]["modality"] == "text"
        assert profiles["qwen21"]["modality"] == "text"
        # The plain text model gets no redundant modality line.
        assert "modality" not in profiles["qwen_text"]


def test_cli_models_scan_forwards_metadata_and_writes_text(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "DEFAULT_PORTS", ())
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "missing-user.toml")
    monkeypatch.delenv("PEDACITO_DISCOVERY_URLS", raising=False)
    # Pin the hardware budget so this metadata-forwarding regression does not
    # depend on the CI runner's memory (macos-15 has ~7 GB unified RAM, which
    # would honestly classify the 8B TEXT model as too large and skip it).
    monkeypatch.setattr(discovery, "detected_hardware_memory",
                        lambda: {"ram_gb": 64.0, "vram_gb": 24.0})
    with LemonadeFake() as fake:
        cfgfile = tmp_path / "config.toml"
        rc = cli.main(["models", "scan", "--yes", "--calibrate", "none",
                       "--url", fake.base, "--config", str(cfgfile)])
        assert rc == 0
        text = cfgfile.read_text(encoding="utf-8")
        data = tomllib.loads(text)
        by_model = {p["model"]: p for p in data["profiles"].values()}
        assert by_model[QWEN_IMG]["modality"] == "image"
        assert by_model[FLUX]["modality"] == "text"
        assert by_model[QWEN21]["modality"] == "text"
        assert "modality" not in by_model[TEXT]

        # The CLI entry helper itself forwards labels/recipe/modality.
        entries = cli._to_scan_entry({
            "id": FLUX, "base_url": fake.v1, "labels": ["chat", "vision"],
            "recipe": "llamacpp"})
        assert entries["labels"] == ["chat", "vision"]
        assert entries["recipe"] == "llamacpp"
        assert entries["modality"] == "text"
        # ...and upserting writes explicit text, never modality = "image".
        out = config_editor.upsert_profiles('vram_gb = 8\n', [entries])
        _flat, profiles = config_editor.validate_text(out)
        only = next(iter(profiles.values()))
        assert only["modality"] == "text"


def test_frontend_do_import_forwards_metadata():
    p = (Path(__file__).resolve().parents[1] / "pedacito" / "gui"
         / "static" / "views" / "settings_providers.js")
    text = p.read_text(encoding="utf-8")
    imp = text[text.index("function doImport("):]
    assert "modality: r.modality" in imp
    assert "labels: r.labels" in imp
    assert "recipe: r.recipe" in imp


# ------------------------------------------------------- config --check -----

def test_config_check_normalizes_mislabeled_image_profiles(tmp_path, home,
                                                           monkeypatch):
    cfgfile = tmp_path / "config.toml"
    with LemonadeFake() as fake:
        cfgfile.write_text(
            'default_profile = "qwen3"\n'
            'vram_gb = 8\n'
            'auto_evict_servers = false\n\n'
            '[profiles.qwen3]\n'
            f'base_url = "{fake.v1}"\n'
            f'model = "{TEXT}"\n\n'
            '[profiles.qwen_img]\n'
            f'base_url = "{fake.v1}"\n'
            f'model = "{QWEN_IMG}"\n'
            'modality = "image"  # keep me\n\n'
            '[profiles.flux_vision]\n'
            f'base_url = "{fake.v1}"\n'
            f'model = "{FLUX}"\n'
            'modality = "image"\n\n'
            '[profiles.qwen21]\n'
            f'base_url = "{fake.v1}"\n'
            f'model = "{QWEN21}"\n'
            'modality = "image"\n\n'
            '[profiles.other_server]\n'
            'base_url = "http://127.0.0.1:9/v1"\n'
            f'model = "{FLUX}"\n'
            'modality = "image"\n',
            encoding="utf-8")
        rc = cli.main(["config", "--check", "--config", str(cfgfile),
                       "--root", str(tmp_path)])
        assert rc == 0
        text = cfgfile.read_text(encoding="utf-8")
        data = tomllib.loads(text)
        profiles = data["profiles"]
        assert profiles["qwen_img"]["modality"] == "image"
        assert profiles["flux_vision"]["modality"] == "text"
        assert profiles["qwen21"]["modality"] == "text"
        assert "modality" not in profiles["qwen3"]
        # Other endpoints are never probed or rewritten.
        assert profiles["other_server"]["modality"] == "image"
        assert cfgfile.with_name(cfgfile.name + ".bak").is_file()


# --------------------------------------------------- resident LLM eviction --

def test_evict_resident_llms_uses_metadata_not_flux_name(monkeypatch):
    with LemonadeFake(loaded=[FLUX, QWEN21, QWEN_IMG, TEXT]) as fake:
        monkeypatch.setattr(servers, "_lease_protected",
                            lambda state, model, cfg: False)
        result = servers.evict_resident_llms_for_image(
            {"name": "lemon", "kind": "lemonade", "provider": "lemonade",
             "base_url": fake.v1},
            image_model=QWEN_IMG, config=Config())
        assert result["applicable"] is True and result["ok"] is True
        assert set(fake.unloaded) == {FLUX, QWEN21, TEXT}
        assert QWEN_IMG not in fake.unloaded
        skipped = set(result["skipped"])
        assert QWEN_IMG in skipped
        assert FLUX not in skipped and QWEN21 not in skipped


# ------------------------------------------- image card fingerprint/badges --

def _image_cfg(base_url, model=QWEN_IMG) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.modality = "image"
    cfg.active_profile = "img"
    cfg.image_profile = "img"
    cfg.profiles = {"img": {"base_url": base_url, "model": model,
                            "modality": "image"}}
    cfg.auto_evict_servers = False
    cfg.auto_fit = False
    cfg.auto_detect_context = False
    cfg.timeout = 5.0
    return cfg


def test_calibrate_image_model_records_fingerprint_and_metadata(home):
    with LemonadeFake() as fake:
        cfg = _image_cfg(fake.v1)
        card = modelcard.calibrate_image_model(cfg, verbose=False)
        assert card["measured"]["image_ok"] is True
        assert isinstance(card.get("fingerprint"), dict) and card["fingerprint"]
        assert card["labels"] == ["image"]
        assert card["recipe"] == "sd-cpp"
        meta = modelcard.card_meta(card)
        assert meta["is_image_model"] is True
        assert meta["image_ok"] is True
        assert meta["image_invalidated"] == ""


def test_non_image_image_card_and_text_modality_are_invalidated(home):
    assert modelcard._card_is_image(
        {"modality": "text", "model": "flux-schnell",
         "measured": {"image_ok": True}}) is False
    bad = {
        "version": modelcard.CARD_VERSION, "key": "k", "ts": time.time(),
        "model": FLUX, "url": "http://127.0.0.1:1/v1", "modality": "image",
        "labels": ["chat", "vision"], "recipe": "llamacpp",
        "measured": {"overall": 10.0, "image_ok": True}, "choices": {},
        "fingerprint": {"model_digest": "abc"},
    }
    meta = modelcard.card_meta(bad)
    assert meta["is_image_model"] is False
    assert meta["image_ok"] is False
    assert meta["image_invalidated"] == "non_image_metadata"
    assert meta["card_score"] == 0.0

    stale = {
        "version": modelcard.CARD_VERSION, "key": "k",
        "ts": time.time() - 40 * 86400, "model": QWEN_IMG,
        "url": "http://127.0.0.1:1/v1", "modality": "image",
        "measured": {"overall": 10.0, "image_ok": True}, "choices": {},
        "fingerprint": {"model_digest": "abc"},
    }
    meta = modelcard.card_meta(stale)
    assert meta["calibrated_stale"] is True
    assert meta["image_ok"] is False
    assert meta["card_score"] == 0.0
    assert meta["image_invalidated"] == "stale"


def test_unfingerprinted_image_card_is_not_verified(home):
    card = {
        "version": modelcard.CARD_VERSION,
        "key": "http://127.0.0.1:1/v1|" + QWEN_IMG, "ts": time.time(),
        "model": QWEN_IMG, "url": "http://127.0.0.1:1/v1",
        "modality": "image",
        "measured": {"overall": 10.0, "image_ok": True}, "choices": {},
    }
    meta = modelcard.card_meta(card)
    assert meta["image_ok"] is False
    assert meta["card_score"] == 0.0
    assert meta["image_invalidated"] == "missing_fingerprint"

    cfg = _image_cfg("http://127.0.0.1:1/v1")
    modelcard.save_card(card)
    loaded = modelcard.load(cfg)
    assert loaded is not None
    assert loaded["image_ok"] is False
    prof = modelcard.profile_calibration(cfg)
    assert prof["image_ok"] is False


def test_failing_image_endpoint_card_never_shows_verified(home):
    with LemonadeFake() as fake:
        cfg = _image_cfg(fake.v1)
        ok_card = modelcard.calibrate_image_model(cfg, verbose=False)
        assert modelcard.card_meta(ok_card)["image_ok"] is True
        fake.image_ok = False
        failed = modelcard.calibrate_image_model(cfg, verbose=False)
        assert failed["measured"]["image_ok"] is False
        meta = modelcard.card_meta(failed)
        assert meta["image_ok"] is False
        assert meta["card_score"] == 0.0
        modelcard.save_card(failed)
        assert modelcard.profile_calibration(cfg)["image_ok"] is False
