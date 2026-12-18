"""WP-9507 slice 07a: canonical Spanish command aliases at parser boundaries."""
from __future__ import annotations

import io
import json

import pytest

from pedacito import cli, i18n
from pedacito import command_aliases as aliases
from pedacito.cli import common as cli_common
from pedacito.cli import dispatch
from pedacito.cli.parser import build_parser
from pedacito.config.schema import Config
from pedacito.tui.session import TuiSession


def test_canonical_alias_map_contract_and_ambiguity_rejection():
    assert dict(aliases.CLI_COMMAND_ALIASES) == {
        "iniciar": "init",
        "preguntar": "ask",
        "modelos": "models",
        "calibrar": "calibrate",
    }
    assert dict(aliases.CLI_NESTED_ALIASES) == {
        "modelos buscar": "models scan",
    }
    assert dict(aliases.CLI_OPTION_ALIASES) == {
        "--ayuda": "--help",
        "--idioma": "--lang",
    }
    assert dict(aliases.TUI_COMMAND_ALIASES) == {
        "/ayuda": "/help",
        "/modelos": "/models",
        "/idioma": "/lang",
        "/salir": "/quit",
    }
    assert aliases.ALIAS_MAP["cli.command"] is aliases.CLI_COMMAND_ALIASES
    assert aliases.ALIAS_MAP["tui.command"] is aliases.TUI_COMMAND_ALIASES

    with pytest.raises(aliases.AmbiguousAliasError):
        aliases._build_alias_map({
            "cli.command": (("iniciar", "init"), ("iniciar", "ask")),
        })


def test_cli_normalizer_covers_pairs_and_preserves_data():
    cases = [
        (["iniciar", "proj"], ["init", "proj"]),
        (["preguntar", ".", "-t", "fix it"], ["ask", ".", "-t", "fix it"]),
        (["modelos", "buscar", "--json"], ["models", "scan", "--json"]),
        (["models", "buscar"], ["models", "scan"]),
        (["modelos", "scan"], ["models", "scan"]),
        (["calibrar", "--quick"], ["calibrate", "--quick"]),
        (["--ayuda"], ["--help"]),
        (["--idioma", "es"], ["--lang", "es"]),
        (["--idioma=es"], ["--lang=es"]),
        (["--idioma", "es", "iniciar", "--json"],
         ["--lang", "es", "init", "--json"]),
    ]
    for argv, expected in cases:
        assert aliases.normalize_cli_argv(argv) == expected

    original = [
        "preguntar", "iniciar", "-t", "iniciar modelos buscar --ayuda",
        "--root", "preguntar", "--", "calibrar", "--ayuda", "--idioma", "es",
    ]
    expected = [
        "ask", "iniciar", "-t", "iniciar modelos buscar --ayuda",
        "--root", "preguntar", "--", "calibrar", "--ayuda", "--idioma", "es",
    ]
    assert aliases.normalize_cli_argv(original) == expected
    assert original[0] == "preguntar"              # input never mutated

    # A separate alias word as an option value or nested option value is data.
    assert aliases.normalize_cli_argv(
        ["preguntar", ".", "-t", "iniciar"]) == [
            "ask", ".", "-t", "iniciar"]
    assert aliases.normalize_cli_argv(
        ["models", "--model", "buscar"]) == [
            "models", "--model", "buscar"]
    # REMAINDER and `--` forwarded commands are never rewritten.
    assert aliases.normalize_cli_argv(
        ["serve", "npm", "--ayuda", "--idioma", "es"]) == [
            "serve", "npm", "--ayuda", "--idioma", "es"]
    assert aliases.normalize_cli_argv(
        ["serve", "--", "npm", "iniciar", "--ayuda"]) == [
            "serve", "--", "npm", "iniciar", "--ayuda"]
    assert aliases.normalize_cli_argv(["serve", "--ayuda"]) == [
        "serve", "--help"]


def test_cli_parser_selects_canonical_handlers_and_rejects_bad_aliases():
    parser = build_parser(lang="en")

    assert parser.parse_args(["iniciar", "proj"]).cmd == "init"
    ask = parser.parse_args(["preguntar", ".", "-t", "hola"])
    assert ask.cmd == "ask" and ask.task == "hola"
    scan = parser.parse_args(["modelos", "buscar", "qwen"])
    assert scan.cmd == "models"
    assert scan.action == "scan" and scan.target == "qwen"
    assert parser.parse_args(["models", "buscar"]).action == "scan"
    assert parser.parse_args(["modelos", "scan"]).action == "scan"
    assert parser.parse_args(["calibrar", "--all"]).cmd == "calibrate"
    assert parser.parse_args(["--idioma", "es", "iniciar"]).lang == "es"
    assert parser.parse_args(["--idioma=es", "iniciar"]).lang == "es"

    for argv in (
        ["buscar"],
        ["modelos", "modelos"],
        ["modelos", "iniciar"],
        ["iniciar", "--definitely-not-an-option"],
    ):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 2


def test_early_language_recognizes_aliases_before_help(monkeypatch, capsys):
    assert dispatch._preparse_lang_light(["--idioma", "es"]) == "es"
    assert dispatch._preparse_lang_light(["--idioma=fr"]) == "fr"
    assert dispatch._preparse_lang_light(["iniciar", "--idioma", "de"]) == "de"
    assert dispatch._preparse_lang_light(["--", "--idioma", "es"]) == "en"
    assert dispatch._preparse_lang_light(["serve", "npm", "--lang", "es"]) == "en"
    assert dispatch._preparse_lang_light(["ask", "-t", "--lang=es"]) == "en"
    assert cli_common._preparse_lang(["--idioma", "es"]) == "es"

    monkeypatch.setenv("PEDACITO_LANG", "es")
    assert dispatch._preparse_lang_light(["--idioma", "en"]) == "en"
    assert dispatch._preparse_lang_light(["init", "--lang", "en"]) == "en"
    monkeypatch.setenv("PEDACITO_LANG", "en")

    with pytest.raises(SystemExit) as exc:
        cli.main(["--idioma", "es", "--ayuda"])
    assert exc.value.code == 0
    assert "asistente de programación" in capsys.readouterr().out

    # Spanish alias under an English locale; English command under Spanish.
    monkeypatch.setenv("PEDACITO_LANG", "en")
    with pytest.raises(SystemExit) as exc:
        cli.main(["iniciar", "--ayuda"])
    assert exc.value.code == 0
    assert "usage: pedacito init" in capsys.readouterr().out

    monkeypatch.setenv("PEDACITO_LANG", "es")
    with pytest.raises(SystemExit) as exc:
        cli.main(["init", "--ayuda"])
    assert exc.value.code == 0
    assert "usage: pedacito init" in capsys.readouterr().out

    i18n.set_current_lang("en")


def test_cli_alias_runs_same_handlers(tmp_path, capsys):
    project = tmp_path / "proj"
    project.mkdir()
    code = cli.main(["iniciar", str(project), "--dry-run", "--json",
                     "--lang", "en"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["root"] == str(project)


def test_tui_alias_dispatch_and_prose_safety(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    session = TuiSession(root, Config(), headless=True, stdout=io.StringIO(),
                         lang="es")
    try:
        assert session.handle_line("/ayuda") is True
        text = "\n".join(line for _kind, line in session.transcript)
        assert "Comandos de Pedacito TUI" in text

        assert session.handle_line("/idioma en") is True
        assert session.lang == "en"
        session.transcript.clear()
        assert session.handle_line("/ayuda") is True
        text = "\n".join(line for _kind, line in session.transcript)
        assert "Pedacito TUI commands" in text

        session.transcript.clear()
        assert session.handle_line("/modelos") is True
        text = "\n".join(line for _kind, line in session.transcript)
        assert "Active model:" in text

        captured: list[str] = []
        monkeypatch.setattr(session, "_route_plain_text", captured.append)
        assert session.handle_line("por favor /salir ahora") is True
        assert captured == ["por favor /salir ahora"]
        assert session.handle_line("/AYUDA") is True
        assert session.handle_line("/desconocido") is True
        assert session.handle_line("/salir") is False
    finally:
        session.close()
    i18n.set_current_lang("en")


def test_tui_resolver_all_pairs_case_insensitive_and_unknown():
    for alias, canonical in aliases.TUI_COMMAND_ALIASES.items():
        assert aliases.resolve_tui_command(alias) == canonical
        assert aliases.resolve_tui_command(alias.upper()) == canonical
        assert aliases.resolve_tui_command(alias.lstrip("/")) == canonical
    assert aliases.resolve_tui_command("/nope") == "/nope"
