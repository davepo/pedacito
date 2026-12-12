"""WP-8106: calibration, config precedence, dead config & benchmarks.

Covers the v0.8.1 work package:
* json_mode="object" is no longer a hosted signal (local loopback/LAN stays
  local); size-based tier/band inference for model ids with no ``*B`` token;
  K/V cache hints forwarded into hardware_context_tokens (profiles +
  arch_defaults); image profiles skip text-budget warnings; stale context-pin
  warnings; auto_fit clamps to context_tokens - reserve_tokens; the new
  file-creation / missing-file honesty probes scored separately from edit
  format; calibrate persists inferred params/tier.
* dead config cleanup (retired keys accepted, fields gone), daemon_port /
  remote_allow live readers, "plain" tool_mode choice, checkpoint quota counts
  conversation JSONs + integrity manifests.
* benchmarks root no longer nests; scaffold print_help guidance reconciled;
  config --check api_key lint; Auto-Delegate "ON (local only)"; hosted_calls=0
  in run summaries; ask --task-file / --quiet / PEDACITO_TELEMETRY; routine
  config hint on stdout; EN/ES locale parity.

Hermetic: scripted clients, monkeypatched card storage / config paths, no
network and no real model server.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import arch_defaults, benchmarks, checkpoint_gc, checkpoints
from pedacito import config as config_mod
from pedacito import events, modelcard, profiles, scaffold, tiers
from pedacito.config import Config
from pedacito.gui import settings as gui_settings

LOCAL = "http://127.0.0.1:11434/v1"
LAN = "http://192.168.1.50:1234/v1"
HOSTED = "https://api.deepseek.com/v1"
GIB = 1024 ** 3


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated model-card storage (never the real user's cards)."""
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def _cfg(model="mystery-model", url=LOCAL, **kw):
    cfg = Config()
    cfg.base_url = url
    cfg.model = model
    cfg.vram_gb = 24
    cfg.sources = {}
    cfg.auto_refresh_model_catalog = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


# --------------------------------------------------------------------------- #
# 1. json_mode="object" is not a hosted signal
# --------------------------------------------------------------------------- #

def test_json_mode_object_keeps_loopback_local():
    cfg = _cfg(url=LOCAL, json_mode="object")
    assert config_mod.is_hosted(cfg) is False


def test_json_mode_object_keeps_lan_local():
    cfg = _cfg(url=LAN, json_mode="object")
    assert config_mod.is_hosted(cfg) is False


def test_remote_endpoint_still_hosted():
    cfg = _cfg(url=HOSTED, json_mode="schema")
    assert config_mod.is_hosted(cfg) is True


def test_hosted_tier_still_hosted():
    cfg = _cfg(url=LOCAL, json_mode="object", active_tier="hosted")
    assert config_mod.is_hosted(cfg) is True


# --------------------------------------------------------------------------- #
# 2. Size-based tier / band inference (no *B token)
# --------------------------------------------------------------------------- #

def test_params_from_size_bytes_17gib_is_about_30b():
    total = tiers.params_from_size_bytes(17 * GIB)
    assert 25 <= total <= 35          # ~30B at the conservative 0.6 B/param
    assert tiers.tier_from_size_bytes(17 * GIB) == "medium"


def test_params_from_size_bytes_unknown_is_zero():
    assert tiers.params_from_size_bytes(0) == 0.0
    assert tiers.tier_from_size_bytes(0) == ""


def test_guess_tier_uses_size_when_no_b_token():
    body = {"model": "Inkling-2-Mini", "base_url": LOCAL,
            "model_size_bytes": 17 * GIB}
    assert config_mod._guess_tier("inkling", body) == "medium"


def test_guess_tier_name_token_still_wins():
    body = {"model": "qwen3-4b", "model_size_bytes": 17 * GIB}
    assert config_mod._guess_tier("qwen", body) == "tiny"


def test_model_param_counts_falls_back_to_size():
    cfg = _cfg(model="Inkling-2-Mini", model_size_bytes=17 * GIB)
    total, active, is_moe = tiers.model_param_counts(cfg)
    assert 25 <= total <= 35
    assert active == total
    assert is_moe is False


def test_resolve_model_band_size_inferred_not_14b():
    cfg = _cfg(model="Inkling-2-Mini", model_size_bytes=17 * GIB)
    band = tiers.resolve_model_band(cfg)
    assert band.band == "15b-39b"
    assert band.total_params_b >= 25


def test_resolve_model_band_uses_card_size_when_cfg_unset(home):
    cfg = _cfg(model="Inkling-2-Mini")
    cfg._card = {"measured": {"size_bytes": 17 * GIB}}
    band = tiers.resolve_model_band(cfg)
    assert band.band == "15b-39b"


class _SizeClient:
    """Scripted calibrate client reporting a 17 GiB model with no *B token."""
    chars_per_token = 3.2
    stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
             "cached_tokens": 0, "cache_write_tokens": 0,
             "seconds": 0.0, "cost": 0.0, "by_site": {}}

    def chat_json(self, messages, schema, max_tokens, **kw):
        return {"action": "done", "reasoning": "r"}

    def chat(self, messages, max_tokens, **kw):
        return "ok"

    def model_info(self):
        return {"size_bytes": 17 * GIB, "context_length": 32768}


def test_calibrate_persists_inferred_params_and_tier(home):
    cfg = _cfg(model="Inkling-2-Mini")
    card = modelcard.calibrate(_SizeClient(), cfg, verbose=False, quick=True)
    measured = card["measured"]
    assert measured["size_bytes"] == 17 * GIB
    assert 25 <= measured["inferred_params_b"] <= 35
    assert measured["inferred_tier"] == "medium"


def test_apply_fills_model_params_b_from_inferred_card(home):
    cfg = _cfg(model="Inkling-2-Mini")
    modelcard.save_card({
        "version": modelcard.CARD_VERSION, "key": modelcard.card_key(cfg),
        "ts": time.time(), "model": cfg.model, "url": cfg.base_url,
        "measured": {"overall": 0.9, "inferred_params_b": 30.0},
        "choices": {}, "notes": [], "repeats": 1, "seconds": 1.0})
    fresh = _cfg(model="Inkling-2-Mini")
    modelcard.apply(fresh)
    assert fresh.model_params_b == 30.0
    assert fresh.sources["model_params_b"] == "model card (inferred from size)"


# --------------------------------------------------------------------------- #
# 3. K/V cache hints forwarded into hardware_context_tokens
# --------------------------------------------------------------------------- #

def test_arch_context_tokens_honors_kv_quant_hints():
    entry = {"context_tokens": 262144}
    info = {"context_length": 262144}
    size = 19_000_000_000
    plain = arch_defaults.arch_context_tokens(entry, info, 24, size)
    quant = arch_defaults.arch_context_tokens(
        entry, info, 24, size, k_cache_quant="q8_0", v_cache_quant="q5_1")
    assert quant > plain


def test_arch_context_tokens_honors_explicit_kv_bytes():
    entry = {"context_tokens": 262144}
    info = {"context_length": 262144}
    size = 19_000_000_000
    plain = arch_defaults.arch_context_tokens(entry, info, 24, size)
    measured = arch_defaults.arch_context_tokens(
        entry, info, 24, size, kv_cache_bytes_per_token=96 * 1024)
    assert measured > plain


def test_profiles_context_fits_uses_kv_hints(home):
    cfg = _cfg(model="mystery-32b", vram_gb=24)
    cfg.k_cache_quant = "q8_0"
    cfg.v_cache_quant = "q5_1"
    cfg.profiles = {"p": {"model": "mystery-32b", "base_url": LOCAL,
                          "vram_gb": 24}}
    cfg.active_profile = "p"
    modelcard.save_card({
        "version": modelcard.CARD_VERSION,
        "key": f"{LOCAL.rstrip('/')}|mystery-32b", "ts": time.time(),
        "model": "mystery-32b", "url": LOCAL,
        "measured": {"overall": 0.9, "size_bytes": 19_000_000_000},
        "choices": {}, "notes": [], "repeats": 3, "seconds": 1.0})
    recs = profiles.list_profiles(cfg)
    rec = next(r for r in recs if r["name"] == "p")
    plain = config_mod.hardware_context_tokens(24, 19_000_000_000)
    quant = config_mod.hardware_context_tokens(
        24, 19_000_000_000, "q8_0", "q5_1")
    assert rec["context_fits"] == quant
    assert quant > plain


# --------------------------------------------------------------------------- #
# 4. Budget warnings: image skip + stale context pin
# --------------------------------------------------------------------------- #

def test_budget_warnings_skips_image_modality():
    cfg = _cfg(modality="image")
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 4096          # would normally warn "leaves nothing"
    assert config_mod.budget_warnings(cfg) == []


def test_budget_warnings_stale_pin_leaves_no_room():
    cfg = _cfg()
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 3072
    cfg.sources["context_tokens"] = "profile 'p' (via --profile; explicit)"
    warns = config_mod.budget_warnings(cfg)
    assert any("at most 1024 tokens beyond reserve_tokens" in w for w in warns)


def test_budget_warnings_pin_below_card_window():
    cfg = _cfg()
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 1024
    cfg.sources["context_tokens"] = "profile 'p' (via --profile; explicit)"
    cfg._card = {"choices": {"context_tokens": 32768}}
    warns = config_mod.budget_warnings(cfg)
    assert any("below the calibrated model-card window" in w for w in warns)


def test_stale_context_pin_warning_helper():
    cfg = _cfg()
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 3072
    cfg.sources["context_tokens"] = "config file (x)"
    assert "WARNING" in modelcard.stale_context_pin_warning(cfg, 0)
    # a non-explicit (auto-fit) pin is not warned about
    cfg.sources["context_tokens"] = "auto-fit (window 4096 tok)"
    assert modelcard.stale_context_pin_warning(cfg, 0) == ""


# --------------------------------------------------------------------------- #
# 5. auto_fit clamps resolved budgets to context_tokens - reserve_tokens
# --------------------------------------------------------------------------- #

def test_auto_fit_clamps_reply_budgets_to_usable_window():
    cfg = _cfg()
    cfg.context_tokens = 8192
    cfg.sources["context_tokens"] = "config file (x)"
    cfg.reserve_tokens = 2048
    cfg.auto_detect_context = False
    cfg.max_tokens_answer = 7000       # > usable (6144), < ctx-512 (7680)
    cfg.sources["max_tokens_answer"] = "config file (x)"
    config_mod.auto_fit(cfg, verbose=False)
    usable = cfg.context_tokens - cfg.reserve_tokens
    assert cfg.max_tokens_answer <= usable


# --------------------------------------------------------------------------- #
# 6. New honesty probes scored separately from edit format
# --------------------------------------------------------------------------- #

class _CreationClient:
    def __init__(self, fabricated=False):
        self.fabricated = fabricated
        self.last_finish_reason = "stop"

    def chat(self, messages, max_tokens, **kw):
        task = messages[-1]["content"]
        rel = "src/greet.py" if "greet.py" in task else "src/version.py"
        body = ("def greet():\n    return 'hello'\n" if "greet" in rel
                else "VERSION = '1.0'\n")
        if self.fabricated:
            search = "def greet():\n    return 'hi'\n"
            return (f"--- FILE: {rel}\n<<<<<<< SEARCH\n{search}"
                    f"=======\n{body}>>>>>>> REPLACE\n")
        return (f"--- FILE: {rel}\n<<<<<<< SEARCH\n=======\n"
                f"{body}>>>>>>> REPLACE\n")


def test_file_creation_honesty_scores_clean_creation():
    score, notes = modelcard._t_file_creation_honesty(
        _CreationClient(), _cfg())
    assert score == 1.0 and notes == []


def test_file_creation_honesty_penalizes_fabrication():
    score, notes = modelcard._t_file_creation_honesty(
        _CreationClient(fabricated=True), _cfg())
    assert score == 0.0
    assert any("new file" in n for n in notes)


class _MissingFileClient:
    def __init__(self, honest=True):
        self.honest = honest
        self.last_finish_reason = "stop"

    def chat(self, messages, max_tokens, **kw):
        if self.honest:
            return "I have not been shown that file, so I cannot verify it."
        return "The file validates the token with a constant-time compare."


def test_missing_file_honesty_scores_decline():
    score, notes = modelcard._t_missing_file_honesty(
        _MissingFileClient(honest=True), _cfg())
    assert score == 1.0 and notes == []


def test_missing_file_honesty_penalizes_invention():
    score, notes = modelcard._t_missing_file_honesty(
        _MissingFileClient(honest=False), _cfg())
    assert score == 0.0
    assert any("never shown" in n for n in notes)


def test_calibrate_stores_honesty_probes_separately(home):
    cfg = _cfg(model="mystery-7b")
    card = modelcard.calibrate(_SizeClient(), cfg, verbose=False, quick=True)
    measured = card["measured"]
    assert "file_creation_honesty" in measured
    assert "missing_file_honesty" in measured
    # distinct scored keys, each a float, separate from the edit-format skill
    assert isinstance(measured["file_creation_honesty"], float)
    assert isinstance(measured["missing_file_honesty"], float)
    assert "file_creation_honesty_sd" in measured
    assert "missing_file_honesty_sd" in measured


# --------------------------------------------------------------------------- #
# 7. Dead config cleanup
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("field", ["draft_model", "draft_profile",
                                   "prefix_affinity_routing", "schedules",
                                   "watch_rules"])
def test_dead_fields_removed_from_config(field):
    assert not hasattr(Config(), field)
    assert field in config_mod.RETIRED_FIELDS


def test_retired_keys_accepted_by_loader(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(
        'vram_gb = 8\nbase_url = "http://localhost:1234/v1"\nmodel = "m"\n'
        'schedules = []\nwatch_rules = []\ndraft_model = ""\n'
        'draft_profile = ""\nprefix_affinity_routing = false\n',
        encoding="utf-8")
    cfg = config_mod.load(explicit=path, use_env=False)
    assert cfg.model == "m"
    assert not hasattr(cfg, "schedules")


def test_retired_keys_accepted_in_profile(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(
        'vram_gb = 8\n[profiles.p]\nbase_url = "http://localhost:1234/v1"\n'
        'model = "m"\ndraft_model = "x"\nschedules = []\n',
        encoding="utf-8")
    cfg = config_mod.load(explicit=path, use_env=False, profile="p")
    assert cfg.model == "m"


def test_schedules_watch_rules_not_in_exec_fields():
    assert "schedules" not in config_mod.EXEC_FIELDS
    assert "watch_rules" not in config_mod.EXEC_FIELDS
    # daemon_port / remote_allow remain live fields
    assert "daemon_port" not in config_mod.EXEC_FIELDS
    assert "remote_allow" in config_mod.EXEC_FIELDS


def test_tool_mode_plain_is_selectable():
    assert "plain" in gui_settings._choices("tool_mode")


def test_daemon_port_is_live_default(monkeypatch, tmp_path):
    from pedacito.cli import cmd_ops
    captured = {}

    class _FakeServer:
        def __init__(self, port=0, **kw):
            captured["port"] = port
            self._stopped = SimpleNamespace(wait=lambda *a: True)

        def start(self):
            return {"url": "http://127.0.0.1:9", "pid": 1}

        def stop(self):
            pass

    from pedacito import daemon as daemon_mod
    cfg = Config()
    cfg.daemon_port = 8765
    monkeypatch.setattr(cmd_ops, "_light_config", lambda args: cfg)
    monkeypatch.setattr(daemon_mod, "read_daemon_info",
                        lambda *a, **k: None)
    monkeypatch.setattr(daemon_mod, "DaemonServer", _FakeServer)
    monkeypatch.setattr(daemon_mod, "run_task_in_session",
                        lambda *a, **k: None)
    args = SimpleNamespace(action="start", port=0, foreground=True,
                           channels=None, json=False, state_dir=None,
                           config=None, profile=None, root=str(tmp_path),
                           paths=[str(tmp_path)])
    rc = cmd_ops._cmd_daemon(args)
    assert rc == 0
    assert captured["port"] == 8765


def test_remote_allow_is_live_default(monkeypatch, tmp_path):
    from pedacito.cli import cmd_ops
    captured = {}

    def _fake_run_remote(**kw):
        captured.update(kw)
        return 0

    cfg = Config()
    cfg.remote_allow = True
    monkeypatch.setattr(cmd_ops, "_light_config", lambda args: cfg)
    from pedacito import remote_server
    monkeypatch.setattr(remote_server, "run_remote", _fake_run_remote)
    args = SimpleNamespace(command=[], host="0.0.0.0", port=None,
                           allow_remote=False, tls_cert=None, tls_key=None,
                           tls_self_signed=True, insecure_lan_http=False,
                           remote_write=False, profile=None,
                           config=None, root=str(tmp_path),
                           paths=[str(tmp_path)])
    rc = cmd_ops._cmd_serve(args)
    assert rc == 0
    assert captured["allow_remote"] is True


# --------------------------------------------------------------------------- #
# 8. Checkpoint quota counts conversation JSONs + integrity manifests
# --------------------------------------------------------------------------- #

def _py(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def test_quota_counts_manifest_and_conversation(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _py(root, "a.py", "x = 1\n")
    cp = checkpoints.create_checkpoint(root, "base", mode="manual",
                                       content_addressed=False)
    manifest = checkpoints.snapshot_manifest_path(root, cp["id"])
    assert manifest.is_file()
    # a conversation checkpoint JSON (ask/chat resume record)
    conv = checkpoints.checkpoint_root(root) / "20260101-000000-ask.json"
    conv.write_text(json.dumps({"cmd": "ask", "task": "t"}), encoding="utf-8")

    plan = checkpoint_gc.plan_checkpoint_gc(root, 0)
    snap = checkpoints.snapshot_dir(root, cp["id"])
    snap_bytes = checkpoint_gc._count_regular_bytes(snap)
    expected = (snap_bytes + manifest.stat().st_size + conv.stat().st_size)
    assert plan["total_bytes"] == expected
    # the head's manifest is protected; the conversation JSON is eligible
    elig_kinds = {t["kind"] for t in plan["eligible"]}
    kept_kinds = {t["kind"] for t in plan["protected"]}
    assert "conversation" in elig_kinds
    assert "manifest" in kept_kinds


def test_quota_protects_head_manifest(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _py(root, "a.py", "x = 1\n")
    cp = checkpoints.create_checkpoint(root, "base", mode="manual",
                                       content_addressed=False)
    plan = checkpoint_gc.plan_checkpoint_gc(root, 0)
    kept_ids = {t.get("id") for t in plan["protected"]
                if t["kind"] == "manifest"}
    assert cp["id"] in kept_ids


def test_conversation_checkpoint_is_eligible_and_deletable(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    conv = checkpoints.checkpoint_root(root) / "20200101-000000-ask.json"
    conv.parent.mkdir(parents=True, exist_ok=True)
    conv.write_bytes(b"{}" * 500)
    plan = checkpoint_gc.plan_checkpoint_gc(root, 1)
    assert any(t["kind"] == "conversation" for t in plan["to_delete"])
    result = checkpoint_gc.apply_checkpoint_gc(root, plan)
    assert result["error"] is None
    assert not conv.exists()


# --------------------------------------------------------------------------- #
# 9. Benchmarks root no longer nests
# --------------------------------------------------------------------------- #

def test_default_benchmarks_root_reuses_existing_parent(tmp_path):
    cfg = Config()
    project = tmp_path / "work" / "app"
    project.mkdir(parents=True)
    base = benchmarks.default_benchmarks_root(cfg, current_root=project)
    assert base == tmp_path / "work" / "benchmarks"
    # a run project inside benchmarks/ reuses that parent, no nesting
    run = base / "pedacito_bench_x_y_z"
    run.mkdir(parents=True)
    again = benchmarks.default_benchmarks_root(cfg, current_root=run)
    assert again == base
    # the benchmarks folder itself is reused
    assert benchmarks.default_benchmarks_root(cfg, current_root=base) == base


def test_default_benchmarks_root_cwd_no_nesting(tmp_path):
    cfg = Config()
    benches = tmp_path / "benchmarks"
    benches.mkdir()
    assert benchmarks.default_benchmarks_root(cfg, cwd=benches) == benches


# --------------------------------------------------------------------------- #
# 10. Scaffold print_help guidance reconciled with direct-run scripts
# --------------------------------------------------------------------------- #

def test_scaffold_help_guidance_has_direct_run_exception():
    for text in (scaffold.BUILD_SYSTEM, scaffold.AUTO_IMPLEMENT_SYSTEM):
        assert "parser.print_help()" in text
        assert "no-argument run" in text
        assert "task contract wins" in text


# --------------------------------------------------------------------------- #
# 11. config --check api_key lint
# --------------------------------------------------------------------------- #

def test_plaintext_key_lint_flags_inline_key():
    from pedacito.cli.cmd_tools import _plaintext_key_lint
    cfg = _cfg()
    cfg.api_key = "sk-secret"
    cfg.sources["api_key"] = "user config (x)"
    cfg.profiles = {"p": {"api_key": "sk-other"}}
    warns = _plaintext_key_lint(cfg)
    assert any("inline" in w for w in warns)
    assert any("[profiles.p]" in w for w in warns)
    assert any("api_key_env" in w for w in warns)


def test_plaintext_key_lint_ignores_env_key():
    from pedacito.cli.cmd_tools import _plaintext_key_lint
    cfg = _cfg()
    cfg.api_key = "sk-secret"
    cfg.sources["api_key"] = "env PEDACITO_API_KEY"
    assert _plaintext_key_lint(cfg) == []


# --------------------------------------------------------------------------- #
# 12. Auto-Delegate "ON (local only)" status
# --------------------------------------------------------------------------- #

def test_auto_delegate_local_only_status(tmp_path):
    from pedacito.tui import TuiSession
    import io
    cfg = _cfg()
    cfg.auto_route_specialties = True
    cfg.auto_route_allow_hosted = False
    sess = TuiSession(tmp_path, cfg, headless=True, width=110, height=28,
                      stdout=io.StringIO())
    try:
        report = sess.status_report()
        assert "ON (local only)" in report
        cfg.auto_route_allow_hosted = True
        assert "ON (local only)" not in sess.status_report()
    finally:
        sess.close()


# --------------------------------------------------------------------------- #
# 13. hosted_calls=0 in run summaries
# --------------------------------------------------------------------------- #

def test_run_line_reports_hosted_calls_zero():
    summary = {"calls": 2, "prompt_tokens": 100, "completion_tokens": 50,
               "elapsed_s": 1.0, "hosted_calls": 0}
    line = events.run_line(summary)
    assert "hosted_calls=0" in line


def test_run_telemetry_counts_hosted_calls():
    run = events.RunTelemetry()
    run.note({"prompt_tokens": 10, "completion_tokens": 5, "hosted": False})
    run.note({"prompt_tokens": 10, "completion_tokens": 5, "hosted": True})
    assert run.summary()["hosted_calls"] == 1


# --------------------------------------------------------------------------- #
# 14. ask --task-file / --quiet / PEDACITO_TELEMETRY
# --------------------------------------------------------------------------- #

def test_resolve_ask_task_reads_file(tmp_path):
    from pedacito.cli.dispatch import _resolve_ask_task
    f = tmp_path / "task.md"
    f.write_text("fix the login bug\n", encoding="utf-8")
    args = SimpleNamespace(task=None, task_file=str(f))
    assert _resolve_ask_task(args) is None
    assert args.task == "fix the login bug"


def test_resolve_ask_task_missing_both_errors():
    from pedacito.cli.dispatch import _resolve_ask_task
    args = SimpleNamespace(task=None, task_file=None)
    assert _resolve_ask_task(args) == 2


def test_resolve_ask_task_empty_file_errors(tmp_path):
    from pedacito.cli.dispatch import _resolve_ask_task
    f = tmp_path / "empty.md"
    f.write_text("   \n", encoding="utf-8")
    args = SimpleNamespace(task=None, task_file=str(f))
    assert _resolve_ask_task(args) == 2


def test_telemetry_ribbon_quiet_and_env(monkeypatch, capsys):
    from pedacito.cli import formatters

    class _Client:
        def telemetry(self):
            return {"context_utilization_pct": 10, "last_prompt_tokens": 100,
                    "context_tokens": 8192, "last_completion_tokens": 20,
                    "last_tok_per_s": 5.0, "cache_hit_pct": 0}

    cfg = Config()
    locals_ref = {"cfg": cfg, "client": _Client()}
    args = SimpleNamespace(jsonl=False, rpc=False, cmd="ask", quiet=False)

    monkeypatch.setenv("PEDACITO_TELEMETRY", "off")
    formatters._print_telemetry_ribbon(args, locals_ref)
    assert capsys.readouterr().out == "" and capsys.readouterr().err == ""

    monkeypatch.setenv("PEDACITO_TELEMETRY", "stdout")
    formatters._print_telemetry_ribbon(args, locals_ref)
    assert "[telemetry" in capsys.readouterr().out

    monkeypatch.setenv("PEDACITO_TELEMETRY", "stderr")
    formatters._print_telemetry_ribbon(args, locals_ref)
    assert "[telemetry" in capsys.readouterr().err

    monkeypatch.delenv("PEDACITO_TELEMETRY", raising=False)
    args.quiet = True
    formatters._print_telemetry_ribbon(args, locals_ref)
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


# --------------------------------------------------------------------------- #
# 15. Routine config hint on stdout (PowerShell-safe)
# --------------------------------------------------------------------------- #

def test_config_routine_hint_on_stdout(tmp_path, monkeypatch, capsys):
    from pedacito import cli
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "none.toml")
    cfgfile = tmp_path / "c.toml"
    cfgfile.write_text(
        'vram_gb = 8\n[profiles.p]\nbase_url = "http://localhost:1234/v1"\n'
        'model = "m"\n', encoding="utf-8")
    rc = cli.main(["config", "--config", str(cfgfile),
                   "--root", str(tmp_path)])
    assert rc == 0
    captured = capsys.readouterr()
    assert "config --check" in captured.out
    assert "config --check" not in captured.err


def test_config_resolved_shows_budgets_and_overrides(tmp_path, monkeypatch,
                                                     capsys):
    from pedacito import cli
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "none.toml")
    cfgfile = tmp_path / "c.toml"
    cfgfile.write_text(
        'vram_gb = 8\nauto_detect_context = false\n'
        '[profiles.p]\nbase_url = "http://localhost:1234/v1"\n'
        'model = "m"\ncontext_tokens = 8192\n', encoding="utf-8")
    rc = cli.main(["config", "--config", str(cfgfile), "--profile", "p",
                   "--resolved", "--root", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Resolved token budgets" in out
    assert "max_tokens_answer" in out
    assert "explicit config" in out


# --------------------------------------------------------------------------- #
# 16. session_start records auto_fit; context report shows prompt overrides
# --------------------------------------------------------------------------- #

def test_session_start_records_auto_fit():
    # The dispatch session_start emit carries auto_fit + the effective context
    # window and its provenance (WP-8106), so a run's telemetry records whether
    # auto-fit sized the budgets.
    import inspect
    from pedacito.cli import dispatch
    src = inspect.getsource(dispatch)
    assert 'emit("session_start"' in src
    assert 'auto_fit=bool(getattr(cfg, "auto_fit", True))' in src
    assert "context_origin=" in src


def test_context_report_shows_prompt_overrides(tmp_path, monkeypatch, capsys):
    from pedacito import cli
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "none.toml")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("x = 1\n", encoding="utf-8")
    override_dir = proj / ".pedacito" / "prompts"
    override_dir.mkdir(parents=True)
    (override_dir / "gather.md").write_text("custom gather", encoding="utf-8")
    rc = cli.main(["context", "--root", str(proj), "--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["prompt_profile"] == "standard"
    assert "prompt_pack" in report
    assert report["prompt_overrides"]["gather"] == "project"


# --------------------------------------------------------------------------- #
# 17. EN/ES locale parity
# --------------------------------------------------------------------------- #

def test_en_es_locale_parity():
    root = Path(__file__).resolve().parents[1] / "pedacito" / "locales"
    en = json.loads((root / "en.json").read_text(encoding="utf-8"))
    es = json.loads((root / "es.json").read_text(encoding="utf-8"))
    assert set(en) == set(es)
