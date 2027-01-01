"""WP-5100: v0.5.0 dogfood stabilization regression suite (BUG-001..BUG-015).

Every test is local and deterministic: no model server, network, Node or LSP is
required. Each bug from the v0.5.0 dogfood audit gets a targeted guard so the
fix cannot silently regress.
"""
from __future__ import annotations

import io
import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, cli, diagnostics, how, i18n  # noqa: E402
from pedacito import loop, memory, scaffold, tools, verify  # noqa: E402
from pedacito import edits as edits_mod  # noqa: E402
from pedacito.codemod import CodemodRequest, apply, preview  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.loop import orchestrator  # noqa: E402
from pedacito.tui import common as tui_common  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"


def _w(root: Path, name: str, text: str) -> Path:
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="")
    return p


# ---------------------------------------------------------------------------
# BUG-001: checkout excludes byte-identical files from "restored" lines
# ---------------------------------------------------------------------------
def test_checkout_reports_only_changed_files_and_folds_unchanged(tmp_path,
                                                                 capsys):
    root = tmp_path / "proj"
    root.mkdir()
    for i in range(6):
        _w(root, f"f{i}.py", f"VALUE = {i}\n")
    base = checkpoints.create_checkpoint(root, "base")
    _w(root, "f0.py", "VALUE = 99\n")
    checkpoints.create_checkpoint(root, "the run")

    code = cli.main(["checkout", base["id"], "--root", str(root)])
    err = capsys.readouterr().err
    assert code == 0
    assert (root / "f0.py").read_text(encoding="utf-8") == "VALUE = 0\n"
    assert err.count("restored f0.py") == 1
    assert "restored f1.py" not in err
    assert "unchanged f1.py" not in err
    assert "1 file(s) restored" in err
    assert "5 unchanged" in err
    assert "head is now" in err


# ---------------------------------------------------------------------------
# BUG-002: coverage / required-literal matcher respects disk state
# ---------------------------------------------------------------------------
def test_insertion_literal_already_on_disk_is_not_missing(tmp_path):
    _w(tmp_path, "index.html", "<p>Hello world</p>\n")
    task = ('Add the tagline "Hello world" to index.html. '
            'Then add the heading "Welcome" to index.html.')
    # No edit touched the file: "Hello world" is already on disk, "Welcome" is not.
    found = verify.check_coverage(task, "done", [], root=tmp_path)
    msgs = [f.message for f in found]
    assert not any("Hello world" in m for m in msgs)
    assert any("Welcome" in m for m in msgs)
    seeds = verify.coverage_seeds(task, "done", [], root=tmp_path)
    assert not any("Hello world" in " ".join(r.literals) for r in seeds)
    # Without root the old behaviour stands: both literals look missing.
    blind = verify.check_coverage(task, "done", [])
    assert any("Hello world" in f.message for f in blind)


def test_already_implemented_tests_on_disk_are_addressed(tmp_path):
    _w(tmp_path, "test_parser.py", "def test_parser():\n    assert True\n")
    _w(tmp_path, "index.html", "<p>hi</p>\n")
    task = ('Add unit tests for the parser to test_parser.py. '
            'Then add the heading "Welcome" to index.html.')
    found = verify.check_coverage(task, "done", [], root=tmp_path)
    msgs = [f.message for f in found]
    assert not any("test_parser.py" in m for m in msgs)
    assert any("Welcome" in m for m in msgs)


def test_literal_matcher_normalizes_quotes_and_whitespace():
    # Curly apostrophe on the page, straight quote in the clause.
    assert verify._literal_in("Here\u2019s a bit about me",
                              "Here's a bit about me")
    # Collapsed whitespace.
    assert verify._literal_in("Hello   world", "Hello world")
    # Content words still must match exactly (insertion stays exact).
    assert not verify._literal_in("Consultant, builder, and lifelong tinkerer.",
                                  "Consultant, builder, lifelong tinker")


# ---------------------------------------------------------------------------
# BUG-003: ask --json verify_passed null + additive tests_status
# ---------------------------------------------------------------------------
def test_tests_status_verdicts():
    assert cli._tests_status(None) == "not_run"
    assert cli._tests_status(types.SimpleNamespace(tests_ok=None)) == "not_run"
    assert cli._tests_status(types.SimpleNamespace(tests_ok=True)) == "passed"
    assert cli._tests_status(types.SimpleNamespace(
        tests_ok=False, tests_preexisting_only=False)) == "failed"
    assert cli._tests_status(types.SimpleNamespace(
        tests_ok=False, tests_preexisting_only=True)) == "preexisting_only"


def test_ask_json_report_carries_tests_status_and_null_verify():
    cfg = Config()
    report = cli._ask_json_report(cfg, {}, ok=True, files_changed=[],
                                  diff="", verify_passed=None,
                                  tests_status="preexisting_only")
    assert report["verify_passed"] is None
    assert report["tests_status"] == "preexisting_only"
    assert report["ok"] is True


class _StubClient:
    """The gather/answer subset the ask pipeline uses, with usage records."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.actions = 0
        self.calls = 0
        self.stream_truncated = False
        self.reply = ("Raised the limit.\n\n--- FILE: app.py\n"
                      "<<<<<<< SEARCH\nLIMIT = 10\n=======\n"
                      "LIMIT = 25\n>>>>>>> REPLACE\n")
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0, "reasoning_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "seconds": 0.0, "cost": 0.0}

    def check(self, warn=True):
        return ""

    def warmup(self):
        return None

    def cancel(self):
        return None

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        from pedacito import events
        action = ({"action": "read", "file": "app.py", "pattern": "",
                   "symbol": "", "start": 1, "end": 200, "content": "",
                   "reasoning": "read it"} if self.actions == 0 else
                  {"action": "done", "file": "", "pattern": "", "symbol": "",
                   "start": 0, "end": 0, "content": "", "reasoning": "done"})
        self.actions += 1
        self._record(events, "gather")
        return action

    def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
        from pedacito import events
        self._record(events, "answer")
        return self.reply

    def _record(self, events, site):
        self.calls += 1
        rec = {"site": site, "prompt_tokens": 100, "completion_tokens": 20,
               "total_tokens": 120, "reasoning_tokens": 0, "cached_tokens": 0,
               "cache_write_tokens": 0, "seconds": 0.25, "tok_per_sec": 80.0,
               "cost": 0.0, "model": self.cfg.model,
               "provider": "stub-provider", "finish": "stop"}
        events.note_call(rec)
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += 100
        self.stats["completion_tokens"] += 20
        self.stats["total_tokens"] += 120
        self.stats["seconds"] += 0.25


def test_verify_passed_null_when_no_verify_cmd_ran_even_if_tests_red(
        tmp_path, monkeypatch, capsys):
    from pedacito import index as index_mod
    proj = tmp_path / "proj"
    proj.mkdir()
    _w(proj, "app.py", "LIMIT = 10\n")
    cfg_file = tmp_path / "user.toml"
    cfg_file.write_text('vram_gb = 8\nrefresh_summaries = 0\n'
                        'log_sessions = false\nshow_telemetry = false\n',
                        encoding="utf-8")
    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "stub-model"
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False,
                          root=proj)
    monkeypatch.setattr(cli, "LLMClient", lambda run_cfg: _StubClient(run_cfg))
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    # The impacted-test verdict is red, but NO --verify-cmd ran: verify_passed
    # must be null (not false) beside ok:true; tests_status carries the verdict.
    monkeypatch.setattr(cli, "_ask_verify_outcome",
                        lambda *a, **k: (False, False))
    code = cli.main(["ask", str(proj), "-t", "raise LIMIT to 25", "--config",
                     str(cfg_file), "--model", "stub-model",
                     "--url", "http://127.0.0.1:9/v1", "--apply", "--json"])
    out = capsys.readouterr().out
    obj = json.loads([ln for ln in out.splitlines() if ln.strip()][0])
    assert code == 0
    assert obj["verify_passed"] is None
    assert "tests_status" in obj


# ---------------------------------------------------------------------------
# BUG-004: add_import inserts into the I001 group alphabetically
# ---------------------------------------------------------------------------
def test_add_import_stdlib_group_alphabetical(tmp_path):
    _w(tmp_path, "app.py", "import sys\n\nimport requests\n\nx = 1\n")
    res = apply(tmp_path, CodemodRequest("add_import", "app.py", "",
                                         {"module": "os"}))
    assert res.ok, res.error
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == (
        "import os\nimport sys\n\nimport requests\n\nx = 1\n")


def test_add_import_creates_stdlib_group_before_third_party(tmp_path):
    _w(tmp_path, "app.py", "import requests\n\nx = 1\n")
    res = apply(tmp_path, CodemodRequest("add_import", "app.py", "",
                                         {"module": "os"}))
    assert res.ok, res.error
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == (
        "import os\n\nimport requests\n\nx = 1\n")


def test_add_import_creates_third_party_group_after_stdlib(tmp_path):
    _w(tmp_path, "app.py", "import os\n\nx = 1\n")
    res = apply(tmp_path, CodemodRequest("add_import", "app.py", "",
                                         {"module": "requests"}))
    assert res.ok, res.error
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == (
        "import os\n\nimport requests\n\nx = 1\n")


# ---------------------------------------------------------------------------
# BUG-005: post-edit lint uses the same ruff selection as diagnose
# ---------------------------------------------------------------------------
def test_ruff_argv_is_project_configured_and_shared():
    argv = diagnostics._ruff_check_argv(["a.py"])
    assert argv == ["ruff", "check", "--output-format", "concise", "a.py"]
    assert "--select" not in argv and "--isolated" not in argv
    quiet = diagnostics._ruff_check_argv(["a.py"], quiet=True)
    assert quiet == ["ruff", "check", "--quiet", "--output-format",
                     "concise", "a.py"]
    assert "--select" not in quiet and "--isolated" not in quiet


def test_post_edit_lint_runs_project_ruff_not_an_isolated_subset(tmp_path,
                                                                monkeypatch):
    _w(tmp_path, "app.py", "import os\n")
    captured = {}

    def fake_run(argv, **kw):
        captured["argv"] = argv
        return 1, "app.py:1:1: F401 `os` imported but unused", "ok", 0.0

    monkeypatch.setattr(diagnostics, "_which",
                        lambda name, environment=None: name == "ruff")
    monkeypatch.setattr(diagnostics.proc, "run", fake_run)
    found = diagnostics.quick_findings(tmp_path, ["app.py"])
    assert found["app.py"] == ["app.py:1:1: F401 `os` imported but unused"]
    assert "--select" not in captured["argv"]
    assert "--isolated" not in captured["argv"]


# ---------------------------------------------------------------------------
# BUG-006: one reconciled edit-result line per file
# ---------------------------------------------------------------------------
def test_report_dedups_contradictory_lines_per_file(capsys):
    results = [edits_mod.Result(False, "foo.py", "search block not found"),
               edits_mod.Result(True, "foo.py", "applied 1 block(s)"),
               edits_mod.Result(True, "bar.py", "applied 1 block(s)")]
    loop._report(results, dry_run=False)
    err = capsys.readouterr().err
    # WP-91000: a mixed batch is reported honestly -- the failed block is
    # never hidden behind an "[ok ]" line and the old "reconciled" jargon is
    # gone; the single grouped line now reads "failed N of M block(s)".
    foo_lines = [line for line in err.splitlines() if "foo.py" in line]
    assert len(foo_lines) == 1
    assert foo_lines[0].startswith("[FAIL]")
    assert "failed 1 of 2 block(s)" in foo_lines[0]
    assert "reconciled" not in err.lower()
    assert "bar.py" in err


def test_report_single_result_file_keeps_its_line(capsys):
    loop._report([edits_mod.Result(True, "solo.py", "applied 1 block(s)")],
                 dry_run=False)
    err = capsys.readouterr().err
    assert "[ok ] solo.py: applied 1 block(s)" in err


# ---------------------------------------------------------------------------
# BUG-007: smoke label reports exit code vs real timeout
# ---------------------------------------------------------------------------
def test_smoke_check_label_distinguishes_exit_from_timeout():
    assert scaffold._smoke_check_label("(exit 0)", 20) == (
        "smoke run: python main.py (exit 0)")
    assert scaffold._smoke_check_label("boom\n(exit 1)", 20) == (
        "smoke run: python main.py (exit 1)")
    assert scaffold._smoke_check_label(
        "(still running after 20s -- treated as started)", 20) == (
        "smoke run: python main.py (timed out after 20s = started)")
    assert scaffold._smoke_check_label(
        "(could not run main.py: nope)", 20) == (
        "smoke run: python main.py (could not run)")


def test_smoke_run_carries_the_real_exit_code(tmp_path):
    _w(tmp_path, "main.py", "raise SystemExit('boom')\n")
    ok, out = scaffold.smoke_run(tmp_path, "main.py", timeout=10)
    assert not ok
    assert "(exit 1)" in out
    assert "boom" in out


# ---------------------------------------------------------------------------
# BUG-008: Complex/Auto tally surfaces unverified (gate RED)
# ---------------------------------------------------------------------------
def test_auto_finish_tally_surfaces_unverified():
    tally = orchestrator._auto_finish_tally(8, 2, 0, 0, False)
    assert "8 task(s) done" in tally
    assert "2 unverified (gate RED)" in tally
    assert "0 failed" in tally
    clean = orchestrator._auto_finish_tally(8, 0, 0, 0, False)
    assert "unverified" not in clean
    assert "8 task(s) done, 0 failed" in clean


# ---------------------------------------------------------------------------
# BUG-009: codemod --file outside CWD gets an actionable project-root hint
# ---------------------------------------------------------------------------
def test_codemod_absolute_file_outside_root_explains_project_arg(tmp_path):
    outside = tmp_path.parent / "other_repo_app.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    res = preview(tmp_path, CodemodRequest("add_import", str(outside), "",
                                           {"module": "os"}))
    assert not res.ok
    assert "absolute path outside" in res.error
    assert "project root" in res.error
    assert "PROJECT" in res.error
    assert str(tmp_path) in res.error or tmp_path.as_posix() in res.error


def test_codemod_relative_traversal_still_refuses_normally(tmp_path):
    outside = tmp_path.parent / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    res = preview(tmp_path, CodemodRequest("add_import", "../outside.py", "",
                                           {"module": "os"}))
    assert not res.ok
    assert "traversal" in res.error or "escapes" in res.error


# ---------------------------------------------------------------------------
# BUG-010: Spanish fragments, cp1252 arrow fallback, save_user_language log
# ---------------------------------------------------------------------------
def test_safe_glyph_falls_back_on_cp1252(monkeypatch):
    monkeypatch.setattr(tui_common.sys, "stdout",
                        types.SimpleNamespace(encoding="utf-8"))
    assert tui_common._safe_glyph("\u2192", "->") == "\u2192"
    monkeypatch.setattr(tui_common.sys, "stdout",
                        types.SimpleNamespace(encoding="cp1252"))
    assert tui_common._safe_glyph("\u2192", "->") == "->"
    assert tui_common._safe_glyph("\u21b3", "+->") == "+->"


def test_spanish_scout_badges_are_translated():
    es = json.loads((LOCALES / "es.json").read_text(encoding="utf-8"))
    for key in ("tui.header.scout", "gui.scout", "gui.tele.scout",
                "settings.pair.scout"):
        assert es[key] == "Explorador", key


def test_new_locale_keys_have_parity():
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    es = json.loads((LOCALES / "es.json").read_text(encoding="utf-8"))
    for key in ("tui.lang_save_failed", "tui.security.send_prompt"):
        assert key in en and key in es
    assert "{error}" in en["tui.lang_save_failed"]
    assert "{error}" in es["tui.lang_save_failed"]


def test_save_user_language_oserror_is_logged(tmp_path, monkeypatch):
    from pedacito.tui.session import TuiSession

    def boom(code):
        raise OSError("read-only state dir")

    monkeypatch.setattr(i18n, "save_user_language", boom)
    session = TuiSession(tmp_path, Config(), headless=True,
                         stdout=io.StringIO())
    try:
        session._set_lang("en")
        text = "\n".join(line for _kind, line in session.transcript)
        assert "Could not save" in text
        assert "read-only state dir" in text
    finally:
        session.close()


# ---------------------------------------------------------------------------
# BUG-012: how corpus is disk-cached under USER_STATE_DIR
# ---------------------------------------------------------------------------
def test_cached_corpus_reuses_the_disk_cache(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    docs_root = tmp_path / "docs_root"
    docs_root.mkdir()
    readme = docs_root / "README.md"
    readme.write_text("# Pedacito\nSample help text.\n", encoding="utf-8")
    monkeypatch.setattr(how, "USER_STATE_DIR", state_dir)
    calls = {"n": 0}
    sample = how.chunk_reference("README.md", readme)

    def counting(root=None, lang="en"):
        calls["n"] += 1
        return list(sample)

    monkeypatch.setattr(how, "build_corpus", counting)
    first = how.cached_corpus(docs_root=docs_root, lang="en")
    assert calls["n"] == 1
    assert (state_dir / "how_corpus_en.json").is_file()
    second = how.cached_corpus(docs_root=docs_root, lang="en")
    assert calls["n"] == 1                 # served from cache, no rebuild
    assert len(second) == len(first)


def test_cached_corpus_tolerates_read_only_state_dir(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    docs_root = tmp_path / "docs_root"
    docs_root.mkdir()
    readme = docs_root / "README.md"
    readme.write_text("# Pedacito\nSample help text.\n", encoding="utf-8")
    monkeypatch.setattr(how, "USER_STATE_DIR", state_dir)
    sample = how.chunk_reference("README.md", readme)
    monkeypatch.setattr(how, "build_corpus", lambda root=None, lang="en": list(sample))

    def ro(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(how.fileio, "write_bytes", ro)
    chunks = how.cached_corpus(docs_root=docs_root, lang="en")  # must not raise
    assert chunks


# ---------------------------------------------------------------------------
# BUG-013: [auto-fit] banner only on model-run commands
# ---------------------------------------------------------------------------
def test_auto_fit_allowlist_quiets_non_run_commands():
    assert "ask" in cli._MODEL_RUN_COMMANDS
    for cmd in ("diagnose", "how", "checkpoints", "codemod", "plan"):
        assert cmd not in cli._MODEL_RUN_COMMANDS
        assert cmd in cli._NON_MODEL_COMMANDS


def test_non_model_commands_do_not_verbose_auto_fit(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "load_config", lambda **kw: Config())
    monkeypatch.setattr(cli, "auto_fit",
                        lambda cfg, verbose=True: calls.append(verbose) or [])
    monkeypatch.setattr(cli.modelcard, "apply", lambda cfg: None)
    args = types.SimpleNamespace(
        cmd="diagnose", root=str(tmp_path), project=None, config=None,
        profile=None, lang=None, safe_mode=False, json=False, jsonl=False,
        rpc=False)
    cli._config(args)
    assert calls == [False]


# ---------------------------------------------------------------------------
# BUG-014: checkpoints render a readable DAG with ASCII fallback
# ---------------------------------------------------------------------------
def test_checkpoints_render_tree_with_head_and_parent(tmp_path):
    _w(tmp_path, "a.py", "A = 1\n")
    checkpoints.create_checkpoint(tmp_path, "base")
    _w(tmp_path, "a.py", "A = 2\n")
    checkpoints.create_checkpoint(tmp_path, "second")
    text = checkpoints.render_list(tmp_path)
    assert "Checkpoints for" in text
    assert "<-" in text                    # parent link visible
    assert "second" in text


def test_checkpoints_tree_caps_indent_without_hiding_deep_labels(tmp_path):
    _w(tmp_path, "a.py", "A = 0\n")
    for i in range(7):
        _w(tmp_path, "a.py", f"A = {i + 1}\n")
        checkpoints.create_checkpoint(tmp_path, f"depth label {i + 1}")
    text = checkpoints.render_list(tmp_path)
    assert all(f"depth label {i}" in text for i in range(1, 8))
    assert "... " in text


def test_checkpoints_ascii_fallback(monkeypatch, tmp_path):
    _w(tmp_path, "a.py", "A = 1\n")
    checkpoints.create_checkpoint(tmp_path, "base")
    _w(tmp_path, "a.py", "A = 2\n")
    checkpoints.create_checkpoint(tmp_path, "second")
    monkeypatch.setattr(checkpoints, "_stdout_supports_unicode",
                        lambda: False)
    text = checkpoints.render_list(tmp_path)
    assert "\\--" in text or "|--" in text
    assert "\u2514" not in text and "\u251c" not in text
    assert "*" in text                     # ASCII head marker


def test_stdout_supports_unicode_detects_cp1252(monkeypatch):
    monkeypatch.setattr(checkpoints.sys, "stdout",
                        types.SimpleNamespace(encoding="cp1252"))
    assert checkpoints._stdout_supports_unicode() is False
    monkeypatch.setattr(checkpoints.sys, "stdout",
                        types.SimpleNamespace(encoding="utf-8"))
    assert checkpoints._stdout_supports_unicode() is True


# ---------------------------------------------------------------------------
# BUG-015: run stays exposed during Complex sub-tasks with allow_shell
# ---------------------------------------------------------------------------
def test_run_kept_for_complex_subtask_with_allow_shell(tmp_path):
    cfg = Config()
    cfg._root = str(tmp_path)
    cfg._task_text = "polish the parser"   # no run/verify trigger word
    cfg.allow_shell = True
    for _ in range(10):
        memory.begin_tool_task(tmp_path, cfg)
    enum = tools.schema_for(cfg)["properties"]["action"]["enum"]
    assert "run" not in enum               # stale + untriggered -> pruned
    cfg._auto_step = 1                     # Complex/Auto sub-task marker
    enum = tools.schema_for(cfg)["properties"]["action"]["enum"]
    assert "run" in enum                   # BUG-015: keep run exposed


def test_run_kept_when_task_names_verification(tmp_path):
    cfg = Config()
    cfg._root = str(tmp_path)
    cfg._task_text = "verify the parser handles empty input"
    cfg.allow_shell = True
    for _ in range(10):
        memory.begin_tool_task(tmp_path, cfg)
    enum = tools.schema_for(cfg)["properties"]["action"]["enum"]
    assert "run" in enum
