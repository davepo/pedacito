"""WP-9200.2: ImageGen error handling, active profile resolution, pre-warmup
attachment validation, vision label propagation, scratchpad Save validation,
and cancellable cold-load UX.

Real-boundary regressions: a loopback Lemonade-shaped HTTP server, real CLI
argparse entry, real HTTP GUI routes, real TUI turn dispatch, and real TOML
config files -- no fabricated SimpleNamespace interface bypasses.
"""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import cli, config as config_mod, explain, imagegen, tui
from pedacito.config import Config
from pedacito.gui import core as gui_core
from pedacito.gui.routes import files as files_routes
from tests.helpers.v092_harnesses import (
    LoopbackMultiProviderServer,
    TINY_PNG_BYTES,
)
from test_gui import gui as _shared_gui  # noqa: F401


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _image_cfg(base_url: str, model: str = "mock-image",
               profile: str = "mockimg") -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.modality = "image"
    cfg.active_profile = profile
    cfg.image_profile = profile
    cfg.profiles = {profile: {"base_url": base_url, "model": model,
                              "modality": "image"}}
    cfg.auto_evict_servers = False
    cfg.auto_fit = False
    cfg.auto_detect_context = False
    cfg.timeout = 10.0
    return cfg


def _write_cfg_file(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def _isolate_user_config(tmp_path: Path, monkeypatch) -> Path:
    user_cfg = tmp_path / "no-user-config.toml"
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_cfg)
    monkeypatch.setattr(cli, "USER_CONFIG", user_cfg, raising=False)
    from pedacito.cli import common as cli_common
    monkeypatch.setattr(cli_common, "USER_CONFIG", user_cfg)
    monkeypatch.setenv("PEDACITO_CHECK_FOR_UPDATES", "0")
    return user_cfg


# ---------------------------------------------------------------- (a) errors ----

def test_deterministic_image_errors_are_not_retried_or_misreported(tmp_path):
    with LoopbackMultiProviderServer(
            models=[{"id": "mock-image", "labels": ["image"],
                     "recipe": "sd-cpp"}],
            image_scenarios=[
                {"error_kind": "unsupported_operation"},
                {"error_kind": "model_load_error"},
            ]) as server:
        cfg = _image_cfg(server.openai_base_url)
        started = time.monotonic()
        with pytest.raises(imagegen.ImageGenError) as first:
            imagegen.generate_image(cfg, "a cat", root=tmp_path)
        first_elapsed = time.monotonic() - started
        first_msg = str(first.value)
        assert len(server.requests_for(provider="images")) == 1
        assert first_elapsed < 1.2
        assert "Image generation not supported by gpu" in first_msg
        assert "unsupported_operation" in first_msg
        assert "VRAM" not in first_msg
        assert "may not fit" not in first_msg
        assert "lease" not in first_msg
        assert "retried" not in first_msg.lower()

        server.clear_requests()
        started = time.monotonic()
        with pytest.raises(imagegen.ImageGenError) as second:
            imagegen.generate_image(cfg, "a dog", root=tmp_path)
        second_elapsed = time.monotonic() - started
        second_msg = str(second.value)
        assert len(server.requests_for(provider="images")) == 1
        assert second_elapsed < 1.2
        assert "Failed to load model mock-image: llama-server failed to start" in second_msg
        assert "model_load_error" in second_msg
        assert "VRAM" not in second_msg
        assert "may not fit" not in second_msg
        assert "lease" not in second_msg


# ------------------------------------------------- (b) pre-warmup validation ----

def test_cli_ask_and_explain_validate_images_before_any_server_request(
        tmp_path, monkeypatch, capsys):
    _isolate_user_config(tmp_path, monkeypatch)
    project = tmp_path / "proj"
    project.mkdir()
    (project / "note.md").write_text("project notes\n", encoding="utf-8")
    malformed = tmp_path / "bad.png"
    malformed.write_bytes(b"this is not an image")
    missing = tmp_path / "missing.png"

    with LoopbackMultiProviderServer(
            models=[{"id": "mock-model"}],
            scenarios=[{"text": "should not be called"}]) as server:
        cfg_file = _write_cfg_file(
            tmp_path / "cfg.toml",
            'default_profile = "mock"\n'
            'vram_gb = 8\n'
            'auto_evict_servers = false\n\n'
            '[profiles.mock]\n'
            f'base_url = "{server.openai_base_url}"\n'
            'model = "mock-model"\n')

        rc = cli.main(["ask", str(project), "-t", "describe this image",
                       "--image", str(missing), "--config", str(cfg_file),
                       "--no-review", "--quiet"])
        assert rc == 2
        err = capsys.readouterr().err
        assert "Image file not found" in err
        assert server.requests == []

        rc = cli.main(["explain", str(project), "-q", "what is this?",
                       "--image", str(missing), "--config", str(cfg_file)])
        assert rc == 2
        err = capsys.readouterr().err
        assert "Image file not found" in err
        assert server.requests == []

        rc = cli.main(["explain", str(project), "-q", "what is this?",
                       "--image", str(malformed), "--config", str(cfg_file)])
        assert rc == 2
        err = capsys.readouterr().err
        assert "not a supported PNG, JPEG, WebP, or GIF image" in err
        assert server.requests == []


# ----------------------------------------------- (c) active image profile ----

def test_pdc_image_dispatches_active_image_profile_not_other_image_profile(
        tmp_path, monkeypatch, capsys):
    _isolate_user_config(tmp_path, monkeypatch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with LoopbackMultiProviderServer(
            models=[{"id": "qwen-image-2512", "labels": ["image"],
                     "recipe": "sd-cpp"}]) as other, \
            LoopbackMultiProviderServer(
                models=[{"id": "mock-image", "labels": ["image"],
                         "recipe": "sd-cpp"}]) as active:
        cfg_file = _write_cfg_file(
            tmp_path / "cfg.toml",
            'default_profile = "mockimg"\n'
            'vram_gb = 8\n'
            'auto_evict_servers = false\n\n'
            '[profiles.qwen-image-2512]\n'
            f'base_url = "{other.openai_base_url}"\n'
            'model = "qwen-image-2512"\n'
            'modality = "image"\n\n'
            '[profiles.mockimg]\n'
            f'base_url = "{active.openai_base_url}"\n'
            'model = "mock-image"\n'
            'modality = "image"\n')
        rc = cli.main([
            "image", "active profile resolution test",
            "--size", "512x512", "--steps", "1",
            "--out", "active.png",
            "--root", str(workspace), "--config", str(cfg_file), "--json",
        ])
        assert rc == 0, capsys.readouterr()
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["model"] == "mock-image"
        assert payload["profile"] == "mockimg"
        posts = active.requests_for(provider="images")
        assert len(posts) == 1 and posts[0]["model"] == "mock-image"
        assert other.requests_for(provider="images") == []
        assert (workspace / "active.png").is_file()


def test_metadata_verified_image_profile_beats_heuristic_only(tmp_path):
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "plain-chat"
    cfg.profiles = {
        "heuristic-flux": {
            "base_url": "http://127.0.0.1:9/v1",
            "model": "flux-schnell",
        },
        "verified-sd": {
            "base_url": "http://127.0.0.1:9/v2",
            "model": "custom-diffuser",
            "labels": ["image"],
            "recipe": "sd-cpp",
        },
    }
    name, pcfg = imagegen.find_image_profile(cfg)
    assert name == "verified-sd"
    assert pcfg.base_url == "http://127.0.0.1:9/v2"


# ----------------------------------------- (d) TUI attach + GUI vision gating --

def test_tui_run_ask_forwards_pending_images_and_clears_staging(
        tmp_path, monkeypatch):
    shot = tmp_path / "red_circle.png"
    shot.write_bytes(TINY_PNG_BYTES)
    cfg = Config()
    cfg.model = "qwen3_5-4b-3d-coder-q8-0"
    cfg.base_url = "http://127.0.0.1:9/v1"
    sess = tui.TuiSession(tmp_path, cfg, headless=True)
    captured: list = []
    try:
        sess.handle_line(f"/attach {shot}")
        assert len(sess.pending_images) == 1
        monkeypatch.setattr(
            explain, "answer",
            lambda agent, question, **kw: (
                captured.append(kw) or "The shape is a red circle."))
        monkeypatch.setattr(sess, "_evict_servers", lambda: None)
        monkeypatch.setattr(sess, "_sync_pins", lambda: None)
        monkeypatch.setattr(sess, "_refresh_warmup", lambda client: None)
        monkeypatch.setattr(
            sess, "_ensure_backend",
            lambda: (object(), object(), object()))
        sess.run_ask("What shape is in the attached image?")
        assert len(captured) == 1
        images = captured[0].get("images") or []
        assert len(images) == 1
        assert images[0]["name"] == "red_circle.png"
        assert images[0]["mime"] == "image/png"
        assert sess.pending_images == []
        transcript = "\n".join(text for _kind, text in sess.transcript)
        assert "1 img: red_circle.png" in transcript
    finally:
        sess.close()


def test_gui_vision_gating_honors_authoritative_server_vision_labels(
        gui, tmp_path, monkeypatch):
    prof_name = "qwen3_5-4b-3d-coder-q8-0"
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.model = "Qwen3.5-4B-3D-Coder-Q8_0"
    cfg.active_profile = prof_name
    cfg.profiles = {
        prof_name: {
            "base_url": cfg.base_url,
            "model": cfg.model,
            "labels": ["chat", "custom", "tool-calling", "vision"],
            "recipe": "llamacpp",
        },
        "text-only": {
            "base_url": cfg.base_url,
            "model": "qwen2.5-coder-7b",
            "labels": ["chat", "custom"],
            "recipe": "llamacpp",
        },
    }
    monkeypatch.setattr(gui_core.STATE, "cfg", cfg)
    monkeypatch.setattr(gui_core.STATE, "root", None)
    status, state = gui.get("/api/state")
    assert status == 200
    cat = state["profile_catalog"][prof_name]
    assert cat["labels"] == ["chat", "custom", "tool-calling", "vision"]
    assert cat["vision"] is True
    assert state["calibration"][prof_name]["vision"] is True
    assert state["calibration"][prof_name]["labels"] == [
        "chat", "custom", "tool-calling", "vision"]
    assert state["profile_catalog"]["text-only"]["vision"] is False

    chat_js = (Path(__file__).resolve().parents[1] / "pedacito" / "gui"
               / "static" / "views" / "chat.js").read_text(encoding="utf-8")
    fn = chat_js[chat_js.index("function profileSupportsVision"):]
    fn = fn[:fn.index("\n}\n")]
    assert "cat.labels" in fn and "cal.labels" in fn
    assert "server_labels" in fn


# -------------------------------- (e) scratchpad Save path validation ----

def test_http_image_generate_scratchpad_allows_pedacito_images_and_rejects_unsafe_before_post(
        gui, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    (scratch / ".pedacito" / "images").mkdir(parents=True)
    monkeypatch.setattr(gui_core.STATE, "root", None)
    monkeypatch.setattr(gui_core.STATE, "scratchpad_path", lambda: scratch)
    with LoopbackMultiProviderServer(
            models=[{"id": "mock-image", "labels": ["image"],
                     "recipe": "sd-cpp"}]) as server:
        cfg = _image_cfg(server.openai_base_url)
        monkeypatch.setattr(gui_core.STATE, "cfg", cfg)

        status, body = gui.post("/api/image/generate", {
            "prompt": "a blue square",
            "output_path": ".pedacito/images/out.png",
            "size": "512x512",
        })
        assert status == 200 and body["ok"] is True, body
        out = scratch / ".pedacito" / "images" / "out.png"
        assert out.is_file()
        assert out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert len(server.requests_for(provider="images")) == 1

        for bad in ("../escape.png", ".pedacito/state.json",
                    ".git/hooks/pre-commit.png", "/etc/passwd.png"):
            status, body = gui.post("/api/image/generate", {
                "prompt": "must not generate", "output_path": bad,
            })
            assert status in (400, 403) and body["ok"] is False, (bad, body)
            assert len(server.requests_for(provider="images")) == 1
            assert not (tmp_path / "escape.png").exists()

        # Custom bare filename still lands under scratchpad .pedacito/images/
        status, body = gui.post("/api/image/generate", {
            "prompt": "custom name", "output_path": "round10_gui.png",
        })
        assert status == 200 and body["ok"] is True, body
        assert (scratch / ".pedacito" / "images"
                / "round10_gui.png").is_file()
        assert len(server.requests_for(provider="images")) == 2

        # Workspace `.pedacito/images/...` is likewise allowed; VCS state is
        # refused before any image POST.
        ws = tmp_path / "ws"
        ws.mkdir()
        monkeypatch.setattr(gui_core.STATE, "root", ws)
        status, body = gui.post("/api/image/generate", {
            "prompt": "workspace image",
            "output_path": ".pedacito/images/ws.png",
        })
        assert status == 200 and body["ok"] is True, body
        assert (ws / ".pedacito" / "images" / "ws.png").is_file()
        assert len(server.requests_for(provider="images")) == 3
        status, body = gui.post("/api/image/generate", {
            "prompt": "workspace vcs",
            "output_path": ".git/hooks/hook.png",
        })
        assert status in (400, 403) and body["ok"] is False
        assert len(server.requests_for(provider="images")) == 3


# ------------------------------------ (f) cancel_event / HTTP cancel/abort ----

def test_image_cancel_event_stops_slow_load_without_writing(
        tmp_path, monkeypatch):
    with LoopbackMultiProviderServer(
            models=[{"id": "mock-image", "labels": ["image"],
                     "recipe": "sd-cpp"}],
            default_image_scenario={"delay": 3.0}) as server:
        cfg = _image_cfg(server.openai_base_url)
        cfg.timeout = 10.0
        cancel_event = threading.Event()
        timer = threading.Timer(0.1, cancel_event.set)
        timer.start()
        started = time.monotonic()
        try:
            with pytest.raises(imagegen.ImageGenError) as excinfo:
                imagegen.generate_image(
                    cfg, "slow load", root=tmp_path,
                    output_path=".pedacito/images/cancel.png",
                    cancel_event=cancel_event)
        finally:
            timer.cancel()
        elapsed = time.monotonic() - started
        assert "cancelled" in str(excinfo.value).lower()
        assert elapsed < 1.5
        assert len(server.requests_for(provider="images")) == 1
        assert not (tmp_path / ".pedacito" / "images" / "cancel.png").exists()


def test_http_image_generate_explicit_cancel_and_client_disconnect_cancel(
        gui, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    (scratch / ".pedacito" / "images").mkdir(parents=True)
    monkeypatch.setattr(gui_core.STATE, "root", None)
    monkeypatch.setattr(gui_core.STATE, "scratchpad_path", lambda: scratch)
    with LoopbackMultiProviderServer(
            models=[{"id": "mock-image", "labels": ["image"],
                     "recipe": "sd-cpp"}],
            default_image_scenario={"delay": 3.0}) as server:
        cfg = _image_cfg(server.openai_base_url)
        cfg.timeout = 10.0
        monkeypatch.setattr(gui_core.STATE, "cfg", cfg)

        result: dict = {}

        def run_explicit():
            started = time.monotonic()
            status, _headers, raw = gui.req(
                "POST", "/api/image/generate",
                body={"prompt": "explicit cancel", "cancel_id": "c1",
                      "output_path": ".pedacito/images/c1.png"})
            result.update(status=status, raw=raw,
                          elapsed=time.monotonic() - started)

        worker = threading.Thread(target=run_explicit, daemon=True)
        worker.start()
        server.wait_for_requests(1, timeout=4)
        assert len(server.requests_for(provider="images")) == 1
        code, cancel_body = gui.post("/api/image/cancel",
                                     {"cancel_id": "c1"})
        assert code == 200 and cancel_body["ok"] is True
        assert cancel_body["cancelled"] is True
        worker.join(timeout=4)
        assert not worker.is_alive()
        assert result["status"] == 400
        assert "cancelled" in json.loads(result["raw"])["detail"].lower()
        assert result["elapsed"] < 2.5
        assert not (scratch / ".pedacito" / "images" / "c1.png").exists()

        # Client disconnect: send a raw slow request, wait until the image
        # server receives the POST, then close the client socket. The route's
        # watcher notices EOF and unregisters/cancels without writing output.
        req_body = json.dumps({
            "prompt": "disconnect cancel", "cancel_id": "c2",
            "output_path": ".pedacito/images/c2.png",
        }).encode("utf-8")
        request = (
            "POST /api/image/generate HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{gui.port}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(req_body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("utf-8")
        sock = socket.create_connection(("127.0.0.1", gui.port), timeout=5)
        try:
            sock.sendall(request + req_body)
            server.wait_for_requests(2, timeout=4)
            assert len(server.requests_for(provider="images")) == 2
        finally:
            sock.close()
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            if "c2" not in files_routes._IMAGE_GENERATE_CANCELS:
                break
            time.sleep(0.05)
        assert "c2" not in files_routes._IMAGE_GENERATE_CANCELS
        assert not (scratch / ".pedacito" / "images" / "c2.png").exists()


def test_imagegen_dialog_source_has_cancel_elapsed_refresh_and_settings():
    app_js = (Path(__file__).resolve().parents[1] / "pedacito" / "gui"
              / "static" / "app.js").read_text(encoding="utf-8")
    start = app_js.index("function imageGenDialog() {")
    end = app_js.index("\n// ------------------------------------------------------------------ project dialogs ---", start)
    fn = app_js[start:end]
    for needle in (
            "new AbortController()",
            "abort()",
            "Loading model / generating (",
            "cancel_id",
            "/api/image/cancel",
            "Open Settings",
            "callSettings(",
            "refreshState({ full: true })",
    ):
        assert needle in fn, needle
