"""WP-8603b: Dynamic GUI Thinking Dropdown, Settings -> Profiles controls,
per-session /api/thinking endpoint, and Trace Inspector thinking-policy UI."""
# ruff: noqa: F811
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs, settings as gui_settings  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: F401,E402


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    yield _shared_gui
    for sid in core.REGISTRY.list_ids():
        if sid != core.REGISTRY.default_id:
            core.REGISTRY.remove(sid)
    core.STATE.__init__()


def _write_user_cfg(gui, body: str) -> None:
    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text(body, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. /api/state thinking_spec & options across all 4 model classes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("model,provider,base_url,exp_mode,exp_options", [
    ("llama3.1:8b", "ollama", "http://127.0.0.1:11434/v1", "none", []),
    ("qwen3:14b", "ollama", "http://127.0.0.1:11434/v1", "toggle",
     ["default", "off", "on"]),
    ("gpt-oss:20b", "ollama", "http://127.0.0.1:11434/v1", "always_on_levels",
     ["default", "low", "medium", "high"]),
    ("gemini-2.5-pro", "gemini",
     "https://generativelanguage.googleapis.com/v1beta", "levels",
     ["default", "off", "low", "medium", "high", "xhigh"]),
])
def test_api_state_thinking_spec_across_four_model_classes(
        gui, model, provider, base_url, exp_mode, exp_options):
    with core.STATE.lock:
        core.STATE.cfg = Config(
            model=model, provider=provider, base_url=base_url,
            thinking_level="default", max_thinking_level="high",
        )
    status, st = gui.get("/api/state")
    assert status == 200
    spec = st["thinking_spec"]
    assert spec["mode"] == exp_mode
    assert spec["options"] == exp_options
    assert st["thinking_level"] == "default"
    assert st["thinking_effective"] == "default"
    assert st["max_thinking_level"] == "high"
    assert st["allow_orchestrator_thinking_override"] is True
    assert spec["supports_thinking"] is (exp_mode != "none")
    assert spec["supports_off"] is ("off" in exp_options)
    for key in ("levels", "default", "wire_hint", "ui_hint", "verified", "source"):
        assert key in spec
    assert st["disable_thinking"] is False
    assert st["reasoning_effort"] == "default"


# ---------------------------------------------------------------------------
# 2. POST /api/thinking per-tab isolation & zero config.toml mutation
# ---------------------------------------------------------------------------

def test_post_thinking_per_tab_isolation_and_no_disk_mutation(
        gui, tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "_probe_server", lambda client, cfg: None)
    cfg_text = (
        'default_profile = "qwen_prof"\n\n'
        '[profiles.qwen_prof]\n'
        'provider = "ollama"\n'
        'model = "qwen3:14b"\n'
        'base_url = "http://127.0.0.1:11434/v1"\n'
        'vram_gb = 16\n'
        'thinking_level = "default"\n'
    )
    _write_user_cfg(gui, cfg_text)

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    jobs.open_project(str(proj), "qwen_prof", announce=False)
    before_disk = gui.cfg_path.read_text(encoding="utf-8")

    # Create Tab 2
    code, created = gui.post("/api/gui/sessions/new", {"title": "Tab 2"})
    assert code == 200 and created["ok"] is True
    sid2 = created["session_id"]

    # Set Tab 2 to thinking_level="off" via POST /api/thinking (persist omitted)
    status, hdrs, raw = gui.req(
        "POST", "/api/thinking",
        body={"level": "off", "session_id": sid2},
    )
    res = json.loads(raw)
    assert status == 200 and res["ok"] is True
    assert res["thinking_level"] == "off"
    assert res["thinking_effective"] == "off"
    assert res["disable_thinking"] is True
    assert res["persisted"] is False

    # Tab 2 reflects "off"; Tab 1 (default) remains "default"
    code1, st1 = gui.get("/api/state")
    assert code1 == 200
    assert st1["thinking_level"] == "default"
    assert st1["disable_thinking"] is False

    code2, _h2, raw2 = gui.req("GET", f"/api/state?session_id={sid2}")
    assert code2 == 200
    st2 = json.loads(raw2)
    assert st2["thinking_level"] == "off"
    assert st2["thinking_effective"] == "off"
    assert st2["disable_thinking"] is True

    # config.toml on disk MUST NOT be mutated
    assert gui.cfg_path.read_text(encoding="utf-8") == before_disk

    # Dispatched job on Tab 2 honors Tab 2's session thinking_level override
    from pedacito import session_ctx
    with session_ctx.use_session(session_ctx.SessionContext(session_id=sid2)):
        snap = jobs._project(need_index=False)
        assert snap.cfg.thinking_level == "off"
        assert snap.cfg.disable_thinking is True
    snap1 = jobs._project(need_index=False)
    assert snap1.cfg.thinking_level == "default"
    assert snap1.cfg.disable_thinking is False


# ---------------------------------------------------------------------------
# 3. Rejections: "off" on always_on_levels, levels on "none", invalid levels
# ---------------------------------------------------------------------------

def test_post_thinking_rejects_invalid_none_and_always_on_off(gui):
    # Invalid token
    with core.STATE.lock:
        core.STATE.cfg = Config(model="qwen3:14b", provider="ollama",
                                base_url="http://127.0.0.1:11434/v1")
    code, res = gui.post("/api/thinking", {"level": "turbo"})
    assert code == 400 and res["ok"] is False

    # Non-thinking model (mode == "none")
    with core.STATE.lock:
        core.STATE.cfg = Config(model="llama3.1:8b", provider="ollama",
                                base_url="http://127.0.0.1:11434/v1")
    for lvl in ("on", "off", "low", "high"):
        code, res = gui.post("/api/thinking", {"level": lvl})
        assert code == 400 and res["ok"] is False
        assert "does not support thinking" in res["detail"]

    # always_on_levels (gpt-oss and Inkling) reject "off"
    for model in ("gpt-oss:20b", "Inkling-1"):
        with core.STATE.lock:
            core.STATE.cfg = Config(model=model, provider="ollama",
                                    base_url="http://127.0.0.1:11434/v1")
        code, res = gui.post("/api/thinking", {"level": "off"})
        assert code == 400 and res["ok"] is False
        assert "cannot be turned off" in res["detail"]
        code_ok, res_ok = gui.post("/api/thinking", {"level": "medium"})
        assert code_ok == 200 and res_ok["thinking_effective"] == "medium"


# ---------------------------------------------------------------------------
# 4. Clamping to max_thinking_level and honest ui_hint (LM Studio / llama.cpp)
# ---------------------------------------------------------------------------

def test_post_thinking_clamps_to_max_and_returns_ui_hint(gui):
    # Clamping to max_thinking_level = "medium"
    with core.STATE.lock:
        core.STATE.cfg = Config(
            model="gemini-2.5-pro",
            provider="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            max_thinking_level="medium",
        )
    code, res = gui.post("/api/thinking", {"level": "xhigh"})
    assert code == 200 and res["ok"] is True
    assert res["requested_level"] == "xhigh"
    assert res["thinking_level"] == "medium"
    assert res["thinking_effective"] == "medium"
    assert res["clamped"] is True
    assert res["max_thinking_level"] == "medium"

    # llama-server ui_hint
    with core.STATE.lock:
        core.STATE.cfg = Config(
            model="qwen3:14b",
            provider="llama-server",
            base_url="http://127.0.0.1:8080/v1",
        )
    code, res = gui.post("/api/thinking", {"level": "off"})
    assert code == 200 and res["ok"] is True
    assert "--reasoning off" in res["ui_hint"]
    assert "--reasoning off" in res["thinking_spec"]["ui_hint"]

    # LM Studio server_toggle_only ui_hint (via verified card with server_toggle_only)
    with core.STATE.lock:
        lm_cfg = Config(
            model="custom-model",
            provider="lmstudio",
            base_url="http://127.0.0.1:1234/v1",
        )
        lm_cfg._card = {
            "thinking_verified": True,
            "thinking_mode": "toggle",
            "supported_thinking_levels": ["off", "on"],
            "thinking_default": "on",
            "thinking_wire_mechanism": "server_toggle_only",
        }
        core.STATE.cfg = lm_cfg
    code, st = gui.get("/api/state")
    assert code == 200
    assert "LM Studio" in st["thinking_spec"]["ui_hint"]
    code2, res2 = gui.post("/api/thinking", {"level": "on"})
    assert code2 == 200 and "LM Studio" in res2["ui_hint"]


# ---------------------------------------------------------------------------
# 5. Settings -> Profiles schema, thinking_specs, and persistence
# ---------------------------------------------------------------------------

def test_settings_profiles_thinking_schema_and_persistence(gui):
    _write_user_cfg(gui, (
        'default_profile = "gptoss"\n\n'
        '[profiles.gptoss]\n'
        'provider = "ollama"\n'
        'model = "gpt-oss:20b"\n'
        'base_url = "http://127.0.0.1:11434/v1"\n\n'
        '[profiles.llama]\n'
        'provider = "ollama"\n'
        'model = "llama3.1:8b"\n'
        'base_url = "http://127.0.0.1:11434/v1"\n'
    ))

    schema_by_name = {item["name"]: item for item in gui_settings.schema()}
    for key in ("thinking_level", "max_thinking_level",
                "allow_orchestrator_thinking_override"):
        assert key in schema_by_name
        assert schema_by_name[key]["label"]
        assert schema_by_name[key]["help"]

    status, payload = gui.get("/api/settings")
    assert status == 200
    specs = payload["thinking_specs"]
    assert specs["gptoss"]["mode"] == "always_on_levels"
    assert "off" not in specs["gptoss"]["options"]
    assert specs["llama"]["mode"] == "none"
    assert specs["llama"]["options"] == []

    # Persist profile overrides to config.toml via /api/settings/set
    code, saved = gui.post("/api/settings/set", {
        "file": "user",
        "profile": "gptoss",
        "changes": {
            "thinking_level": "medium",
            "max_thinking_level": "high",
            "allow_orchestrator_thinking_override": False,
        },
    })
    assert code == 200 and saved["ok"] is True
    text = gui.cfg_path.read_text(encoding="utf-8")
    seg = text[text.index("[profiles.gptoss]"):]
    assert 'thinking_level = "medium"' in seg
    assert 'max_thinking_level = "high"' in seg
    assert "allow_orchestrator_thinking_override = false" in seg

    _st, after = gui.get("/api/settings")
    prof = after["user"]["profiles"]["gptoss"]
    assert prof["thinking_level"] == "medium"
    assert prof["max_thinking_level"] == "high"
    assert prof["allow_orchestrator_thinking_override"] is False


# ---------------------------------------------------------------------------
# 6. Static JS / CSS markup assertions for topbar, Settings, and Trace UI
# ---------------------------------------------------------------------------

def test_static_gui_thinking_dropdown_settings_and_trace_inspector_markup():
    static = REPO_ROOT / "pedacito" / "gui" / "static"
    app_js = (static / "app.js").read_text(encoding="utf-8")
    chat_js = (static / "views" / "chat.js").read_text(encoding="utf-8")
    settings_js = (static / "settings.js").read_text(encoding="utf-8")
    trace_js = (static / "views" / "trace.js").read_text(encoding="utf-8")
    app_css = (static / "app.css").read_text(encoding="utf-8")

    # Topbar thinking dropdown beside ProfileSelect, wired to /api/thinking
    assert 'id="topbarThinkingControl"' in app_js
    assert 'id="topbarThinkingSelect"' in app_js
    assert "function ThinkingSelect(" in app_js
    assert "'/api/thinking'" in app_js
    assert "persist: false" in app_js
    assert "gui.thinking.na_title" in app_js
    assert "spec.ui_hint" in app_js
    assert "<${ThinkingSelect}" in app_js
    assert 'id="effortControl"' not in chat_js

    # Settings -> Profiles exposes the 3 new controls & filters via thinking_specs
    assert "'thinking_level'" in settings_js
    assert "'max_thinking_level'" in settings_js
    assert "'allow_orchestrator_thinking_override'" in settings_js
    assert "thinking_specs" in settings_js

    # Trace Inspector renders thinking_policy, thinking_decisions, gate:thinking_policy
    assert "function thinkingPolicyCard(" in trace_js
    assert "thinking_policy" in trace_js
    assert "thinking_decisions" in trace_js
    assert 'id="traceThinkingPolicy"' in trace_js
    assert "campaign_wp_thinking" in trace_js

    # CSS styles present with focus ring and trace policy styles
    assert ".thinking-control" in app_css
    assert ".tr-thinking-policy" in app_css
