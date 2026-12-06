"""WP-8107: local image VRAM handoff, Lemonade residency and texture preview.

Covers the four acceptance areas without any real model server:

* same-server Lemonade LLM eviction before `/v1/images/generations`, the one
  automatic retry after an OOM response, and the status message;
* the hard wall-clock timeout and Stop (`cancel_event`) cancellation path;
* Lemonade `all_models_loaded` parsing in ``servers.py``, the GUI payload and
  the TUI `/servers` renderer, plus the remote-hardware label that replaces a
  misleading ``0.0 / 0.0 GB``;
* the GUI seamless-texture preset and 2x2 tile preview markup, CSS and
  bilingual locale keys.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]

from pedacito import config as config_mod  # noqa: E402
from pedacito import imagegen, servers, session_ctx, tools  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402

Config = config_mod.Config

# A valid 1x1 PNG; enough for the magic-byte sniff and the dimension reader.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAusB9Y9Zl1sAAAAASUVORK5CYII=")
_PNG_B64 = base64.b64encode(_PNG).decode("ascii")


class _Resp:
    def __init__(self, status: int, payload=None, text: str = ""):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        return self._payload

    def close(self):
        pass


def _img_cfg(base_url="http://127.0.0.1:9/v1", **kw) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = "flux-schnell"
    cfg.modality = "image"
    cfg.image_profile = "flux"
    cfg.profiles = {"flux": {"base_url": base_url, "model": "flux-schnell",
                             "modality": "image"}}
    cfg.auto_evict_servers = True
    cfg.auto_fit = False
    cfg.auto_detect_context = False
    cfg.timeout = 5.0
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _zero_mem() -> dict:
    return {
        "ram": {"total_gb": 0.0, "used_gb": 0.0, "percent": 0.0},
        "vram": {"total_gb": 0.0, "used_gb": 0.0, "percent": 0.0,
                 "cards": []},
        "ram_total_gb": 0.0, "ram_used_gb": 0.0,
        "vram_total_gb": 0.0, "vram_used_gb": 0.0,
        "available": False,
    }


def _24gb_mem() -> dict:
    return {
        "ram": {"total_gb": 64.0, "used_gb": 32.0, "percent": 50.0},
        "vram": {"total_gb": 24.0, "used_gb": 20.0, "percent": 83.3,
                 "cards": []},
        "ram_total_gb": 64.0, "ram_used_gb": 32.0,
        "vram_total_gb": 24.0, "vram_used_gb": 20.0,
        "available": True,
    }


def _lemonade_state(**kw) -> dict:
    state = {
        "name": "lemon", "kind": "lemonade", "provider": "lemonade",
        "base_url": "http://127.0.0.1:8000/v1", "online": True,
        "models": ["qwen3.8-flash", "flux-schnell"],
        "loaded_models": ["qwen3.8-flash"],
        "all_models_loaded": ["qwen3.8-flash"],
        "pinned_models": [], "loading_models": [], "pinned": False,
        "remote": False,
    }
    state.update(kw)
    return state


# ------------------------------------------------------- eviction + retry ----


def test_same_server_llm_is_evicted_before_image_generation(monkeypatch,
                                                            tmp_path):
    """The resident text LLM on the Lemonade endpoint is unloaded first, and
    the image model itself is kept."""
    calls: list[tuple[str, str]] = []

    def fake_evict(server, model="", config=None, **kw):
        calls.append((str(server), str(model)))
        return {
            "ok": True,
            "applicable": True,
            "server": "lemon",
            "kind": "lemonade",
            "evicted": [{"ok": True, "model": "qwen3.8-flash",
                         "detail": "POST /v1/unload"}],
            "skipped": ["flux-schnell"],
            "message": ("VRAM handoff: unloaded qwen3.8-flash from Lemonade "
                        "before generating"),
        }

    monkeypatch.setattr(servers, "evict_resident_llms_for_image", fake_evict)
    monkeypatch.setattr(servers, "evict_other_local_servers",
                        lambda *a, **k: {"ok": True, "evicted": []})
    posts: list[dict] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        posts.append(json or {})
        return _Resp(200, {"data": [{"b64_json": _PNG_B64}]})

    monkeypatch.setattr(imagegen.requests, "post", fake_post)
    result = imagegen.generate_image(_img_cfg(), "a brick wall",
                                     root=tmp_path)

    assert result["ok"] is True
    assert result["vram_handoff"].startswith("VRAM handoff:")
    assert "qwen3.8-flash" in result["vram_handoff"]
    assert calls == [("http://127.0.0.1:9/v1", "flux-schnell")]
    assert len(posts) == 1
    assert posts[0]["model"] == "flux-schnell"


def test_one_automatic_retry_after_vram_oom(monkeypatch, tmp_path):
    """An OOM response triggers one eviction + retry, never an endless loop."""
    evictions: list[str] = []

    def fake_evict(server, model="", config=None, **kw):
        evictions.append(str(model))
        return {
            "ok": True, "applicable": True,
            "evicted": [{"ok": True, "model": "qwen3.8-flash"}],
            "skipped": [],
            "message": ("VRAM handoff: unloaded qwen3.8-flash from Lemonade "
                        "before generating"),
        }

    monkeypatch.setattr(servers, "evict_resident_llms_for_image", fake_evict)
    monkeypatch.setattr(servers, "evict_other_local_servers",
                        lambda *a, **k: {"ok": True, "evicted": []})
    responses = [
        _Resp(500, text="CUDA out of memory while loading the diffusion model"),
        _Resp(200, {"data": [{"b64_json": _PNG_B64}]}),
    ]
    posts: list[dict] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        posts.append(json or {})
        return responses.pop(0)

    monkeypatch.setattr(imagegen.requests, "post", fake_post)
    result = imagegen.generate_image(_img_cfg(), "a metal grate",
                                     root=tmp_path)

    assert result["ok"] is True
    assert result["retried"] is True
    assert len(posts) == 2
    assert len(evictions) == 2                 # proactive + post-OOM retry
    assert "retried once after an out-of-memory response" \
        in result["vram_handoff"]


def test_eviction_helper_keeps_image_pinned_and_leased_models(monkeypatch):
    state = _lemonade_state(
        loaded_models=["qwen3.8-flash", "flux-schnell", "gemma-pinned",
                       "leased-model"],
        pinned_models=["gemma-pinned"])
    unloaded: list[str] = []

    def fake_unload(server, model="", config=None, **kw):
        unloaded.append(str(model))
        return {"ok": True, "action": "unload", "model": model,
                "server": "lemon", "detail": "done"}

    monkeypatch.setattr(servers, "unload_server_model", fake_unload)
    monkeypatch.setattr(servers, "_lease_protected",
                        lambda server, model, config: model == "leased-model")
    result = servers.evict_resident_llms_for_image(
        state, "flux-schnell", _img_cfg())

    assert unloaded == ["qwen3.8-flash"]
    assert "flux-schnell" in result["skipped"]
    assert "gemma-pinned" in result["skipped"]
    assert "leased-model" in result["skipped"]
    assert result["applicable"] is True
    assert result["ok"] is True


# ---------------------------------------------- hard timeout + cancellation --


def test_generate_image_hard_timeout_cancels_the_request(monkeypatch, tmp_path):
    def slow_post(url, headers=None, json=None, timeout=None):
        time.sleep(1.0)
        return _Resp(200, {"data": [{"b64_json": _PNG_B64}]})

    monkeypatch.setattr(imagegen.requests, "post", slow_post)
    cfg = _img_cfg(auto_evict_servers=False)
    started = time.monotonic()
    with pytest.raises(imagegen.ImageGenError) as excinfo:
        imagegen.generate_image(cfg, "slow", root=tmp_path, timeout=0.15)
    elapsed = time.monotonic() - started

    assert "timed out after" in str(excinfo.value)
    assert elapsed < 0.8


def test_generate_image_cancel_event_stops_in_flight_request(monkeypatch,
                                                             tmp_path):
    def slow_post(url, headers=None, json=None, timeout=None):
        time.sleep(1.0)
        return _Resp(200, {"data": [{"b64_json": _PNG_B64}]})

    monkeypatch.setattr(imagegen.requests, "post", slow_post)
    cancel_event = threading.Event()
    timer = threading.Timer(0.05, cancel_event.set)
    timer.start()
    cfg = _img_cfg(auto_evict_servers=False)
    started = time.monotonic()
    try:
        with pytest.raises(imagegen.ImageGenError) as excinfo:
            imagegen.generate_image(cfg, "stop me", root=tmp_path,
                                    timeout=5.0,
                                    cancel_event=cancel_event)
    finally:
        timer.cancel()
    elapsed = time.monotonic() - started

    assert "cancelled" in str(excinfo.value).lower()
    assert elapsed < 0.8


def test_tool_generate_image_propagates_the_session_cancel_event(
        monkeypatch, tmp_path):
    captured: dict = {}

    def fake_generate(cfg, prompt, **kw):
        captured.update(kw)
        return {"rel_path": "a.png", "format": "png", "width": 1,
                "height": 1, "bytes": len(_PNG), "vram_handoff": ""}

    monkeypatch.setattr(imagegen, "generate_image", fake_generate)
    monkeypatch.setattr(tools, "_policy_denied", lambda *a, **k: "")
    cfg = Config()
    cfg.allow_image_gen = True
    cfg.allow_write = True
    ctx = session_ctx.SessionContext(root=tmp_path, cfg=cfg)
    with session_ctx.use_session(ctx):
        out = tools.tool_generate_image(
            SimpleNamespace(root=tmp_path), cfg, "a cat")

    assert out.startswith("Generated image saved to a.png")
    assert captured.get("cancel_event") is ctx.cancel_event


# ------------------------------------------------- Lemonade residency parse --


def test_all_models_loaded_is_the_authoritative_resident_set(monkeypatch):
    """`/v1/models` may list every downloaded recipe without markers; the
    health body's `all_models_loaded` is what the GUI/TUI must show."""
    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/v1/models"):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [
                {"id": "qwen3.8-flash"},
                {"id": "flux-schnell"},
                {"id": "gemma-3-27b"},
            ]})
        if url.endswith("/v1/health"):
            return SimpleNamespace(status_code=200, json=lambda: {
                "all_models_loaded": [
                    {"model_name": "qwen3.8-flash", "pinned": True},
                    {"model_name": "flux-schnell", "pinned": False},
                ]})
        return SimpleNamespace(status_code=404, json=lambda: {})

    monkeypatch.setattr(servers.requests, "get", fake_get)
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:8000/v1"
    cfg.active_profile = "lemon"
    cfg.profiles = {"lemon": {
        "base_url": "http://127.0.0.1:8000/v1",
        "model": "qwen3.8-flash", "provider": "lemonade"}}

    state = servers.list_server_states(cfg)[0]
    assert state["kind"] == "lemonade"
    assert state["loaded_models"] == ["qwen3.8-flash", "flux-schnell"]
    assert state["all_models_loaded"] == state["loaded_models"]
    assert state["pinned_models"] == ["qwen3.8-flash"]


def test_gui_servers_payload_exposes_all_models_loaded(monkeypatch):
    state = _lemonade_state(
        loaded_models=["qwen3.8-flash", "flux-schnell"],
        all_models_loaded=["qwen3.8-flash", "flux-schnell"],
        pinned_models=["qwen3.8-flash"])
    monkeypatch.setattr(servers, "list_server_states",
                        lambda *a, **k: [state])
    cfg = Config()
    payload = gui_server._server_payload(cfg, memory=_24gb_mem())

    row = payload["servers"][0]
    assert row["all_models_loaded"] == ["qwen3.8-flash", "flux-schnell"]
    assert row["loaded_models"] == row["all_models_loaded"]
    assert row["pinned_models"] == ["qwen3.8-flash"]


def test_tui_servers_report_uses_the_parsed_resident_set():
    state = _lemonade_state(
        loaded_models=["qwen3.8-flash", "flux-schnell"],
        all_models_loaded=["qwen3.8-flash", "flux-schnell"])
    text = servers.format_server_states([state], _24gb_mem())
    assert "qwen3.8-flash, flux-schnell" in text
    assert "no model resident" not in text


# ------------------------------------------ remote hardware vs zero totals ----


def test_remote_server_without_vram_reports_hardware_unknown():
    state = _lemonade_state(
        base_url="http://192.168.1.50:8000/v1", remote=True,
        loaded_models=["qwen3.8-flash"])
    label = servers.hardware_label(_zero_mem(), [state])
    assert label == "remote server: hardware unknown"

    text = servers.format_server_states([state], _zero_mem())
    assert "remote server: hardware unknown" in text
    assert "0.0 / 0.0 GB" not in text
    assert "remote" in text.lower()


def test_loopback_server_with_zero_vram_keeps_the_zero_reading():
    state = _lemonade_state(base_url="http://127.0.0.1:8000/v1")
    label = servers.hardware_label(_zero_mem(), [state])
    assert label.startswith("VRAM: 0.0 / 0.0 GB")
    assert "remote server" not in label


def test_gui_payload_flags_unknown_remote_hardware(monkeypatch):
    state = _lemonade_state(
        base_url="http://192.168.1.50:8000/v1", remote=True,
        loaded_models=["qwen3.8-flash"])
    monkeypatch.setattr(servers, "list_server_states",
                        lambda *a, **k: [state])
    payload = gui_server._server_payload(Config(), memory=_zero_mem())

    assert payload["hardware_label"] == "remote server: hardware unknown"
    assert payload["badge"] == "remote server: hardware unknown"
    assert payload["remote_hardware_unknown"] is True
    assert payload["servers"][0]["remote"] is True


# ------------------------------------- seamless preset + 2x2 tile preview ----


def test_apply_image_preset_appends_guidance_once():
    plain = "mossy stone wall"
    once = imagegen.apply_image_preset(plain, "seamless")
    twice = imagegen.apply_image_preset(once, "seamless")

    assert plain in once
    assert once == twice
    assert "seamless tileable texture" in once
    assert "edge-to-edge" in once
    assert imagegen.apply_image_preset(plain, "") == plain
    assert imagegen.apply_image_preset(plain, "unknown") == plain
    assert imagegen.apply_image_preset(
        plain, "Seamless tileable texture") == once


def test_gui_image_dialog_has_preset_and_2x2_tile_preview():
    static = ROOT / "pedacito" / "gui" / "static"
    app_js = (static / "app.js").read_text(encoding="utf-8")
    app_css = (static / "app.css").read_text(encoding="utf-8")
    gui_dir = ROOT / "pedacito" / "gui"
    gui_sources = [gui_dir / "server.py",
                   *sorted((gui_dir / "routes").glob("*.py"))]
    gui_py = "\n".join(path.read_text(encoding="utf-8")
                       for path in gui_sources)

    assert "imgGenPreset" in app_js
    assert "gui.image.preset_seamless" in app_js
    assert "seamlessGuidance" in app_js
    assert "imgGenTilePreview" in app_js
    assert "img-gen-tile-grid" in app_js
    assert "i < 4" in app_js                    # four repeated tiles
    assert "tileImgs.forEach" in app_js
    assert "gui.image.tile_preview" in app_js
    assert "j.vram_handoff" in app_js

    assert ".img-gen-tile-grid" in app_css
    assert "grid-template-columns: repeat(2" in app_css

    assert "apply_image_preset" in gui_py
    assert 'body.get("preset")' in gui_py


def test_gui_image_generate_applies_the_seamless_preset(monkeypatch, tmp_path):
    captured: dict = {}

    def fake_generate(cfg, prompt, **kw):
        captured["prompt"] = prompt
        return {"path": str(tmp_path / "t.png"), "rel_path": "t.png",
                "format": "png", "width": 1, "height": 1,
                "bytes": len(_PNG), "elapsed_s": 0.1,
                "model": "flux-schnell", "profile": "flux",
                "vram_handoff": "", "retried": False}

    monkeypatch.setattr(imagegen, "generate_image", fake_generate)
    monkeypatch.setattr(gui_server, "_effective_root", lambda: tmp_path)
    monkeypatch.setattr(gui_server.STATE, "cfg", _img_cfg())
    code, body = gui_server.POST_ROUTES["/api/image/generate"](
        {}, {"prompt": "mossy stone wall", "preset": "seamless"})

    assert code == 200 and body["ok"] is True
    assert "mossy stone wall" in captured["prompt"]
    assert "seamless tileable texture" in captured["prompt"]
    assert "edge-to-edge" in captured["prompt"]


def test_new_locale_keys_exist_in_every_catalog():
    keys = {
        "gui.image.preset_label",
        "gui.image.preset_none",
        "gui.image.preset_seamless",
        "gui.image.seamless_guidance",
        "gui.image.tile_preview",
        "gui.image.tile_preview_alt",
        "gui.image.tile_preview_title",
        "gui.servers.hardware_unknown",
        "tui.servers.hardware_unknown",
    }
    for code in ("en", "es", "fr", "de", "pt-br", "ja", "zh"):
        path = ROOT / "pedacito" / "locales" / f"{code}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        missing = sorted(keys - set(data))
        assert not missing, (code, missing)
        for key in keys:
            assert data[key].strip(), (code, key)
    en = json.loads(
        (ROOT / "pedacito" / "locales" / "en.json").read_text(
            encoding="utf-8"))
    assert en["gui.servers.hardware_unknown"] == \
        "remote server: hardware unknown"
    assert "Seamless" in en["gui.image.preset_seamless"]
