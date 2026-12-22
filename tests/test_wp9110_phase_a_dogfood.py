"""WP-9110 Phase A dogfooding fixes (Issues #1-#4).

Three real dogfooding bugs, pinned end to end without a real model server:

1. Hosted DeepSeek/Qwen profiles showing up as local for calibration (Issue #2):
   with an active ``cfg.provider = "lemonade"`` and a local ``cfg.base_url``, a
   profile whose own ``base_url`` points at ``api.deepseek.com`` /
   ``dashscope*.aliyuncs.com`` (or whose own ``provider`` is ``deepseek`` /
   ``qwen``) must read as hosted -- ``profile_is_hosted()``, ``calibration_map``
   and ``profile_catalog`` all agree, and ``hosted_profile_error`` refuses.
2. Lemonade holding an image model resident while an LLM loads (Issue #1):
   ``evict_conflicting_same_server_models`` unloads the other resident (image)
   before the target (LLM), respecting pins/leases; ``run_calibrate_all``
   unloads a probed image model in ``finally`` before the next profile loads.
3. Multi-model telemetry + legacy upgrade notice (Issues #3/#4): the Servers
   dialog stores residents on ``S.server_loaded_models`` and offers a per-model
   Unload, the Telemetry bar renders a clean multi-model summary, and
   ``open_project`` announces a legacy migration with its backup location.

Hermetic: scripted clients, monkeypatched card storage and server probes, no
network and no real model server.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import modelcard  # noqa: E402
from pedacito import roles, servers  # noqa: E402
from pedacito.config.schema import Config  # noqa: E402

LOCAL = "http://127.0.0.1:8000/api/v1"
DEEPSEEK = "https://api.deepseek.com/v1"
QWEN_INTL = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
QWEN = "https://dashscope.aliyuncs.com/compatible-mode/v1"

HOSTED_HOSTS = (
    "api.deepseek.com", "dashscope-intl.aliyuncs.com",
    "dashscope.aliyuncs.com", "api.openai.com", "api.anthropic.com",
    "generativelanguage.googleapis.com", "openrouter.ai", "api.groq.com",
    "api.moonshot.cn", "api.z.ai",
)


def _lemonade_cfg(**kw) -> Config:
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = "Qwen4"
    cfg.provider = "lemonade"
    cfg.active_profile = "local-qwen"
    cfg.profiles = {"local-qwen": {"base_url": LOCAL, "model": "Qwen4",
                                   "provider": "lemonade"}}
    cfg.auto_evict_servers = True
    cfg.auto_fit = False
    cfg.sources = {}
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _lemonade_state(**kw) -> dict:
    state = {
        "name": "lemon", "kind": "lemonade", "provider": "lemonade",
        "base_url": LOCAL, "online": True,
        "models": ["Qwen4", "Qwen-Image-2512-GGUF"],
        "loaded_models": ["Qwen-Image-2512-GGUF"],
        "all_models_loaded": ["Qwen-Image-2512-GGUF"],
        "pinned_models": [], "loading_models": [], "pinned": False,
        "remote": False,
    }
    state.update(kw)
    return state


# --------------------------------------------------------------------------- #
# Issue #2: hosted DeepSeek/Qwen profiles under an active Lemonade config     #
# --------------------------------------------------------------------------- #

def test_known_hosted_hosts_never_local_even_with_local_label():
    for host in HOSTED_HOSTS:
        url = "https://" + host + "/v1"
        assert config_mod._endpoint_is_local(url, "lemonade") is False, host
        assert config_mod._endpoint_is_local(url) is False, host


def test_tunnel_host_with_explicit_local_label_stays_local():
    assert config_mod._endpoint_is_local(
        "https://my-tunnel.example.com/v1", "lemonade") is True
    assert config_mod._endpoint_is_local(
        "http://100.64.0.10:8080/v1", "lemonade") is True
    assert config_mod._endpoint_is_local("http://127.0.0.1:8000/v1") is True


def test_hosted_profiles_are_hosted_under_lemonade_config():
    cfg = _lemonade_cfg()
    cfg.profiles.update({
        "deepseek-base": {"base_url": DEEPSEEK, "model": "deepseek-chat"},
        "qwen-base": {"base_url": QWEN_INTL, "model": "qwen-max"},
        "qwen-base-cn": {"base_url": QWEN, "model": "qwen-max"},
        "deepseek-prov": {"provider": "deepseek", "model": "deepseek-chat"},
        "qwen-prov": {"provider": "qwen", "model": "qwen-max"},
    })
    for name in ("deepseek-base", "qwen-base", "qwen-base-cn",
                 "deepseek-prov", "qwen-prov"):
        assert roles.profile_is_hosted(cfg, name) is True, name
    assert roles.profile_is_hosted(cfg, "local-qwen") is False


def test_calibration_map_marks_hosted_profiles_hosted(monkeypatch, tmp_path):
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    cfg = _lemonade_cfg()
    cfg.profiles.update({
        "deepseek-base": {"base_url": DEEPSEEK, "model": "deepseek-chat"},
        "qwen-base": {"base_url": QWEN_INTL, "model": "qwen-max"},
    })
    cal = modelcard.calibration_map(cfg)
    assert cal["deepseek-base"]["is_hosted"] is True
    assert cal["qwen-base"]["is_hosted"] is True
    assert cal["local-qwen"]["is_hosted"] is False


def test_profile_catalog_reports_hosted_under_lemonade_config():
    from pedacito.gui import core as gui_core
    cfg = _lemonade_cfg()
    cfg.profiles.update({
        "deepseek-base": {"base_url": DEEPSEEK, "model": "deepseek-chat"},
        "qwen-base": {"base_url": QWEN_INTL, "model": "qwen-max"},
        "deepseek-prov": {"provider": "deepseek", "model": "deepseek-chat"},
    })
    details = {p["name"]: p for p in gui_core.profile_catalog(cfg, {})}
    assert details["deepseek-base"]["is_hosted"] is True
    assert details["qwen-base"]["is_hosted"] is True
    assert details["deepseek-prov"]["is_hosted"] is True
    assert details["local-qwen"]["is_hosted"] is False


def test_hosted_profile_error_refuses_calibration(monkeypatch):
    from pedacito.gui import settings_api
    cfg = _lemonade_cfg()
    cfg.profiles.update({
        "deepseek-base": {"base_url": DEEPSEEK, "model": "deepseek-chat"},
    })
    monkeypatch.setattr(settings_api, "STATE", SimpleNamespace(cfg=cfg))
    monkeypatch.setattr(settings_api, "file_info",
                        lambda which: {"profiles": {}})
    monkeypatch.setattr(settings_api, "_merged_profile_view",
                        lambda c, out: c)
    err = settings_api.hosted_profile_error("deepseek-base")
    assert "hosted" in err and "deepseek-chat" in err
    assert settings_api.hosted_profile_error("local-qwen") == ""


# --------------------------------------------------------------------------- #
# Issue #1: Lemonade holds an image model while an LLM loads                 #
# --------------------------------------------------------------------------- #

def test_evict_same_server_unloads_image_before_llm_respecting_pins(monkeypatch):
    state = _lemonade_state(
        loaded_models=["Qwen-Image-2512-GGUF", "pinned-llm"],
        pinned_models=["pinned-llm"])
    monkeypatch.setattr(servers, "_resolve_server", lambda url, cfg: state)
    monkeypatch.setattr(servers, "_probe_server", lambda s, **k: state)
    unloaded: list[str] = []
    invalidated: list[str] = []

    def fake_unload(server, model="", config=None, **kw):
        unloaded.append(str(model))
        return {"ok": True, "action": "unload", "model": model,
                "server": "lemon", "detail": "done"}

    monkeypatch.setattr(servers, "unload_server_model", fake_unload)
    monkeypatch.setattr(servers, "_lease_protected",
                        lambda server, model, config: False)
    monkeypatch.setattr(
        "pedacito.llm.transports.local.invalidate_readiness",
        lambda url, model=None, reason="": invalidated.append(str(model)))

    result = servers.evict_conflicting_same_server_models(LOCAL, "Qwen4",
                                                          _lemonade_cfg())

    assert unloaded == ["Qwen-Image-2512-GGUF"]
    assert invalidated == ["Qwen-Image-2512-GGUF"]
    assert "pinned-llm" in result["skipped"]
    assert result["ok"] is True
    assert result["applicable"] is True


def test_evict_same_server_keeps_target_model_resident(monkeypatch):
    state = _lemonade_state(
        loaded_models=["Qwen4", "Qwen-Image-2512-GGUF"])
    monkeypatch.setattr(servers, "_resolve_server", lambda url, cfg: state)
    unloaded: list[str] = []

    def fake_unload(server, model="", config=None, **kw):
        unloaded.append(str(model))
        return {"ok": True, "action": "unload", "model": model,
                "server": "lemon", "detail": "done"}

    monkeypatch.setattr(servers, "unload_server_model", fake_unload)
    monkeypatch.setattr(servers, "_lease_protected",
                        lambda server, model, config: False)

    result = servers.evict_conflicting_same_server_models(LOCAL, "Qwen4",
                                                          _lemonade_cfg())
    assert unloaded == ["Qwen-Image-2512-GGUF"]
    assert "Qwen4" in result["skipped"]


def test_evict_same_server_disabled_when_both_flags_off(monkeypatch):
    cfg = _lemonade_cfg(auto_evict_servers=False)

    class FakeMgr:
        single_gpu_pool = False

    monkeypatch.setattr("pedacito.leases.default_lease_manager",
                        lambda: FakeMgr())
    result = servers.evict_conflicting_same_server_models(LOCAL, "Qwen4", cfg)
    assert result["applicable"] is False
    assert result["evicted"] == []


def test_run_calibrate_all_unloads_image_in_finally_before_llm(monkeypatch,
                                                               tmp_path):
    from pedacito import imagegen
    from pedacito.gui import jobs as gui_jobs
    from pedacito.gui.core import Job, STATE
    from pedacito.llm import diagnostics as diagnostics_mod

    monkeypatch.setattr(modelcard, "_path", lambda: tmp_path / "model_cards.json")
    events: list[str] = []

    class FakeLease:
        def __init__(self):
            self.lease_id = "lease_1"

        def release(self):
            events.append("release")

    class FakeMgr:
        single_gpu_pool = True

        def acquire(self, *a, **k):
            events.append("acquire")
            return FakeLease()

    monkeypatch.setattr("pedacito.leases.default_lease_manager",
                        lambda: FakeMgr())
    monkeypatch.setattr("pedacito.servers.evict_other_local_servers",
                        lambda url, cfg: (events.append("evict")
                                          or {"ok": True, "evicted": []}))
    monkeypatch.setattr(
        "pedacito.servers.evict_conflicting_same_server_models",
        lambda url, model, cfg: (events.append("same-server-evict")
                                 or {"ok": True, "evicted": []}))
    monkeypatch.setattr(
        diagnostics_mod, "verified_unload_model",
        lambda client, reason="", cancel_event=None: (
            events.append("unload")
            or {"ok": True, "model": client.cfg.model}))

    class FakeClient:
        def __init__(self, cfg):
            self.cfg = cfg
            self.cancel_event = None

        def check(self, warn=False):
            events.append("check")

        def warmup(self):
            events.append("warmup")

    monkeypatch.setattr(gui_jobs, "LLMClient", FakeClient)
    monkeypatch.setattr(
        modelcard, "calibrate_image_model",
        lambda cfg, verbose=True, cancel_event=None: (
            events.append("image-probe")
            or {"version": modelcard.CARD_VERSION, "key": "k",
                "model": cfg.model, "url": cfg.base_url, "modality": "image",
                "measured": {"image_ok": True, "latency_s": 0.1},
                "choices": {}, "notes": [], "repeats": 1, "seconds": 0.1}))
    monkeypatch.setattr(
        modelcard, "calibrate",
        lambda client, cfg, verbose=True, quick=False: (
            events.append("llm-calibrate")
            or {"key": "k", "measured": {"overall": 0.9}}))
    monkeypatch.setattr(modelcard, "save_card",
                        lambda card: tmp_path / "model_cards.json")
    monkeypatch.setattr(modelcard, "apply", lambda cfg: None)

    img_cfg = Config()
    img_cfg.base_url = LOCAL
    img_cfg.model = "Qwen-Image-2512-GGUF"
    img_cfg.provider = "lemonade"
    img_cfg.modality = "image"
    img_cfg.profiles = {"img": {"base_url": LOCAL,
                                "model": "Qwen-Image-2512-GGUF",
                                "modality": "image"}}

    llm_cfg = Config()
    llm_cfg.base_url = LOCAL
    llm_cfg.model = "Qwen4"
    llm_cfg.provider = "lemonade"
    llm_cfg.profiles = {"llm": {"base_url": LOCAL, "model": "Qwen4"}}

    base = Config()
    base.base_url = LOCAL
    base.model = "Qwen4"
    base.provider = "lemonade"
    base.active_profile = "llm"
    base.profiles = {
        "img": {"base_url": LOCAL, "model": "Qwen-Image-2512-GGUF",
                "modality": "image"},
        "llm": {"base_url": LOCAL, "model": "Qwen4"},
    }

    monkeypatch.setattr(STATE, "root", tmp_path)
    monkeypatch.setattr(STATE, "cfg", base)
    monkeypatch.setattr(config_mod, "load", lambda **k: base)
    monkeypatch.setattr(
        gui_jobs, "_todo_profiles",
        lambda names, root, recalibrate=False, stale_only=False:
        [("img", img_cfg), ("llm", llm_cfg)])
    monkeypatch.setattr(imagegen, "profile_is_image_model",
                        lambda c: c.model == "Qwen-Image-2512-GGUF")

    job = Job(1, "calibrate", "calibrate all")
    gui_jobs.run_calibrate_all(job, {"mode": "quick", "recalibrate": True})

    i_img = events.index("image-probe")
    i_unload = events.index("unload", i_img)
    i_warmup = events.index("warmup")
    i_llm = events.index("llm-calibrate")
    # The probed image model is unloaded in `finally` BEFORE the LLM warmup.
    assert i_img < i_unload < i_warmup < i_llm, events
    # The image branch evicted same-server conflicts before probing too.
    assert "same-server-evict" in events


def test_calibration_classifier_tolerates_legacy_single_arg_stub(monkeypatch):
    """Regression: calibration passes probe_server=True to the real image
    classifier but must not crash on legacy single-argument test doubles."""
    from pedacito import imagegen
    from pedacito.gui import jobs as gui_jobs

    cfg = Config()
    cfg.model = "Qwen-Image-2512-GGUF"
    calls: list[str] = []
    monkeypatch.setattr(
        imagegen, "profile_is_image_model",
        lambda c: calls.append(c.model) or True)
    assert gui_jobs._profile_is_image_model(cfg, probe_server=True) is True
    assert calls == ["Qwen-Image-2512-GGUF"]

    seen_flags: list[bool] = []

    def modern(c, *, probe_server=False):
        seen_flags.append(probe_server)
        return False

    monkeypatch.setattr(imagegen, "profile_is_image_model", modern)
    assert gui_jobs._profile_is_image_model(cfg, probe_server=True) is False
    assert seen_flags == [True]


# --------------------------------------------------------------------------- #
# Issue #4: open_project announces a legacy migration                        #
# --------------------------------------------------------------------------- #

def test_open_project_announces_legacy_migration_notice(monkeypatch, tmp_path):
    from pedacito import index as index_mod
    from pedacito import migrations as migrations_mod
    from pedacito.gui import core as core_mod
    from pedacito.gui import jobs as gui_jobs

    st = core_mod.State(session_id="wp9110-test", load_global_threads=False)
    monkeypatch.setattr(gui_jobs, "STATE", st)
    root = tmp_path / "proj"
    root.mkdir()

    cfg = SimpleNamespace(manage_gitignore=False, create_ignore_file=False,
                          model="Qwen4", base_url=LOCAL, active_profile="")
    idx = index_mod.Index(root, [])

    class FakeClient:
        def __init__(self, c):
            self.cfg = c
            self.cancel_event = None

    class FakeAgent:
        def __init__(self, client):
            self.client = client

    fake_client = FakeClient(cfg)
    fake_agent = FakeAgent(fake_client)

    # Replace gui_jobs.cli_mod with a local proxy instead of mutating
    # pedacito.cli.common._root (a lazy `from .common import _root` in another
    # module during this test would otherwise capture the test lambda).
    monkeypatch.setattr(
        gui_jobs,
        "cli_mod",
        SimpleNamespace(
            _config=lambda args: cfg,
            _root=lambda args: root,
            _refresh=lambda idx, args, cfg, root, verbose=False: idx,
        ),
    )
    monkeypatch.setattr(st, "set_root", lambda *a, **k: None)
    monkeypatch.setattr(gui_jobs.workspace, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(gui_jobs.index_mod.Index, "load", lambda r: idx)

    res = migrations_mod.MigrationResult(
        ok=True, changed=True,
        migrated_artifacts=[str(root / ".pedacito" / "index.json")],
        backups=[str(root / ".pedacito" / "index.json.bak")])
    monkeypatch.setattr("pedacito.migrations.detect_and_migrate_workspace",
                        lambda *a, **k: res)

    monkeypatch.setattr(gui_jobs, "LLMClient", lambda cfg: fake_client)
    monkeypatch.setattr(gui_jobs, "Agent",
                        lambda idx, client, cfg: fake_agent)
    monkeypatch.setattr(gui_jobs, "_sync_index_watcher", lambda idx, cfg: None)
    monkeypatch.setattr(gui_jobs, "remember_recent", lambda root: None)
    monkeypatch.setattr(gui_jobs, "_probe_server", lambda client, cfg: None)
    monkeypatch.setattr(st, "apply_index", lambda idx: None)
    monkeypatch.setattr(gui_jobs.update_mod, "updates_enabled",
                        lambda cfg: True)

    notices: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(st, "add_message",
                        lambda role, text="", **kw: notices.append(
                            (role, text, kw)))

    gui_jobs.open_project(str(root), "default", announce=True)

    upgrade = [t for (r, t, k) in notices if r == "system" and "Upgraded" in t]
    assert upgrade, notices
    assert "backup" in upgrade[0].lower()
    assert "index.json.bak" in upgrade[0]


def test_open_project_no_notice_when_no_migration(monkeypatch, tmp_path):
    from pedacito import index as index_mod
    from pedacito import migrations as migrations_mod
    from pedacito.gui import core as core_mod
    from pedacito.gui import jobs as gui_jobs

    st = core_mod.State(session_id="wp9110-test", load_global_threads=False)
    monkeypatch.setattr(gui_jobs, "STATE", st)
    root = tmp_path / "proj"
    root.mkdir()

    cfg = SimpleNamespace(manage_gitignore=False, create_ignore_file=False,
                          model="Qwen4", base_url=LOCAL, active_profile="")
    idx = index_mod.Index(root, [])

    class FakeClient:
        def __init__(self, c):
            self.cfg = c
            self.cancel_event = None

    class FakeAgent:
        def __init__(self, client):
            self.client = client

    fake_client = FakeClient(cfg)
    fake_agent = FakeAgent(fake_client)

    # Replace gui_jobs.cli_mod with a local proxy instead of mutating
    # pedacito.cli.common._root (a lazy `from .common import _root` in another
    # module during this test would otherwise capture the test lambda).
    monkeypatch.setattr(
        gui_jobs,
        "cli_mod",
        SimpleNamespace(
            _config=lambda args: cfg,
            _root=lambda args: root,
            _refresh=lambda idx, args, cfg, root, verbose=False: idx,
        ),
    )
    monkeypatch.setattr(st, "set_root", lambda *a, **k: None)
    monkeypatch.setattr(gui_jobs.workspace, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(gui_jobs.index_mod.Index, "load", lambda r: idx)
    monkeypatch.setattr(
        "pedacito.migrations.detect_and_migrate_workspace",
        lambda *a, **k: migrations_mod.MigrationResult(ok=True, changed=False))
    monkeypatch.setattr(gui_jobs, "LLMClient", lambda cfg: fake_client)
    monkeypatch.setattr(gui_jobs, "Agent",
                        lambda idx, client, cfg: fake_agent)
    monkeypatch.setattr(gui_jobs, "_sync_index_watcher", lambda idx, cfg: None)
    monkeypatch.setattr(gui_jobs, "remember_recent", lambda root: None)
    monkeypatch.setattr(gui_jobs, "_probe_server", lambda client, cfg: None)
    monkeypatch.setattr(st, "apply_index", lambda idx: None)
    monkeypatch.setattr(gui_jobs.update_mod, "updates_enabled",
                        lambda cfg: True)

    notices: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(st, "add_message",
                        lambda role, text="", **kw: notices.append(
                            (role, text, kw)))

    gui_jobs.open_project(str(root), "default", announce=True)

    upgrade = [t for (r, t, k) in notices if r == "system" and "Upgraded" in t]
    assert not upgrade, notices


# --------------------------------------------------------------------------- #
# Issue #3: multi-model telemetry + Servers dialog                           #
# --------------------------------------------------------------------------- #

STATIC = Path(__file__).resolve().parents[1] / "pedacito" / "gui" / "static"


def test_agents_js_servers_dialog_multimodel_unload_and_store():
    text = (STATIC / "views" / "agents.js").read_text(encoding="utf-8")
    assert "S.server_loaded_models" in text
    assert "loaded.length > 1" in text
    assert "unload this resident model" in text
    # per-model unload acts on the resident selector's chosen model
    assert "model: pinSel.value" in text


def test_plan_js_telemetry_multimodel_summary():
    text = (STATIC / "views" / "plan.js").read_text(encoding="utf-8")
    assert "S.server_loaded_models" in text
    assert "multiResident" in text
    assert "loaded</b>" in text or "loaded" in text
    assert "residents.join(', ')" in text


@pytest.mark.skipif(shutil.which("node") is None,
                    reason="node not available on PATH")
def test_js_node_syntax_check_edited_views():
    failures: list[str] = []
    for rel in ("app.js", "settings.js", "views/agents.js", "views/plan.js"):
        js_file = STATIC / rel
        proc = subprocess.run(["node", "--check", str(js_file)],
                              capture_output=True, text=True, encoding="utf-8")
        if proc.returncode != 0:
            failures.append(f"{rel}: {proc.stderr.strip()}")
    assert not failures, "\n".join(failures)


def test_gguf_shard_path_matches_recipe_id_without_false_wrong_served_model():
    """Real Phase A repro: llama-server / Lemonade returns a full multi-shard
    GGUF path when requested by recipe ID; identity matching must accept the
    same model+quant while still rejecting a different quant or model."""
    from pedacito.llm import LLMClient

    client = LLMClient(config_mod.Config(
        base_url="http://127.0.0.1:8000/api/v1",
        model="Qwen4-35B-A3B-GGUF-UD-IQ4_XS",
        provider="lemonade",
    ))
    served_shard = (
        "/mnt/secondary/models/hf_models/models--unsloth--Qwen4-35B-A3B-GGUF/"
        "snapshots/252c8a4e6592fd0e6e9a603f0230eb55eddcbe5c/UD-IQ4_XS/"
        "Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
    )
    assert client._model_ids_match("Qwen4-35B-A3B-GGUF-UD-IQ4_XS", served_shard) is True
    assert client._model_ids_match(served_shard, "Qwen4-35B-A3B-GGUF-UD-IQ4_XS") is True
    # Different quantization on same base model MUST still be rejected (A3/LH6).
    wrong_quant = (
        "/mnt/secondary/models/hf_models/models--unsloth--Qwen4-35B-A3B-GGUF/"
        "snapshots/abc/Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"
    )
    assert client._model_ids_match("Qwen4-35B-A3B-GGUF-UD-IQ4_XS", wrong_quant) is False
    # Different model MUST still be rejected.
    wrong_model = "/mnt/secondary/models/Qwopus3.5-9B-Coder-Q6_K.gguf"
    assert client._model_ids_match("Qwen4-35B-A3B-GGUF-UD-IQ4_XS", wrong_model) is False
    # Entry carrying model_path matches via _entry_names too.
    entry = {"id": "Qwen4-35B-A3B-GGUF-UD-IQ4_XS", "model_path": served_shard}
    assert client._model_ids_match("Qwen4-35B-A3B-GGUF-UD-IQ4_XS", served_shard, entry) is True


def test_lite_poll_preserves_calibration_and_hosted_flags_in_settings_and_app():
    """Real Phase A repro: /api/state?lite=1 omits `calibration` in favor of
    `calibration_hash`. Neither app.js:applyStatus() nor
    settings.js:syncSettingsFromState() may wipe `calibration` to `{}` (which
    dropped `is_hosted` and re-enabled Calibrate on hosted DeepSeek/Qwen)."""
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    settings_js = (STATIC / "settings.js").read_text(encoding="utf-8")
    assert "if (s.calibration === undefined)" in app_js
    assert "s.calibration = prev.calibration;" in app_js
    assert "if (hasCalObj) X.data.calibration = cal;" in settings_js
    assert "status.calibration_hash" in settings_js
