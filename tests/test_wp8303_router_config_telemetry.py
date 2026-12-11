"""WP-8303: config keys, GUI settings, routing telemetry and EN/ES parity.

Hermetic and offline. Covers the three optional CPU semantic-router settings
(defaults, load-time clamping, save/load round-trip), the GUI settings payload
and settings card, the routing telemetry shown by the prompt inspector, the
execution trace and the TUI `/status`, and the EN/ES docs and catalogs. The
router backend is always a recording mock; nothing loads model2vec.
"""
from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import hybrid_routing, i18n, intent_router  # noqa: E402
from pedacito import prompt_inspect, trace_store  # noqa: E402
from pedacito import semantic_router as sem_mod  # noqa: E402
from pedacito import events  # noqa: E402
from pedacito.config import Config, ConfigError  # noqa: E402
from pedacito import config_editor as E  # noqa: E402
from pedacito.gui import settings as gui_settings  # noqa: E402
from pedacito.gui import settings_api  # noqa: E402
from pedacito.semantic_router import SemanticRouteResult  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODEL = "minishlab/potion-multilingual-128M"


def _cfg(**overrides) -> Config:
    cfg = Config()
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    cfg.sources = {}
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _load_text(tmp_path: Path, text: str) -> Config:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return config_mod.load(explicit=path, use_env=False,
                           require_hardware=False, warn_budgets=False)


# ---------------------------------------------------------------- config ---

def test_semantic_router_defaults_are_off_and_bilingual():
    cfg = Config()
    assert cfg.semantic_router_enabled is False
    assert cfg.semantic_router_model == DEFAULT_MODEL
    assert cfg.semantic_router_threshold == 0.65


def test_semantic_router_keys_load_from_toml(tmp_path):
    cfg = _load_text(tmp_path, (
        "[universal]\n"
        "semantic_router_enabled = true\n"
        'semantic_router_model = "potion-base-8M"\n'
        "semantic_router_threshold = 0.8\n"))
    assert cfg.semantic_router_enabled is True
    # The short alias is normalised to the canonical model id.
    assert cfg.semantic_router_model == "minishlab/potion-base-8M"
    assert cfg.semantic_router_threshold == 0.8


@pytest.mark.parametrize("raw,expected", [
    (1.7, 1.0), (-0.3, 0.0), (0, 0.0), (1, 1.0), (0.42, 0.42),
])
def test_threshold_is_clamped_to_unit_interval(tmp_path, raw, expected):
    cfg = _load_text(tmp_path, f"[universal]\nsemantic_router_threshold = {raw}\n")
    assert cfg.semantic_router_threshold == pytest.approx(expected)
    assert isinstance(cfg.semantic_router_threshold, float)


def test_threshold_rejects_non_numbers(tmp_path):
    with pytest.raises(ConfigError, match="semantic_router_threshold"):
        _load_text(tmp_path,
                   '[universal]\nsemantic_router_threshold = "high"\n')
    with pytest.raises(ConfigError, match="semantic_router_threshold"):
        _load_text(tmp_path,
                   "[universal]\nsemantic_router_threshold = true\n")


def test_enabled_flag_must_be_a_bool(tmp_path):
    with pytest.raises(ConfigError, match="semantic_router_enabled"):
        _load_text(tmp_path,
                   '[universal]\nsemantic_router_enabled = "yes"\n')


def test_blank_model_falls_back_to_the_default(tmp_path):
    cfg = _load_text(tmp_path, '[universal]\nsemantic_router_model = "  "\n')
    assert cfg.semantic_router_model == DEFAULT_MODEL
    with pytest.raises(ConfigError, match="semantic_router_model"):
        _load_text(tmp_path, "[universal]\nsemantic_router_model = 3\n")


def test_semantic_router_settings_round_trip_through_the_editor(tmp_path):
    text = E.set_values(config_mod.TEMPLATE, {
        "semantic_router_enabled": True,
        "semantic_router_model": "minishlab/blink-8M",
        "semantic_router_threshold": 0.7,
    })
    flat, _profiles = E.validate_text(text)
    assert flat["semantic_router_enabled"] is True
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    cfg = config_mod.load(explicit=path, use_env=False,
                          require_hardware=False, warn_budgets=False)
    assert cfg.semantic_router_enabled is True
    assert cfg.semantic_router_model == "minishlab/blink-8M"
    assert cfg.semantic_router_threshold == pytest.approx(0.7)

    # Saving the defaults back out leaves the router off.
    off = E.set_values(text, {"semantic_router_enabled": False})
    assert "semantic_router_enabled = false" in off
    assert E.validate_text(off)[0]["semantic_router_enabled"] is False


def test_template_documents_the_router_keys_default_off():
    template = config_mod.TEMPLATE
    assert "# semantic_router_enabled = false" in template
    assert "# semantic_router_threshold = 0.65" in template
    assert "pip install 'pedacito[router]'" in template
    # Default-off means the starter config never turns the router on by itself.
    flat, _ = E.validate_text(template)
    assert "semantic_router_enabled" not in flat


# ----------------------------------------------------------- GUI settings ---

def test_gui_schema_exposes_the_router_controls():
    items = {item["name"]: item for item in gui_settings.schema()}
    enabled = items["semantic_router_enabled"]
    assert enabled["type"] == "bool" and enabled["default"] is False
    assert enabled["label"] == "Semantic Router (CPU, optional)"
    model = items["semantic_router_model"]
    assert model["default"] == DEFAULT_MODEL
    assert model["choices"] == [
        "minishlab/potion-multilingual-128M",
        "minishlab/potion-base-8M",
        "minishlab/blink-8M",
    ]
    threshold = items["semantic_router_threshold"]
    assert threshold["type"] == "float" and threshold["default"] == 0.65
    for name in ("semantic_router_enabled", "semantic_router_model",
                 "semantic_router_threshold"):
        assert items[name]["help"].strip(), name


def test_router_status_reports_package_availability(monkeypatch):
    monkeypatch.setattr(sem_mod, "router_available", lambda: False)
    status = settings_api._semantic_router_status(_cfg(semantic_router_enabled=True))
    assert status["enabled"] is True
    assert status["router_available"] is False
    assert status["model"] == DEFAULT_MODEL
    assert status["backend"] == "model2vec"
    assert status["install_hint"] == "pip install 'pedacito[router]'"
    assert status["models"] == list(sem_mod.SUPPORTED_ROUTER_MODELS)

    monkeypatch.setattr(sem_mod, "router_available", lambda: True)
    assert settings_api._semantic_router_status(_cfg())["router_available"] is True


def test_router_status_clamps_the_threshold_for_display():
    status = settings_api._semantic_router_status(
        _cfg(semantic_router_threshold=3.5))
    assert status["threshold"] == 1.0
    assert settings_api._semantic_router_status(
        _cfg(semantic_router_threshold=-1.0))["threshold"] == 0.0


def test_settings_payload_carries_the_router_block(monkeypatch):
    cfg = _cfg(semantic_router_enabled=True, semantic_router_model="minishlab/blink-8M")
    monkeypatch.setattr(settings_api.STATE, "cfg", cfg)
    payload = settings_api.payload()
    block = payload["semantic_router"]
    assert block["enabled"] is True
    assert block["model"] == "minishlab/blink-8M"
    assert isinstance(block["router_available"], bool)


def test_settings_card_is_vanilla_js_and_writes_through_the_validated_path():
    static = ROOT / "pedacito" / "gui" / "static"
    sjs = (static / "settings.js").read_text(encoding="utf-8")
    pjs = (static / "views" / "settings_providers.js").read_text(encoding="utf-8")
    js = sjs + "\n" + pjs
    assert "function routerCard(" in js
    assert "routerCard(X.data" in js
    for key in ("semantic_router_enabled", "semantic_router_model",
                "semantic_router_threshold"):
        assert key in js, key
    assert "/api/settings/set" in js
    card_body = pjs.split("function routerCard", 1)[1].split("\nexport {", 1)[0]
    assert "https://" not in card_body


# ------------------------------------------------------------ routing data ---

def _chat_telemetry(**overrides) -> dict:
    base = {
        "router_backend": "model2vec", "router_model": DEFAULT_MODEL,
        "router_confidence": 0.82, "router_latency_ms": 3.2,
        "router_fallback_reason": "",
    }
    base.update(overrides)
    return base


def test_routing_snapshot_is_bounded_and_plain():
    snap = hybrid_routing.routing_snapshot(
        _chat_telemetry(resolved_route="task", specialty="coding"))
    assert snap == {
        "route": "task", "specialty": "coding", "backend": "model2vec",
        "model": DEFAULT_MODEL, "confidence": 0.82, "latency_ms": 3.2,
        "fallback_reason": "",
    }
    long = hybrid_routing.routing_snapshot(
        {"router_backend": "x" * 500, "router_confidence": "bogus"},
        route="y" * 500)
    assert len(long["backend"]) <= 40 and len(long["route"]) <= 40
    assert long["confidence"] == 0.0


def test_last_routing_merges_the_specialty_recommendation():
    cfg = _cfg()
    assert hybrid_routing.last_routing(cfg) == {}
    cfg._last_router_telemetry = hybrid_routing.routing_snapshot(
        _chat_telemetry(), route="auto")
    cfg._semantic_specialty_telemetry = _chat_telemetry(specialty="testing_qa")
    merged = hybrid_routing.last_routing(cfg)
    assert merged["route"] == "auto"
    assert merged["specialty"] == "testing_qa"
    assert merged["backend"] == "model2vec"


def test_route_intent_records_its_router_telemetry(tmp_path, monkeypatch):
    calls: list = []

    class _Router:
        backend = "model2vec"
        model = DEFAULT_MODEL

        def route_chat(self, prompt):
            calls.append(prompt)
            return SemanticRouteResult("task", 0.91, 2.5, "model2vec",
                                       DEFAULT_MODEL, {}, "")

    monkeypatch.setattr("pedacito.semantic_router.get_semantic_router",
                        lambda **kwargs: _Router())
    sem_mod.reset_router_cache()
    cfg = _cfg(semantic_router_enabled=True)
    decision = intent_router.route_intent(
        "please add a docstring to parse_config in config.py", tmp_path, cfg)
    snap = cfg._last_router_telemetry
    assert snap["route"] == decision.resolved_route
    assert snap["latency_ms"] == pytest.approx(decision.router_latency_ms)
    assert snap["confidence"] == pytest.approx(decision.router_confidence)
    assert calls, "the prompt should reach the semantic router"
    assert snap["backend"] == "model2vec"
    assert snap["model"] == DEFAULT_MODEL


def test_route_intent_with_router_off_records_the_fallback(tmp_path):
    cfg = _cfg(semantic_router_enabled=False)
    decision = intent_router.route_intent("what does this module do?",
                                          tmp_path, cfg)
    snap = cfg._last_router_telemetry
    assert snap["route"] == decision.resolved_route
    assert snap["backend"]           # heuristic or deterministic, never empty
    assert snap["fallback_reason"] in ("", "disabled")


# ------------------------------------------------------- prompt inspection ---

_ROUTER = {
    "backend": "model2vec", "model": DEFAULT_MODEL, "route": "task",
    "specialty": "coding", "confidence": 0.8234, "latency_ms": 3.25,
    "fallback_reason": "below_threshold",
}


def _capture(tmp_path: Path, router=None) -> prompt_inspect.PromptReport:
    cap = prompt_inspect.PromptCapture(
        model="m", root=tmp_path, run_id=None, session_id="s1",
        schema_actions=("read",))
    cap.add("system:gather", "SYSTEM TEXT", disposition="kept")
    cap.prefix_message_count = 2
    cap.prefix_hash = "b" * 64
    if router is not None:
        cap.set_router(router)
    return cap.report()


def test_router_meta_keeps_only_bounded_routing_fields():
    meta = prompt_inspect.router_meta({
        "backend": "model2vec", "route": "ask", "api_key": "sk-leak",
        "confidence": "0.5", "latency_ms": "1.23456", "specialty": "",
        "fallback_reason": "x" * 500,
    })
    assert meta["backend"] == "model2vec"
    assert "api_key" not in meta and "specialty" not in meta
    assert meta["confidence"] == 0.5
    assert meta["latency_ms"] == 1.235
    assert len(meta["fallback_reason"]) <= 80
    assert prompt_inspect.router_meta(None) == {}


def test_report_without_a_router_keeps_its_shape(tmp_path):
    report = _capture(tmp_path)
    assert report.router == {}
    assert "router" not in prompt_inspect.report_to_dict(report)
    assert not any("routing:" in ln for ln in prompt_inspect.render_report(report))


def test_router_block_is_rendered_saved_and_loaded(tmp_path):
    report = _capture(tmp_path, _ROUTER)
    lines = prompt_inspect.render_report(report)
    line = next(ln for ln in lines if ln.startswith("routing:"))
    for needle in ("model2vec", DEFAULT_MODEL, "route=task",
                   "specialty=coding", "confidence=0.82",
                   "latency=3.25 ms", "fallback=below_threshold"):
        assert needle in line, needle

    path = prompt_inspect.save_report(tmp_path, report, session_id="s1")
    assert path is not None
    loaded = prompt_inspect.load_report(tmp_path, report.run_id, session_id="s1")
    assert loaded is not None
    assert loaded.router["route"] == "task"
    assert loaded.router["confidence"] == pytest.approx(0.8234, abs=1e-4)
    assert prompt_inspect.report_to_dict(loaded)["router"]["backend"] == "model2vec"


def test_begin_capture_attaches_the_router_snapshot(tmp_path):
    prev = prompt_inspect.current_capture()
    cap = prompt_inspect.begin_capture(model="m", root=tmp_path,
                                       router=dict(_ROUTER))
    try:
        assert cap.report().router["backend"] == "model2vec"
        assert prompt_inspect.event_payload(cap.report())["router_route"] == "task"
        assert prompt_inspect.trace_metadata(cap.report())["router"]["specialty"] == "coding"
    finally:
        prompt_inspect.activate(prev)


# --------------------------------------------------------------- trace ---

def _write_log(root: Path, records: list[dict]) -> None:
    d = root / ".pedacito" / events.EVENT_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / "20260101-000000-1.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _ev(kind: str, seq: int, **fields) -> dict:
    return {"t": float(seq), "kind": kind, "session_id": "s1", "seq": seq,
            **fields}


def test_trace_surfaces_routing_on_the_turn_and_prompt_spans(tmp_path):
    report = _capture(tmp_path, _ROUTER)
    prompt_inspect.save_report(tmp_path, report, session_id="s1")
    _write_log(tmp_path, [
        _ev("prompt_report", 1, section_count=1,
            **{f"router_{k}": v
               for k, v in prompt_inspect.router_meta(_ROUTER).items()}),
        _ev("call", 2, prompt_tokens=10, completion_tokens=2,
            model="m", provider="p", seconds=0.1),
    ])
    trace = trace_store.build_execution_trace(tmp_path)
    assert trace.routing["backend"] == "model2vec"
    assert trace.routing["route"] == "task"

    root_span = next(s for s in trace.spans if s.kind == "turn")
    assert root_span.payload["routing"]["specialty"] == "coding"

    prompt_span = next(s for s in trace.spans if s.kind == "prompt")
    assert "router model2vec" in prompt_span.summary

    data = trace_store.trace_to_dict(trace)
    # Timeline scalars are rounded to three decimals (autopsy._clean_scalar).
    assert data["routing"]["confidence"] == pytest.approx(0.823, abs=1e-3)
    assert data["routing"]["latency_ms"] == pytest.approx(3.25, abs=1e-2)


def test_trace_routing_comes_from_bare_router_events(tmp_path):
    _write_log(tmp_path, [
        _ev("call", 1, prompt_tokens=5, completion_tokens=1, model="m",
            provider="p", seconds=0.1, router_backend="model2vec",
            router_model=DEFAULT_MODEL, router_confidence=0.7,
            router_latency_ms=1.5, router_fallback_reason="",
            router_route="ask"),
    ])
    trace = trace_store.build_execution_trace(tmp_path)
    assert trace.routing["backend"] == "model2vec"
    assert trace.routing["route"] == "ask"
    assert trace.routing["latency_ms"] == pytest.approx(1.5)


def test_trace_without_routing_has_an_empty_block(tmp_path):
    _write_log(tmp_path, [_ev("step", 1, action="read", file="a.py")])
    trace = trace_store.build_execution_trace(tmp_path)
    assert trace.routing == {}
    assert trace_store.trace_to_dict(trace)["routing"] == {}
    root_span = next(s for s in trace.spans if s.kind == "turn")
    assert "routing" not in root_span.payload


# ------------------------------------------------------------------- TUI ---

def _session(tmp_path: Path, cfg: Config) -> TuiSession:
    return TuiSession(tmp_path, cfg, headless=True, width=110, height=28,
                      stdout=io.StringIO())


def test_tui_status_shows_router_off_by_default(tmp_path):
    sess = _session(tmp_path, _cfg())
    try:
        report = sess.status_report()
        assert "router  : OFF (heuristic)" in report
        assert "threshold 0.65" in report
        assert DEFAULT_MODEL in report
        assert "last    : no routing decision yet" in report
    finally:
        sess.close()


def test_tui_status_shows_backend_and_last_routing_decision(tmp_path, monkeypatch):
    monkeypatch.setattr(sem_mod, "router_available", lambda: True)
    cfg = _cfg(semantic_router_enabled=True,
               semantic_router_model="minishlab/blink-8M",
               semantic_router_threshold=0.5)
    cfg._last_router_telemetry = hybrid_routing.routing_snapshot(
        _chat_telemetry(router_confidence=0.82, router_latency_ms=3.2),
        route="task")
    cfg._semantic_specialty_telemetry = _chat_telemetry(specialty="coding")
    sess = _session(tmp_path, cfg)
    try:
        report = sess.status_report()
        assert "ON (model2vec)" in report
        assert "minishlab/blink-8M" in report
        assert "threshold 0.50" in report
        assert "package installed" in report
        assert "route task" in report
        assert "specialty coding" in report
        assert "confidence 0.82" in report
        assert "3.2 ms" in report
        assert "fallback -" in report

        monkeypatch.setattr(sem_mod, "router_available", lambda: False)
        assert "package missing: pip install 'pedacito[router]'" in sess.status_report()
    finally:
        sess.close()


def test_tui_status_router_lines_localize_to_spanish(tmp_path, monkeypatch):
    # This case models a host without model2vec: the router falls back to the
    # heuristic and must say so. Pin availability so an environment that has
    # the optional package installed does not flip the expected line.
    monkeypatch.setattr(sem_mod, "router_available", lambda: False)
    cfg = _cfg(semantic_router_enabled=True)
    cfg._last_router_telemetry = hybrid_routing.routing_snapshot(
        _chat_telemetry(), route="ask")
    sess = _session(tmp_path, cfg)
    try:
        sess.handle_line("/lang es")
        report = sess.status_report()
        assert "enrutador" in report
        # TUI-10: without model2vec the router really runs heuristic, so the
        # line must not claim "ACTIVO (model2vec)" next to "paquete ausente".
        assert "fallback -> heuristic" in report
        assert "paquete ausente" in report
        assert "ACTIVO (model2vec)" not in report
        assert "ruta ask" in report
    finally:
        sess.close()


# ------------------------------------------------------------ EN/ES parity ---

_ROUTER_KEYS = (
    "tui.status.router", "tui.status.router_on", "tui.status.router_off",
    "tui.status.router_value", "tui.status.router_pkg_ok",
    "tui.status.router_pkg_missing", "tui.status.last_route",
    "tui.status.last_route_value", "tui.status.last_route_none",
    "settings.router.title", "settings.router.help",
    "settings.router.enabled", "settings.router.threshold",
    "settings.router.saved", "gui.trace.routing", "gui.trace.router",
    "gui.trace.route", "gui.trace.specialty", "gui.trace.confidence",
    "gui.trace.latency", "gui.trace.fallback", "cli.prompt.router",
)


def _placeholders(text: str) -> list[str]:
    return sorted(set(re.findall(r"\{([^{}]+)\}", text)))


@pytest.mark.parametrize("code", list(i18n.SUPPORTED_LANGUAGES))
def test_router_strings_exist_in_every_ui_catalog(code):
    catalog = i18n.load_catalog(code)
    en = i18n.load_catalog("en")
    missing = [k for k in _ROUTER_KEYS if k not in catalog]
    assert not missing, (code, missing)
    for key in _ROUTER_KEYS:
        assert catalog[key].strip(), (code, key)
        # Placeholder names must match English so `.format` never fails.
        assert _placeholders(catalog[key]) == _placeholders(en[key]), (code, key)


@pytest.mark.parametrize("rel", ["docs/CONFIG.md", "docs/es/CONFIG.md"])
def test_config_docs_document_the_router_keys(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    for key in ("semantic_router_enabled", "semantic_router_model",
                "semantic_router_threshold"):
        assert f"`{key}`" in text, (rel, key)
    assert "pip install 'pedacito[router]'" in text, rel
    assert "minishlab/potion-multilingual-128M" in text, rel


def test_how_index_retrieves_the_router_settings():
    from pedacito import how_index
    keys = {item["key"] for item in how_index.settings_dictionary()}
    assert {"semantic_router_enabled", "semantic_router_model",
            "semantic_router_threshold"} <= keys
    hits = how_index.search("how do I turn on the semantic router?")
    setting_ids = [item.get("key") or item.get("id")
                   for item in hits.get("settings") or []]
    assert "semantic_router_enabled" in setting_ids, setting_ids
