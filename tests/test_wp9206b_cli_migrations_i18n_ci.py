"""WP-9206-B real-boundary regression tests for CLI/session/migration/i18n/CI polish.

Covers:
1. `pdc history` / `pdc export` over unified SessionStore alongside legacy logs.
2. Unknown user TOML keys preserved through `config --upgrade` and load.
3. 0o700 permissions on migration backups/ and staging/ intermediates.
4. `pdc pr --dry-run --json` emits valid machine-readable JSON.
5. `pdc lsp` returns nonzero on errors and timeouts.
6. `.pedacito/commands/*.md` loaded in TUI and `$ARGUMENTS` expanded in GUI.
7. Bare non-TTY `pdc` suppresses the stray telemetry line.
8. `pdc diagnose` resolves venv sibling-bin linters without PATH.
9. Spanish `Planea…` plan-intent routing and `pdc how --lang es` localization.
10. GitHub Actions workflows use Node.js 24 native action majors.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import (  # noqa: E402
    cli,
    config as config_mod,
    intent_router,
    lsp,
    migrations,
    session_store,
)
from pedacito.config import Config, ConfigError  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: E402,F401


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------
# 1. history / export over SessionStore + legacy markdown logs
# ---------------------------------------------------------------------------

def test_history_and_export_read_unified_session_store_alongside_legacy(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    legacy_dir = root / ".pedacito" / "sessions"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "20240101-000000.md").write_text(
        "# 20240101-000000\n\n**Task:** legacy task\n\n## Response\n\nold\n",
        encoding="utf-8")

    secret = "ghp_1a2B3c4D5e6F7g8H9i0J1k2L3m4N5o6P7q8R"
    with session_store.SessionStore(root) as store:
        active = store.create_session(title="Fix calc helper", mode="tui")
        store.append_turn(active.session_id, "user", "please fix calc helper")
        store.append_turn(active.session_id, "assistant",
                          f"done calc with token {secret}", model="test-model",
                          tokens_in=120, tokens_out=30, cost_usd=0.012)
        archived = store.create_session(title="Old archived candidate",
                                        mode="gui")
        store.append_turn(archived.session_id, "user", "old work")
        store.set_archived(archived.session_id, True)
        # Keep the active session newest/latest for `export last`.
        store.set_archived(active.session_id, False)

    rc, out, err = _run_cli(["history", str(root), "--json"])
    assert rc == 0, err
    payload = json.loads(out)
    ids = [row["id"] for row in payload["timeline"]]
    assert active.session_id in ids
    assert archived.session_id in ids
    assert "20240101-000000.md" in ids
    assert payload["totals"]["prompt_tokens"] == 120
    assert payload["totals"]["completion_tokens"] == 30
    assert payload["totals"]["cost"] == pytest.approx(0.012)
    assert payload["totals"]["calls"] >= 1
    assert "test-model" in payload["totals"]["models"]
    assert secret not in out

    rc, out, err = _run_cli(["history", str(root), "--search", "calc"])
    assert rc == 0, err
    assert active.session_id in out
    assert "Fix calc helper" in out

    for fmt in ("json", "md", "html"):
        rc, out, err = _run_cli([
            "export", active.session_id, str(root), "--format", fmt])
        assert rc == 0, (fmt, err)
        assert secret not in out
        assert "Fix calc helper" in out or active.session_id in out or fmt == "html"
    rc, out, err = _run_cli([
        "export", active.session_id, str(root), "--format", "json"])
    doc = json.loads(out)
    assert doc["schema"] == "pedacito.session-export/1"
    assert doc["session"] == active.session_id
    assert doc["task"] == "Fix calc helper"
    assert any(t["role"] == "assistant" and "done calc" in t["content"]
               for t in doc["turns"])

    rc, out, err = _run_cli(["export", "last", str(root), "--format", "json"])
    assert rc == 0, err
    assert json.loads(out)["session"] == active.session_id

    # Legacy markdown remains exportable by name.
    rc, out, err = _run_cli([
        "export", "20240101-000000.md", str(root), "--format", "md"])
    assert rc == 0, err
    assert "legacy task" in out


# ---------------------------------------------------------------------------
# 2. Unknown user TOML keys preserved through upgrade + load
# ---------------------------------------------------------------------------

def test_config_upgrade_and_load_tolerate_and_preserve_unknown_keys(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "isolated" / "config.toml")
    cfg_path = tmp_path / "config.toml"
    original = (
        'unknown_user_key = "keep-me"\n'
        'vram_gb = 8\n'
        'check_for_updates = false\n\n'
        '[my_plugin]\n'
        'enabled = true\n\n'
        '[profiles.default]\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'model = "mock-model"\n'
        'unknown_profile_key = 42\n'
    )
    cfg_path.write_text(original, encoding="utf-8")

    rc, out, err = _run_cli([
        "config", "--upgrade", "--path", str(cfg_path)])
    assert rc == 0, err
    assert "added" in out
    upgraded = cfg_path.read_text(encoding="utf-8")
    for needle in ('unknown_user_key = "keep-me"', "[my_plugin]",
                   "enabled = true", "unknown_profile_key = 42",
                   'model = "mock-model"'):
        assert needle in upgraded
    assert cfg_path.with_name("config.toml.bak").read_text(
        encoding="utf-8") == original

    cfg = config_mod.load(explicit=cfg_path, use_env=False,
                          require_hardware=False, warn_budgets=False,
                          upgrade_user_config=False)
    assert cfg.vram_gb == 8
    assert cfg.profiles["default"]["model"] == "mock-model"
    assert cfg.check_for_updates is False

    rc, out, err = _run_cli([
        "config", "--config", str(cfg_path)])
    assert rc == 0, err

    # Genuine typos of known settings are still reported.
    with pytest.raises(ConfigError, match="did you mean 'temperature'"):
        config_mod._flatten({"temprature": 1}, tmp_path / "bad.toml")


# ---------------------------------------------------------------------------
# 3. Migration backups/ and staging/ intermediate directories are 0o700
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name != "posix", reason="POSIX permission semantics")
def test_migration_intermediate_dirs_are_restricted_0o700(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")
    ped = root / ".pedacito"
    ped.mkdir()
    (ped / "index.json").write_text(json.dumps({
        "version": 1,
        "root": str(root),
        "file_summaries": {},
        "file_hashes": {},
        "file_stats": {},
        "file_imports": {},
        "chunks": [],
    }), encoding="utf-8")

    res = migrations.migrate_legacy_json_index(root)
    assert res.ok and res.changed
    mig_dir = ped / "migrations"
    backups = mig_dir / "backups"
    staging = mig_dir / "staging"
    assert backups.is_dir() and staging.is_dir()
    for directory in (mig_dir, backups, staging):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700, directory
    for leaf in backups.iterdir():
        if leaf.is_dir():
            assert stat.S_IMODE(leaf.stat().st_mode) == 0o700, leaf
    for file in backups.rglob("*"):
        if file.is_file():
            assert stat.S_IMODE(file.stat().st_mode) == 0o600, file


# ---------------------------------------------------------------------------
# 4. `pdc pr --dry-run --json`
# ---------------------------------------------------------------------------

def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(root), check=True,
                   capture_output=True, text=True, encoding="utf-8")


def test_pr_dry_run_json_emits_valid_json(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-m", "init")

    rc, out, err = _run_cli([
        "pr", "--dry-run", "--no-model", "--json", "--root", str(root)])
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["action"] == "pr"
    assert payload["base"] == "main"
    assert payload["dry_run"] is True
    assert payload["created"] is False
    assert payload["title"] and isinstance(payload["body"], str)
    assert "Base:" not in out


# ---------------------------------------------------------------------------
# 5. `pdc lsp` errors and timeouts return nonzero
# ---------------------------------------------------------------------------

_SLOW_LSP = r'''
import json, sys, time
def read():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        k, v = line.decode("ascii", "replace").split(":", 1)
        headers[k.strip().lower()] = v.strip()
    n = int(headers.get("content-length", "0"))
    return json.loads(sys.stdin.buffer.read(n).decode()) if n > 0 else None
def send(obj):
    body = json.dumps(obj).encode()
    sys.stdout.buffer.write(b"Content-Length: " + str(len(body)).encode()
                            + b"\r\n\r\n" + body)
    sys.stdout.buffer.flush()
while True:
    msg = read()
    if msg is None or msg.get("method") == "exit":
        break
    m, rid = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"capabilities": {}}})
    elif m in ("shutdown", "initialized"):
        if rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "result": None})
    elif m == "textDocument/definition":
        time.sleep(30)
    elif rid is not None:
        send({"jsonrpc": "2.0", "id": rid, "result": None})
'''


def test_lsp_cli_returns_nonzero_on_error_and_timeout(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")

    cfg_path = tmp_path / "cfg.toml"
    cfg_path.write_text(
        '[profiles.default]\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'model = "m"\n'
        'allow_lsp = true\n'
        'lsp_timeout = 1\n'
        'lsp_servers = { ".py" = "pedacito-no-such-lsp --stdio" }\n',
        encoding="utf-8")
    rc, out, err = _run_cli([
        "lsp", "--file", "a.py", "--op", "definition",
        "--root", str(root), "--config", str(cfg_path),
        "--profile", "default"])
    assert rc != 0
    assert "ERROR" in out

    slow = tmp_path / "slow_lsp.py"
    slow.write_text(_SLOW_LSP, encoding="utf-8")
    cfg_slow = tmp_path / "slow.toml"
    lsp_command = f'"{sys.executable}" "{slow}"'
    cfg_slow.write_text(
        '[profiles.default]\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'model = "m"\n'
        'allow_lsp = true\n'
        'lsp_timeout = 1\n'
        f'lsp_servers = {{ ".py" = {json.dumps(lsp_command)} }}\n',
        encoding="utf-8")
    lsp.close_all()
    try:
        rc, out, err = _run_cli([
            "lsp", "--file", "a.py", "--op", "definition",
            "--root", str(root), "--config", str(cfg_slow),
            "--profile", "default"])
        assert rc != 0
        assert "ERROR" in out and "timed out" in out
    finally:
        lsp.close_all()


# ---------------------------------------------------------------------------
# 6. Custom .pedacito/commands/*.md in TUI and $ARGUMENTS expansion in GUI
# ---------------------------------------------------------------------------

def test_tui_loads_direct_project_commands_and_expands_arguments(tmp_path):
    root = tmp_path / "proj"
    cmd_dir = root / ".pedacito" / "commands"
    cmd_dir.mkdir(parents=True)
    (cmd_dir / "hello.md").write_text(
        "---\ndescription: Greet\n---\nSay hello to $ARGUMENTS and $1\n",
        encoding="utf-8")
    cfg = Config(check_for_updates=False)
    cfg.model = "stub"
    cfg.packages_enabled = False
    session = TuiSession(root, cfg, client=None, headless=True,
                         stdin=io.StringIO(""), stdout=io.StringIO())
    seen: list[str] = []
    session.run_task = lambda text: seen.append(text)
    try:
        session.handle_line("/hello broken-widget")
        assert seen == ["Say hello to broken-widget and broken-widget"]
    finally:
        session.close()


@pytest.mark.skipif(
    not __import__("pedacito.domcheck", fromlist=["available"]).available()[0],
    reason="Playwright + Chromium not installed")
def test_gui_expands_custom_command_arguments_before_submit(gui, tmp_path):
    from playwright.sync_api import sync_playwright
    from pedacito.gui import core

    proj = tmp_path / "proj"
    cmd_dir = proj / ".pedacito" / "commands"
    cmd_dir.mkdir(parents=True)
    (cmd_dir / "hello.md").write_text(
        "---\ndescription: Greet\n---\nSay hello to $ARGUMENTS and $1\n",
        encoding="utf-8")
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model", "vram_gb": "8",
    })
    assert st == 200 and body.get("ok") is True, body
    with core.STATE.lock:
        core.STATE.root = proj
        core.STATE.cfg = Config(model="test-model")
    st, cmds = gui.get("/api/commands")
    assert st == 200
    assert any(c["name"] == "hello" and "$ARGUMENTS" in c["body"]
               for c in cmds["commands"]), cmds

    captured: list[dict] = []

    def handle_chat(route):
        try:
            captured.append(json.loads(route.request.post_data or "{}"))
        except Exception:
            captured.append({})
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"ok": True}))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 860})
            page.route(re.compile(r".*/api/chat$"), handle_chat)
            page.goto(f"http://127.0.0.1:{gui.port}/",
                      wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            page.wait_for_selector("#input", timeout=10000)
            page.fill("#input", "/hello broken-widget")
            page.click("#sendBtn")
            for _ in range(80):
                if captured:
                    break
                page.wait_for_timeout(100)
            assert captured, "custom command never reached /api/chat"
            prompt = str(captured[0].get("prompt")
                         or captured[0].get("text") or "")
            assert prompt == "Say hello to broken-widget and broken-widget"
            assert "$ARGUMENTS" not in prompt and "$1" not in prompt
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# 7. Bare non-TTY `pdc` suppresses stray telemetry line
# ---------------------------------------------------------------------------

def test_bare_non_tty_pdc_does_not_print_telemetry(tmp_path):
    xdg_cfg = tmp_path / "xdg_cfg"
    xdg_state = tmp_path / "xdg_state"
    cfg_dir = xdg_cfg / "pedacito"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.toml").write_text(
        "[universal]\n"
        "vram_gb = 8\n"
        "check_for_updates = false\n"
        "language = \"en\"\n\n"
        "[profiles.default]\n"
        "base_url = \"http://127.0.0.1:9/v1\"\n"
        "model = \"mock\"\n",
        encoding="utf-8")
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(REPO),
        "XDG_CONFIG_HOME": str(xdg_cfg),
        "XDG_STATE_HOME": str(xdg_state),
        "APPDATA": str(xdg_cfg),
        "LOCALAPPDATA": str(xdg_state),
        "PEDACITO_CHECK_FOR_UPDATES": "false",
    })
    proc = subprocess.run(
        [sys.executable, "-m", "pedacito"],
        cwd=str(tmp_path), env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert proc.returncode == 0, proc.stderr
    combined = proc.stdout + proc.stderr
    assert "telemetry:" not in combined
    assert "Active: worker" not in combined


# ---------------------------------------------------------------------------
# 8. `pdc diagnose` resolves venv sibling-bin linters without PATH
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == "nt", reason="POSIX executable/venv layout")
def test_diagnose_resolves_project_and_interpreter_sibling_linters(
        tmp_path, monkeypatch, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("import os\n", encoding="utf-8")
    venv_bin = proj / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    ruff = venv_bin / "ruff"
    ruff.write_text("#!/bin/sh\necho 'app.py:1:1: F401 project ruff'\nexit 1\n",
                    encoding="utf-8")
    ruff.chmod(0o755)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    rc, out, err = _run_cli(["diagnose", "--root", str(proj)])
    assert rc == 1
    assert "CHECK ruff: FAIL" in out
    assert "project ruff" in out

    # Running from a fake interpreter whose sibling bin holds ruff (the
    # pdc-venv context where `.venv/bin` is NOT on PATH or in the project).
    proj2 = tmp_path / "proj2"
    proj2.mkdir()
    (proj2 / "app.py").write_text("import os\n", encoding="utf-8")
    sib = tmp_path / "sibvenv" / "bin"
    sib.mkdir(parents=True)
    fake_ruff = sib / "ruff"
    fake_ruff.write_text(
        "#!/bin/sh\necho 'app.py:1:1: F401 sibling ruff'\nexit 1\n",
        encoding="utf-8")
    fake_ruff.chmod(0o755)
    fake_python = sib / "python"
    fake_python.symlink_to(sys.executable)
    env = dict(os.environ)
    env["PATH"] = "/usr/bin:/bin"
    env["PYTHONPATH"] = str(REPO)
    env["PEDACITO_CHECK_FOR_UPDATES"] = "false"
    proc = subprocess.run(
        [str(fake_python), "-m", "pedacito", "diagnose",
         "--root", str(proj2)],
        cwd=str(tmp_path), env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=30)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "CHECK ruff: FAIL" in proc.stdout
    assert "sibling ruff" in proc.stdout


# ---------------------------------------------------------------------------
# 9. Spanish plan-intent routing and `pdc how --lang es`
# ---------------------------------------------------------------------------

def test_spanish_planea_plan_intent_routes_to_plan():
    cfg = Config()
    cfg.model = "test-model"
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.context_tokens = 32768
    cfg.semantic_router_enabled = False
    cfg.auto_route_allow_hosted = False
    for prompt in (
        "Planea cómo agregar autenticación",
        "Planear la migración de la base de datos",
        "Planifica el refactor del indexador",
        "Plan how to add authentication",
    ):
        decision = intent_router.route_intent(prompt, None, cfg)
        assert decision.resolved_route == "plan", (prompt, decision)
    question = intent_router.route_intent(
        "¿Puedes crear un plan para auth?", None, cfg)
    assert question.resolved_route == "ask"


def test_how_spanish_index_scope_answer_has_no_english_leftovers(capsys):
    rc = cli.main([
        "how", "--offline", "--lang", "es",
        "¿Cómo funcionan el ámbito del índice y .git/info/exclude?"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "**Referencia integrada**" in out
    assert "**En la interfaz gráfica (GUI)**" in out
    assert "**Configuración relevante (`config.toml`)**" in out
    assert "Elige qué se indexa (.pedacitoignore)" in out
    assert "Los ajustes integrados siempre excluyen" in out
    for english in (
        "Choose what gets indexed",
        "Open Project ▾",
        "Built-in defaults always exclude",
        "Tick a folder",
        "In the GUI",
        "Relevant Settings",
        "⚙ Settings",
        "All settings",
    ):
        assert english not in out, english


# ---------------------------------------------------------------------------
# 10. GitHub Actions workflows use Node.js 24 native action majors
# ---------------------------------------------------------------------------

def test_workflows_use_node24_native_github_actions():
    workflows = sorted((REPO / ".github" / "workflows").glob("*.yml"))
    assert workflows
    minimum = {
        "actions/checkout": 5,
        "actions/setup-python": 6,
        "actions/cache": 5,
        "actions/attest-build-provenance": 4,
        "actions/upload-artifact": 7,
        "actions/download-artifact": 8,
    }
    found = set()
    for wf in workflows:
        text = wf.read_text(encoding="utf-8")
        assert "actions/checkout@v4" not in text
        assert "actions/setup-python@v5" not in text
        assert "actions/cache@v4" not in text
        assert "actions/attest-build-provenance@v2" not in text
        for action, major in re.findall(
                r"uses:\s*(actions/[A-Za-z0-9_.-]+)@v(\d+)", text):
            found.add(action)
            assert int(major) >= minimum[action], (wf.name, action, major)
    assert {"actions/checkout", "actions/setup-python"} <= found
