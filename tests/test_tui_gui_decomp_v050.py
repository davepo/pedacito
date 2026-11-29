"""WP-5002C: TUI package decomposition and GUI ES-module views.

The TUI was one 6k-line module; it is now ``pedacito/tui/`` with a re-export
shim. The GUI's 6.6k-line ``app.js`` now imports four native ES modules under
``static/views/`` -- no bundler, no Node, no build step. These tests pin both
contracts in fresh subprocesses and through the real static-file server.
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC = REPO_ROOT / "pedacito" / "gui" / "static"
TUI_DIR = REPO_ROOT / "pedacito" / "tui"


def _run_python(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=False,
        check=False,
        timeout=90,
    )


# --------------------------------------------------------------- TUI package
def test_tui_is_a_package_and_the_monolith_is_gone():
    assert TUI_DIR.is_dir()
    assert (TUI_DIR / "__init__.py").is_file()
    assert not (REPO_ROOT / "pedacito" / "tui.py").exists()
    for name in ("common.py", "diff.py", "input.py", "render.py",
                 "commands.py", "session.py"):
        assert (TUI_DIR / name).is_file(), name


@pytest.mark.parametrize("module", [
    "pedacito.tui",
    "pedacito.tui.common",
    "pedacito.tui.diff",
    "pedacito.tui.input",
    "pedacito.tui.render",
    "pedacito.tui.commands",
    "pedacito.tui.session",
])
def test_submodule_imports_cleanly_in_a_fresh_subprocess(module):
    proc = _run_python(
        "import importlib, json\n"
        f"m = importlib.import_module({module!r})\n"
        "print(json.dumps({'file': getattr(m, '__file__', ''), "
        "'name': m.__name__}))\n"
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["name"] == module


def test_tui_shim_reexports_the_public_and_test_internal_surface():
    code = (
        "import json, pedacito.tui as t\n"
        "required = ['TuiSession', 'run_tui', 'enable_vt_mode', "
        "'parse_escape_sequence', 'HELP_TEXT', 'KEYS_TEXT', "
        "'HELP_TEXT_ES', 'KEYS_TEXT_ES', 'help_text', 'keys_text', "
        "'style_unified_diff_line', 'format_unified_diff', "
        "'fuzzy_rank_picker_candidates', 'extract_at_query', "
        "'_SLASH_COMMANDS', '_TAB_PREFIX', '_KNOWN_KEYS', '_meter', "
        "'_headless_rows', '_windows_key_sequence', '_untrusted_text', "
        "'_ALT_SCREEN_ON', '_ALT_SCREEN_OFF', 'MAX_PROMPT_ROWS', "
        "'loop', 'os', 'servers_mod', 'security', 'themes_mod']\n"
        "missing = [n for n in required if not hasattr(t, n)]\n"
        "print(json.dumps({'missing': missing, 'all_ok': "
        "all(n in t.__all__ for n in t.__all__)}))\n"
    )
    proc = _run_python(code)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["missing"] == []
    assert payload["all_ok"] is True


def test_session_class_is_composed_from_the_split_mixins():
    code = (
        "import json, pedacito.tui as t\n"
        "mro = [c.__name__ for c in t.TuiSession.__mro__]\n"
        "print(json.dumps(mro))\n"
    )
    proc = _run_python(code)
    assert proc.returncode == 0, proc.stderr
    mro = json.loads(proc.stdout)
    for name in ("TuiSession", "InputMixin", "RenderMixin", "CommandsMixin"):
        assert name in mro


def test_tui_submodule_dag_has_no_cycles():
    """Static guard beside the runtime imports: common <- {diff,input,render,
    commands} <- session, with __init__ as the only aggregator."""
    edges: dict[str, set[str]] = {}
    for path in TUI_DIR.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1 \
                    and node.module:
                deps.add(node.module)
            elif isinstance(node, ast.ImportFrom) and node.level == 1:
                deps.update(alias.name for alias in node.names
                            if alias.name in {"common", "diff", "input",
                                              "render", "commands", "session"})
        edges[path.stem] = deps

    seen: set[str] = set()
    active: set[str] = set()

    def visit(name: str) -> None:
        if name in active:
            raise AssertionError(f"circular import through {name}")
        if name in seen:
            return
        active.add(name)
        for dep in edges.get(name, set()):
            visit(dep)
        active.remove(name)
        seen.add(name)

    for name in edges:
        visit(name)


def test_tui_helpers_keep_their_exact_contract():
    code = (
        "import json\n"
        "from pedacito.tui import (parse_escape_sequence, extract_at_query, "
        "fuzzy_rank_picker_candidates, style_unified_diff_line, "
        "format_unified_diff, _windows_key_sequence)\n"
        "cands = [{'kind': 'file', 'value': 'src/app.py', 'label': 'src/app.py'},"
        " {'kind': 'file', 'value': 'README.md', 'label': 'README.md'}]\n"
        "print(json.dumps({\n"
        "  'f3': parse_escape_sequence('\\x1bOR'),\n"
        "  'enter': parse_escape_sequence('\\r'),\n"
        "  'query': extract_at_query('see @app', 8),\n"
        "  'rank': [c['value'] for c in "
        "fuzzy_rank_picker_candidates('app', cands)],\n"
        "  'plain': style_unified_diff_line('+x', color=False),\n"
        "  'diff': format_unified_diff('@@ -1 +1 @@\\n-a\\n+b', color=False),\n"
        "  'win': _windows_key_sequence('='),\n"
        "}))\n"
    )
    proc = _run_python(code)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["f3"] == ["F3", 3]
    assert payload["enter"] == ["ENTER", 1]
    assert payload["query"] == [4, 8, "app"]
    assert payload["rank"] == ["src/app.py"]
    assert payload["plain"] == "+x"
    assert payload["diff"] == ["@@ -1 +1 @@", "-a", "+b"]
    assert payload["win"] == "\x1bOR"


# ------------------------------------------------------------- GUI ES modules
@pytest.mark.parametrize("filename", [
    "chat.js", "plan.js", "review.js", "agents.js",
])
def test_gui_view_modules_are_native_es_modules(filename):
    path = STATIC / "views" / filename
    assert path.is_file()
    src = path.read_text(encoding="utf-8")
    assert "from '../app.js'" in src or "from './" in src
    assert "export {" in src
    assert "window.PDC" not in src           # one shared PDC surface in app.js
    assert not src.startswith("#!") and "require(" not in src
    assert "node_modules" not in src


def test_app_js_imports_every_view_and_keeps_the_page_contract():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for name in ("chat", "plan", "review", "agents"):
        assert f"from './views/{name}.js'" in app
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<script type="module" src="/static/app.js"></script>' in index
    assert (STATIC / "vendor.js").is_file()
    assert (STATIC / "theme.js").is_file()
    assert "const PDC = window.PDC = {};" in app
    assert "PDC.api = " in app and "PDC.modal = " in app


@pytest.mark.parametrize("name", [
    "chat.js", "plan.js", "review.js", "agents.js",
])
def test_gui_server_serves_native_view_modules(gui, name):
    status, headers, body = gui.req("GET", f"/static/views/{name}")
    assert status == 200
    assert headers["Content-Type"].startswith("application/javascript")
    assert b"export {" in body


def test_gui_server_rejects_traversal_through_the_views_directory(gui):
    for path in (
        "/static/views/../../../gui/server.py",
        "/static/views/%2e%2e/%2e%2e/%2e%2e/gui/server.py",
        "/static/../gui/server.py",
    ):
        status, _headers, body = gui.req("GET", path)
        assert status == 404, (path, status)
        assert b"not found" in body


# ``gui`` lives in tests/test_gui.py; importing it registers the fixture.
from test_gui import gui as _shared_gui  # noqa: E402,F401


@pytest.fixture
def gui(_shared_gui):  # noqa: F811  (re-export the shared server fixture)
    return _shared_gui
