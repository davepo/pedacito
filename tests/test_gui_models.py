"""The GUI's model-workflow endpoints: reset to the recommended baseline,
discovery scan, selective profile import, and the one-click calibration job.

Everything runs against the fake OpenAI-style server from
``test_models_scan``: no model, no GPU, and no real port is required (the
scan probes the usual local ports too, but the assertions only look at the
rows that came from the fake server's URL)."""
# `gui` below is test_gui's server fixture: pytest hands it to each test as a
# parameter, which ruff otherwise reads as a redefinition.
# ruff: noqa: F811
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import config as config_mod
from pedacito import modelcard
from pedacito.gui import core, jobs
from test_gui import gui  # noqa: F401  (the shared server fixture)
from test_models_scan import _lmstudio, _serve

GIB = 1024 ** 3

# A config with profiles, a default, and per-role assignments: exactly the
# state "Reset to Baseline" is supposed to wipe.
DIRTY = '''\
default_profile = "qwen3-8b"

[universal]
vram_gb = 12
base_url = "http://localhost:1234/v1"
model = "qwen3-8b"

[agent]
roles = { planner = "big", summarizer = "tiny" }
max_total_model_calls = 99
max_read_tokens = 9999

[profiles.qwen3-8b]
base_url = "http://localhost:1234/v1"
model = "qwen3-8b"

[profiles.gemma-4b]
base_url = "http://localhost:1234/v1"
model = "gemma-4b-it"
'''


@pytest.fixture
def fake_local():
    """Start the fake server; yields its OpenAI-style base URL."""
    servers = []

    def start(models):
        srv = _serve(_lmstudio(models))
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}/v1"

    yield start
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def _write(gui_client, text):
    gui_client.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui_client.cfg_path.write_text(text, encoding="utf-8")


def _rows(j, base_url):
    return [m for m in j["models"] if m["server_url"] == base_url]


# ----------------------------------------------------------- reset to baseline

def test_reset_backs_up_wipes_profiles_and_restores_defaults(gui):
    _write(gui, DIRTY)
    status, j = gui.post("/api/settings/reset", {})
    assert status == 200 and j["ok"] is True

    backups = list(gui.cfg_path.parent.glob("config.toml.reset.*.bak"))
    assert len(backups) == 1 and Path(j["backup"]) == backups[0]
    assert backups[0].read_text(encoding="utf-8") == DIRTY

    new = gui.cfg_path.read_text(encoding="utf-8")
    assert "[profiles." not in new
    assert "default_profile" not in new
    assert "roles = " not in new
    # the recommended small-model defaults are what a fresh setup should get
    for line in ('step_reasoning_first = true', 'edit_plan_brief = true',
                 'incremental_edit_loop = true', 'max_read_tokens = 1200',
                 'max_total_model_calls = 600', 'max_no_progress_steps = 4',
                 'temperature_answer = 0.3'):
        assert line in new, line
    from pedacito.gui import settings_api as _sa
    assert f"vram_gb = {_sa._detected_local_vram_gb(8)}" in new
    assert "max_total_model_calls = 99" not in new

    # ...and the live state agrees: no profiles left anywhere
    status, s = gui.get("/api/settings")
    assert status == 200 and s["user"]["profiles"] == {}
    status, st = gui.get("/api/state")
    assert st["profiles"] == [] and st["needs_setup"] is False


def test_reset_on_a_missing_config_still_writes_the_baseline(gui):
    assert not gui.cfg_path.exists()
    status, j = gui.post("/api/settings/reset", {})
    assert status == 200 and j["ok"] and j["backup"] == ""
    assert "step_reasoning_first = true" in gui.cfg_path.read_text(encoding="utf-8")
    assert list(gui.cfg_path.parent.glob("*.bak")) == []


def test_reset_response_carries_the_settings_payload(gui):
    _write(gui, DIRTY)
    _status, j = gui.post("/api/settings/reset", {})
    assert j["schema"] and j["user"]["available"] and "active_profile" in j


# ---------------------------------------------------------------- scan (read-only)

MODELS = [
    {"id": "lmstudio-ai/qwen3-8b", "size_bytes": 5 * GIB,
     "context_length": 40960, "quantization": "q4_k_m", "loaded_in_memory": True},
    {"id": "text-embedding-small", "type": "embeddings", "size_bytes": 1 * GIB},
]


def test_scan_lists_models_without_touching_the_config(gui, fake_local):
    base = fake_local(MODELS)
    status, j = gui.post("/api/models/scan", {"urls": [base], "vram_gb": 16})
    assert status == 200 and j["ok"]
    rows = _rows(j, base)
    assert [r["model_id"] for r in rows] == ["lmstudio-ai/qwen3-8b"]  # embeddings skipped
    r = rows[0]
    assert r["provider"] and r["base_url"] == base
    assert r["suggested_profile_name"] == "qwen3-8b"
    assert r["context_length"] == 40960 and r["loaded"] is True
    assert r["already_imported"] is False
    assert not gui.cfg_path.exists()          # a scan writes nothing
    assert j["servers"][0]["base_url"] == base
    assert j["servers"][0]["models"] == rows


def test_scan_marks_models_a_profile_already_imports(gui, fake_local):
    base = fake_local(MODELS)
    _write(gui, DIRTY.replace("http://localhost:1234/v1", base)
           .replace('model = "qwen3-8b"', 'model = "lmstudio-ai/qwen3-8b"'))
    _status, j = gui.post("/api/models/scan", {"urls": [base], "vram_gb": 16})
    rows = _rows(j, base)
    assert [r["already_imported"] for r in rows] == [True]
    # the suggested name must not collide with the profile that is already there
    assert rows[0]["suggested_profile_name"] != "qwen3-8b"


def test_scan_of_an_unreachable_url_reports_no_rows(gui):
    status, j = gui.post("/api/models/scan", {"urls": ["http://127.0.0.1:1/v1"]})
    assert status == 200 and _rows(j, "http://127.0.0.1:1/v1") == []


def test_scan_collapses_url_spellings_into_one_server_and_row(gui, fake_local):
    """`localhost` vs `127.0.0.1`, with or without `/v1` or a trailing slash:
    one server probed once, listed once, one row per model."""
    base = fake_local(MODELS)                       # http://127.0.0.1:PORT/v1
    port = base.rsplit(":", 1)[1].split("/")[0]
    spellings = [f"http://localhost:{port}/v1/", base,
                 f"http://127.0.0.1:{port}/v1/"]
    status, j = gui.post("/api/models/scan", {"urls": spellings, "vram_gb": 16})
    assert status == 200 and j["ok"]
    # (this machine may run a real LM Studio on a default port: look only at
    # the rows that came from the fake server's URL)
    assert len(_rows(j, base)) == 1
    assert [r["model_id"] for r in _rows(j, base)] == ["lmstudio-ai/qwen3-8b"]
    same = [s for s in j["servers"] if any(m["server_url"] == base for m in s["models"])]
    assert len(same) == 1 and same[0]["base_url"] == base


def test_scan_reads_profiles_from_the_gui_config_not_the_cli_global(
        gui, fake_local, monkeypatch, tmp_path):
    """The scan's profile URLs come from the GUI's own config path. A stray
    cli-level config global (the real user config on a dev machine, with its
    remote servers) must not leak extra candidates into the probe list."""
    from pedacito import cli as cli_mod
    from pedacito import discovery
    base = fake_local(MODELS)
    _write(gui, DIRTY.replace("http://localhost:1234/v1", base))
    stray = tmp_path / "stray-config.toml"
    stray.write_text('[profiles.stray]\nbase_url = "http://stray.invalid/v1"\n'
                     'model = "stray-model"\n', encoding="utf-8")
    monkeypatch.setattr(cli_mod, "USER_CONFIG", stray)
    seen = {}

    def spy(*a, **k):
        seen.update(k)
        return []

    monkeypatch.setattr(discovery, "discover_servers", spy)
    status, j = gui.post("/api/models/scan", {"urls": [base], "vram_gb": 16})
    assert status == 200 and j["ok"]
    assert seen["urls"] == [base]
    assert seen["profile_urls"] == [base]      # the stray server is not probed


def test_scan_sends_each_profiles_key_to_its_own_server(gui, monkeypatch):
    """A Strata server rejects an unauthenticated /v1/models. The scan must
    carry the key stored in its profile, and only to that profile's origin."""
    from pedacito import discovery
    from pedacito.gui import settings_api
    _write(gui, '''\
default_profile = "strata"
[universal]
vram_gb = 24

[profiles.strata]
base_url = "http://127.0.0.1:8090/v1"
model = "qwen3.8-flash"
provider = "strata"
api_key = "sk-strata"

[profiles.other]
base_url = "http://127.0.0.1:9000/v1"
model = "other-model"
api_key = "sk-other"
''')
    seen = {}

    def spy(*a, **k):
        seen.update(k)
        return []

    monkeypatch.setattr(discovery, "discover_servers", spy)
    settings_api.scan_models(urls=[])
    auth = seen["auth"]
    assert auth[discovery.normalize_url("http://127.0.0.1:8090/v1")] == \
        {"Authorization": "Bearer sk-strata"}
    assert auth[discovery.normalize_url("http://127.0.0.1:9000/v1")] == \
        {"Authorization": "Bearer sk-other"}
    assert seen["profile_urls"] == ["http://127.0.0.1:8090/v1",
                                    "http://127.0.0.1:9000/v1"]


def test_scan_passes_the_keys_to_describe_models(gui, monkeypatch):
    """Listing is only half the scan: the metadata walk needs the same key or
    Strata's /props answers 401 and the context/size columns stay empty."""
    from pedacito import discovery
    from pedacito.gui import settings_api
    _write(gui, '''\
[profiles.strata]
base_url = "http://127.0.0.1:8090/v1"
model = "qwen3.8-flash"
provider = "strata"
api_key = "sk-strata"
''')
    seen = {}

    def fake_discover(*a, **k):
        return [("Strata", "http://127.0.0.1:8090/v1", ["qwen3.8-flash"])]

    def fake_describe(base_url, *a, **k):
        seen.update(k)
        return [{"id": "qwen3.8-flash", "base_url": base_url, "loaded": True,
                 "context_length": 131072}]

    monkeypatch.setattr(discovery, "discover_servers", fake_discover)
    monkeypatch.setattr(discovery, "describe_models", fake_describe)
    out = settings_api.scan_models(urls=[])
    assert [m["model_id"] for m in out["models"]] == ["qwen3.8-flash"]
    assert seen["auth"][discovery.normalize_url(
        "http://127.0.0.1:8090/v1")] == {"Authorization": "Bearer sk-strata"}


def test_scan_dedups_even_when_discovery_repeats_a_server(gui, fake_local,
                                                          monkeypatch):
    """Belt and braces at the display layer: if discovery ever hands the same
    server twice (differently spelled), the scan still returns one row per
    (normalized server URL, model id)."""
    from pedacito import discovery
    base = fake_local(MODELS)
    dup = [("LM Studio", base, ["x"]),
           ("LM Studio", base + "/", ["x"])]
    monkeypatch.setattr(discovery, "discover_servers",
                        lambda *a, **k: list(dup))
    status, j = gui.post("/api/models/scan", {"urls": [base], "vram_gb": 16})
    assert status == 200 and j["ok"]
    assert len(j["models"]) == 1 and len(j["servers"]) == 1
    assert j["models"][0]["server_url"] == base


def test_scan_honours_a_wall_clock_budget(gui, fake_local):
    """R3: the whole scan (discovery + per-server description) shares one
    monotonic deadline. A slow server past the budget is dropped and the scan
    returns promptly with the fast server's models."""
    import time

    from pedacito.gui import settings_api
    from test_discovery import _serve_sleeping

    base = fake_local(MODELS)
    slow_srv = _serve_sleeping(5.0)
    slow = f"http://127.0.0.1:{slow_srv.server_address[1]}/v1"
    try:
        t0 = time.monotonic()
        out = settings_api.scan_models(urls=[base, slow], vram_gb=16,
                                       budget=0.8)
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"scan blew its budget: {elapsed:.2f}s"
        assert [m["model_id"] for m in _rows(out, base)] == \
            ["lmstudio-ai/qwen3-8b"]
        assert _rows(out, slow) == []       # the slow server was cut off
    finally:
        slow_srv.shutdown()
        slow_srv.server_close()


# ---------------------------------------------------------------- selective import

def _sel(base, name, model, default=False, ctx=40960, vram=16):
    return {"profile_name": name, "base_url": base, "model": model,
            "context_length": ctx, "vram_gb": vram, "set_default": default}


def test_import_writes_only_what_was_selected(gui, fake_local):
    base = fake_local(MODELS)
    status, j = gui.post("/api/models/import", {"models": [
        _sel(base, "qwen3-8b", "lmstudio-ai/qwen3-8b", default=True),
        _sel(base, "gemma-4b", "gemma-4b-it", ctx=8192)]})
    assert status == 200 and sorted(j["imported"]) == ["gemma-4b", "qwen3-8b"]
    assert j["skipped"] == [] and j["default_profile"] == "qwen3-8b"

    text = gui.cfg_path.read_text(encoding="utf-8")
    assert '[profiles.qwen3-8b]' in text and '[profiles.gemma-4b]' in text
    assert 'default_profile = "qwen3-8b"' in text
    assert "vram_gb = 16" in text
    # WP-8106: a local server's probed window is not pinned into the profile.
    from pedacito import config_editor
    assert "context_tokens" not in config_editor.profile_body(text, "gemma-4b")
    assert not gui.cfg_path.with_name("model_cards.json").exists()

    status, st = gui.get("/api/state")
    # the starter template's own `default` profile survives; the two imported
    # ones are added next to it and the default pointer moves to qwen3-8b
    assert set(st["profiles"]) >= {"gemma-4b", "qwen3-8b"}
    assert st["default_profile"] == "qwen3-8b"
    # the file that did not exist is now valid TOML the loader accepts
    assert config_mod.load(root=None, require_hardware=False).model == "lmstudio-ai/qwen3-8b"


def test_import_skips_names_that_already_exist(gui, fake_local):
    base = fake_local(MODELS)
    _write(gui, DIRTY.replace("http://localhost:1234/v1", base))
    before = gui.cfg_path.read_text(encoding="utf-8")
    status, j = gui.post("/api/models/import", {"models": [
        _sel(base, "qwen3-8b", "lmstudio-ai/qwen3-8b")]})
    assert status == 200 and j["imported"] == []
    assert j["skipped"] == ["qwen3-8b"]
    assert gui.cfg_path.read_text(encoding="utf-8") == before


def test_import_refuses_empty_and_bad_names_without_writing(gui, fake_local):
    base = fake_local(MODELS)
    assert gui.post("/api/models/import", {"models": []})[0] == 400
    assert gui.post("/api/models/import", {})[0] == 400
    status, j = gui.post("/api/models/import", {"models": [
        _sel(base, "bad/name", "lmstudio-ai/qwen3-8b")]})
    assert status == 400 and "detail" in j
    assert not gui.cfg_path.exists()


# ---------------------------------------------------------------- calibrate (job)

def test_calibrate_needs_a_known_profile(gui):
    _write(gui, DIRTY)
    status, j = gui.post("/api/models/calibrate", {"profile": "nope", "mode": "quick"})
    assert status == 400 and "nope" in j["detail"] and "qwen3-8b" in j["detail"]
    assert gui.post("/api/models/calibrate", {})[0] == 400


def test_calibrate_runs_in_the_background_and_saves_a_card(gui, monkeypatch):
    _write(gui, DIRTY)
    cards = []

    class FakeClient:
        def __init__(self, cfg):
            self.cfg = cfg

        def check(self, warn=True):
            pass

        def warmup(self):
            pass

    def fake_calibrate(client, cfg, verbose=True, quick=False):
        print(f"probing {cfg.model} (quick={quick})")
        return {"version": modelcard.CARD_VERSION,
                "key": modelcard.card_key(cfg), "ts": 1, "model": cfg.model,
                "url": cfg.base_url, "seconds": 1.5, "repeats": 1,
                "measured": {"overall": 0.83, "cap_tools": True,
                             "tok_per_sec": 42.0},
                "choices": {}, "notes": []}

    monkeypatch.setattr(jobs, "LLMClient", FakeClient)
    monkeypatch.setattr(modelcard, "calibrate", fake_calibrate)
    real_save = modelcard.save_card
    monkeypatch.setattr(modelcard, "save_card",
                        lambda card: (cards.append(card), real_save(card))[1])

    # in production the server installs the stdout tee; this harness does not,
    # so mirror it here to prove the suite's progress reaches the pane
    orig = core.install_tee()
    try:
        status, j = gui.post("/api/models/calibrate", {"profile": "qwen3-8b",
                                                      "mode": "quick"})
        assert status == 202 and j["ok"]
        assert gui.wait_idle(30), "calibration job did not finish"
    finally:
        core.uninstall_tee(orig)
    assert not gui.get("/api/state")[1]["job"]

    _status, st = gui.get("/api/state")
    texts = " ".join(m["text"] for m in st["messages"])
    assert "Calibrating" in texts and "qwen3-8b" in texts
    assert "Calibration of 'qwen3-8b' finished" in texts and "0.83" in texts
    # the tee of the job's stdout reached the terminal pane
    assert "probing qwen3-8b" in gui.get("/api/snapshot")[1]["term"]
    saved = gui.cfg_path.parent / "model_cards.json"
    assert saved.exists()
    assert json.loads(saved.read_text(encoding="utf-8"))  # keyed by server+model
    assert cards and cards[0]["measured"]["overall"] == 0.83


# ------------------------------------------- Strata/Avalon import fidelity

def test_scan_includes_requires_api_key_for_a_key_protected_strata(gui):
    """A Strata whose /v1/models answers 401 is still listed via /health, and
    the row carries requires_api_key so the UI can offer an api_key field."""
    srv = _serve({
        "/health": (200, {"service": "strata", "model": "qwen3.8-flash",
                          "max_context": 131072, "loaded": True,
                          "api_key": True}),
        "/v1/models": (401, {"error": {"type": "authentication_error"}}),
    })
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        status, j = gui.post("/api/models/scan", {"urls": [base + "/v1"]})
        assert status == 200 and j["ok"]
        rows = [m for m in j["models"] if m["server_url"] == base + "/v1"]
        assert rows and rows[0]["requires_api_key"] is True
        assert rows[0]["provider"] == "Strata"
    finally:
        srv.shutdown()
        srv.server_close()


def test_import_normalizes_strata_label_to_provider_and_tier(gui):
    """Selecting a Strata scan row imports provider="strata" (and therefore
    tier="local-moe"), not a generic custom profile; a per-model key rides."""
    from pedacito import config_editor
    status, j = gui.post("/api/models/import", {"models": [
        {"profile_name": "strata", "base_url": "http://127.0.0.1:8090/v1",
         "model": "some-model-7b", "provider": "Strata",
         "api_key": "sk-strata", "vram_gb": 24}]})
    assert status == 200 and "strata" in j["imported"]
    body = config_editor.profile_body(gui.cfg_path.read_text(encoding="utf-8"),
                                      "strata")
    assert body["provider"] == "strata"
    assert body["tier"] == "local-moe"
    assert body["api_key"] == "sk-strata"


def test_import_stores_per_model_api_key_env(gui):
    from pedacito import config_editor
    status, j = gui.post("/api/models/import", {"models": [
        {"profile_name": "avalon", "base_url": "http://127.0.0.1:8091/v1",
         "model": "some-model-7b", "provider": "Avalon",
         "api_key_env": "AVALON_API_KEY"}]})
    assert status == 200 and "avalon" in j["imported"]
    body = config_editor.profile_body(gui.cfg_path.read_text(encoding="utf-8"),
                                      "avalon")
    assert body["provider"] == "avalon"
    assert body["api_key_env"] == "AVALON_API_KEY"
    assert "api_key" not in body


def test_scanner_ui_makes_strata_effortless_to_import():
    """The scan card names Strata/Lemonade, offers one key field per
    key-protected server group, and forwards both the provider label and the
    non-empty key with the selected rows."""
    static_dir = Path(__file__).resolve().parents[1] / "pedacito" / "gui" / "static"
    sjs = (static_dir / "settings.js").read_text(encoding="utf-8")
    pjs = (static_dir / "views" / "settings_providers.js").read_text(encoding="utf-8")
    scan = sjs[sjs.index("function scanner()"):sjs.index("function calibrate(", sjs.index("function scanner()"))]
    imp = pjs[pjs.index("function doImport("):]
    assert ("probes LM Studio, Ollama, Lemonade, Strata, llama.cpp and your "
            "existing profiles") in scan
    assert "API key required" in scan
    assert "API key (or STRATA_API_KEY)" in scan
    assert "The STRATA_API_KEY environment variable also works." in scan
    assert "grp.some(function (x) { return !!x.requires_api_key; })" in scan
    assert "provider: r.provider || ''" in imp
    assert "if (key) item.api_key = key;" in imp


def test_import_hosted_models_detects_a_local_strata(gui):
    """Aiming the hosted-provider dialog at a local Strata must not force
    tier="hosted"/json_mode="object": /health names the runtime and context."""
    from pedacito import config_editor
    srv = _serve({"/health": (200, {"service": "strata",
                                    "max_context": 131072})})
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}/v1"
        status, j = gui.post("/api/providers/import", {
            "preset_id": "custom", "base_url": base,
            "models": [{"model": "qwen3.8-flash"}]})
        assert status == 200 and j["imported"]
        body = config_editor.profile_body(
            gui.cfg_path.read_text(encoding="utf-8"), j["imported"][0])
        assert body["provider"] == "strata"
        assert body["tier"] == "local-moe"
        # WP-8106: the /health-probed window is NOT pinned into a local profile
        # (it is the server's current setting, stale as an explicit pin);
        # auto-fit/calibrate size the window instead.
        assert "context_tokens" not in body
        assert body.get("json_mode") is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_discover_endpoint_passes_profile_urls_and_auth(gui, monkeypatch):
    """`POST /api/settings/discover` carries the user config's profile URLs and
    per-origin keys, so a key-protected Strata on a custom port is still found."""
    from pedacito import discovery
    _write(gui, '''\
[profiles.strata]
base_url = "http://127.0.0.1:8090/v1"
model = "qwen3.8-flash"
provider = "strata"
api_key = "sk-strata"
''')
    seen = {}

    def spy(*a, **k):
        seen.update(k)
        return []

    monkeypatch.setattr(discovery, "discover_servers", spy)
    status, j = gui.post("/api/settings/discover", {})
    assert status == 200
    assert seen["profile_urls"] == ["http://127.0.0.1:8090/v1"]
    assert seen["auth"][discovery.normalize_url(
        "http://127.0.0.1:8090/v1")] == {"Authorization": "Bearer sk-strata"}
