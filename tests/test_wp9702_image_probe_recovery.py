"""WP-9702: image probe/generation routing, full errors and event logging.

Hermetic loopback Lemonade-shaped server (no GPU/model calls): the real TOML
loader, roles derivation, imagegen HTTP POST, modelcard save/read, GUI
calibration job and events JSONL are exercised end to end.
"""
from __future__ import annotations

import base64
import json
import threading
import tomllib
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from pedacito import config as config_mod
from pedacito import config_editor, imagegen, model_policy as mp, modelcard, roles
from pedacito.gui import jobs as gui_jobs
from pedacito.gui.core import Job
from pedacito.local_server import LocalHTTPServer

QWEN_IMG = "Qwen-Image-2512-GGUF"
QWEN_TURBO = "Qwen-Image-2.1-Turbo-INT8"
DAISY = "DaisyRose-27B-GGUF-Q4_K_XL"

PNG = (b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
       + (64).to_bytes(4, "big") + (64).to_bytes(4, "big")
       + bytes([8, 2, 0, 0, 0]) + b"\x00\x00\x00\x00")
PNG_B64 = base64.b64encode(PNG).decode("ascii")

MODELS = [
    {"id": QWEN_IMG, "object": "model", "owned_by": "lemonade",
     "labels": ["image"], "recipe": "sd-cpp",
     "size_bytes": 18_000_000_000, "context_length": 32768},
    {"id": QWEN_TURBO, "object": "model", "owned_by": "lemonade",
     "labels": ["image", "edit"], "recipe": "thenoise",
     "size_bytes": 12_000_000_000, "context_length": 32768},
    {"id": DAISY, "object": "model", "owned_by": "lemonade",
     "labels": ["chat", "custom", "tool-calling", "vision"],
     "recipe": "llamacpp", "size_bytes": 16_000_000_000,
     "context_length": 32768},
]


class LemonadeImageFake:
    """Loopback server exposing /v1/models metadata and image generation."""

    def __init__(self, *, fail_status: int = 0, fail_body: dict | None = None):
        self.models = list(MODELS)
        self.requests: list[dict] = []
        self.chat_hits = 0
        self.fail_status = fail_status
        self.fail_body = fail_body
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
                    self._send(200, {"status": "ok",
                                     "all_models_loaded": []})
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
                    parent.requests.append({"path": path, "body": body})
                    if parent.fail_status:
                        self._send(parent.fail_status,
                                   parent.fail_body or {"error": "failed"})
                        return
                    self._send(200, {"data": [{"b64_json": PNG_B64}]})
                    return
                if path.endswith("/chat/completions"):
                    parent.chat_hits += 1
                    self._send(200, {
                        "id": "cmpl-1", "model": body.get("model", DAISY),
                        "choices": [{
                            "index": 0, "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "ok"},
                        }],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                  "total_tokens": 2},
                    })
                    return
                self._send(404, {"error": "not found"})

        self._srv = LocalHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self._srv.server_address[1]}"
        self.v1 = self.base + "/v1"
        self._thread = threading.Thread(target=self._srv.serve_forever,
                                        daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._srv.server_close()


def _write_config(path: Path, base_url: str, *, mode: str = "balanced") -> Path:
    policy = f'model_policy_mode = "{mode}"\n' if mode else ""
    path.write_text(
        policy
        + 'default_profile = "daisyrose-27b"\n'
        + 'auto_evict_servers = false\n'
        + 'auto_detect_context = false\n'
        + 'vram_gb = 24\n\n'
        + '[profiles.daisyrose-27b]\n'
        + f'base_url = "{base_url}"\n'
        + f'model = "{DAISY}"\n'
        + 'provider = "lemonade"\n'
        + 'tier = "medium"\n\n'
        + '[profiles.sd-cpp]\n'
        + f'base_url = "{base_url}"\n'
        + f'model = "{QWEN_IMG}"\n'
        + 'provider = "lemonade"\n'
        + 'modality = "image"\n'
        + 'labels = ["image"]\n'
        + 'recipe = "sd-cpp"\n\n'
        + '[profiles.thenoise]\n'
        + f'base_url = "{base_url}"\n'
        + f'model = "{QWEN_TURBO}"\n'
        + 'provider = "lemonade"\n'
        + 'modality = "image"\n'
        + 'labels = ["image", "edit"]\n'
        + 'recipe = "thenoise"\n',
        encoding="utf-8",
    )
    return path


def _load(tmp_path: Path, cfg_path: Path, *, profile: str = "daisyrose-27b"):
    return config_mod.load(
        root=tmp_path, explicit=cfg_path, profile=profile, use_env=False,
        require_hardware=False, warn_budgets=False,
        upgrade_user_config=False)


@pytest.fixture
def cards(tmp_path, monkeypatch):
    path = tmp_path / "home" / "model_cards.json"
    path.parent.mkdir()
    monkeypatch.setattr(modelcard, "_path", lambda: path)
    return path


def test_metadata_modality_thenoise_and_image_labels():
    assert imagegen.metadata_modality(recipe="thenoise") == "image"
    assert imagegen.metadata_modality(recipe="sd-cpp") == "image"
    assert imagegen.metadata_modality(labels=["image", "edit"]) == "image"
    assert imagegen.profile_modality(
        QWEN_TURBO, labels=["image", "edit"], recipe="thenoise") == "image"


@pytest.mark.parametrize("mode", ["", "balanced"])
def test_balanced_policy_never_hijacks_image_profiles(tmp_path, cards, mode):
    with LemonadeImageFake() as fake:
        cfg_path = _write_config(tmp_path / "config.toml", fake.v1, mode=mode)
        cfg = _load(tmp_path, cfg_path, profile="daisyrose-27b")
        if mode == "balanced":
            # Repro precondition: the text policy prefers DaisyRose.
            res = mp.resolve_cfg_route(cfg)
            assert res.configured and res.selected_profile == "daisyrose-27b"

        for prof, model in (("sd-cpp", QWEN_IMG),
                            ("thenoise", QWEN_TURBO)):
            derived = roles.derive_config(cfg, prof)
            assert derived is not None
            assert derived.model == model
            assert derived.active_profile == prof
            assert derived.base_url == fake.v1

            from_config = imagegen.find_image_profile(cfg, prof)
            assert from_config[0] == prof
            assert from_config[1].model == model

            out = imagegen.generate_image(
                cfg, "a small blue square", profile=prof, root=tmp_path)
            assert out["ok"] is True
            assert out["model"] == model
            assert fake.requests[-1]["body"]["model"] == model

        # Auto discovery picks an image profile, never the text default.
        name, pcfg = imagegen.find_image_profile(cfg)
        assert name in ("sd-cpp", "thenoise")
        assert pcfg.model in (QWEN_IMG, QWEN_TURBO)
        assert fake.chat_hits == 0


@pytest.mark.parametrize("mode", ["balanced"])
@pytest.mark.parametrize("prof,model", [
    ("sd-cpp", QWEN_IMG), ("thenoise", QWEN_TURBO),
])
def test_calibrate_image_model_dispatches_exact_profile_model(
        tmp_path, cards, mode, prof, model):
    with LemonadeImageFake() as fake:
        cfg_path = _write_config(tmp_path / "config.toml", fake.v1, mode=mode)
        cfg = _load(tmp_path, cfg_path, profile=prof)
        card = modelcard.calibrate_image_model(cfg, verbose=False)
        assert card["model"] == model
        assert card["measured"]["image_ok"] is True
        assert fake.requests[-1]["body"]["model"] == model
        assert fake.chat_hits == 0
        modelcard.save_card(card)
        loaded = modelcard.load(cfg)
        assert loaded is not None
        assert loaded["image_ok"] is True
        assert loaded["calibrated_stale"] is False
        # Active text profile identity (size/quant) must not leak into the
        # image profile's card fingerprint in the GUI calibration map.
        text_cfg = _load(tmp_path, cfg_path, profile="daisyrose-27b")
        text_cfg.model_size_bytes = 16_000_000_000
        meta = modelcard.calibration_map(text_cfg)[prof]
        assert meta["image_ok"] is True
        assert meta["calibrated_stale"] is False


def test_image_profile_skips_text_budget_hardware_and_autofit(tmp_path):
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.model = QWEN_TURBO
    cfg.active_profile = "thenoise"
    cfg.profiles = {
        "thenoise": {"base_url": cfg.base_url, "model": QWEN_TURBO,
                     "modality": "image", "labels": ["image"],
                     "recipe": "thenoise"},
    }
    cfg.sources = {"context_tokens": "default", "reserve_tokens": "default"}
    cfg.auto_fit = True
    cfg.auto_detect_context = False
    before = (cfg.context_tokens, cfg.reserve_tokens)
    from pedacito.config import budgets
    assert budgets.missing_hardware(cfg) == []
    assert budgets.auto_fit(cfg, verbose=False, _probe=False) == []
    assert budgets.budget_warnings(cfg) == []
    assert (cfg.context_tokens, cfg.reserve_tokens) == before


def test_import_image_profile_omits_text_llm_defaults():
    entry = {
        "base_url": "http://127.0.0.1:11434/v1", "model": QWEN_TURBO,
        "modality": "image", "labels": ["image", "edit"],
        "recipe": "thenoise", "tier": "medium", "vram_gb": 24,
        "context_tokens": 32768, "provider": "lemonade",
    }
    out = config_editor.upsert_profiles(
        'vram_gb = 24\n', [entry])
    data = tomllib.loads(out)
    body = next(iter(data["profiles"].values()))
    assert body["modality"] == "image"
    assert body["recipe"] == "thenoise"
    assert "tier" not in body
    assert "vram_gb" not in body
    assert "context_tokens" not in body


def test_image_probe_500_surfaces_full_redacted_detail_and_events(
        tmp_path, cards, monkeypatch):
    detail_marker = "FULL-BACKEND-DETAIL-MARKER-9876543210"
    server_error = (
        "Qwen-Image-2.1-Turbo-INT8 failed to load on CUDA: "
        f"{detail_marker} reason=unsupported_operation for this GPU backend; "
        "check llama-server logs and VRAM pressure before retrying"
    )
    secret = "sk-proj-WP9702SECRETTOKENABCDEFGHIJKLMNOPQRSTUVWX"
    error_message = server_error + f" api_key={secret}"
    with LemonadeImageFake(
            fail_status=500,
            fail_body={"error": {"type": "model_load_error",
                                 "message": error_message}}) as fake:
        cfg_path = _write_config(tmp_path / "config.toml", fake.v1,
                                 mode="balanced")
        monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)

        # The CLI-visible card carries the full redacted backend detail.
        cfg = _load(tmp_path, cfg_path, profile="thenoise")
        card = modelcard.calibrate_image_model(cfg, verbose=False)
        assert card["measured"]["image_ok"] is False
        note = "\n".join(card.get("notes") or [])
        assert detail_marker in note
        assert "HTTP 500" in note
        assert QWEN_TURBO in note
        assert fake.v1 in note
        assert secret not in note
        assert len(card["notes"][0]) > 120
        assert len(card["notes"][0]) <= 600
        assert detail_marker in modelcard.render(card)

        # Saved card + status payload expose the same detail.
        modelcard.save_card(card)
        meta = modelcard.card_meta(card)
        assert meta["image_ok"] is False
        assert detail_marker in meta["image_error"]
        assert secret not in meta["image_error"]
        prof_meta = modelcard.profile_calibration(cfg)
        assert detail_marker in prof_meta["image_error"]

        # GUI job: chat output carries full detail; events record the exact
        # probed image model and a matching finish event (never DaisyRose).
        messages: list[dict] = []

        class FakeState:
            lock = threading.RLock()
            root = tmp_path

            def __init__(self, current_cfg):
                self.cfg = current_cfg

            def add_message(self, role, text="", **extra):
                msg = {"role": role, "text": text, **extra}
                messages.append(msg)
                return msg

        monkeypatch.setattr(gui_jobs, "STATE", FakeState(cfg))
        job = Job(7, "calibrate", "calibrating profile thenoise")
        job.run_id = "wp9702-probe-run"
        gui_jobs.run_calibrate(job, {"profile": "thenoise",
                                     "mode": "quick"})
        joined = "\n".join(m["text"] for m in messages)
        assert detail_marker in joined
        assert secret not in joined
        assert "HTTP 500" in joined

        records = []
        for path in (tmp_path / ".pedacito" / "events").glob("*.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                rec = json.loads(line)
                if rec.get("run_id") == "wp9702-probe-run":
                    records.append(rec)
        starts = [r for r in records if r.get("kind") == "run_start"]
        finishes = [r for r in records if r.get("kind") == "finish"]
        assert starts and all(r.get("model") == QWEN_TURBO for r in starts)
        assert finishes and all(r.get("model") == QWEN_TURBO
                                for r in finishes)
        assert any(r.get("ok") is False for r in finishes)
        assert all(r.get("model") != DAISY for r in records)
        assert fake.chat_hits == 0


def test_frontend_and_tui_surface_full_image_error_detail():
    root = Path(__file__).resolve().parents[1]
    providers = (root / "pedacito" / "gui" / "static" / "views"
                 / "settings_providers.js").read_text(encoding="utf-8")
    plan = (root / "pedacito" / "gui" / "static" / "views"
            / "plan.js").read_text(encoding="utf-8")
    settings = (root / "pedacito" / "gui" / "static"
                / "settings.js").read_text(encoding="utf-8")
    assert "cal.image_error" in providers
    assert "gui.cal.image_failed" in providers
    assert "cal.image_error" in plan
    assert "item.image_error" in settings
    for code in ("en", "es", "fr", "de", "pt-br", "ja", "zh"):
        catalog = json.loads(
            (root / "pedacito" / "locales" / f"{code}.json").read_text(
                encoding="utf-8"))
        assert "gui.cal.image_failed" in catalog
        assert "{message}" in catalog["gui.cal.image_failed"]
