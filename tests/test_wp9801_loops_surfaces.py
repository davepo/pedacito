"""WP-9801 (Part B) Slice 2C: loop wiring across CLI, TUI, GUI and locales.

Coverage map (Plan 02 checklist):
  1. CLI `--loop`: accepted modes for ask/auto/goal, unknown-mode rejection
     with the valid list, `--execution-mode` regression, loop + rationale in
     human and `--json` output, manual-override precedence on a constrained
     fixture.
  2. `pdc ask` dry-run hint: exact EN text, ES localization, suppression with
     `--apply` or without proposed edits, and `--json` stdout staying a
     single object.
  3. TUI `/loop` (+ `/bucle` ES alias), `/status` active loop + rationale,
     help entries, and compact render without clipping at EN 80x24 and
     ES 120x36.
  4. GUI static wiring: execution_mode selectors in Settings->Profiles and
     Composer Options, run-header loop pill + tooltip rationale, Trace
     Inspector `loop_selected` rationale, and daemon/API/RPC execution_mode
     wiring.
  5. Plain-language coverage / auto-fit messages: no opaque `(still LOCATED)`
     jargon and no bare 1,024 clamp warning.
  6. 7-locale key parity (en, es, fr, de, pt-br, ja, zh) following the
     existing repo convention: identical key sets and per-key placeholders.
  7. Comparative multi-tier auto-selection (constrained 4B vs larger tiers)
     with explicit override precedence, fully offline.
  8. Repair-round contracts: the shared `resolve_loop_override` precedence
     (canonical `execution_mode` wins over the `loop` alias) across
     CLI/daemon/RPC/ACP/GUI routes, GUI invalid-alias 400 vs legacy
     execution_mode passthrough, stale loop-pill resets, and the single
     Loop line per `auto` run.

Everything is offline: CLI runs use the stubbed client doubles from
test_ask_json, TUI sessions run headless, and selector fixtures are
deterministic dicts. The file is ASCII-only so it stays portable under
PYTHONIOENCODING=cp1252.
"""
from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, i18n  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402

from test_ask_json import KEYS, StubClient  # noqa: E402

# ============================================================== constants
ALL_MODES = ("auto", "two_phase", "interleaved", "direct",
             "micro_step", "deep_refactor")
LOOP_MODES = ("two_phase", "interleaved", "direct", "micro_step",
             "deep_refactor")

LOCAL_URL = "http://127.0.0.1:9/v1"

# The plan's exact dry-run hint (EN), with an em dash.
EN_DRY_RUN_HINT = ("Dry run \u2014 no files were modified. "
                   "Re-run with --apply to write these changes.")

# Locale keys Plan 02 adds for loop wiring (2A CLI + 2B TUI/GUI).
WP9801_LOCALE_KEYS = (
    "cli.dry_run.hint",
    "cli.loop.selected",
    "cli.loop.manual_override",
    "tui.status.loop",
    "tui.loop.manual_override",
    "tui.loop.fallback_from",
    "tui.header.loop",
    "tui.footer.loop",
    "gui.loop.pill",
    "gui.loop.override",
    "gui.loop.pill_title",
    "gui.loop.pill_reason",
    "gui.loop.composer_title",
    "gui.loop.mode.auto",
    "gui.loop.mode.two_phase",
    "gui.loop.mode.interleaved",
    "gui.loop.mode.direct",
    "gui.loop.mode.micro_step",
    "gui.loop.mode.deep_refactor",
    "gui.loop.mode_tip.auto",
    "gui.loop.mode_tip.deep_refactor",
    "gui.trace.loop",
    "gui.trace.loop_reason",
    "gui.settings.execution_mode_hint",
    "cli.coverage.no_edit",
    "cli.coverage.prose_only",
    "cli.autofit.max_gathered_chars",
    "loop.gather.requirement_located_note",
    "loop.gather.budget_cap_hint",
    "loop.budget.max_gathered_reason",
    "loop.budget.max_gathered_safety_floor",
    "loop.budget.max_gathered_override_hint",
)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")


def _plain(text: str) -> str:
    return ANSI_RE.sub("", text)


def _norm_dashes(text: str) -> str:
    """Collapse dash variants and whitespace so EN/ES hint comparisons are
    robust to the exact dash glyph the implementer used."""
    text = text.replace("\u2014", "-").replace("\u2013", "-")
    return " ".join(text.split())


# ============================================================== fixtures
@pytest.fixture
def isolated_user_config(tmp_path, monkeypatch):
    """Keep USER_CONFIG, GUI state and the language global hermetic."""
    from pedacito import config as config_mod2
    from pedacito.gui import core as gui_core
    from pedacito.gui import settings_api
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setattr(config_mod2, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(gui_core, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(settings_api, "USER_CONFIG", cfg_path)
    monkeypatch.delenv("PEDACITO_LANG", raising=False)
    monkeypatch.delenv("PEDACITO_LANGUAGE", raising=False)
    i18n.set_current_lang("en")
    yield cfg_path
    i18n.set_current_lang("en")


@pytest.fixture
def project(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text(
        "LIMIT = 10\n\n\ndef check(n):\n    return n < LIMIT\n",
        encoding="utf-8")
    return proj


@pytest.fixture
def cfg_file(tmp_path, monkeypatch):
    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    path = tmp_path / "user.toml"
    path.write_text(
        'vram_gb = 8\nrefresh_summaries = 0\nlog_sessions = false\n'
        'show_telemetry = false\n', encoding="utf-8")
    return path


def _ask(project, cfg_file, monkeypatch, *extra, reply=None, lang=None):
    """Run `pdc ask` through the stubbed pipeline; return the exit code.

    Output is read from capsys by the caller (stdout/stderr separation is
    part of the contract under test).
    """
    from pedacito import index as index_mod
    cfg = Config()
    cfg.base_url = LOCAL_URL
    cfg.model = "stub-model"
    cfg.refresh_summaries = 0
    cfg.log_sessions = False
    cfg.show_telemetry = False
    idx = index_mod.build([str(project)], cfg, client=None,
                          summarise=False, root=project)

    def make_client(run_cfg):
        client = StubClient(run_cfg)
        if reply is not None:
            client.reply = reply
        return client

    monkeypatch.setattr(cli, "LLMClient", make_client)
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    argv = ["ask", str(project), "-t", "raise LIMIT to 25",
            "--config", str(cfg_file), "--model", "stub-model",
            "--url", LOCAL_URL]
    if lang:
        argv = ["--lang", lang] + argv
    previous_lang = i18n.get_current_lang()
    try:
        return cli.main([*argv, *extra])
    finally:
        i18n.set_current_lang(previous_lang)


def _one_object(out: str) -> dict:
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 1, f"stdout is not one JSON object: {out!r}"
    return json.loads(lines[0])


# ============================================================== 1. CLI --loop
def test_cli_loop_flag_accepted_for_ask_auto_goal():
    parser = cli.build_parser()
    cmds = {"ask": ["-t", "x"], "auto": ["-t", "x"],
            "goal": ["-c", "done"]}
    for cmd, extra in cmds.items():
        for mode in ALL_MODES:
            args = parser.parse_args([cmd, ".", *extra, "--loop", mode])
            effective = getattr(args, "loop", None)
            if effective is None:
                effective = getattr(args, "execution_mode", None)
            assert effective == mode, (cmd, mode)


def test_cli_loop_rejects_unknown_mode_with_valid_list(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(
            ["ask", ".", "-t", "x", "--loop", "three_phase"])
    assert exc.value.code != 0
    err = capsys.readouterr().err
    for mode in ALL_MODES:
        assert mode in err, f"rejection message omits {mode}"


def test_cli_execution_mode_flag_regression():
    # Part A contract: --execution-mode keeps working alongside --loop.
    parser = cli.build_parser()
    for mode in LOOP_MODES:
        args = parser.parse_args(["ask", ".", "-t", "x",
                                  "--execution-mode", mode])
        assert args.execution_mode == mode


def test_cli_loop_summary_line_contract():
    from pedacito.cli.cmd_run import (_loop_summary_line,
                                      _select_loop_decision)
    cfg = Config()
    cfg.sources = {}
    cfg.execution_mode = "direct"
    cfg.model = "qwen2.5-coder-4b-instruct"
    cfg.context_tokens = 8192
    decision = _select_loop_decision(cfg, task="fix pricing.py")
    assert decision is not None
    line = _loop_summary_line(decision)
    assert line.startswith("Loop: direct")
    assert "manual override" in line.lower()
    # the auto flavour names the loop and a non-empty rationale
    auto_cfg = Config()
    auto_cfg.sources = {}
    auto_cfg.execution_mode = "auto"
    auto_decision = _select_loop_decision(auto_cfg, task="fix pricing.py")
    auto_line = _loop_summary_line(auto_decision)
    assert re.match(r"Loop: \w+ \(.+\)", auto_line), auto_line


def test_auto_and_goal_paths_print_the_loop_line():
    # ask (dispatch), auto and goal all route through _loop_summary_line.
    src = (Path(cli.__file__).parent / "cmd_run.py").read_text(
        encoding="utf-8")
    assert src.count("_loop_summary_line(") >= 3, (
        "auto/goal command paths must print the Loop summary line")


def test_ask_human_output_prints_loop_and_rationale(project, cfg_file,
                                                    monkeypatch, capsys):
    _ask(project, cfg_file, monkeypatch, "--loop", "direct")
    err = capsys.readouterr().err
    m = re.search(r"Loop: (\w+) \(([^)]*)\)", err)
    assert m, f"no Loop rationale line in stderr: {err[-400:]!r}"
    assert m.group(1) == "direct"
    assert "manual override" in m.group(2).lower()


def test_ask_default_run_prints_auto_rationale(project, cfg_file,
                                               monkeypatch, capsys):
    _ask(project, cfg_file, monkeypatch)
    err = capsys.readouterr().err
    m = re.search(r"Loop: (\w+) \(([^)]*)\)", err)
    assert m, f"no Loop rationale line in stderr: {err[-400:]!r}"
    assert m.group(1) in ALL_MODES
    assert m.group(2).strip(), "empty auto rationale"


def test_ask_json_payload_carries_loop_and_rationale(project, cfg_file,
                                                     monkeypatch, capsys):
    _ask(project, cfg_file, monkeypatch, "--loop", "deep_refactor",
         "--json")
    obj = _one_object(capsys.readouterr().out)
    assert obj["selected_loop"] == "deep_refactor"
    assert obj["loop_selected"] == "deep_refactor"
    assert isinstance(obj["loop_rationale"], str)
    assert obj["loop_rationale"].strip()
    decision = obj["execution_decision"]
    assert decision["mode"] == "deep_refactor"
    assert decision["override_applied"] is True
    assert isinstance(decision["signals"], dict)


def test_ask_json_default_payload_shape_stays_valid(project, cfg_file,
                                                    monkeypatch, capsys):
    # An APPLIED default run keeps the legacy key set exactly (no explicit
    # loop flag, default two_phase selector fallback -> no loop fields).
    _ask(project, cfg_file, monkeypatch, "--apply", "--json")
    obj = _one_object(capsys.readouterr().out)
    assert set(obj) == KEYS


def test_ask_json_dry_run_payload_may_carry_reply_and_loop_fields(
        project, cfg_file, monkeypatch, capsys):
    # A dry-run JSON payload stays one object; the proposed-edit `reply`
    # (WP-9801 dry-run clarity) and the loop fields are the only additions
    # allowed on top of the legacy key set.
    _ask(project, cfg_file, monkeypatch, "--json")
    obj = _one_object(capsys.readouterr().out)
    allowed = set(KEYS) | {"reply", "error", "selected_loop",
                           "loop_selected", "loop_rationale",
                           "execution_decision"}
    extra = set(obj) - allowed
    assert not extra, f"dry-run JSON gained unexpected keys: {extra}"
    if "selected_loop" in obj:
        assert obj["selected_loop"] in ALL_MODES
        assert isinstance(obj.get("loop_rationale"), str)
        assert set(obj["execution_decision"]) >= {"mode", "rationale",
                                                  "signals",
                                                  "override_applied"}


# ============================================================== 2. dry-run hint
def test_ask_dry_run_hint_exact_en_text(project, cfg_file, monkeypatch,
                                        capsys):
    _ask(project, cfg_file, monkeypatch)
    err = _norm_dashes(capsys.readouterr().err)
    assert _norm_dashes(EN_DRY_RUN_HINT) in err, (
        f"exact dry-run hint missing from stderr: {err[-400:]!r}")


def test_ask_dry_run_hint_localized_in_spanish(project, cfg_file,
                                               monkeypatch, capsys):
    _ask(project, cfg_file, monkeypatch, lang="es")
    err = _norm_dashes(capsys.readouterr().err)
    assert "--apply" in err
    assert re.search(r"modific|escrib|simulaci", err, re.IGNORECASE), (
        f"Spanish dry-run hint missing: {err[-400:]!r}")
    assert "Re-run with --apply to write these changes" not in err, (
        "dry-run hint fell back to English in the Spanish UI")


def test_dry_run_hint_helper_localizes_via_catalog(isolated_user_config):
    from pedacito.cli import cmd_run
    i18n.set_current_lang("en")
    assert _norm_dashes(cmd_run._dry_run_apply_hint()) == \
        _norm_dashes(EN_DRY_RUN_HINT)
    i18n.set_current_lang("es")
    es_hint = _norm_dashes(cmd_run._dry_run_apply_hint())
    assert es_hint != _norm_dashes(EN_DRY_RUN_HINT), (
        "_dry_run_apply_hint falls back to English in the Spanish UI "
        "(catalog key mismatch?)")
    assert "--apply" in es_hint and re.search(r"modific|escrib|simulaci",
                                              es_hint, re.IGNORECASE)


def test_ask_dry_run_hint_absent_with_apply(project, cfg_file, monkeypatch,
                                            capsys):
    _ask(project, cfg_file, monkeypatch, "--apply")
    err = _norm_dashes(capsys.readouterr().err)
    assert "no files were modified" not in err


def test_ask_dry_run_hint_absent_without_proposed_edits(project, cfg_file,
                                                        monkeypatch,
                                                        capsys):
    _ask(project, cfg_file, monkeypatch,
         reply="No changes are needed; the threshold is already correct.")
    err = _norm_dashes(capsys.readouterr().err)
    assert "no files were modified" not in err


def test_ask_dry_run_json_stdout_stays_single_object(project, cfg_file,
                                                     monkeypatch, capsys):
    _ask(project, cfg_file, monkeypatch, "--json")
    captured = capsys.readouterr()
    obj = _one_object(captured.out)          # hint must ride on stderr
    assert obj["files_changed"] == []
    assert "no files were modified" in _norm_dashes(captured.err)


# ============================================================== 3. TUI
def _tui(tmp_path, cfg=None):
    from pedacito import tui
    return tui.TuiSession(tmp_path, cfg or Config(), headless=True,
                          stdin=io.StringIO(""), stdout=io.StringIO())


def _transcript_texts(session):
    return [text for _role, text in session.transcript]


def test_tui_loop_shows_active_loop_and_rationale(tmp_path,
                                                  isolated_user_config):
    session = _tui(tmp_path)
    try:
        session.handle_line("/loop micro_step")
        texts = _transcript_texts(session)
        assert session.cfg.execution_mode == "micro_step"
        line = next(t for t in texts if t.startswith("loop:"))
        m = re.match(r"loop: (\w+) \((.+)\)", line)
        assert m and m.group(1) == "micro_step"
        assert "manual override" in m.group(2).lower()
        # no argument: shows the effective loop + usage
        session.handle_line("/loop")
        last = _transcript_texts(session)[-1]
        assert re.search(r"loop: \w+ \(.+\)", last)
        assert "Usage: /loop" in last
    finally:
        session.close()


def test_tui_bucle_alias_and_invalid_mode(tmp_path, isolated_user_config):
    session = _tui(tmp_path)
    try:
        session.handle_line("/bucle deep_refactor")
        assert session.cfg.execution_mode == "deep_refactor"
        session.handle_line("/loop bogus_mode")
        assert session.cfg.execution_mode == "deep_refactor"  # unchanged
        last = _transcript_texts(session)[-1]
        assert "Usage: /loop" in last
        assert "bogus_mode" not in last.split("Usage:")[0]
    finally:
        session.close()


def test_tui_status_shows_active_loop_and_rationale(tmp_path,
                                                   isolated_user_config):
    session = _tui(tmp_path)
    try:
        session.handle_line("/loop micro_step")
        session.handle_line("/status")
        status = _transcript_texts(session)[-1]
        assert re.search(r"(?i)loop\s*: micro_step \(manual override\)",
                         status), "EN /status lacks the loop line"
        session.handle_line("/lang es")
        session.handle_line("/status")
        status_es = _transcript_texts(session)[-1]
        assert re.search(r"(?i)bucle\s*: micro_step \(anulaci", status_es), \
            "ES /status lacks the localized loop line"
    finally:
        session.close()


def test_tui_help_lists_loop_commands_en_and_es(tmp_path,
                                                isolated_user_config):
    session = _tui(tmp_path)
    try:
        session.handle_line("/help")
        en_help = _transcript_texts(session)[-1]
        assert "/loop" in en_help and "/bucle" in en_help
        session.handle_line("/lang es")
        session.handle_line("/help")
        es_help = _transcript_texts(session)[-1]
        assert "/loop" in es_help and "/bucle" in es_help
    finally:
        session.close()


def test_tui_compact_render_no_clipping_en_80x24(tmp_path,
                                                 isolated_user_config):
    session = _tui(tmp_path)
    try:
        session.handle_line("/loop micro_step")
        frame = _plain(session.render_frame(width=80, height=24))
        lines = frame.splitlines()
        assert len(lines) == 24
        for ln in lines:
            assert len(ln) <= 80, f"clipped line at 80 cols: {ln!r}"
        # the [CODE] mode badge renders whole, never truncated
        assert "[CODE]" in frame
        assert "[COD" not in frame.replace("[CODE]", "")
    finally:
        session.close()


def test_tui_compact_render_no_clipping_es_120x36(tmp_path,
                                                  isolated_user_config):
    session = _tui(tmp_path)
    try:
        session.handle_line("/loop micro_step")
        session.handle_line("/lang es")
        frame = _plain(session.render_frame(width=120, height=36))
        lines = frame.splitlines()
        assert len(lines) == 36
        for ln in lines:
            assert len(ln) <= 120, f"clipped line at 120 cols: {ln!r}"
        # the ES loop badge and the ES [C...IGO] badge both render whole
        assert "Bucle: micro_step" in frame
        assert "DIGO]" in frame
    finally:
        session.close()


# ============================================================== 4. GUI wiring
def _static(name: str) -> str:
    from pedacito.gui import server as gui_server
    return (Path(gui_server.STATIC) / name).read_text(encoding="utf-8")


def test_gui_execution_mode_selectors_in_composer_and_profiles():
    app_js = _static("app.js")
    settings_js = _static("settings.js")
    # Composer Options: both the task and auto option bars carry the selector
    assert app_js.count("k: 'execution_mode'") >= 2
    for label in ("Auto (recommended)", "Two-Phase", "Interleaved",
                  "Direct", "Micro-Step", "Deep Refactor"):
        assert label in app_js, f"composer selector missing {label!r}"
    # Settings -> Profiles: execution_mode is a profile field with a hint
    assert "'execution_mode'" in settings_js
    assert "gui.settings.execution_mode_hint" in settings_js


def test_gui_run_header_loop_pill_and_tooltip():
    # The pill builder lives in the controls module (imported by app.js and
    # the chat view); app.js must still render it in the run header.
    app_js = _static("app.js")
    controls_js = _static("views/controls.js")
    chat_js = _static("views/chat.js")
    assert "function loopPill" in controls_js or "loopPill(s, live)" in controls_js
    assert 'id="loopChip"' in controls_js
    # the tooltip carries the exact selector rationale when available
    assert "gui.loop.pill_reason" in controls_js
    assert "gui.loop.pill_title" in controls_js
    assert "gui.loop.override" in controls_js     # manual-override tag
    assert "rationale" in controls_js
    # app.js wires the pill into the top bar; chat.js into the composer row
    assert "loopPill(s, S.loop)" in app_js
    assert "loopPill" in app_js and "loopPill" in chat_js
    # the run header renders the pill (chat view + top bar)
    assert "loopPill(S.status, S.loop)" in chat_js


def test_gui_trace_inspector_loop_selected_rationale():
    trace_js = _static("views/trace.js")
    assert "loop_selected" in trace_js
    assert "rationale" in trace_js
    # the rationale/why labels resolve through the gui.trace.* namespace
    # (tt('loop_reason', ...) builds 'gui.trace.loop_reason')
    assert "loop_reason" in trace_js
    assert "loop_why" in trace_js or "gui.loop.pill_reason" in trace_js
    assert ("loop_override" in trace_js or "gui.trace.loop_override"
            in trace_js or "manual override" in trace_js)
    # the live event lands in GUI state
    workspace_js = _static("views/workspace.js")
    assert "S.loop = e" in workspace_js or "S.loop=" in workspace_js


def test_gui_api_run_execution_mode_wiring():
    from pedacito.gui import jobs as gui_jobs
    assert set(ALL_MODES) == set(gui_jobs._EXECUTION_MODES)
    cfg = Config()
    cfg.sources = {}
    for mode in ALL_MODES:
        fresh = Config()
        fresh.sources = {}
        fresh.execution_mode = "auto"
        gui_jobs._apply_execution_mode(fresh, {"execution_mode": mode})
        assert fresh.execution_mode == mode
        assert fresh.sources.get("execution_mode") == "gui /api/run"
    # absent/empty/invalid values never touch the config
    untouched = Config()
    untouched.sources = {}
    untouched.execution_mode = "two_phase"
    gui_jobs._apply_execution_mode(untouched, {})
    gui_jobs._apply_execution_mode(untouched, {"execution_mode": ""})
    gui_jobs._apply_execution_mode(untouched, {"execution_mode": "bogus"})
    assert untouched.execution_mode == "two_phase"
    # the /api/run path actually applies it
    src = (Path(gui_jobs.__file__)).read_text(encoding="utf-8")
    assert "_apply_execution_mode(cfg, opts)" in src


def test_daemon_execution_mode_wiring():
    # The headless daemon runner must honour an explicit execution loop.
    from pedacito import daemon
    src = Path(daemon.__file__).read_text(encoding="utf-8")
    assert "execution_mode" in src, (
        "daemon.py has no execution_mode/loop wiring")


def test_rpc_execution_mode_wiring():
    from pedacito import rpc
    src = Path(rpc.__file__).read_text(encoding="utf-8")
    assert "execution_mode" in src, (
        "rpc.py has no execution_mode/loop wiring")


# ============================================================== 5. plain-language diagnostics
def _autofit_cfg(context_tokens=2048):
    cfg = Config()
    cfg.sources = {}
    cfg.base_url = "http://127.0.0.1:1234/v1"
    cfg.model = "qwen2.5-coder-4b-instruct"
    cfg.vram_gb = 4
    cfg.context_tokens = context_tokens
    cfg.max_gathered_chars = 100000
    return cfg


def test_autofit_max_gathered_chars_cap_message_is_plain_language():
    from pedacito.config import budgets
    notes = budgets.auto_fit(_autofit_cfg(), verbose=False,
                             _probe=False, _quiet=True)
    cap_notes = [n for n in notes if "max_gathered_chars" in n
                 and "->" in n]
    assert cap_notes, "auto_fit never reported the gathered-char cap"
    for note in cap_notes:
        low = note.lower()
        # no bare "X -> Y (hardware)" clamp warning without an explanation
        assert not re.match(
            r"^max_gathered_chars: [\d,]+ -> [\d,]+ \(hardware\)$", note), \
            f"bare clamp warning: {note!r}"
        # explains WHY the cap applied ...
        assert re.search(r"fit|window|capped|cap\b", low), \
            f"cap note lacks a reason: {note!r}"
        # ... and how to override it
        assert re.search(r"raise|max_gathered_chars|config|PEDACITO_|--",
                         low), f"cap note lacks an override path: {note!r}"


MULTI_CLAUSE_TASK = (
    "1. In pricing.py raise the bulk discount threshold to 25.\n"
    "2. In pricing.py clamp negative discounts to zero.\n"
    "3. Update tests/test_pricing.py for the new threshold."
)


def _located_tracker(task):
    from pedacito import verify
    tracker = verify.RequirementTracker(task)
    req = tracker.next_unmet()
    assert req is not None
    req.state = verify.REQ_LOCATED
    req.anchors = [("pricing.py", 1, 10)]
    return tracker, req


def test_coverage_finding_explains_located_state_plainly(tmp_path):
    from pedacito import verify
    tracker, _req = _located_tracker(MULTI_CLAUSE_TASK)
    findings = verify.check_coverage(MULTI_CLAUSE_TASK, "done", [],
                                     tracker, root=tmp_path)
    coverage = [f for f in findings if f.kind == "coverage"]
    assert coverage, "no coverage finding for an unaddressed clause"
    for f in coverage:
        # the user-facing render() is the `[warn] coverage ...` line the
        # AAR dogfood flagged; it must never show a bare state token again
        detail = f.render()
        assert "coverage" in detail and "warn" in detail
        assert not re.search(r"still (LOCATED|UNLOCATED|READ)|\(still",
                             detail, re.IGNORECASE), \
            f"opaque state jargon in coverage warning: {detail!r}"
        low = detail.lower()
        # ... and every warning stays actionable
        assert re.search(r"edit|add|fix|read|say|make the change|implement",
                         low), f"coverage warning lacks an action: {detail!r}"


def test_requirement_prompt_explains_located_state_plainly(tmp_path):
    # The harness nudge is model-facing, but it must still gloss what the
    # state means and name the next action -- never a bare state token.
    tracker, req = _located_tracker(MULTI_CLAUSE_TASK)
    prompt = tracker.prompt(req)
    assert prompt
    low = prompt.lower()
    assert re.search(r"located|found", low), \
        f"prompt lacks a plain-language gloss: {prompt!r}"
    assert "read" in low, f"prompt lacks an actionable step: {prompt!r}"


def test_gather_located_note_is_localized_and_jargon_free():
    # The user-facing verbose gather note (the "(a requirement was still
    # LOCATED ...)" AAR finding) routes through a catalog key with a
    # plain-language fallback.
    src = (Path(__file__).resolve().parents[1]
           / "pedacito" / "loop" / "gather.py").read_text(encoding="utf-8")
    assert "loop.gather.requirement_located_note" in src
    m = re.search(r"loop\.gather\.requirement_located_note\",\s*(.*?)\)",
                  src, re.DOTALL)
    assert m, "gather.py does not localize the located-requirement note"
    fallback = m.group(1)
    assert "still {req.state}" not in fallback and "still LOCATED" \
        not in fallback, f"opaque jargon fallback: {fallback!r}"
    # the note ships in all seven locales (parity list above) and the EN
    # value explains the state in plain language
    en = _catalog("en")["loop.gather.requirement_located_note"]
    low = en.lower()
    assert re.search(r"located|found", low) and re.search(r"read", low), \
        f"EN located-note lacks a plain-language gloss: {en!r}"


# ============================================================== 6. locale parity
LOCALES = Path(__file__).resolve().parents[1] / "pedacito" / "locales"
SEVEN = ("en", "es", "fr", "de", "pt-br", "ja", "zh")


def _catalog(code: str) -> dict:
    return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))


def test_wp9801_keys_present_in_all_seven_locales():
    for code in SEVEN:
        catalog = _catalog(code)
        missing = sorted(set(WP9801_LOCALE_KEYS) - set(catalog))
        assert not missing, f"{code}.json is missing WP-9801 keys: {missing}"


def test_seven_locale_key_set_parity():
    # Same convention as tests/test_i18n_and_docs_integrity.py: every UI
    # locale ships the exact EN key set (no silent fallback gaps) and the
    # same per-key placeholders.
    en = _catalog("en")
    for code in SEVEN[1:]:
        other = _catalog(code)
        missing = sorted(set(en) - set(other))
        extra = sorted(set(other) - set(en))
        assert not missing, f"{code}.json is missing keys: {missing}"
        assert not extra, f"{code}.json has keys absent from en.json: {extra}"
        assert len(other) == len(en), code
        for key in sorted(set(en) & set(other)):
            en_names = set(PLACEHOLDER_RE.findall(en[key]))
            other_names = set(PLACEHOLDER_RE.findall(other[key]))
            assert en_names == other_names, \
                f"{code}.json placeholder mismatch for {key!r}"


def test_dry_run_hint_translation_values():
    en = _catalog("en")["cli.dry_run.hint"]
    assert _norm_dashes(en) == _norm_dashes(EN_DRY_RUN_HINT)
    es = _catalog("es")["cli.dry_run.hint"]
    assert es != en
    assert "--apply" in es
    assert re.search(r"modific|escrib|simulaci", es, re.IGNORECASE)


def test_es_loop_rationale_strings_are_localized():
    es = _catalog("es")
    assert es["tui.loop.manual_override"] != \
        _catalog("en")["tui.loop.manual_override"]
    assert re.search(r"anulaci|manual", es["cli.loop.manual_override"],
                     re.IGNORECASE)
    assert "Bucle" in es["gui.loop.pill"] or "bucle" in es["gui.loop.pill"]


# ============================================================== 7. multi-tier
NATIVE_CARD = {"choices": {"tool_mode": "native"},
               "measured": {"tool_choice_native": 0.95,
                            "edit_fidelity": 0.9}}
GRAMMAR_CARD = {"choices": {"tool_mode": "grammar"}, "measured": {}}

BOUNDED_TASK = "fix discount threshold in pricing.py"
COMPLEX_TASK = (
    "refactor the pricing engine: restructure pricing.py, discount.py and "
    "tax.py into new module boundaries, redesign the configuration "
    "architecture across files, update every caller and migrate the tests"
)


def _tier_cfg(**kw):
    cfg = Config()
    cfg.sources = {}
    cfg.log_events = False
    cfg.log_sessions = False
    base = dict(execution_mode="auto", model="", base_url=LOCAL_URL,
                provider="", active_tier="", active_profile="", profiles={},
                json_mode="schema", context_tokens=8192, vram_gb=8)
    base.update(kw)
    for key, value in base.items():
        setattr(cfg, key, value)
    return cfg


def _constrained_4b_8k():
    cfg = _tier_cfg(model="qwen2.5-coder-4b-instruct", context_tokens=8192,
                    base_url="http://127.0.0.1:8080/v1", vram_gb=6)
    card = {"choices": {"tool_mode": "native"},
            "measured": {"tool_choice_native": 0.9, "edit_fidelity": 0.5}}
    return cfg, card


def test_multitier_auto_selection_picks_the_right_loop_per_tier():
    # constrained 4B / 8K local tier -> micro_step ratchet
    cfg, card = _constrained_4b_8k()
    decision = config_mod.select_execution_loop(cfg, task=BOUNDED_TASK,
                                                card=card)
    assert decision.mode == "micro_step"
    assert "constrained" in decision.rationale.lower()
    # capable local tier, bounded task -> direct
    cfg = _tier_cfg(model="llama-3.3-70b", context_tokens=65536)
    decision = config_mod.select_execution_loop(cfg, task=BOUNDED_TASK,
                                                card=NATIVE_CARD)
    assert decision.mode == "direct"
    # high-context complex refactor -> deep_refactor
    cfg = _tier_cfg(model="llama-3.3-70b", context_tokens=131072)
    decision = config_mod.select_execution_loop(cfg, task=COMPLEX_TASK,
                                                card=NATIVE_CARD)
    assert decision.mode == "deep_refactor"
    # ambiguous mid tier with native tools -> interleaved
    cfg = _tier_cfg(model="some-27b-model", context_tokens=24576)
    decision = config_mod.select_execution_loop(cfg, task=BOUNDED_TASK,
                                                card=NATIVE_CARD)
    assert decision.mode == "interleaved"
    # uncalibrated / grammar-only tiers stay on the legacy ladder
    cfg = _tier_cfg(model="some-27b-model", context_tokens=24576)
    assert config_mod.select_execution_loop(
        cfg, task=BOUNDED_TASK).mode == "two_phase"
    assert config_mod.select_execution_loop(cfg, task=BOUNDED_TASK,
                                            card=GRAMMAR_CARD).mode == \
        "two_phase"


def test_multitier_explicit_override_wins_everywhere():
    # The constrained fixture would auto-resolve to micro_step; every named
    # loop override beats it (Part A invariant, re-checked at the surface).
    cfg, card = _constrained_4b_8k()
    for mode in LOOP_MODES:
        decision = config_mod.select_execution_loop(cfg, task=BOUNDED_TASK,
                                                    card=card, override=mode)
        assert decision.mode == mode
        assert decision.override_applied is True


# ============================================================== 8. repair round
def test_shared_loop_resolver_canonical_wins_over_alias():
    from pedacito.loop.modes import (ALL_LOOP_MODES, resolve_loop_override)
    assert set(ALL_LOOP_MODES) == set(ALL_MODES)
    # canonical wins whenever it is explicitly supplied
    mode, err = resolve_loop_override(execution_mode="direct",
                                      loop="micro_step")
    assert (mode, err) == ("direct", "")
    # the alias applies only when the canonical field is absent/empty
    mode, err = resolve_loop_override(execution_mode="", loop="deep_refactor")
    assert (mode, err) == ("deep_refactor", "")
    mode, err = resolve_loop_override(execution_mode=None, loop="auto")
    assert (mode, err) == ("auto", "")
    # neither supplied -> no override, no error
    assert resolve_loop_override() == ("", "")
    assert resolve_loop_override(execution_mode="", loop="") == ("", "")
    # an invalid canonical value is rejected even when the alias is valid
    mode, err = resolve_loop_override(execution_mode="bogus", loop="direct")
    assert mode == "" and "bogus" in err
    for valid in ALL_MODES:
        assert valid in err
    # spelling normalisation
    mode, err = resolve_loop_override(execution_mode=" MICRO-STEP ")
    assert (mode, err) == ("micro_step", "")


def test_cli_both_flags_canonical_execution_mode_wins(project, cfg_file,
                                                     monkeypatch, capsys):
    # Same rule end-to-end on the CLI: --execution-mode beats --loop even
    # when the alias comes last, and the run reports the canonical pick.
    _ask(project, cfg_file, monkeypatch,
         "--execution-mode", "direct", "--loop", "micro_step")
    err = capsys.readouterr().err
    m = re.search(r"Loop: (\w+) \(([^)]*)\)", err)
    assert m, f"no Loop line in stderr: {err[-300:]!r}"
    assert m.group(1) == "direct"
    assert "manual override" in m.group(2).lower()


def test_daemon_resolver_matches_shared_precedence():
    from pedacito.daemon import resolve_execution_mode_override
    mode, err = resolve_execution_mode_override(
        {"execution_mode": "interleaved", "loop": "direct"})
    assert (mode, err) == ("interleaved", "")
    mode, err = resolve_execution_mode_override({"loop": "micro_step"})
    assert (mode, err) == ("micro_step", "")
    mode, err = resolve_execution_mode_override({"loop": "three_phase"})
    assert mode == "" and "three_phase" in err
    for valid in ALL_MODES:
        assert valid in err
    assert resolve_execution_mode_override({"text": "x"}) == ("", "")
    # camelCase executionMode is the canonical field too
    mode, err = resolve_execution_mode_override(
        {"executionMode": "deep_refactor", "loop": "direct"})
    assert (mode, err) == ("deep_refactor", "")


def test_rpc_resolver_matches_shared_precedence():
    from pedacito.rpc import _resolve_loop_override
    mode, err = _resolve_loop_override(
        {"execution_mode": "two_phase", "loop": "direct"})
    assert (mode, err) == ("two_phase", "")
    mode, err = _resolve_loop_override({"executionMode": "direct",
                                        "loop": "micro_step"})
    assert (mode, err) == ("direct", "")
    mode, err = _resolve_loop_override({"loop": "auto"})
    assert (mode, err) == ("auto", "")
    mode, err = _resolve_loop_override({"loop": "bogus"})
    assert mode == "" and "bogus" in err
    assert _resolve_loop_override({}) == ("", "")
    assert _resolve_loop_override(None) == ("", "")


def test_gui_route_loop_alias_rejected_legacy_passthrough():
    from pedacito.gui.routes.jobs import _normalize_loop_override
    # canonical wins and the body is untouched
    body, err = _normalize_loop_override(
        {"execution_mode": "direct", "loop": "micro_step"})
    assert err == "" and body["execution_mode"] == "direct"
    # a valid loop alias normalises into execution_mode
    body, err = _normalize_loop_override({"loop": "deep_refactor"})
    assert err == "" and body["execution_mode"] == "deep_refactor"
    # an invalid explicit loop alias is rejected with the valid-mode list
    body, err = _normalize_loop_override({"loop": "three_phase"})
    assert err and "three_phase" in err
    for valid in ALL_MODES:
        assert valid in err
    # legacy invalid execution_mode stays passthrough (per-run applier
    # ignores it) -- the pre-existing /api/run contract
    body, err = _normalize_loop_override({"execution_mode": "bogus"})
    assert err == "" and body["execution_mode"] == "bogus"
    assert _normalize_loop_override({}) == ({}, "")
    # every handler that normalises refuses an invalid alias with a 400
    src = (Path(__file__).resolve().parents[1]
           / "pedacito" / "gui" / "routes" / "jobs.py").read_text(
        encoding="utf-8")
    assert src.count("_normalize_loop_override(body or {})") >= 3
    assert src.count('return 400, {"ok": False, "detail": loop_error') >= 3
    assert "valid_modes" in src


def test_acp_rejects_invalid_modes_via_shared_resolver():
    from pedacito.acp import AcpError, AcpServer
    # The validator raises before touching instance state, so the rejection
    # path is safe to exercise unbound.
    with pytest.raises(AcpError) as exc:
        AcpServer._apply_execution_mode(None, "three_phase")
    message = str(exc.value)
    assert "three_phase" in message
    for valid in ALL_MODES:
        assert valid in message
    src = (Path(__file__).resolve().parents[1]
           / "pedacito" / "acp.py").read_text(encoding="utf-8")
    assert src.count("resolve_loop_override") >= 2
    assert "AcpError(-32602, mode_error)" in src


def test_gui_static_resets_stale_loop_pill():
    app_js = _static("app.js")
    workspace_js = _static("views/workspace.js")
    # every per-run/per-thread reset path clears the loop pill state
    assert app_js.count("S.loop = null") >= 3
    assert "S.loop = null" in workspace_js          # msgs_clear handler
    # the pill only renders from live state or the status fallback
    assert "loopPill(S.status, S.loop)" in app_js or \
        "loopPill(S.status, S.loop)" in _static("views/chat.js")


def test_auto_prints_exactly_one_loop_line_per_run():
    src = (Path(cli.__file__).parent / "cmd_run.py").read_text(
        encoding="utf-8")
    assignments = [m.start() for m in
                   re.finditer(r"_auto_loop_line = _loop_summary_line\(",
                               src)]
    assert len(assignments) == 2, (
        "auto must print its Loop line once on the plan-only path and once "
        "on the run path")
    # the plan-only branch returns before the run-path line can print
    first = assignments[0]
    ret = src.index("return 0", first)
    assert ret < assignments[1], (
        "plan-only auto path falls through to a second Loop line")
    # goal keeps its single dedicated line
    assert src.count("goal_loop_line = _loop_summary_line(") == 1


def test_cli_constrained_fixture_honours_manual_override(project, cfg_file,
                                                         monkeypatch,
                                                         capsys):
    # A small-context fixture that the selector would ratchet to micro_step
    # still honours an explicit --loop override on the CLI surface.
    cfg_file.write_text(cfg_file.read_text(encoding="utf-8")
                        + 'context_tokens = 8192\nmodel = '
                          '"qwen2.5-coder-4b-instruct"\n', encoding="utf-8")
    _ask(project, cfg_file, monkeypatch, "--loop", "deep_refactor")
    err = capsys.readouterr().err
    m = re.search(r"Loop: (\w+) \(([^)]*)\)", err)
    assert m, f"no Loop line in stderr: {err[-300:]!r}"
    assert m.group(1) == "deep_refactor"
    assert "manual override" in m.group(2).lower()