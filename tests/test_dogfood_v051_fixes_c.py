"""Regression coverage for v0.5.1 dogfood Batch C (BUG-5103, 5113-5116, 5120)."""
from __future__ import annotations

import json
import sys
import types
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, cli, how, i18n, sessions  # noqa: E402
from pedacito.chunker import Chunk  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.tui.render import RenderMixin  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def test_ask_json_tests_status_prefers_explicit_verify_outcome():
    red_tests = types.SimpleNamespace(
        tests_ok=False, tests_preexisting_only=False)
    green_tests = types.SimpleNamespace(tests_ok=True)

    assert cli._tests_status(red_tests, True, True) == "passed"
    assert cli._tests_status(green_tests, False, True) == "failed"
    assert cli._tests_status(None, False, True) == "failed"
    assert cli._tests_status(red_tests) == "failed"
    assert cli._tests_status(None) == "not_run"


def test_how_cli_reads_disk_corpus_and_skips_synthesis_on_cache_hit(
        tmp_path, monkeypatch, capsys):
    calls = {}
    chunk = Chunk("README.md", "help", "module", 1, 1)

    monkeypatch.setattr(how, "config_from_args", lambda *a, **k: Config())
    monkeypatch.setattr(
        how, "cached_corpus",
        lambda **kw: ([chunk], True))

    def answer(question, *, cfg, use_model, lang):
        calls.update(question=question, use_model=use_model, lang=lang)
        return {"model_error": "", "used_model": False, "answer": "Reference"}

    monkeypatch.setattr(how, "answer_structured", answer)
    args = types.SimpleNamespace(
        offline=False, no_model=False, fast=False, config=None, profile=None,
        url=None, api_key=None, model=None, vram_gb=None, lang="en",
        json=False, safe_mode=False, question=["session"], question_opt=None)

    assert how.run_cli(args) == 0
    assert calls == {"question": "session", "use_model": False, "lang": "en"}
    assert "Reference" in capsys.readouterr().out


def test_how_offline_mode_uses_cards_without_a_model_warning(
        monkeypatch, capsys):
    calls = []
    chunk = Chunk("README.md", "help", "module", 1, 1)
    monkeypatch.setattr(how, "config_from_args", lambda *a, **k: Config())
    monkeypatch.setattr(how, "cached_corpus", lambda **kw: ([chunk], False))
    monkeypatch.setattr(
        how, "answer_structured",
        lambda question, **kw: (
            calls.append(kw["use_model"])
            or {"model_error": "", "used_model": False, "answer": "Cards"}))
    args = types.SimpleNamespace(
        offline=True, no_model=False, fast=False, config=None, profile=None,
        url=None, api_key=None, model=None, vram_gb=None, lang="en",
        json=False, safe_mode=False, question=["how"], question_opt=None)

    assert how.run_cli(args) == 0
    out = capsys.readouterr()
    assert calls == [False]
    assert "Cards" in out.out
    assert "model synthesis skipped" not in out.err


def test_how_cache_hit_is_persisted_and_short_timeout_falls_back(
        tmp_path, monkeypatch):
    monkeypatch.setattr(how, "USER_STATE_DIR", tmp_path)
    monkeypatch.setattr(how, "_corpus_fingerprint", lambda root, lang: "stable")
    calls = {"build": 0}
    chunk = Chunk("README.md", "help", "module", 1, 1)

    def build(*args, **kwargs):
        calls["build"] += 1
        return [chunk]

    monkeypatch.setattr(how, "build_corpus", build)
    first, first_hit = how.cached_corpus(lang="en", with_cache_hit=True)
    second, second_hit = how.cached_corpus(lang="en", with_cache_hit=True)
    assert first == second == [chunk]
    assert first_hit is False
    assert second_hit is True
    assert calls["build"] == 1
    assert (tmp_path / "how_corpus_en.json").is_file()

    cfg = Config()
    cfg.timeout = 3.5

    class TimeoutClient:
        def chat(self, *args, **kwargs):
            raise TimeoutError("request timed out")

    result = how.answer_structured(
        "how do I use session history?", cfg=cfg, use_model=True,
        client=TimeoutClient())
    assert result["used_model"] is False
    assert result["answer"] == result["reference_answer"]
    assert "3.5s" in result["model_error"]
    assert "20s" in result["model_error"]


@pytest.mark.parametrize(
    ("configured_timeout", "expected_timeout", "expected_warning"),
    [(600.0, 20.0, "20s (the help synthesis cap)"),
     (4.0, 4.0, "4s (configured timeout; help synthesis cap is 20s)")])
def test_how_synthesis_timeout_reports_the_effective_cap(
        monkeypatch, configured_timeout, expected_timeout, expected_warning):
    cfg = Config()
    cfg.timeout = configured_timeout
    cfg.model = "stub-model"
    captured = {}

    class TimeoutClient:
        def chat(self, *args, **kwargs):
            raise how.LLMError(
                "The server did not answer within 20s "
                "(`timeout` in your config is 600s).")

    def make_client(fast_cfg):
        captured["timeout"] = fast_cfg.timeout
        return TimeoutClient()

    monkeypatch.setattr(how, "_server_models", lambda _cfg: ["stub-model"])
    monkeypatch.setattr(how, "LLMClient", make_client)
    answer, warning = how._model_synthesis("question", {}, cfg)
    assert answer == ""
    assert captured["timeout"] == expected_timeout
    assert expected_warning in warning
    if configured_timeout == 600.0:
        assert "600s" not in warning


def test_spanish_help_descriptions_and_tree_options_are_localized():
    original = i18n.get_current_lang()
    try:
        parser = cli.build_parser(lang="es")
        top_help = parser.format_help()
        for phrase in ("restaurar", "puntos de control",
                       "comprobador de tipos", "estimar el costo"):
            assert phrase in top_help

        tree_parser = parser._subparsers._group_actions[0].choices["tree"]
        tree_help = tree_parser.format_help()
        assert "raíz del proyecto" in tree_help
        assert "mostrar una sesión" in tree_help
        assert "conectores de árbol solo ASCII" in tree_help
        assert "show one session" not in tree_help
    finally:
        i18n.set_current_lang(original)


def test_tui_telemetry_translates_in_out_but_preserves_english():
    class Renderer(RenderMixin):
        def __init__(self, lang):
            self.lang = lang
            self.cfg = types.SimpleNamespace(context_tokens=0)
            self.client = None
            self._event_prompt = 0
            self._event_completion = 0
            self._event_session_prompt = 0
            self._event_session_completion = 0
            self._event_cached = 0
            self._event_speed = 0.0
            self._event_cost = 0.0
            self._event_active = ""
            self._context_override = None
            self._control_remote = ""
            self.folds = 0

        def _size(self):
            return 120, 24

        def _style(self, value, *args, **kwargs):
            return value

    english = "\n".join(Renderer("en").telemetry_lines(120))
    spanish = "\n".join(Renderer("es").telemetry_lines(120))
    assert "Turn: +0 in / +0 out" in english
    assert "Session: 0 in / 0 out" in english
    assert "Turno: +0 ent / +0 sal" in spanish
    assert "Sesión: 0 ent / 0 sal" in spanish


def test_ask_verify_is_an_explicit_alias_not_an_ambiguous_prefix():
    args = cli.build_parser().parse_args([
        "ask", ".", "-t", "run tests", "--apply", "--verify",
        "python -m pytest -q"])
    assert args.verify_cmd == "python -m pytest -q"
    assert args.verify_dom is False


def test_checkpoint_dag_caps_depth_and_resets_depth_for_limit_window(
        tmp_path, monkeypatch):
    _write(tmp_path / "app.py", "VALUE = 0\n")
    for value in range(9):
        _write(tmp_path / "app.py", f"VALUE = {value + 1}\n")
        checkpoints.create_checkpoint(tmp_path, f"step {value + 1}")
    monkeypatch.setattr(checkpoints, "_stdout_supports_unicode", lambda: False)

    full = checkpoints.render_list(tmp_path)
    assert "... " in full
    marker_columns = [
        line.index("*") if "*" in line else line.index("o")
        for line in full.splitlines()
        if ("* cp_" in line or "o cp_" in line)
    ]
    assert marker_columns
    assert max(marker_columns) <= 20

    window = checkpoints.render_list(tmp_path, limit=4)
    checkpoint_lines = [
        line for line in window.splitlines()
        if " cp_" in line and ("* cp_" in line or "o cp_" in line)
    ]
    assert len(checkpoint_lines) == 4
    # The oldest visible checkpoint starts a new visual tree even though its
    # real parent is outside the --limit window.
    first_marker = (checkpoint_lines[0].index("*")
                    if "*" in checkpoint_lines[0]
                    else checkpoint_lines[0].index("o"))
    assert first_marker == 0


def test_history_human_timestamps_are_local_but_json_is_unchanged(
        tmp_path, capsys):
    project = tmp_path / "project"
    project.mkdir()
    sessions.session_dir(project).mkdir(parents=True, exist_ok=True)
    _write(sessions.session_dir(project) / "20260102-030405.md",
           "# Session\n\n**Task:** timestamp formatting test\n")

    assert cli.main(["history", str(project)]) == 0
    human = capsys.readouterr().out
    expected = datetime.strptime(
        "20260102-030405", "%Y%m%d-%H%M%S").astimezone().strftime(
            "%Y-%m-%d %H:%M:%S %z")
    assert expected in human

    assert cli.main(["history", str(project), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    session_row = next(row for row in payload["timeline"]
                       if row["kind"] == "session")
    assert session_row["time"] == "20260102-030405"
