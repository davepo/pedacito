"""WP-9507: Spanish aliases stay discoverable in either interface language."""
import io

import pytest

from pedacito import i18n
from pedacito.cli.parser import build_parser
from pedacito.command_aliases import ALIAS_PAIRS, TUI_COMMAND_ALIASES
from pedacito.config.schema import Config
from pedacito.tui import TuiSession, help_text


@pytest.fixture(autouse=True)
def restore_language():
    previous = i18n.get_current_lang()
    yield
    i18n.set_current_lang(previous)


@pytest.mark.parametrize(("lang", "title"), [
    ("en", "Spanish aliases"), ("es", "Alias en español"),
])
def test_help_pairs_are_visible_on_the_right_surface(lang, title):
    cli = build_parser(lang).format_help()
    tui = help_text(lang)
    assert title in cli and title in tui
    for surface, alias, target in ALIAS_PAIRS:
        pair = f"{alias} = {target}"
        visible, other = (cli, tui) if surface.startswith("cli.") else (tui, cli)
        assert pair in visible
        assert pair not in other


def test_nested_alias_help_is_scoped(capsys):
    parser = build_parser("es")
    for cmd in ("modelos", "preguntar"):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args([cmd, "--ayuda"])
        assert exc.value.code == 0
        text = " ".join(capsys.readouterr().out.split())
        assert "--ayuda = --help" in text
        assert ("modelos buscar = models scan" in text) == (cmd == "modelos")


@pytest.mark.parametrize("lang", ["en", "es"])
def test_popup_and_tab_keep_alias_spelling(tmp_path, lang):
    session = TuiSession(tmp_path, Config(), headless=True,
                         stdout=io.StringIO(), lang=lang)
    try:
        for alias, target in TUI_COMMAND_ALIASES.items():
            session.input_buf = alias[:-1]
            session.cursor_pos = len(session.input_buf)
            session._sync_slash_popup()
            assert session.slash_popup_items == [alias]
            session._complete()
            assert session.input_buf == alias + " "
            assert target in session._collect_slash_commands()
    finally:
        session.close()
