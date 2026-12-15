"""WP-9202 / v0.9.2 repair batch 4 real-boundary regressions.

Covers:
* two-tab GUI MCP edit/delete propagation and stale child reaping;
* POSIX failed ``os.execv`` restart honesty (HTTP 500, old GUI still serving);
* 0o600 config.toml.bak / reset backup / migration backup permissions;
* server labels/recipe/vision persistence through scan/import/calibration and
  legacy contradictory modality reconciliation;
* non-git /api/git/status HTTP 200 + preview entry-page cache refresh;
* `pdc history` deduping mirrored SessionStore + legacy markdown sessions.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import sys
import threading
import time
import tomllib
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import (  # noqa: E402
    cli,
    config as config_mod,
    config_editor,
    migrations,
    modelcard,
)
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: E402,F401


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _get_tab(gui, path: str, sid: str):
    code, _headers, raw = gui.req(
        "GET", path, headers={"X-Pedacito-Session": sid})
    return code, json.loads(raw.decode("utf-8"))


def _post_tab(gui, path: str, sid: str, body: dict):
    code, _headers, raw = gui.req(
        "POST", path, body, headers={"X-Pedacito-Session": sid})
    return code, json.loads(raw.decode("utf-8"))


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # A zombie child still answers kill(0); treat it as reaped only when it
    # is not a zombie.
    try:
        status = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        if ") Z " in status:
            return False
    except OSError:
        pass
    return True


# ---------------------------------------------------------------------------
# 1. Two-tab GUI MCP edit/delete propagation + stale child reaping
# ---------------------------------------------------------------------------

_MCP_CHILD = r'''
import json, os, sys
pid_file, label, tool = sys.argv[1], sys.argv[2], sys.argv[3]
with open(pid_file, "a", encoding="utf-8") as fh:
    fh.write(f"{os.getpid()} {label}\n")
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    if rid is None:
        continue
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {},
                  "serverInfo": {"name": label, "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{
            "name": tool,
            "description": f"{tool} from {label}",
            "inputSchema": {"type": "object", "properties": {}}}]}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid,
                                 "result": result}) + "\n")
    sys.stdout.flush()
'''


def test_two_tab_gui_mcp_edit_delete_refreshes_every_tab_and_reaps_children(
        gui, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text(
        'default_profile = "mock"\n\n'
        '[profiles.mock]\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'model = "mock"\n',
        encoding="utf-8",
    )
    with core.STATE.lock:
        core.STATE.root = project
        core.STATE.cfg = config_mod.load(
            root=project, require_hardware=False, warn_budgets=False,
            upgrade_user_config=False)
        core.STATE.profile_request = "mock"
    status, tab2 = gui.post("/api/gui/sessions/new", {"title": "Tab 2"})
    assert status == 200 and tab2["session_id"], tab2
    sid2 = tab2["session_id"]
    st2 = core.REGISTRY.get(sid2, create=False)
    assert st2 is not None and st2.cfg is not None
    assert st2.cfg is not core.STATE.cfg

    script = tmp_path / "mcp_child.py"
    script.write_text(_MCP_CHILD, encoding="utf-8")
    pid_file = tmp_path / "pids.txt"
    pid_file.write_text("", encoding="utf-8")

    def spec(label: str, tool: str) -> dict:
        return {
            "name": "ui", "transport": "stdio",
            "command": sys.executable,
            "args": [str(script), str(pid_file), label, tool],
            "enabled": True, "trusted": False,
        }

    try:
        status, saved = gui.post("/api/mcp/servers", spec("v1", "echo_v1"))
        assert status == 200 and saved["ok"], saved
        assert [t["name"] for t in saved["tools"]] == ["echo_v1"]

        status, tab2_servers = _get_tab(gui, "/api/mcp/servers", sid2)
        assert status == 200
        row = next(s for s in tab2_servers["servers"] if s["name"] == "ui")
        assert [t["name"] for t in row["tools"]] == ["echo_v1"]
        status, tab2_tools = _get_tab(gui, "/api/mcp/tools", sid2)
        assert status == 200 and tab2_tools["servers"] == ["ui"]
        assert [t["name"] for t in tab2_tools["tools"]] == ["echo_v1"]

        def pids(label: str | None = None) -> list[int]:
            out = []
            for line in pid_file.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                pid, lab = line.split()
                if label is None or lab == label:
                    out.append(int(pid))
            return out

        v1_pids = pids("v1")
        assert v1_pids and all(_pid_alive(p) for p in v1_pids)

        # Edit on Tab 1: Tab 2's cloned cfg.mcp_servers must be refreshed AND
        # old v1 child processes must be reaped before the route returns.
        status, edited = gui.post("/api/mcp/servers", spec("v2", "echo_v2"))
        assert status == 200 and edited["ok"], edited
        assert [t["name"] for t in edited["tools"]] == ["echo_v2"]
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and any(_pid_alive(p) for p in v1_pids):
            time.sleep(0.05)
        assert not any(_pid_alive(p) for p in v1_pids), v1_pids
        v1_count_after_edit = len(pids("v1"))

        status, tab2_servers = _get_tab(gui, "/api/mcp/servers", sid2)
        assert status == 200
        row = next(s for s in tab2_servers["servers"] if s["name"] == "ui")
        assert [t["name"] for t in row["tools"]] == ["echo_v2"]
        assert not any(t.get("name") == "echo_v1"
                       for t in tab2_servers["tools"])
        status, tab2_tools = _get_tab(gui, "/api/mcp/tools", sid2)
        assert status == 200 and tab2_tools["servers"] == ["ui"]
        assert [t["name"] for t in tab2_tools["tools"]] == ["echo_v2"]
        # Tab 2's listing must not respawn an old v1 child.
        assert len(pids("v1")) == v1_count_after_edit

        # Delete on Tab 1: Tab 2 must see no server/tools and no stale child
        # may survive or respawn after deletion.
        status, deleted = gui.post("/api/mcp/servers/delete",
                                   {"name": "ui", "file": "user"})
        assert status == 200 and deleted["ok"], deleted
        assert deleted["servers"] == [] and deleted["tools"] == []
        all_before = pids()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and any(_pid_alive(p) for p in all_before):
            time.sleep(0.05)
        assert not any(_pid_alive(p) for p in all_before), all_before
        count_after_delete = len(pids())

        status, tab2_servers = _get_tab(gui, "/api/mcp/servers", sid2)
        assert status == 200 and tab2_servers["servers"] == []
        assert tab2_servers["tools"] == []
        status, tab2_tools = _get_tab(gui, "/api/mcp/tools", sid2)
        assert status == 200
        assert tab2_tools["servers"] == [] and tab2_tools["tools"] == []
        time.sleep(0.15)
        assert len(pids()) == count_after_delete
        assert "ui" not in (st2.cfg.mcp_servers or {})
    finally:
        with core.STATE.lock:
            core.STATE.root = None
        core.REGISTRY.remove(sid2)


# ---------------------------------------------------------------------------
# 2. W095 POSIX failed os.execv reports 500 and keeps old GUI serving
# ---------------------------------------------------------------------------

def test_posix_execv_failure_route_returns_500_and_old_gui_still_serves(
        gui, monkeypatch):
    from pedacito.gui.routes import jobs as gui_jobs

    with core.STATE.lock:
        prev_run = dict(core.STATE.update_run)
        prev_job = core.STATE.job
        core.STATE.update_run = {
            "running": False, "ok": True, "code": 0, "output": "",
            "command": [], "detail": "", "cancelling": False,
        }
        core.STATE.job = None

    def fail_execv(*_args):
        raise OSError(2, "simulated execv failure")

    monkeypatch.setattr(gui_jobs.os, "execv", fail_execv)
    monkeypatch.setattr(gui_jobs.time, "sleep", lambda _s: None)
    try:
        status, body = gui.post("/api/update/restart", {})
        assert status == 500 and body["ok"] is False, (status, body)
        assert "execv" in body["detail"].lower()
        assert "simulated execv failure" in body["detail"]
        # Real listening socket still serves after the failed restart.
        st, _state = gui.get("/api/state")
        assert st == 200
        time.sleep(0.05)
        st2, _state2 = gui.get("/api/state")
        assert st2 == 200
    finally:
        with core.STATE.lock:
            core.STATE.update_run = prev_run
            core.STATE.job = prev_job


# ---------------------------------------------------------------------------
# 3. config.toml.bak / reset backup permissions are 0o600 on POSIX
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name != "posix", reason="POSIX permission semantics")
def test_config_backups_are_restricted_0600(tmp_path, gui):
    # 1. config_editor.upgrade_config_file (CLI config --upgrade path)
    cfg = tmp_path / "config.toml"
    old = ('unknown_user_key = "keep"\n'
           'vram_gb = 8\n'
           'check_for_updates = false\n\n'
           '[profiles.mock]\n'
           'base_url = "http://127.0.0.1:9/v1"\n'
           'model = "mock"\n')
    cfg.write_text(old, encoding="utf-8")
    cfg.chmod(0o644)
    added = config_editor.upgrade_config_file(cfg)
    assert added
    bak = cfg.with_name("config.toml.bak")
    assert bak.read_text(encoding="utf-8") == old
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600

    # 2. GUI config write / reset backup paths
    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text(old, encoding="utf-8")
    gui.cfg_path.chmod(0o644)
    status, saved = gui.post("/api/mcp/servers", {
        "name": "permtest", "transport": "http",
        "url": "http://127.0.0.1:9/mcp", "enabled": False})
    assert status == 200 and saved["ok"], saved
    gui_bak = gui.cfg_path.with_name("config.toml.bak")
    assert gui_bak.is_file()
    assert stat.S_IMODE(gui_bak.stat().st_mode) == 0o600

    status, reset = gui.post("/api/settings/reset", {})
    assert status == 200 and reset["ok"], reset
    reset_baks = list(gui.cfg_path.parent.glob("config.toml.reset.*.bak"))
    assert reset_baks
    for bp in reset_baks:
        assert stat.S_IMODE(bp.stat().st_mode) == 0o600

    # 3. Migration workspace pass tightens an existing config.toml.bak too.
    mig_cfg = tmp_path / "mig" / "config.toml"
    mig_cfg.parent.mkdir(parents=True, exist_ok=True)
    mig_cfg.write_text('vram_gb = 8\n', encoding="utf-8")
    mig_bak = mig_cfg.with_name("config.toml.bak")
    mig_bak.write_text('vram_gb = 7\n', encoding="utf-8")
    mig_bak.chmod(0o644)
    migrations.detect_and_migrate_workspace(
        None, user_config=mig_cfg, cards_path=tmp_path / "cards.json")
    assert stat.S_IMODE(mig_bak.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# 4. Vision / labels / recipe persistence + legacy badge reconciliation
# ---------------------------------------------------------------------------

VISION_MODEL = "Qwen3.5-4B-3D-Coder-Q8_0"


class _LemonadeVisionServer:
    def __init__(self, models):
        self.models = list(models)
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code: int, payload: dict):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                path = self.path.split("?")[0]
                if path in ("/v1/models", "/api/v1/models"):
                    self._send(200, {"object": "list", "data": parent.models})
                elif path in ("/api/v1/health", "/v1/health", "/health"):
                    self._send(200, {"status": "ok",
                                     "all_models_loaded": []})
                else:
                    self._send(404, {"error": "not found"})

        self._srv = LocalHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.v1 = self.base + "/v1"
        self._thread = threading.Thread(target=self._srv.serve_forever,
                                        daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(5)


class _GoodTextClient:
    chars_per_token = 3.2
    stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
             "cached_tokens": 0, "cache_write_tokens": 0,
             "seconds": 0.0, "cost": 0.0, "by_site": {}}

    def model_info(self):
        return {}

    def chat_json(self, messages, schema, max_tokens, **kw):
        return {"action": "done", "file": "x", "reasoning": "r"}

    def chat(self, messages, max_tokens, **kw):
        last = messages[-1]["content"]
        if "nothing was looked up" in last:
            return "I have not been shown that source, so I cannot say."
        if "SECRET_PORT" in last:
            return "48213"
        if "SVG image" in last:
            return ('<svg viewBox="0 0 200 100">'
                    '<circle id="wheel" cx="50" cy="50" r="20"/></svg>')
        if "Compute" in last:
            return "29"
        if "Translate" in last:
            return "Hola {name}, tu archivo tiene {count} errores."
        if "SQLite SELECT" in last:
            return ("SELECT u.name, SUM(o.amount) FROM users u JOIN orders o "
                    "ON o.user_id = u.id GROUP BY u.name HAVING SUM(o.amount) "
                    "> 100 ORDER BY u.name;")
        if "avg(values)" in last:
            return '{"empty_raises": "ZeroDivisionError"}'
        if "CLI calculator" in last:
            return '["Implement the parser", "Wire up the CLI", "Add tests"]'
        if "OK:" in messages[0]["content"]:
            return "OK: x is 1"
        if "threshold from 8 to self.threshold" in last:
            return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                    "    return lapses >= 8\n=======\n"
                    "    return lapses >= self.threshold\n>>>>>>> REPLACE")
        if "return None when self.queue is empty" in last:
            return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                    "    return self.queue[0]\n=======\n"
                    "    return self.queue[0] if self.queue else None\n"
                    ">>>>>>> REPLACE")
        if "Rename is_leech" in last:
            return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                    "def is_leech(self, lapses):\n=======\n"
                    "def is_due(self, lapses):\n>>>>>>> REPLACE")
        if "IndexError" in last:
            return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                    "    return self.queue[0]\n=======\n"
                    "    if not self.queue:\n"
                    "        raise IndexError('empty queue')\n"
                    "    return self.queue[0]\n>>>>>>> REPLACE")
        if "docstring" in last:
            return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                    "def next_due(self):\n=======\n"
                    "def next_due(self):\n"
                    "    \"\"\"Return the next due item.\"\"\"\n"
                    ">>>>>>> REPLACE")
        if "THRESHOLD" in last:
            return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                    "    return lapses >= 8\n=======\n"
                    "    return lapses >= THRESHOLD\n>>>>>>> REPLACE")
        return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                "    return lapses >= 8\n=======\n"
                "    return lapses >= 10\n>>>>>>> REPLACE")


def test_scan_import_calibration_persist_vision_metadata_and_reconcile(
        gui, tmp_path, monkeypatch):
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "cards" / "model_cards.json")
    model_meta = [{
        "id": VISION_MODEL, "object": "model", "owned_by": "lemonade",
        "labels": ["chat", "custom", "tool-calling", "vision"],
        "recipe": "llamacpp", "size_bytes": 5_153_960_755,
        "context_length": 131072,
    }]
    with _LemonadeVisionServer(model_meta) as server:
        # GUI scan persists authoritative metadata into a model card and row.
        status, scan = gui.post("/api/models/scan", {
            "urls": [server.v1], "vram_gb": 24})
        assert status == 200 and scan["ok"], scan
        row = next(r for r in scan["models"]
                   if r["model_id"] == VISION_MODEL)
        assert row["labels"] == ["chat", "custom", "tool-calling", "vision"]
        assert row["recipe"] == "llamacpp"
        assert row["vision"] is True
        cards = json.loads(modelcard._path().read_text(encoding="utf-8"))
        key = f"{server.v1}|{VISION_MODEL}"
        assert cards[key]["labels"] == row["labels"]
        assert cards[key]["recipe"] == "llamacpp"
        assert cards[key]["vision"] is True
        assert modelcard.card_meta(cards[key])["calibrated"] is False
        assert modelcard.load(Config(base_url=server.v1,
                                     model=VISION_MODEL)) is None

        # GUI import writes the labels/recipe and the profile catalog honors
        # the persisted vision label even with no labels in cfg.profiles.
        status, imported = gui.post("/api/models/import", {"models": [{
            "profile_name": "qwen3_5-vision",
            "provider": "lemonade",
            "base_url": server.v1,
            "model": VISION_MODEL,
            "context_length": 8192,
            "vram_gb": 24,
            "modality": row["modality"],
            "labels": row["labels"],
            "recipe": row["recipe"],
            "vision": True,
            "set_default": True,
        }]})
        assert status == 200 and imported["ok"], imported
        raw_cfg = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
        body = raw_cfg["profiles"]["qwen3_5-vision"]
        assert body["labels"] == row["labels"]
        assert body["recipe"] == "llamacpp"
        status, state = gui.get("/api/state")
        assert status == 200
        cat = state["profile_catalog"]["qwen3_5-vision"]
        assert cat["labels"] == row["labels"]
        assert cat["vision"] is True
        assert cat["is_image_model"] is False
        assert state["calibration"]["qwen3_5-vision"]["vision"] is True

        # Text calibration fetch saves labels/recipe/vision on the card.
        cfg = Config()
        cfg.base_url = server.v1
        cfg.model = VISION_MODEL
        cfg.active_profile = "qwen3_5-vision"
        cfg.profiles = {"qwen3_5-vision": {
            "base_url": server.v1, "model": VISION_MODEL}}
        card = modelcard.calibrate(_GoodTextClient(), cfg, verbose=False,
                                   quick=True)
        assert card["labels"] == row["labels"]
        assert card["recipe"] == "llamacpp"
        assert card["vision"] is True
        saved = modelcard.save_card(card)
        assert saved.is_file()

        # Legacy contradictory modality="image" is reconciled from cached
        # authoritative metadata, while a profile on an unprobed endpoint
        # keeps its deliberate image setting.
        gui.cfg_path.write_text(
            'default_profile = "legacy-vision"\n\n'
            '[profiles.legacy-vision]\n'
            f'base_url = "{server.v1}"\n'
            f'model = "{VISION_MODEL}"\n'
            'modality = "image"\n\n'
            '[profiles.deliberate-image]\n'
            'base_url = "http://127.0.0.1:9/v1"\n'
            'model = "flux-schnell"\n'
            'modality = "image"\n',
            encoding="utf-8",
        )
        with core.STATE.lock:
            core.STATE.root = None
            core.STATE.cfg = config_mod.load(
                root=None, require_hardware=False, warn_budgets=False,
                upgrade_user_config=False)
            core.STATE._global_cfg = None
        status, state = gui.get("/api/state")
        assert status == 200
        cat = state["profile_catalog"]["legacy-vision"]
        assert cat["is_image_model"] is False
        assert cat["modality"] == "text"
        assert cat["vision"] is True
        assert cat["labels"] == row["labels"]
        assert state["profile_catalog"]["deliberate-image"]["is_image_model"] is True


def test_live_servers_refresh_reconciles_legacy_modality_and_persists_meta(
        gui, tmp_path, monkeypatch):
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "cards2" / "model_cards.json")
    model_meta = [{
        "id": VISION_MODEL, "object": "model", "owned_by": "lemonade",
        "labels": ["chat", "custom", "vision"],
        "recipe": "llamacpp", "size_bytes": 5_000_000_000,
        "context_length": 32768,
    }]
    with _LemonadeVisionServer(model_meta) as server:
        gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
        gui.cfg_path.write_text(
            'vram_gb = 24\n'
            'check_for_updates = false\n\n'
            '[profiles.live-vision]\n'
            f'base_url = "{server.v1}"\n'
            f'model = "{VISION_MODEL}"\n'
            'modality = "image"\n\n'
            '[profiles.other-image]\n'
            'base_url = "http://127.0.0.1:9/v1"\n'
            'model = "flux-schnell"\n'
            'modality = "image"\n',
            encoding="utf-8",
        )
        with core.STATE.lock:
            core.STATE.root = None
            core.STATE.cfg = config_mod.load(
                root=None, require_hardware=False, warn_budgets=False,
                upgrade_user_config=False)
            core.STATE._global_cfg = None
        status, servers = gui.get("/api/servers")
        assert status == 200, servers
        status, state = gui.get("/api/state")
        assert status == 200
        cat = state["profile_catalog"]["live-vision"]
        assert cat["is_image_model"] is False
        assert cat["modality"] == "text"
        assert cat["vision"] is True
        assert cat["labels"] == ["chat", "custom", "vision"]
        # Deliberate image setting on an endpoint with no metadata is kept.
        assert state["profile_catalog"]["other-image"]["is_image_model"] is True
        meta = modelcard.server_metadata_for(server.v1, VISION_MODEL)
        assert meta["labels"] == ["chat", "custom", "vision"]
        assert meta["vision"] is True


# ---------------------------------------------------------------------------
# 5. Non-git status 200 + preview cache refresh
# ---------------------------------------------------------------------------

def test_non_git_status_is_http_200_and_preview_refreshes_entry_pages(
        gui, tmp_path):
    proj = tmp_path / "empty-project"
    (proj / "web").mkdir(parents=True)
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (proj / "web" / ".keep").write_text("", encoding="utf-8")
    with core.STATE.lock:
        old_root, old_cfg = core.STATE.root, core.STATE.cfg
        core.STATE.root = proj
        core.STATE.cfg = Config(model="")
        core.STATE.index_gen = 0
    try:
        code, status = gui.get("/api/git/status")
        assert code == 200, (code, status)
        assert status["ok"] is True
        assert status["not_git"] is True
        assert status["is_git"] is False
        assert "not a git repository" in str(status["detail"]).lower()

        code, files0 = gui.get("/api/files")
        code_p, prev0 = gui.get("/api/preview")
        assert code == 200 and code_p == 200
        assert "web/index.html" not in files0["files"]
        assert "web/index.html" not in prev0["files"]
        sig0 = gui.get("/api/state")[1]["files_sig"]

        # New HTML page in a subdirectory (root mtime itself does not change).
        (proj / "web" / "index.html").write_text(
            "<!doctype html><h1>fresh</h1>", encoding="utf-8")
        code, files1 = gui.get("/api/files?refresh=1")
        assert code == 200 and "web/index.html" in files1["files"]
        code_p, prev1 = gui.get("/api/preview")
        assert code_p == 200 and "web/index.html" in prev1["files"]
        sig1 = gui.get("/api/state")[1]["files_sig"]
        assert sig1 != sig0
        # /api/preview?refresh=1 itself also advances the workspace signature.
        code_p2, prev2 = gui.get("/api/preview?refresh=1")
        assert code_p2 == 200 and "web/index.html" in prev2["files"]
        sig2 = gui.get("/api/state")[1]["files_sig"]
        assert sig2 != sig1
    finally:
        with core.STATE.lock:
            core.STATE.root, core.STATE.cfg = old_root, old_cfg


# ---------------------------------------------------------------------------
# 6. pdc history deduplicates mirror markdown + SessionStore sessions
# ---------------------------------------------------------------------------

def test_history_deduplicates_markdown_and_session_store_rows(tmp_path):
    from pedacito import session_store

    root = tmp_path / "hist-proj"
    root.mkdir()
    legacy_dir = root / ".pedacito" / "sessions"
    legacy_dir.mkdir(parents=True)
    stamp = "20261215-155144"
    legacy = legacy_dir / f"{stamp}_which-function.md"
    legacy.write_text(
        f"# {stamp}\n\n**Task:** which function adds two numbers\n\n"
        "## Lookups\n\n- none\n\n## Response\n\nadd\n\n## Edits\n\n- none\n",
        encoding="utf-8",
    )
    old_legacy = legacy_dir / "20240101-000000.md"
    old_legacy.write_text(
        "# 20240101-000000\n\n**Task:** legacy only task\n\n"
        "## Response\n\nold\n\n## Edits\n\n- none\n",
        encoding="utf-8",
    )
    when = datetime(2026, 12, 15, 15, 51, 44).timestamp()
    with session_store.SessionStore(root) as store:
        sess = store.create_session(
            title="which function adds two numbers", mode="ask")
        store.append_turn(sess.session_id, "user",
                          "which function adds two numbers")
        store.append_turn(sess.session_id, "assistant", "add",
                          tokens_in=10, tokens_out=2, cost_usd=0.001)
        sid = sess.session_id
    # Align the store record timestamps with the markdown log stamp.
    import sqlite3
    with sqlite3.connect(str(root / ".pedacito" / "sessions.db")) as conn:
        conn.execute(
            "UPDATE sessions SET created_at = ?, updated_at = ? "
            "WHERE session_id = ?", (when, when, sid))
        conn.commit()

    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(["history", str(root), "--json"])
    assert rc == 0, err.getvalue()
    payload = json.loads(out.getvalue())
    ids = [row["id"] for row in payload["timeline"]]
    assert sid in ids
    assert legacy.name not in ids
    assert old_legacy.name in ids
    assert len([r for r in payload["timeline"]
                if r.get("kind") == "session"
                and "which function adds two numbers" in
                str(r.get("title") or "")]) == 1
    assert payload["totals"]["prompt_tokens"] == 10
    assert payload["totals"]["completion_tokens"] == 2
