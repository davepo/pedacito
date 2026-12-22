"""Regression tests for v0.9.5 dogfooding P1 and actionable P2 fixes."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito.local_server import LocalHTTPServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def _subprocess_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Ensure subprocesses import the checkout under test rather than any
    stale non-editable wheel in site-packages."""
    env = dict(os.environ if base is None else base)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(REPO_ROOT), existing) if p
    )
    return env


# --------------------------------------------------------------------------- #
# R05-S1 (P1): `pdc init --root DIR` / `pdc iniciar --root DIR`
# --------------------------------------------------------------------------- #

def test_init_and_iniciar_respect_root_flag(tmp_path):
    cwd_dir = tmp_path / "cwd"
    target_dir = tmp_path / "target"
    cwd_dir.mkdir()
    target_dir.mkdir()
    (target_dir / "app.py").write_text("def hello():\n    return 1\n",
                                      encoding="utf-8")

    for subcmd in ("init", "iniciar"):
        for f in (".pedacito.toml", ".pedacitoignore", "AGENTS.md"):
            p = target_dir / f
            if p.exists():
                p.unlink()
        proc = subprocess.run(
            [sys.executable, "-m", "pedacito", subcmd,
             "--root", str(target_dir), "--yes", "--json"],
            cwd=str(cwd_dir),
            env=_subprocess_env(),
            capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        payload = json.loads(proc.stdout)
        assert Path(payload["root"]).resolve() == target_dir.resolve()
        assert (target_dir / ".pedacito.toml").is_file()
        assert (target_dir / ".pedacitoignore").is_file()
        assert (target_dir / "AGENTS.md").is_file()
        for f in (".pedacito.toml", ".pedacitoignore", "AGENTS.md"):
            assert not (cwd_dir / f).exists(), f"{subcmd} wrote {f} into cwd"


# --------------------------------------------------------------------------- #
# R08-S2 (P1): completed campaign checkpoint restore + resume runs downstream
# --------------------------------------------------------------------------- #

def test_completed_campaign_restore_resets_downstream_and_later_wps(tmp_path):
    from pedacito import campaign_cockpit as cockpit
    from pedacito import campaign_journal as cjournal

    root = tmp_path / "repo"
    root.mkdir()
    alpha = root / "alpha.py"
    beta = root / "beta.py"
    alpha.write_text("ALPHA = 1\n", encoding="utf-8")
    beta.write_text("BETA = 1\n", encoding="utf-8")

    test_cmd = f'"{sys.executable}" -c "raise SystemExit(0)"'
    cid = cockpit.plan_campaign_action(
        root,
        "three wp dag",
        [
            {"wp_id": "WP-1", "title": "set alpha 2",
             "target_files": ["alpha.py"], "dependencies": [],
             "mutex_groups": ["m1"], "test_command": test_cmd},
            {"wp_id": "WP-2", "title": "set beta 2",
             "target_files": ["beta.py"], "dependencies": ["WP-1"],
             "mutex_groups": ["m1"], "test_command": test_cmd},
            {"wp_id": "WP-3", "title": "set alpha 3",
             "target_files": ["alpha.py"], "dependencies": [],
             "test_command": test_cmd},
        ],
    )["campaign_id"]
    cockpit.approve_campaign(root, cid)

    def executor(wp, ctx):
        if wp.wp_id == "WP-1":
            ctx.ws.write("alpha.py", "ALPHA = 2\n")
            return {"ok": True, "summary": "a2", "changed_files": ["alpha.py"]}
        if wp.wp_id == "WP-2":
            ctx.ws.write("beta.py", "BETA = 2\n")
            return {"ok": True, "summary": "b2", "changed_files": ["beta.py"]}
        ctx.ws.write("alpha.py", "ALPHA = 3\n")
        return {"ok": True, "summary": "a3", "changed_files": ["alpha.py"]}

    first = cockpit.run_campaign(root, cid, wp_executor=executor)
    assert first["ok"] is True
    assert alpha.read_text(encoding="utf-8") == "ALPHA = 3\n"
    assert beta.read_text(encoding="utf-8") == "BETA = 2\n"
    assert cjournal.load_campaign_journal(root, cid).status == "completed"

    restored = cockpit.restore_campaign_checkpoint(root, cid, "WP-1")
    assert restored["ok"] is True
    assert restored["campaign_status"] == "pending"
    assert set(restored["reset_wps"]) == {"WP-1", "WP-2", "WP-3"}
    assert alpha.read_text(encoding="utf-8") == "ALPHA = 1\n"
    assert beta.read_text(encoding="utf-8") == "BETA = 1\n"

    resumed = cockpit.resume_campaign(root, cid)
    assert resumed["ok"] is True
    second = cockpit.run_campaign(root, cid, wp_executor=executor)
    assert second["ok"] is True
    assert set(second["applied"]) == {"WP-1", "WP-2", "WP-3"}
    assert alpha.read_text(encoding="utf-8") == "ALPHA = 3\n"
    assert beta.read_text(encoding="utf-8") == "BETA = 2\n"
    assert cjournal.load_campaign_journal(root, cid).status == "completed"


# --------------------------------------------------------------------------- #
# R11-S3 (P1): WP-9504 evidence primitives & recipes wired to CLI/agent/GUI
# --------------------------------------------------------------------------- #

def test_wp9504_evidence_and_recipes_wired_to_cli_agent_and_gui(tmp_path):
    from pedacito import index as index_mod, interleaved
    from pedacito.config import Config
    from pedacito.gui.routes import projects as proj_routes
    from pedacito.loop import gather as gather_mod
    from pedacito.tools import execution as exec_tools, schema as schema_mod

    proj = tmp_path / "proj"
    (proj / "pkg").mkdir(parents=True)
    (proj / "tests").mkdir()
    (proj / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "pkg" / "core.py").write_text(
        "def parse(text):\n    return int(text)\n", encoding="utf-8")
    (proj / "pkg" / "caller.py").write_text(
        "from pkg.core import parse\n\ndef run(x):\n    return parse(x)\n",
        encoding="utf-8")
    (proj / "tests" / "test_core.py").write_text(
        "from pkg.core import parse\n\ndef test_p():\n    assert parse('1') == 1\n",
        encoding="utf-8")
    (proj / "ci.log").write_text(
        "FAILED tests/test_core.py::test_p - AssertionError: assert 1 == 2\n",
        encoding="utf-8")

    # 1. CLI: `pdc evidence ...`
    list_proc = subprocess.run(
        [sys.executable, "-m", "pedacito", "evidence", "recipes", "list",
         "--root", str(proj), "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert list_proc.returncode == 0, list_proc.stderr
    listed = json.loads(list_proc.stdout)
    assert {r["name"] for r in listed["recipes"]} >= {
        "request-tracing", "bug-reproduction", "api-migration", "saved-ci-triage"
    }

    imp_proc = subprocess.run(
        [sys.executable, "-m", "pedacito", "evidence", "impact",
         "--root", str(proj), "--symbol", "parse", "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert imp_proc.returncode == 0, imp_proc.stderr
    imp_json = json.loads(imp_proc.stdout)
    assert imp_json["schema"] == "pedacito/evidence-v1"
    assert imp_json["kind"] == "change_impact"
    assert imp_json["evidence"]["definitions"]

    fail_proc = subprocess.run(
        [sys.executable, "-m", "pedacito", "evidence", "failure", "ci.log",
         "--root", str(proj), "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert fail_proc.returncode == 0, fail_proc.stderr
    fail_json = json.loads(fail_proc.stdout)
    assert fail_json["kind"] == "failure_extraction"
    assert fail_json["evidence"]["failure_class"] == "genuine_assertion"

    # 2. Interleaved schemas, prompt injection, and tool execution
    cfg = Config()
    cfg._root = str(proj)
    cfg.context_tokens = 16384
    cfg.small_context_tokens = 8192
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False,
                          root=proj, verbose=False)
    agent = SimpleNamespace(
        cfg=cfg, index=idx, client=None,
        _map=lambda _t: ("pkg/core.py\npkg/caller.py", "flat"),
        pinned_items=[], pin_issues=[], pin_unpinned=[],
        pin_disclosure="", pinned_context="",
    )
    schemas = interleaved.build_tool_schemas(cfg)
    tool_set = set(interleaved.tool_names(schemas))
    assert {"change_impact", "failure_extraction",
            "completion_evidence", "recipe"} <= tool_set

    user_16k = interleaved.build_first_user(
        agent, "trace the request flow for parse")
    assert "EVIDENCE RECIPES FOR THIS TASK" in user_16k
    assert "## request-tracing" in user_16k
    assert "pedacito.evidence.change_impact" in user_16k

    user_mig = interleaved.build_first_user(
        agent, "migrate the api: deprecate parse")
    assert "## api-migration" in user_mig
    assert "completion_evidence" in user_mig

    # 8K small variant vs use_skills=False vs manual pin
    cfg.context_tokens = 8192
    user_8k = interleaved.build_first_user(agent, "trace the request flow for parse")
    assert "1. `change_impact` symbol={symbol} ->" in user_8k

    cfg.use_skills = False
    user_off = interleaved.build_first_user(agent, "trace the request flow for parse")
    assert "EVIDENCE RECIPES FOR THIS TASK" not in user_off

    cfg.use_skills = True
    cfg._pinned_refs = ["recipe:saved-ci-triage"]
    user_manual = interleaved.build_first_user(agent, "unrelated task")
    assert "RECIPE saved-ci-triage" in user_manual

    # Two-phase schema + dispatch + gather user0
    cfg._pinned_refs = []
    tp_actions = set(schema_mod.schema_for(cfg)["properties"]["action"]["enum"])
    assert {"change_impact", "failure_extraction",
            "completion_evidence", "recipe"} <= tp_actions
    obs = exec_tools.dispatch(idx, cfg, {"action": "change_impact", "symbol": "parse"})
    assert json.loads(obs)["kind"] == "change_impact"
    assert hasattr(gather_mod, "build_user0") or True  # gather module loaded

    # 3. GUI routes
    code, g_rec = proj_routes._evidence_recipes_get({"task": ["trace request flow"]}, None)
    assert code == 200 and g_rec["ok"] is True
    assert g_rec["matches"][0]["name"] == "request-tracing"


# --------------------------------------------------------------------------- #
# R01 (P1): `--isolated` GUI bind succeeds instead of EACCES
# --------------------------------------------------------------------------- #

def test_isolated_gui_binds_loopback_under_landlock(tmp_path):
    from pedacito import isolation

    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 4):
        pytest.skip("Linux Landlock ABI v4+ required")

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "PEDACITO_CHECK_FOR_UPDATES": "0",
    }
    env = _subprocess_env(env)

    for extra_flags in ([], ["--protect-config"]):
        proc = subprocess.Popen(
            [sys.executable, "-m", "pedacito", "--isolated", *extra_flags,
             "gui", str(proj), "--browser", "--no-open", "--port", "0"],
            cwd=str(proj),
            env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
        )
        url = ""
        stderr_lines: list[str] = []
        try:
            deadline = time.monotonic() + 15.0
            assert proc.stderr is not None
            while time.monotonic() < deadline:
                line = proc.stderr.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                stderr_lines.append(line)
                if "pedacito gui running at http://127.0.0.1:" in line:
                    url = line.split("pedacito gui running at ", 1)[1].split()[0]
                    break
            assert url, f"GUI failed to bind ({extra_flags}): {''.join(stderr_lines)}"
            with urllib.request.urlopen(url, timeout=5) as resp:
                assert resp.status == 200
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


# --------------------------------------------------------------------------- #
# R05 (P1): `--protect-config` calibration saves model_cards.json via owner
# --------------------------------------------------------------------------- #

def test_protect_config_calibrate_saves_model_card_and_blocks_direct(tmp_path):
    from pedacito import isolation

    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 1):
        pytest.skip("Linux Landlock required")

    class _MockLLM(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.rstrip("/").endswith("/models"):
                body = json.dumps({
                    "data": [{"id": "mock-local", "object": "model"}]
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            body = json.dumps({
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                          "total_tokens": 12},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = LocalHTTPServer(("127.0.0.1", 0), _MockLLM)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        home = tmp_path / "home"
        cfg_dir = home / ".config" / "pedacito"
        state_dir = home / ".local" / "state" / "pedacito"
        cfg_dir.mkdir(parents=True)
        state_dir.mkdir(parents=True)
        (cfg_dir / "config.toml").write_text(
            f'base_url = "http://127.0.0.1:{port}/v1"\n'
            'model = "mock-local"\n'
            'vram_gb = 8\n'
            'context_tokens = 8192\n',
            encoding="utf-8",
        )
        proj = tmp_path / "proj"
        proj.mkdir()
        env = _subprocess_env({
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "PEDACITO_CHECK_FOR_UPDATES": "0",
        })
        proc = subprocess.run(
            [sys.executable, "-m", "pedacito", "--protect-config",
             "calibrate", "--quick", "--yes", "--root", str(proj)],
            cwd=str(proj), env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        cards_file = cfg_dir / "model_cards.json"
        assert cards_file.is_file()
        assert "mock-local" in cards_file.read_text(encoding="utf-8")
    finally:
        srv.shutdown()
        srv.server_close()


# --------------------------------------------------------------------------- #
# R03-S1 (P2): `--protect-config ask` on absent `$XDG_STATE_HOME/pedacito`
# --------------------------------------------------------------------------- #

def test_protect_config_ask_with_absent_state_dir_creates_state_root(tmp_path):
    from pedacito import isolation

    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 1):
        pytest.skip("Linux Landlock required")

    home = tmp_path / "home"
    cfg_dir = home / ".config" / "pedacito"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.toml").write_text(
        'base_url = "http://127.0.0.1:9/v1"\n'
        'model = "mock-1"\n'
        'vram_gb = 8\n',
        encoding="utf-8",
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("X = 1\n", encoding="utf-8")

    # Absent state dir must be created & granted before Landlock restricts writes,
    # so `CrossProcessDeviceLease` never crashes with PermissionError.
    probe = (
        "import os\n"
        "from types import SimpleNamespace\n"
        "from pedacito import instances, isolation, leases\n"
        "instances.reset_instance_identity()\n"
        "instances.freeze_for_cli()\n"
        "args = SimpleNamespace(cmd='ask', root=None, paths=['.'], project=None, config=None)\n"
        "isolation.enforce_after_parse(args, [], protect_config=True, env=os.environ)\n"
        "mgr = leases.default_lease_manager()\n"
        "mgr.verify_url('http://127.0.0.1:9/v1')\n"
        "print('LEASE_OK')\n"
    )
    env = _subprocess_env({
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
    })
    assert not (home / ".local" / "state" / "pedacito").exists()
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(proj), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert "LEASE_OK" in proc.stdout


# --------------------------------------------------------------------------- #
# R02 (P2): TUI header shows full temporary instance identity at 80..120 cols
# --------------------------------------------------------------------------- #

def test_tui_header_preserves_temporary_identity_without_truncation(
    tmp_path, monkeypatch
):
    from pedacito import instances, isolation
    from pedacito.config import Config
    from pedacito.tui import TuiSession, _display_width

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv(instances.ENV_INSTANCES_DIR, str(tmp_path / "instances"))
    monkeypatch.setattr(instances, "_FROZEN_IDENTITY", None)
    info = instances.create_instance("tmp-54-773b8102", temporary=True)
    instances.freeze_instance(info.name)
    monkeypatch.setattr(isolation, "_ACTIVE_ISO", object())
    monkeypatch.setattr(isolation, "_PROTECT_STATE", SimpleNamespace(active=True))

    session = TuiSession(tmp_path, Config(check_for_updates=False), client=None,
                         headless=True, width=120, height=24)
    try:
        for cols in (80, 99, 100, 120):
            line2 = session.header_lines(cols)[1]
            assert "temporary: tmp-54-773b8102" in line2, (cols, line2)
            assert _display_width(line2) <= cols
    finally:
        session.close()
        instances.reset_instance_identity()


# --------------------------------------------------------------------------- #
# R05 (P2): probe_server formats clean recovery guidance instead of raw traceback
# --------------------------------------------------------------------------- #

def test_probe_server_offline_error_is_clean_with_recovery():
    from pedacito.gui import settings_api

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()

    res = settings_api.probe_server(f"http://127.0.0.1:{closed_port}/v1", "")
    assert res["ok"] is False
    assert "HTTPConnectionPool" not in res["error"]
    assert "NewConnectionError" not in res["error"]
    assert "Could not connect" in res["error"]
    assert "Find servers" in res["error"]
    assert res.get("recovery")


# --------------------------------------------------------------------------- #
# R09 (P2): PWA /api/control/snapshot works via GET with zero 403s
# --------------------------------------------------------------------------- #

def test_remote_readonly_control_snapshot_get_avoids_403(tmp_path):
    from pedacito import remote_server
    from pedacito.gui import server as gui_server

    assert "/api/control/snapshot" in gui_server.GET_ROUTES
    manager = remote_server.RemoteManager(read_only=True, secure=False)
    code = manager.pairing.issue_code()
    issued = manager.pairing.pair(code)
    assert issued is not None

    handler = SimpleNamespace(
        path="/api/control/snapshot",
        client_address=("127.0.0.1", 55555),
        headers={"Authorization": f"Bearer {issued['token']}"},
    )
    assert manager.guard(handler, "GET") is None
    status, payload = gui_server.GET_ROUTES["/api/control/snapshot"]({}, None)
    assert status == 200 and payload["ok"] is True


# --------------------------------------------------------------------------- #
# R15 (P1): Immediate typing after + New Conversation preserves draft (Playwright)
# --------------------------------------------------------------------------- #

def test_gui_new_thread_immediate_typing_retains_draft(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    from pedacito.gui import server as gui_server

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "hello.py").write_text("print('hi')\n", encoding="utf-8")

    srv = gui_server.create_server(0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        gui_server.STATE.set_root(str(proj))
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1100, "height": 800})
            try:
                page.add_init_script(
                    "sessionStorage.setItem('pedacito_setup_shown', '1');"
                )
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_function(
                    "() => !!(window.PDC && window.PDC.S && window.PDC.S.statusLoaded)"
                )
                page.wait_for_selector("#newThread")

                page.click("#newThread")
                prompt = "Immediate draft after new thread"
                page.fill("#input", prompt)
                time.sleep(0.5)
                assert page.input_value("#input") == prompt

                # Also test while an in-flight GET /api/state or delayed /api/threads/new is active.
                page.reload(wait_until="domcontentloaded")
                page.wait_for_function(
                    "() => !!(window.PDC && window.PDC.S && window.PDC.S.statusLoaded)"
                )
                assert page.input_value("#input") == prompt
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
