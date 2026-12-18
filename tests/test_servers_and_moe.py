"""The cross-server memory manager and the local-MoE execution profile.

No GPU, model server or real port is required: the hardware files are
fixtures, the lifecycle HTTP calls are captured with a fake ``requests.post``,
and the GUI tests reuse ``test_gui``'s isolated server fixture.
"""
# `gui` is test_gui's server fixture: pytest hands it to each test as a
# parameter, which ruff otherwise reads as a redefinition.
# ruff: noqa: F811
from __future__ import annotations

import json
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import config as config_mod  # noqa: E402
from pedacito import profiler as profiler_mod  # noqa: E402
from pedacito import servers  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import LLMClient  # noqa: E402
from test_gui import gui  # noqa: F401  (the shared GUI server fixture)

GIB = 1024 ** 3


# ---------------------------------------------------------------- hardware ---

def test_get_hardware_memory_parses_meminfo_and_rocm_sysfs(
        tmp_path, monkeypatch):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       16777216 kB\n"
        "MemFree:         1048576 kB\n"
        "MemAvailable:    8388608 kB\n",
        encoding="utf-8")
    drm = tmp_path / "drm"
    for card, total_gib, used_gib in (("card0", 8, 2), ("card1", 16, 4)):
        device = drm / card / "device"
        device.mkdir(parents=True)
        (device / "mem_info_vram_total").write_text(
            str(total_gib * GIB), encoding="ascii")
        (device / "mem_info_vram_used").write_text(
            str(used_gib * GIB), encoding="ascii")

    monkeypatch.setattr(servers, "MEMINFO_PATH", meminfo)
    monkeypatch.setattr(servers, "DRM_ROOT", drm)
    mem = servers.get_hardware_memory()

    assert mem["ram"]["total_gb"] == 16.0
    assert mem["ram"]["used_gb"] == 8.0
    assert mem["ram"]["available_gb"] == 8.0
    assert mem["ram"]["percent"] == 50.0

    assert mem["vram"]["total_gb"] == 24.0
    assert mem["vram"]["used_gb"] == 6.0
    assert mem["vram"]["percent"] == 25.0
    assert [c["card"] for c in mem["vram"]["cards"]] == ["card0", "card1"]
    assert mem["vram"]["cards"][1]["used_gb"] == 4.0
    # Flat aliases the header badge and older clients read.
    assert mem["vram_total_gb"] == 24.0 and mem["ram_total_gb"] == 16.0
    assert servers.memory_badge(mem) == \
        "VRAM: 6.0 / 24.0 GB | RAM: 8.0 / 16.0 GB"


def test_get_hardware_memory_falls_back_when_files_are_missing(
        tmp_path, monkeypatch):
    monkeypatch.setattr(servers, "MEMINFO_PATH", tmp_path / "absent")
    monkeypatch.setattr(servers, "DRM_ROOT", tmp_path / "absent-drm")
    mem = servers.get_hardware_memory()
    assert mem["ram"]["total_gb"] == 0.0
    assert mem["vram"]["total_gb"] == 0.0
    assert mem["vram"]["cards"] == []
    assert mem["available"] is False


# --------------------------------------------------------- server lifecycle ---

class _Resp:
    status_code = 200
    text = '{"status": "success"}'

    def json(self):
        return {"status": "success"}


def _cfg_with(profiles, active=""):
    cfg = Config()
    cfg.profiles = profiles
    cfg.active_profile = active
    body = profiles.get(active) or {}
    cfg.base_url = body.get("base_url", "http://127.0.0.1:9999/v1")
    cfg.model = body.get("model", "model")
    cfg.vram_gb = 24
    # These tests pin the lifecycle HTTP calls; a successful load must not
    # schedule a background speed probe whose daemon thread could fire its
    # own requests.post into the NEXT test's monkeypatched fake.
    cfg.profile_probe_on_load = False
    return cfg


def test_unload_lemonade_and_llama_payloads(monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append({"url": url, "headers": headers or {}, "json": json})
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    cfg = _cfg_with({
        "lemonade": {"base_url": "http://127.0.0.1:8000/v1",
                     "model": "qwen3-8b", "provider": "lemonade"},
        "llama": {"base_url": "http://127.0.0.1:8080/v1",
                  "model": "gemma-3-27b", "provider": "llama-server"},
    }, active="lemonade")

    result = servers.unload_server_model("lemonade", "qwen3-8b", cfg)
    assert result["ok"] is True
    assert calls[-1]["url"] == "http://127.0.0.1:8000/v1/unload"
    assert calls[-1]["json"] == {"model_name": "qwen3-8b"}

    result = servers.unload_server_model("llama", "gemma-3-27b", cfg)
    assert result["ok"] is True
    assert calls[-1]["url"] == "http://127.0.0.1:8080/models/unload"
    assert calls[-1]["json"] == {"model": "gemma-3-27b"}


def test_unload_uses_lemonade_api_key_from_environment(monkeypatch):
    seen = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.update(headers or {})
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    monkeypatch.setenv("LEMONADE_API_KEY", "secret-lemonade")
    cfg = _cfg_with({
        "lemonade": {"base_url": "http://127.0.0.1:8000/v1",
                     "model": "qwen3-8b", "provider": "lemonade"},
    }, active="lemonade")
    assert servers.unload_server_model("lemonade", "qwen3-8b", cfg)["ok"]
    assert seen["Authorization"] == "Bearer secret-lemonade"


def test_load_and_strata_hook_payload(monkeypatch, tmp_path):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append((url, json))
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    cfg = _cfg_with({
        "strata": {"base_url": "http://127.0.0.1:8001/v1",
                   "model": "qwen3.8-flash", "provider": "strata"},
    }, active="strata")
    result = servers.load_server_model("strata", "qwen3.8-flash", cfg)
    assert result["ok"] is True
    assert calls[-1] == ("http://127.0.0.1:8001/v1/load",
                         {"model": "qwen3.8-flash"})

    # HTTP refused: the configured unload_cmd is the fallback, run without a
    # shell and with {model} substituted.
    def no_http(url, headers=None, json=None, timeout=None):
        return SimpleNamespace(status_code=404, text="not found")

    marker = tmp_path / "unloaded.txt"
    cfg.profiles["strata"]["unload_cmd"] = (
        f"{sys.executable} -c \"open(r'{marker}', 'w').write('{{model}}')\"")
    monkeypatch.setattr(servers.requests, "post", no_http)
    result = servers.unload_server_model("strata", "qwen3.8-flash", cfg)
    assert result["ok"] is True and result["method"] == "command unload_cmd"
    assert marker.read_text(encoding="utf-8") == "qwen3.8-flash"


def test_strata_load_401_is_reported_and_not_retried(monkeypatch):
    """A reachable server's 401 is the actionable answer (the profile has no
    key); the generic path must not hide it behind "no lifecycle endpoint
    answered" nor fire the side-effecting load a second time."""
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return SimpleNamespace(
            status_code=401,
            text='{"error": {"type": "authentication_error", '
                 '"message": "missing or wrong API key"}}')

    monkeypatch.setattr(servers.requests, "post", fake_post)
    cfg = _cfg_with({
        "strata": {"base_url": "http://127.0.0.1:8001/v1",
                   "model": "qwen3.8-flash", "provider": "strata"},
    }, active="strata")
    result = servers.load_server_model("strata", "qwen3.8-flash", cfg)
    assert result["ok"] is False
    assert calls == ["http://127.0.0.1:8001/v1/load"]
    assert "401" in result["detail"]
    assert "api_key" in result["detail"]


def test_strata_load_404_tries_the_alternate_spelling(monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        if url.endswith("/v1/load"):
            return SimpleNamespace(status_code=404, text="not found")
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    cfg = _cfg_with({
        "strata": {"base_url": "http://127.0.0.1:8001/v1",
                   "model": "qwen3.8-flash", "provider": "strata"},
    }, active="strata")
    result = servers.load_server_model("strata", "qwen3.8-flash", cfg)
    assert result["ok"] is True
    assert calls == ["http://127.0.0.1:8001/v1/load",
                     "http://127.0.0.1:8001/models/load"]


def test_strata_key_comes_from_the_environment(monkeypatch):
    seen = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.update(headers or {})
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    monkeypatch.setenv("STRATA_API_KEY", "secret-strata")
    cfg = _cfg_with({
        "strata": {"base_url": "http://127.0.0.1:8001/v1",
                   "model": "qwen3.8-flash", "provider": "strata"},
    }, active="strata")
    assert servers.load_server_model("strata", "qwen3.8-flash", cfg)["ok"]
    assert seen["Authorization"] == "Bearer secret-strata"


def test_probe_upgrades_a_keyless_strata_profile_to_its_runtime(monkeypatch):
    """A profile imported through the generic provider dialog may have no
    provider label. The public /health identifies Strata, so the Servers
    dialog labels it and routes its lifecycle instead of calling it custom."""
    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/v1/models"):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [
                {"id": "qwen3.8-flash", "status": {"value": "loaded"}}]})
        if url.endswith("/health"):
            return SimpleNamespace(status_code=200, json=lambda: {
                "service": "strata", "model": "qwen3.8-flash",
                "loaded": True})
        return SimpleNamespace(status_code=404, json=lambda: {})

    monkeypatch.setattr(servers.requests, "get", fake_get)
    cfg = _cfg_with({
        "qwen3_8-flash": {"base_url": "http://127.0.0.1:8001/v1",
                          "model": "qwen3.8-flash"},
    }, active="qwen3_8-flash")
    state = servers.list_server_states(cfg)[0]
    assert state["kind"] == "strata"
    assert state["online"] is True
    assert state["models"] == ["qwen3.8-flash"]


def _lemonade_cfg():
    return _cfg_with({
        "lemonade": {"base_url": "http://127.0.0.1:8000/v1",
                     "model": "qwen3-8b", "provider": "lemonade"},
    }, active="lemonade")


def test_lemonade_pin_and_unpin_payload(monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append({"url": url, "json": json})
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    cfg = _lemonade_cfg()
    result = servers.pin_server_model("lemonade", "qwen3-8b", True, cfg)
    assert result["ok"] is True and result["action"] == "pin"
    assert result["pinned"] is True
    assert calls[-1] == {"url": "http://127.0.0.1:8000/internal/pin",
                         "json": {"model_name": "qwen3-8b",
                                  "pinned": True}}
    result = servers.pin_server_model("lemonade", "qwen3-8b", False, cfg)
    assert result["ok"] is True and result["action"] == "unpin"
    assert result["pinned"] is False
    assert calls[-1] == {"url": "http://127.0.0.1:8000/internal/pin",
                         "json": {"model_name": "qwen3-8b",
                                  "pinned": False}}


def test_lemonade_pin_uses_admin_key_when_set(monkeypatch):
    seen = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.clear()
        seen.update(headers or {})
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    monkeypatch.setenv("LEMONADE_API_KEY", "api-key")
    monkeypatch.setenv("LEMONADE_ADMIN_API_KEY", "admin-key")
    cfg = _lemonade_cfg()
    assert servers.pin_server_model("lemonade", "qwen3-8b", True, cfg)["ok"]
    assert seen["Authorization"] == "Bearer admin-key"
    # Public lifecycle endpoints keep using the regular key.
    assert servers.load_server_model("lemonade", "qwen3-8b", cfg)["ok"]
    assert seen["Authorization"] == "Bearer api-key"


def test_lemonade_pin_accepts_a_probed_kind_override(monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    cfg = _cfg_with({
        "proxy": {"base_url": "http://127.0.0.1:8000/v1",
                  "model": "qwen3-8b", "provider": "custom"},
    }, active="proxy")
    result = servers.pin_server_model("proxy", "qwen3-8b", True, cfg,
                                      kind="lemonade")
    assert result["ok"] is True and not result.get("skipped")
    assert calls == ["http://127.0.0.1:8000/internal/pin"]


def test_lemonade_pin_accepts_a_probed_kind_override_on_a_dict(monkeypatch):
    """The GUI passes the probed row (a dict with base_url), not a profile
    name. The override must apply there too; without it the custom row takes
    the non-Lemonade no-op path and no POST is sent."""
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    row = {"name": "proxy", "kind": "custom", "provider": "custom",
           "base_url": "http://127.0.0.1:8000/v1",
           "models": ["qwen3-8b"], "loaded_models": ["qwen3-8b"]}
    result = servers.pin_server_model(row, "qwen3-8b", True, None,
                                      kind="lemonade")
    assert result["ok"] is True and not result.get("skipped")
    assert result["kind"] == "lemonade"
    assert calls == ["http://127.0.0.1:8000/internal/pin"]
    # The caller's state row is not mutated by the copy.
    assert row["kind"] == "custom"


def test_lemonade_pin_falls_back_on_404(monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        if url == "http://127.0.0.1:8000/internal/pin":
            return SimpleNamespace(status_code=404, text="not found")
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    result = servers.pin_server_model("lemonade", "qwen3-8b", True,
                                      _lemonade_cfg())
    assert result["ok"] is True
    assert calls == ["http://127.0.0.1:8000/internal/pin",
                     "http://127.0.0.1:8000/api/v1/internal/pin"]
    assert result["method"] == (
        "POST http://127.0.0.1:8000/api/v1/internal/pin")


def test_lemonade_pin_reports_real_error_without_retrying(monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return SimpleNamespace(status_code=400,
                               text='{"error": "model is not loaded"}')

    monkeypatch.setattr(servers.requests, "post", fake_post)
    result = servers.pin_server_model("lemonade", "qwen3-8b", True,
                                      _lemonade_cfg())
    assert result["ok"] is False
    assert calls == ["http://127.0.0.1:8000/internal/pin"]
    assert result["method"] == "POST http://127.0.0.1:8000/internal/pin"
    assert "model is not loaded" in result["detail"]


def test_lemonade_pin_500_body_mentioning_404_does_not_retry(monkeypatch):
    """A reachable server's real error decides by STATUS alone: a 500 whose
    body happens to mention "404"/"Connection"/"Timeout" must not re-arm the
    alternate-spelling retry and fire the side-effecting pin twice."""
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return SimpleNamespace(
            status_code=500,
            text='{"error": "upstream 404: Connection reset (Timeout)"}')

    monkeypatch.setattr(servers.requests, "post", fake_post)
    result = servers.pin_server_model("lemonade", "qwen3-8b", True,
                                      _lemonade_cfg())
    assert result["ok"] is False
    assert calls == ["http://127.0.0.1:8000/internal/pin"]
    assert "upstream 404" in result["detail"]


def test_llama_load_real_500_with_timeout_text_does_not_retry(monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return SimpleNamespace(status_code=500,
                               text="worker Timeout waiting for slot 404")

    monkeypatch.setattr(servers.requests, "post", fake_post)
    cfg = _cfg_with({
        "lemonade": {"base_url": "http://127.0.0.1:8000/v1",
                     "model": "qwen3-8b", "provider": "lemonade"},
        "llama": {"base_url": "http://127.0.0.1:8080/v1",
                  "model": "gemma-3-27b", "provider": "llama-server"},
    }, active="lemonade")
    result = servers.load_server_model("llama", "gemma-3-27b", cfg)
    assert result["ok"] is False
    assert calls == ["http://127.0.0.1:8080/models/load"]


@pytest.mark.parametrize("exc_name", ["ConnectionError", "ReadTimeout"])
def test_lifecycle_retries_alternate_spelling_when_no_response(
        monkeypatch, exc_name):
    """With no response at all (connection failure/timeout) the exception
    text still qualifies the attempt for the alternate spelling."""
    calls = []
    exc = getattr(servers.requests.exceptions, exc_name)("boom")

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        if len(calls) == 1:
            raise exc
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    result = servers.load_server_model("lemonade", "qwen3-8b",
                                       _lemonade_cfg())
    assert result["ok"] is True
    assert calls == ["http://127.0.0.1:8000/v1/load",
                     "http://127.0.0.1:8000/api/v1/load"]


@pytest.mark.parametrize("provider,base_url", [
    ("llama-server", "http://127.0.0.1:8080/v1"),
    ("ollama", "http://127.0.0.1:11434/v1"),
    ("custom", "http://127.0.0.1:9000/v1"),
])
def test_pin_is_a_noop_for_non_lemonade(monkeypatch, provider, base_url):
    calls = []

    def fake_post(*a, **kw):
        calls.append(a)
        return _Resp()

    monkeypatch.setattr(servers.requests, "post", fake_post)
    cfg = _cfg_with({
        "srv": {"base_url": base_url, "model": "some-model",
                "provider": provider},
    }, active="srv")
    result = servers.pin_server_model("srv", "some-model", True, cfg)
    assert result["ok"] is True and result["skipped"] is True
    assert result["pinned"] is True
    assert calls == []


_HOOK_ENV_DUMP = (
    "import json, os, sys\n"
    "with open(sys.argv[1], 'w', encoding='utf-8') as fh:\n"
    "    json.dump(dict(os.environ), fh)\n"
)


def _dump_hook_env(env_file, cfg, *, server=None, model="qwen3.8-flash"):
    server = server or {"name": "strata",
                        "base_url": "http://127.0.0.1:8001/v1"}
    ok, detail = servers._run_hook(
        [sys.executable, "-c", _HOOK_ENV_DUMP, str(env_file)],
        server, model, cfg)
    assert ok, detail
    return json.loads(env_file.read_text(encoding="utf-8"))


def test_lifecycle_hook_env_names_cannot_alias_config_overrides():
    """PEDACITO_<KEY> overrides config; the two hook names must not match a
    key (PEDACITO_MODEL would have changed the child's own profile)."""
    assert "server_name" not in config_mod._FIELDS
    assert "model_path" not in config_mod._FIELDS


def test_lifecycle_hook_env_is_scrubbed_and_uses_documented_names(
        monkeypatch, tmp_path):
    ambient = ("OPENAI_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY",
               "DB_PASSWORD", "PEDICITO_SERVER", "PEDICITO_MODEL")
    for name in ambient:
        monkeypatch.setenv(name, "ambient-should-not-leak")

    env = _dump_hook_env(tmp_path / "hook-env.json", Config())

    for name in ambient:
        assert name not in env, name
    assert not any(
        re.search(r"(?i)(?:api_?key|token|secret|passw|credential|access_?key)",
                  key) for key in env)
    assert env["PEDACITO_SERVER_NAME"] == "strata"
    assert env["PEDACITO_MODEL_PATH"] == "qwen3.8-flash"
    assert not any(key.startswith("PEDICITO_") for key in env)
    assert "PATH" in env


def test_lifecycle_hook_env_policy_scrub_off_and_passthrough(
        monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ambient")
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pw@db/app")

    unscubbed = Config()
    unscubbed.scrub_env = False
    env = _dump_hook_env(tmp_path / "hook-env-off.json", unscubbed)
    assert env["OPENAI_API_KEY"] == "sk-ambient"

    passthrough = Config()
    passthrough.env_passthrough = ["DATABASE_URL"]
    env = _dump_hook_env(tmp_path / "hook-env-pass.json", passthrough)
    assert env["DATABASE_URL"] == "postgres://user:pw@db/app"
    assert "OPENAI_API_KEY" not in env


def test_run_hook_windows_split_keeps_backslashes_and_strips_quotes(
        monkeypatch):
    """A Windows load_cmd with quoted backslash paths must reach argv
    intact: POSIX shlex eats the backslashes, and the non-POSIX split keeps
    surrounding quotes that need stripping (tools._split_command pattern)."""
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = list(argv)
        return SimpleNamespace(returncode=0, stdout="loaded", stderr="")

    monkeypatch.setattr(servers.os, "name", "nt")
    monkeypatch.setattr(servers.subprocess, "run", fake_run)
    server = {"name": "llama", "base_url": "http://127.0.0.1:8080/v1"}
    # Unquoted backslash path: POSIX shlex eats every backslash.
    ok, detail = servers._run_hook(
        'C:\\tools\\llama\\llama-server.exe --load "{model}"',
        server, "gemma-3-27b", None)
    assert ok, detail
    assert seen["argv"] == ["C:\\tools\\llama\\llama-server.exe",
                            "--load", "gemma-3-27b"]
    # Quoted path ending in a backslash: POSIX reads \" as an escaped quote
    # and fails to close the quotation; non-POSIX keeps the path intact.
    ok, detail = servers._run_hook(
        '"C:\\Program Files\\llama\\" --load {model}',
        server, "gemma-3-27b", None)
    assert ok, detail
    assert seen["argv"] == ["C:\\Program Files\\llama\\",
                            "--load", "gemma-3-27b"]


def test_unload_hook_uses_the_caller_config_env_policy(monkeypatch, tmp_path):
    """`_server_action` threads the caller's cfg into `_run_hook`, so
    `scrub_env = false` is honoured on the public unload path too."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ambient")
    env_file = tmp_path / "public-hook-env.json"
    dumper = tmp_path / "dump_env.py"
    dumper.write_text(_HOOK_ENV_DUMP, encoding="utf-8")
    cfg = _cfg_with({
        "strata": {"base_url": "http://127.0.0.1:8001/v1",
                   "model": "qwen3.8-flash", "provider": "strata"},
    }, active="strata")
    cfg.scrub_env = False
    cfg.profiles["strata"]["unload_cmd"] = (
        f'"{sys.executable}" "{dumper}" "{env_file}"')

    monkeypatch.setattr(
        servers.requests, "post",
        lambda *a, **k: SimpleNamespace(status_code=404, text="not found"))
    result = servers.unload_server_model("strata", "qwen3.8-flash", cfg)

    assert result["ok"] is True and result["method"] == "command unload_cmd"
    env = json.loads(env_file.read_text(encoding="utf-8"))
    assert env["OPENAI_API_KEY"] == "sk-ambient"
    assert env["PEDACITO_SERVER_NAME"] == "strata"
    assert env["PEDACITO_MODEL_PATH"] == "qwen3.8-flash"


def test_evict_other_local_servers_unloads_idle_local_server(monkeypatch):
    target = {"name": "strata", "kind": "strata", "provider": "strata",
              "base_url": "http://127.0.0.1:8001/v1", "online": True,
              "models": ["qwen3.8-flash"], "loaded_models": ["qwen3.8-flash"],
              "active": True}
    other = {"name": "lemonade", "kind": "lemonade", "provider": "lemonade",
             "base_url": "http://127.0.0.1:8000/v1", "online": True,
             "models": ["gemma-3-27b"], "loaded_models": ["gemma-3-27b"],
             "active": False}
    monkeypatch.setattr(servers, "list_server_states",
                        lambda cfg, timeout=servers.PROBE_TIMEOUT, **kw:
                        [target, other])
    monkeypatch.setattr(servers, "get_hardware_memory",
                        lambda *a, **k: {"ram": {"used_gb": 1.0, "total_gb": 2.0},
                                         "vram": {"used_gb": 1.0, "total_gb": 2.0}})
    unloaded = []

    def fake_unload(state, model="", config=None):
        unloaded.append((state.get("name"), model))
        return {"ok": True, "server": state.get("name"),
                "action": "unload", "detail": "done"}

    monkeypatch.setattr(servers, "unload_server_model", fake_unload)
    cfg = _cfg_with({}, active="")
    cfg.auto_evict_servers = True

    result = servers.evict_other_local_servers("strata", cfg, wait_seconds=0)
    assert result["ok"] is True
    assert unloaded == [("lemonade", "")]
    assert [r["server"] for r in result["evicted"]] == ["lemonade"]

    # The switch is off: nothing is touched.
    unloaded.clear()
    cfg.auto_evict_servers = False
    result = servers.evict_other_local_servers("strata", cfg, wait_seconds=0)
    assert result.get("disabled") is True and unloaded == []


def test_evict_other_local_servers_skips_pinned_residents(monkeypatch):
    """A Lemonade pin is the user's instruction to keep a model resident;
    Pedacito's own switch handshake must not unload it. Unpinned residents on
    the same server still go, and the kept ids are named in `skipped`."""
    target = {"name": "strata", "kind": "strata", "provider": "strata",
              "base_url": "http://127.0.0.1:8001/v1", "online": True,
              "models": ["qwen3.8-flash"], "loaded_models": ["qwen3.8-flash"],
              "active": True}
    mixed = {"name": "lemonade", "kind": "lemonade", "provider": "lemonade",
             "base_url": "http://127.0.0.1:8000/v1", "online": True,
             "models": ["keep-me", "evict-me"],
             "loaded_models": ["keep-me", "evict-me"],
             "pinned_models": ["keep-me"], "active": False}
    all_pinned = {"name": "lemonade2", "kind": "lemonade",
                  "provider": "lemonade",
                  "base_url": "http://127.0.0.1:8002/v1", "online": True,
                  "models": ["stay"], "loaded_models": ["stay"],
                  "pinned_models": ["stay"], "active": False}
    monkeypatch.setattr(servers, "list_server_states",
                        lambda cfg, timeout=servers.PROBE_TIMEOUT, **kw:
                        [target, mixed, all_pinned])
    monkeypatch.setattr(servers, "get_hardware_memory",
                        lambda *a, **k: {"ram": {"used_gb": 1.0, "total_gb": 2.0},
                                         "vram": {"used_gb": 1.0, "total_gb": 2.0}})
    unloaded = []

    def fake_unload(state, model="", config=None):
        unloaded.append((state.get("name"), model))
        return {"ok": True, "server": state.get("name"),
                "action": "unload", "detail": "done"}

    monkeypatch.setattr(servers, "unload_server_model", fake_unload)
    cfg = _cfg_with({}, active="")
    cfg.auto_evict_servers = True

    result = servers.evict_other_local_servers("strata", cfg, wait_seconds=0)
    assert result["ok"] is True
    # Only the unpinned resident on the mixed server is unloaded; the fully
    # pinned server is untouched.
    assert unloaded == [("lemonade", "evict-me")]
    assert [r["server"] for r in result["evicted"]] == ["lemonade"]
    reasons = " ".join(result["skipped"])
    assert "lemonade (pinned: keep-me)" in reasons
    assert "lemonade2 (pinned: stay)" in reasons


def test_configured_local_servers_upgrades_a_shared_url_to_a_concrete_kind():
    """Two profiles point at one URL; the first is generic, the second names
    Strata. The shared record must be upgraded so load/unload route to the
    native /v1/unload rather than a bare OpenAI shim."""
    cfg = _cfg_with({
        "generic": {"base_url": "http://127.0.0.1:8001/v1",
                    "model": "qwen3.8-flash"},
        "strata": {"base_url": "http://127.0.0.1:8001/v1",
                   "model": "qwen3.8-flash", "provider": "strata"},
    }, active="")
    shared = next(s for s in servers.configured_local_servers(cfg)
                  if s["base_url"] == "http://127.0.0.1:8001/v1")
    assert shared["kind"] == "strata"
    assert shared["provider"] == "strata"


def test_configured_local_servers_keeps_custom_when_no_concrete_kind_follows():
    """A later generic profile must not upgrade a shared URL; only a concrete
    runtime label ("strata"/"avalon"/"lemonade"/"llama-server") does."""
    cfg = _cfg_with({
        "a": {"base_url": "http://127.0.0.1:8001/v1", "model": "m1"},
        "b": {"base_url": "http://127.0.0.1:8001/v1", "model": "m2"},
    }, active="")
    shared = next(s for s in servers.configured_local_servers(cfg)
                  if s["base_url"] == "http://127.0.0.1:8001/v1")
    assert shared["kind"] == "custom"
    assert shared["provider"] in ("", "a")


def test_probe_surfaces_auth_required_and_reuses_the_health_fallback(monkeypatch):
    """A key-protected Strata answers 401 on /v1/models; the /health fallback
    must both upgrade the kind and mark auth_required, requesting /health only
    once (no second probe for the custom/local upgrade)."""
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        if url.endswith("/v1/models"):
            return SimpleNamespace(status_code=401, json=lambda: {})
        if url.endswith("/health"):
            return SimpleNamespace(status_code=200, json=lambda: {
                "service": "strata", "model": "qwen3.8-flash",
                "loaded": True})
        return SimpleNamespace(status_code=404, json=lambda: {})

    monkeypatch.setattr(servers.requests, "get", fake_get)
    cfg = _cfg_with({
        "proxy": {"base_url": "http://127.0.0.1:8001/v1",
                  "model": "qwen3.8-flash"},
    }, active="proxy")
    state = servers.list_server_states(cfg)[0]
    assert state["auth_required"] is True
    assert state["kind"] == "strata"
    assert state["models"] == ["qwen3.8-flash"]
    assert calls.count("http://127.0.0.1:8001/health") == 1


def test_load_server_model_evicts_others_before_loading(monkeypatch):
    monkeypatch.setattr(servers, "_server_action", lambda *a, **k: {
        "ok": True, "base_url": "http://127.0.0.1:8001/v1",
        "model": "qwen3.8-flash"})
    evicted = []
    monkeypatch.setattr(servers, "evict_other_local_servers",
                        lambda target, c, **kw: evicted.append(target)
                        or {"ok": True, "evicted": []})
    cfg = _cfg_with({
        "strata": {"base_url": "http://127.0.0.1:8001/v1",
                   "model": "qwen3.8-flash", "provider": "strata"},
    }, active="strata")
    cfg.auto_evict_servers = True
    result = servers.load_server_model(
        "strata", "qwen3.8-flash", cfg, evict_others=True)
    assert result["ok"] is True
    assert evicted == ["http://127.0.0.1:8001"]

    # With auto_evict off the handshake is not run at all.
    evicted.clear()
    cfg.auto_evict_servers = False
    servers.load_server_model("strata", "qwen3.8-flash", cfg, evict_others=True)
    assert evicted == []


def test_load_server_model_applies_a_kind_override_without_mutating(monkeypatch):
    seen = {}
    monkeypatch.setattr(servers, "_server_action",
                        lambda server, *a, **k: (
                            seen.update(server), {"ok": True})[1])
    row = {"name": "proxy", "kind": "custom", "provider": "custom",
           "base_url": "http://127.0.0.1:8000/v1",
           "models": ["qwen3-8b"], "loaded_models": ["qwen3-8b"]}
    servers.load_server_model(row, "qwen3-8b", None, kind="lemonade")
    assert seen["kind"] == "lemonade"
    assert row["kind"] == "custom"          # the caller's row is untouched


def test_unload_server_model_applies_a_kind_override_without_mutating(monkeypatch):
    seen = {}
    monkeypatch.setattr(servers, "_server_action",
                        lambda server, *a, **k: (
                            seen.update(server), {"ok": True})[1])
    row = {"name": "proxy", "kind": "custom", "provider": "custom",
           "base_url": "http://127.0.0.1:8000/v1",
           "models": ["qwen3-8b"], "loaded_models": ["qwen3-8b"]}
    servers.unload_server_model(row, "qwen3-8b", None, kind="lemonade")
    assert seen["kind"] == "lemonade"
    assert row["kind"] == "custom"


def test_evict_confirms_idle_when_memory_does_not_drop(monkeypatch):
    """Strata/Avalon keep a DDR5 working set resident, so the combined
    VRAM+RAM counter may not drop after an unload. A clean unload is also
    confirmed by the evicted server reporting loaded_models == [], which must
    end the poll instead of stalling for the full wait_seconds."""
    target = {"name": "strata", "kind": "strata", "provider": "strata",
              "base_url": "http://127.0.0.1:8001/v1", "online": True,
              "models": ["qwen3.8-flash"], "loaded_models": ["qwen3.8-flash"],
              "active": True}
    other = {"name": "lemonade", "kind": "lemonade", "provider": "lemonade",
             "base_url": "http://127.0.0.1:8000/v1", "online": True,
             "models": ["gemma-3-27b"], "loaded_models": ["gemma-3-27b"],
             "active": False}
    monkeypatch.setattr(servers, "list_server_states",
                        lambda cfg, timeout=servers.PROBE_TIMEOUT, **kw:
                        [target, other])
    monkeypatch.setattr(servers, "get_hardware_memory", lambda *a, **k: {
        "ram": {"used_gb": 1.0, "total_gb": 2.0},
        "vram": {"used_gb": 1.0, "total_gb": 2.0}})
    monkeypatch.setattr(servers, "unload_server_model",
                        lambda state, model="", config=None, kind="":
                        {"ok": True, "server": state.get("name"),
                         "action": "unload", "detail": "done"})
    # The evicted server confirms the unload on the next probe.
    monkeypatch.setattr(servers, "_probe_server",
                        lambda state, timeout=servers.PROBE_TIMEOUT:
                        {**state, "loaded_models": []})
    monkeypatch.setattr(servers.time, "sleep", lambda s: None)
    cfg = _cfg_with({}, active="")
    cfg.auto_evict_servers = True
    result = servers.evict_other_local_servers("strata", cfg, wait_seconds=5.0)
    assert result["ok"] is True
    assert result["confirmed_idle"] is True
    assert result["waited_s"] < 5.0


def test_active_profile_provider_sets_the_server_record_kind(monkeypatch):
    """The active profile is expanded into cfg, but a hand-built config (and
    the GUI's profile switch) may carry only cfg.base_url/model. Its own
    provider key must still classify the record; the name is not a runtime."""
    monkeypatch.setattr(
        servers.requests, "get",
        lambda url, headers=None, timeout=None:
        SimpleNamespace(status_code=200, json=lambda: {"data": [
            {"id": "qwen3-8b", "loaded_in_memory": True}]}))
    cfg = _cfg_with({
        "proxy": {"base_url": "http://127.0.0.1:8000/v1",
                  "model": "qwen3-8b", "provider": "lemonade"},
    }, active="proxy")
    state = servers.list_server_states(cfg)[0]
    assert state["name"] == "proxy"
    assert state["provider"] == "lemonade"
    assert state["kind"] == "lemonade"


def test_active_profile_without_provider_keeps_the_synthesized_kind(monkeypatch):
    monkeypatch.setattr(
        servers.requests, "get",
        lambda url, headers=None, timeout=None:
        SimpleNamespace(status_code=200, json=lambda: {"models": [
            {"id": "qwen3.8-flash"}]}))
    cfg = _cfg_with({
        "strata": {"base_url": "http://127.0.0.1:8001/v1",
                   "model": "qwen3.8-flash"},
    }, active="strata")
    state = servers.list_server_states(cfg)[0]
    assert state["provider"] == "strata"       # name fallback, unchanged
    assert state["kind"] == "strata"


def test_list_server_states_reads_lemonade_pins_from_health(monkeypatch):
    """`/v1/models` has no pin flag; the health endpoint carries it. The
    probe exposes the pinned resident ids for the evict handshake."""
    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/v1/models"):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [
                {"id": "qwen3.8-flash", "loaded_in_memory": True},
                {"id": "gemma-3-27b", "loaded_in_memory": True},
            ]})
        if url.endswith("/v1/health"):
            return SimpleNamespace(status_code=200, json=lambda: {
                "all_models_loaded": [
                    {"model_name": "qwen3.8-flash", "pinned": True},
                    {"model_name": "gemma-3-27b", "pinned": False},
                ]})
        return SimpleNamespace(status_code=404, json=lambda: {})

    monkeypatch.setattr(servers.requests, "get", fake_get)
    cfg = _cfg_with({
        "lemon": {"base_url": "http://127.0.0.1:8000/v1",
                  "model": "qwen3.8-flash", "provider": "lemonade"},
    }, active="")
    state = next(s for s in servers.list_server_states(cfg)
                 if s["name"] == "lemon")
    assert state["kind"] == "lemonade"
    assert state["loaded_models"] == ["qwen3.8-flash", "gemma-3-27b"]
    assert state["pinned_models"] == ["qwen3.8-flash"]


def test_list_server_states_detects_resident_models(monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/v1/models"):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [
                {"id": "qwen3.8-flash", "loaded_in_memory": True},
                {"id": "gemma-3-27b", "loaded": False},
            ]})
        return SimpleNamespace(status_code=404, json=lambda: {})

    monkeypatch.setattr(servers.requests, "get", fake_get)
    cfg = _cfg_with({
        "strata": {"base_url": "http://127.0.0.1:8001/v1",
                   "model": "qwen3.8-flash", "provider": "strata"},
    }, active="strata")
    states = servers.list_server_states(cfg)
    assert len(states) == 1
    state = states[0]
    assert state["online"] is True and state["kind"] == "strata"
    assert state["models"] == ["qwen3.8-flash", "gemma-3-27b"]
    assert state["loaded_models"] == ["qwen3.8-flash"]


def test_list_server_states_probes_concurrently_and_preserves_order(
        monkeypatch):
    """An offline or still-loading server must not stall the rest: with
    several configured servers the probes overlap on a small thread pool,
    and the rows keep the configured order even when they finish shuffled."""
    cfg = _cfg_with({
        "slow": {"base_url": "http://127.0.0.1:8001/v1",
                 "model": "m", "provider": "strata"},
        "fast-a": {"base_url": "http://127.0.0.1:8002/v1",
                   "model": "m", "provider": "lemonade"},
        "fast-b": {"base_url": "http://127.0.0.1:8003/v1",
                   "model": "m", "provider": "strata"},
    }, active="slow")
    # A 3-party barrier only clears when all three probes are in flight at the
    # same time (sequential probing would time out with BrokenBarrierError).
    in_flight = threading.Barrier(3, timeout=5.0)
    fast_done = threading.Event()
    finished: list[str] = []
    threads: set[str] = set()
    lock = threading.Lock()

    def fake_probe(server, timeout=servers.PROBE_TIMEOUT):
        name = server["name"]
        in_flight.wait()
        if name == "slow":
            fast_done.wait(timeout=5.0)
        with lock:
            threads.add(threading.current_thread().name)
            finished.append(name)
            if "fast-a" in finished and "fast-b" in finished:
                fast_done.set()
        return {**server, "online": True, "status": "online",
                "models": [], "loaded_models": []}

    monkeypatch.setattr(servers, "_probe_server", fake_probe)
    states = servers.list_server_states(cfg, include_inactive=True)
    # Configured order survives the shuffled completion order (slow finished last).
    assert [s["name"] for s in states] == ["slow", "fast-a", "fast-b"]
    assert finished[-1] == "slow"
    assert len(threads) == 3


def test_list_server_states_single_server_still_probes(monkeypatch):
    """The one-server path skips the pool but keeps the same row shape."""
    cfg = _cfg_with({
        "solo": {"base_url": "http://127.0.0.1:8001/v1",
                 "model": "m", "provider": "strata"},
    }, active="solo")
    seen = []

    def fake_probe(server, timeout=servers.PROBE_TIMEOUT):
        seen.append((server["name"], threading.current_thread().name))
        return {**server, "online": False, "status": "offline",
                "models": [], "loaded_models": []}

    monkeypatch.setattr(servers, "_probe_server", fake_probe)
    states = servers.list_server_states(cfg)
    assert [s["name"] for s in states] == ["solo"]
    assert states[0]["online"] is False
    assert seen == [("solo", threading.current_thread().name)]


def test_models_from_payload_honors_a_health_loaded_flag():
    """Strata's public /health names the model and says whether it is
    resident. `loaded: false` must keep the id visible but out of the resident
    set, so the UI offers Load instead of Eject."""
    ids, loaded, loading = servers._models_from_payload(
        {"model": "qwen3.8-flash", "loaded": False}, "strata")
    assert ids == ["qwen3.8-flash"] and loaded == [] and loading == []
    ids, loaded, _ = servers._models_from_payload(
        {"model": "qwen3.8-flash", "loaded": True}, "strata")
    assert ids == ["qwen3.8-flash"] and loaded == ["qwen3.8-flash"]


def test_list_server_states_reads_strata_nested_status(monkeypatch):
    """Strata lists its one model with `status: {"value": ...}`. An unloaded
    model must not be treated as resident by the single-model runtime
    fallback: the Servers dialog would otherwise disable Load."""
    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/v1/models"):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [
                {"id": "qwen3.8-flash", "status": {"value": "unloaded"}}]})
        return SimpleNamespace(status_code=404, json=lambda: {})

    monkeypatch.setattr(servers.requests, "get", fake_get)
    cfg = _cfg_with({
        "strata": {"base_url": "http://127.0.0.1:8001/v1",
                   "model": "qwen3.8-flash", "provider": "strata"},
    }, active="strata")
    state = servers.list_server_states(cfg)[0]
    assert state["models"] == ["qwen3.8-flash"]
    assert state["loaded_models"] == [] and state["loaded"] is False

    # The loaded marker is read the same way.
    fake_get = (lambda url, headers=None, timeout=None:
                SimpleNamespace(status_code=200, json=lambda: {"data": [
                    {"id": "qwen3.8-flash",
                     "status": {"value": "loaded"}}]})
                if url.endswith("/v1/models")
                else SimpleNamespace(status_code=404, json=lambda: {}))
    monkeypatch.setattr(servers.requests, "get", fake_get)
    state = servers.list_server_states(cfg)[0]
    assert state["loaded_models"] == ["qwen3.8-flash"]
    assert state["loaded"] is True


def test_list_server_states_surfaces_loading_models(monkeypatch):
    """llama.cpp reports a model being loaded as `state: "loading"`; the
    state row must distinguish that from an idle server and never count the
    model as resident (which also stopped the one-model fallback)."""
    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/v1/models"):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [
                {"id": "gemma-3-27b", "state": "loading"},
            ]})
        return SimpleNamespace(status_code=404, json=lambda: {})

    monkeypatch.setattr(servers.requests, "get", fake_get)
    cfg = _cfg_with({
        "llama": {"base_url": "http://127.0.0.1:8080/v1",
                  "model": "gemma-3-27b", "provider": "llama-server"},
    }, active="")
    state = next(s for s in servers.list_server_states(cfg)
                 if s["name"] == "llama")
    assert state["kind"] == "llama-server"
    assert state["online"] is True
    assert state["loading_models"] == ["gemma-3-27b"]
    assert state["loaded_models"] == [] and state["loaded"] is False

    # The TUI report names the in-flight model instead of hiding it.
    text = servers.format_server_states([state], mem=_fake_memory())
    assert "loading: gemma-3-27b" in text

    # The GUI's Servers dialog renders the same distinction and does not
    # offer a model that is already loading for another load.
    src = (Path(__file__).resolve().parents[1] / "pedacito" / "gui"
           / "static" / "views" / "agents.js").read_text(encoding="utf-8")
    dialog = src[src.index("function serversDialog"):
                 src.index("\nfunction procsDialog",
                           src.index("function serversDialog"))]
    assert "s.loading_models" in dialog
    assert "loading: ' + loading.join" in dialog
    assert "loading.indexOf(m) < 0" in dialog


# ---------------------------------------------------------- local-MoE profile ---

@pytest.mark.parametrize("model", [
    "qwen3.8-flash", "deepseek-v4.1-flash", "qwen3-35b-a3b",
    "Qwen3_8_Flash", "some-moe-model",
])
def test_local_moe_detection_from_model_patterns(model):
    cfg = Config(base_url="http://localhost:8000/v1", model=model)
    assert config_mod.is_local_moe(cfg) is True
    assert config_mod.capability_profile(cfg) == "local-moe"


@pytest.mark.parametrize("provider", ["strata", "avalon", "local-moe"])
def test_local_moe_detection_from_provider(provider):
    cfg = Config(base_url="http://localhost:8000/v1", model="whatever",
                 provider=provider)
    assert config_mod.is_local_moe(cfg) is True
    assert config_mod.capability_profile(cfg) == "local-moe"


def test_local_moe_does_not_claim_remote_or_dense_models():
    remote = Config(base_url="https://api.deepseek.com/v1",
                    model="deepseek-v4.1-flash")
    assert config_mod.is_local_moe(remote) is False
    assert config_mod.capability_profile(remote) == "hosted"
    dense = Config(base_url="http://localhost:1234/v1", model="gemma-3-27b")
    assert config_mod.capability_profile(dense) == "local-dense"


def test_local_moe_defaults_budget_timeout_and_single_stream():
    cfg = Config(base_url="http://localhost:8000/v1",
                 model="qwen3.8-flash", provider="strata")
    client = LLMClient(cfg)
    assert client.local_moe is True
    assert cfg.max_tokens_step >= 8192
    assert cfg.max_tokens_answer >= 8192
    assert cfg.max_tokens_plan >= 16384
    assert cfg.timeout >= 600
    assert cfg.max_concurrency == 1
    assert config_mod.local_moe_output_budget() == 8192
    assert config_mod.local_moe_output_budget(complex_plan=True) == 16384


def test_profile_load_auto_selects_local_moe_tier(tmp_path, monkeypatch):
    cfg_path = tmp_path / "user-config.toml"
    cfg_path.write_text(
        'default_profile = "strata"\n'
        '[profiles.strata]\n'
        'provider = "strata"\n'
        'base_url = "http://127.0.0.1:8001/v1"\n'
        'model = "qwen3.8-flash"\n'
        'vram_gb = 24\n',
        encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    cfg = config_mod.load(require_hardware=False, warn_budgets=False)
    assert cfg.active_tier == "local-moe"
    assert cfg.max_tokens_step >= 8192
    assert cfg.timeout >= 600
    assert cfg.max_concurrency == 1


def test_local_moe_forwards_reasoning_effort_and_keeps_sampling(monkeypatch):
    payloads = []

    class Reply:
        status_code = 200
        text = "{}"

        def json(self):
            return {"choices": [{"message": {"content": "ok"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                              "total_tokens": 2}}

    def fake_post(url, headers=None, timeout=None, json=None, **kw):
        payloads.append(dict(json or {}))
        return Reply()

    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    cfg = Config(base_url="http://localhost:8000/v1",
                 model="deepseek-v4.1-flash", provider="avalon",
                 temperature=0.7, reasoning_effort="high")
    client = LLMClient(cfg)
    client.chat([{"role": "user", "content": "hello"}], max_tokens=64)
    assert payloads
    body = payloads[-1]
    assert body["reasoning_effort"] == "high"
    assert body["temperature"] == 0.7          # never clamped to 0.1
    assert body["max_tokens"] == 64

    # "default" omits the field entirely.
    payloads.clear()
    cfg.reasoning_effort = "default"
    client.chat([{"role": "user", "content": "hello"}], max_tokens=64)
    assert "reasoning_effort" not in payloads[-1]


def test_default_effort_is_not_sent_to_a_dense_local_model(monkeypatch):
    payloads = []

    class Reply:
        status_code = 200
        text = "{}"

        def json(self):
            return {"choices": [{"message": {"content": "ok"},
                                 "finish_reason": "stop"}]}

    monkeypatch.setattr("pedacito.llm.requests.post",
                        lambda url, **kw: (payloads.append(kw.get("json") or {}),
                                           Reply())[1])
    cfg = Config(base_url="http://localhost:1234/v1", model="gemma-3-27b",
                 reasoning_effort="high")
    LLMClient(cfg).chat([{"role": "user", "content": "hi"}], max_tokens=8)
    assert "reasoning_effort" not in payloads[-1]


# ----------------------------------------------------------------- GUI API ---

def _gui_state():
    return {
        "name": "strata", "kind": "strata", "provider": "strata",
        "base_url": "http://127.0.0.1:8001/v1", "online": True,
        "models": ["qwen3.8-flash"], "loaded_models": ["qwen3.8-flash"],
        "active": True,
    }


def _fake_memory():
    return {
        "ram": {"total_gb": 64.0, "used_gb": 32.0, "percent": 50.0},
        "vram": {"total_gb": 24.0, "used_gb": 20.0, "percent": 83.3,
                 "cards": []},
        "ram_total_gb": 64.0, "ram_used_gb": 32.0,
        "vram_total_gb": 24.0, "vram_used_gb": 20.0,
        "available": True,
    }


def test_gui_servers_endpoint_returns_memory_and_states(gui, monkeypatch):
    monkeypatch.setattr(profiler_mod, "snapshot",
                        lambda *a, **k: _fake_memory())
    monkeypatch.setattr(servers, "list_server_states",
                        lambda *a, **k: [_gui_state()])
    status, j = gui.get("/api/servers")
    assert status == 200 and j["ok"] is True
    assert j["memory"]["vram"]["used_gb"] == 20.0
    assert j["badge"] == "VRAM: 20.0 / 24.0 GB | RAM: 32.0 / 64.0 GB"
    assert j["servers"][0]["name"] == "strata"
    assert j["servers"][0]["loaded_models"] == ["qwen3.8-flash"]


def test_gui_unload_endpoint_updates_telemetry(gui, monkeypatch):
    memory = _fake_memory()
    monkeypatch.setattr(profiler_mod, "snapshot",
                        lambda *a, **k: memory)
    monkeypatch.setattr(servers, "list_server_states",
                        lambda *a, **k: [{**_gui_state(),
                                          "loaded_models": []}])
    calls = []

    def fake_unload(target, model="", config=None, kind=""):
        calls.append((target, model))
        return {"ok": True, "action": "unload", "server": target,
                "model": model, "detail": "done"}

    monkeypatch.setattr(servers, "unload_server_model", fake_unload)
    status, j = gui.post("/api/servers/unload",
                         {"server": "strata", "model": "qwen3.8-flash"})
    assert status == 200 and j["ok"] is True
    assert calls == [("strata", "qwen3.8-flash")]
    assert j["memory"]["vram"]["total_gb"] == 24.0
    assert j["servers"][0]["loaded_models"] == []


def test_gui_pin_endpoint_updates_telemetry(gui, monkeypatch):
    memory = _fake_memory()
    monkeypatch.setattr(profiler_mod, "snapshot",
                        lambda *a, **k: memory)
    monkeypatch.setattr(servers, "list_server_states",
                        lambda *a, **k: [_gui_state()])
    calls = []

    def fake_pin(target, model="", pinned=True, config=None, kind=""):
        calls.append((target, model, pinned))
        return {"ok": True, "action": "pin" if pinned else "unpin",
                "server": target, "model": model, "pinned": pinned,
                "detail": "done"}

    monkeypatch.setattr(servers, "pin_server_model", fake_pin)
    status, j = gui.post("/api/servers/pin",
                         {"server": "lemonade", "model": "qwen3-8b",
                          "pinned": True})
    assert status == 200 and j["ok"] is True
    assert calls == [("lemonade", "qwen3-8b", True)]
    assert j["memory"]["vram"]["total_gb"] == 24.0
    status, j = gui.post("/api/servers/pin",
                         {"server": "lemonade", "model": "qwen3-8b",
                          "pinned": False})
    assert status == 200 and j["ok"] is True
    assert calls[-1] == ("lemonade", "qwen3-8b", False)


def test_gui_load_endpoint_returns_telemetry(gui, monkeypatch):
    monkeypatch.setattr(profiler_mod, "snapshot",
                        lambda *a, **k: _fake_memory())
    monkeypatch.setattr(servers, "get_hardware_memory",
                        lambda *a, **k: _fake_memory())
    monkeypatch.setattr(servers, "list_server_states",
                        lambda *a, **k: [_gui_state()])
    calls = []

    def fake_load(target, model="", config=None, evict_others=False, kind=""):
        calls.append((target, model))
        return {"ok": True, "action": "load", "server": target,
                "model": model, "detail": "loaded"}

    monkeypatch.setattr(servers, "load_server_model", fake_load)
    status, j = gui.post("/api/servers/load",
                         {"server": "strata", "model": "qwen3.8-flash"})
    assert status == 200 and j["ok"] is True
    assert calls == [("strata", "qwen3.8-flash")]
    assert j["servers"] and j["memory"]["ram"]["total_gb"] == 64.0


def test_gui_refused_action_still_paints_the_server_registry(gui, monkeypatch):
    """A refused load/unload/pin answers 502 but carries fresh telemetry,
    and the dialog's paint() must keep rendering that registry instead of
    blanking the list on every !j.ok payload."""
    monkeypatch.setattr(profiler_mod, "snapshot",
                        lambda *a, **k: _fake_memory())
    monkeypatch.setattr(servers, "list_server_states",
                        lambda *a, **k: [_gui_state()])

    def refuse_pin(target, model="", pinned=True, config=None, kind=""):
        return {"ok": False, "action": "pin", "server": target,
                "model": model, "detail": "lemonade refused the pin"}

    monkeypatch.setattr(servers, "pin_server_model", refuse_pin)
    status, j = gui.post("/api/servers/pin",
                         {"server": "lemonade", "model": "qwen3-8b",
                          "pinned": True})
    # The 502 payload still carries the fresh registry the dialog needs.
    assert status == 502 and j["ok"] is False
    assert j["servers"][0]["name"] == "strata"
    assert j["memory"]["vram"]["total_gb"] == 24.0

    src = (Path(__file__).resolve().parents[1] / "pedacito" / "gui" /
           "static" / "views" / "agents.js").read_text(encoding="utf-8")
    dialog = src[src.index("function serversDialog"):]
    paint = dialog[dialog.index("function paint(j)"):
                   dialog.index("function refresh()")]
    # The refusal branch shows the detail but stands down only when the
    # payload carries no registry; the rows are painted either way.
    assert "if (!j.ok) {" in paint
    assert "if (!(j.servers || []).length) return;" in paint
    assert "if (!j || !j.ok)" not in paint


def test_strata_unload_sends_empty_body_with_wait_and_cli_evicts(monkeypatch):
    """Strata's POST /v1/unload accepts `{}` (and `?wait=15`) and returns 404
    if a mismatched `model` string is sent. Explicit cross-server eviction
    must reach Strata even when its profile is not the selected one."""
    posted = []

    def fake_post(url, headers=None, json=None, timeout=None):
        posted.append((url, json))
        return SimpleNamespace(status_code=200, text='{"status":"unloaded"}')

    monkeypatch.setattr(servers.requests, "post", fake_post)
    cfg = _cfg_with({
        "strata": {"base_url": "http://127.0.0.1:8090/v1",
                   "model": "qwen3.8-flash-next-iq3_s",
                   "provider": "strata", "api_key": "sk-s"},
        "lemon": {"base_url": "http://127.0.0.1:11434/v1",
                  "model": "DaisyRose-27B-GGUF-Q4_K_XL",
                  "provider": "lemonade"},
    }, active="lemon")
    res = servers.unload_server_model("strata", "wrong-spelling", cfg)
    assert res["ok"] is True
    assert posted[0] == ("http://127.0.0.1:8090/v1/unload?wait=15", {})

    # Explicit eviction probes the inactive Strata profile too, then unloads
    # its resident model before switching to the selected Lemonade endpoint.
    def fake_probe(server, timeout=servers.PROBE_TIMEOUT):
        loaded = (["qwen3.8-flash-next-iq3_s"]
                  if server["name"] == "strata" else [])
        return {**server, "online": True, "status": "online",
                "models": list(loaded), "loaded_models": list(loaded)}

    monkeypatch.setattr(servers, "_probe_server", fake_probe)
    monkeypatch.setattr(servers, "get_hardware_memory", lambda *a, **k: {
        "ram": {"used_gb": 0.0, "total_gb": 0.0},
        "vram": {"used_gb": 0.0, "total_gb": 0.0}})
    unloaded = []

    def fake_unload(state, model="", config=None, kind=""):
        unloaded.append((state.get("name"), model))
        return {"ok": True, "server": state.get("name"),
                "action": "unload", "detail": "done"}

    monkeypatch.setattr(servers, "unload_server_model", fake_unload)
    result = servers.evict_other_local_servers(
        "http://127.0.0.1:11434/v1", cfg, wait_seconds=0, poll=False)
    assert result["ok"] is True
    assert unloaded == [("strata", "")]
    assert [r["server"] for r in result["evicted"]] == ["strata"]

