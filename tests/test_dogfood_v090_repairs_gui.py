"""Regression tests for v0.9.0 Dogfood Repair Batch 2 (GUI/routing/preview/campaign)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints as checkpoints_mod  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito import hybrid_routing, intent_router  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs, settings_api  # noqa: E402

# ruff: noqa: F811
from test_gui import gui  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
VIEWS = STATIC / "views"


# --------------------------------------------------------------------------- #
# B-29 + B-44 / H5-30: Permission modal shortcuts & literal security labels   #
# --------------------------------------------------------------------------- #

def test_b29_permission_modal_shortcuts_and_no_double_fire():
    src = (VIEWS / "permission.js").read_text(encoding="utf-8")
    # Capture-phase keydown with preventDefault + stopPropagation + resolved guard
    assert "document.addEventListener('keydown', permKeydown, true)" in src
    assert "document.removeEventListener('keydown', permKeydown, true)" in src
    assert "e.preventDefault(); e.stopPropagation();" in src
    assert "if (resolved || !permModal" in src
    # Required 4-tier shortcuts: Y=allow_once, S=allow_session, P=allow_project, N/Escape=deny
    assert "choose('allow_once')" in src
    assert "choose('allow_session')" in src
    assert "k === 'p' && canProjectAllow" in src
    assert "choose('allow_project')" in src
    assert "(k === 'n' || k === 'escape')" in src
    assert "choose('deny')" in src
    # Focus moves off background textarea into the modal
    assert "primaryBtn.focus()" in src
    # Shortcuts are scoped strictly to the active connected modal, ignore repeat/IME,
    # and yield when an editable element has focus
    assert "!permModal.box || !permModal.box.isConnected" in src
    assert "e.repeat || e.isComposing || e.keyCode === 229" in src
    assert "t === 'INPUT' || t === 'TEXTAREA' || t === 'SELECT'" in src


def test_b44_h530_persona_flair_never_overrides_security_or_domain_buttons():
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    perm_js = (VIEWS / "permission.js").read_text(encoding="utf-8")
    scope_js = (VIEWS / "index_scope.js").read_text(encoding="utf-8")

    assert "GENERIC_PERSONA_LABELS = new Set(['ok', 'submit', 'confirm'])" in app_js
    assert "!b.noPersona" in app_js
    assert "noPicard: true, noPersona: true" in perm_js
    assert "noPicard: true, noPersona: true" in scope_js
    assert "Apply & Reindex" in scope_js
    for literal in ("Allow Once", "Allow for Session", "Always Allow", "Deny & Redirect"):
        assert literal in perm_js


# --------------------------------------------------------------------------- #
# H5-33: External root add refuses host-denylisted & sensitive paths          #
# --------------------------------------------------------------------------- #

def test_h533_add_external_root_refuses_denylisted_and_sensitive_paths(
        tmp_path, monkeypatch, gui):  # noqa: F811
    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    aws_dir = fake_home / ".aws"
    gnupg_dir = fake_home / ".gnupg"
    bashrc = fake_home / ".bashrc"
    for d in (ssh_dir, aws_dir, gnupg_dir):
        d.mkdir(parents=True, exist_ok=True)
    bashrc.write_text("export FOO=1\n", encoding="utf-8")
    symlink_ssh = tmp_path / "harmless_link"
    has_symlink = True
    try:
        symlink_ssh.symlink_to(ssh_dir, target_is_directory=True)
    except OSError:
        has_symlink = False

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    cfg_path = tmp_path / "user_config.toml"
    cfg_path.write_text("[universal]\n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(settings_api, "USER_CONFIG", cfg_path)

    sys_dir = (Path(os.environ.get("SystemRoot", r"C:\Windows"))
               if os.name == "nt" else Path("/etc"))
    bad_paths = [ssh_dir, aws_dir, gnupg_dir, bashrc, fake_home, sys_dir]
    if has_symlink:
        bad_paths.append(symlink_ssh)
    for bad in bad_paths:
        status, body = gui.post("/api/external/roots", {
            "action": "add",
            "kind": "read",
            "value": str(bad),
        })
        assert status == 400, (bad, status, body)
        assert body["ok"] is False
        assert body["detail"]

    # Nothing denylisted was persisted to user config or live state
    assert "allowed_read_roots" not in cfg_path.read_text(encoding="utf-8")
    assert ".ssh" not in str(core.STATE.external_roots_and_grants()["allowed_read_roots"])

    # Safe external directory still succeeds
    safe_dir = tmp_path / "docs_ref"
    safe_dir.mkdir()
    status, body = gui.post("/api/external/roots", {
        "action": "add",
        "kind": "read",
        "value": str(safe_dir),
    })
    assert status == 200, body
    assert body["ok"] is True
    assert safe_dir.resolve().as_posix() in body["allowed_read_roots"]


# --------------------------------------------------------------------------- #
# B-25 / H5-25 & B-26: Package commands in /api/commands & single slash       #
# --------------------------------------------------------------------------- #

def test_b25_b26_commands_api_scans_packages_and_slash_menu_single_slash(
        tmp_path, monkeypatch, gui):  # noqa: F811
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr(core.STATE, "root", proj)

    user_state = tmp_path / "user_state"
    user_pkg_cmd = user_state / "packages" / "u-pack" / "commands" / "hello.md"
    user_pkg_cmd.parent.mkdir(parents=True, exist_ok=True)
    user_pkg_cmd.write_text("---\ndescription: User hello\n---\nSay hello\n",
                            encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", user_state)

    proj_pkg_cmd = (
        proj / ".pedacito" / "packages" / "mini-check"
        / "commands" / "mini-check.md"
    )
    proj_pkg_cmd.parent.mkdir(parents=True, exist_ok=True)
    proj_pkg_cmd.write_text(
        "---\ndescription: Run mini check sk-1234567890abcdef12345678\n---\n"
        "Check everything\n",
        encoding="utf-8",
    )

    # Symlink escaping package root must be ignored
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "commands").mkdir()
    (outside_dir / "commands" / "escape.md").write_text("bad", encoding="utf-8")
    (proj / ".pedacito" / "packages" / "bad-link").symlink_to(outside_dir)

    status, body = gui.get("/api/commands")
    assert status == 200 and body["ok"] is True
    by_name = {c["name"]: c for c in body["commands"]}
    assert "mini-check" in by_name
    assert by_name["mini-check"]["scope"] == "project"
    assert by_name["mini-check"]["slash"] == "/mini-check"
    assert "sk-1234567890" not in by_name["mini-check"]["description"]
    assert "hello" in by_name
    assert by_name["hello"]["scope"] == "user"
    assert "escape" not in by_name

    # B-26: chat.js #slashMenu renders '/<name>' once (no separate '/' ctx-kind)
    chat_js = (VIEWS / "chat.js").read_text(encoding="utf-8")
    slash_block = chat_js[chat_js.index('id="slashMenu"'):chat_js.index('const optsBox')]
    assert '<span class="ctx-kind">/</span>' not in slash_block
    assert "'/' + cleanName" in slash_block


# --------------------------------------------------------------------------- #
# B-28: Auto-route routes imperative edits to task, keeps questions as ask    #
# --------------------------------------------------------------------------- #

def test_b28_imperative_edits_route_to_task_and_questions_stay_ask(monkeypatch):
    cfg = Config()
    cfg.model = "qwen4-35b"
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.semantic_router_enabled = False

    imperatives = [
        "Add a one-line JSDoc comment in src/foo.js",
        "Add a one-line JSDoc comment to explain greet in src/foo.js",
        "Insert a header banner in src/main.js",
        "Remove unused import in app.py",
        "Rename handleClick to onClick in src/ui.js",
        "Update timeout value in config.toml",
        "Delete dead helper in src/utils.js",
        "Fix off-by-one bug in src/core.js",
        "Write unit tests in tests/core.test.js",
        "Wire audio cue into src/game.js",
    ]
    for prompt in imperatives:
        dec = intent_router.route_intent(prompt, None, cfg)
        assert dec.resolved_route == "task", (prompt, dec)
        assert dec.requires_mutation is True, prompt

    # Even if an advisory semantic router misclassifies a concrete edit as "ask",
    # the concrete imperative guard preserves "task".
    monkeypatch.setattr(
        hybrid_routing, "semantic_chat_route",
        lambda *a, **k: ("ask", {
            "router_backend": "mock",
            "router_model": "mock",
            "router_confidence": 0.9,
            "router_latency_ms": 1.0,
            "router_fallback_reason": "",
        }),
    )
    dec_sem = intent_router.route_intent(
        "Add a one-line JSDoc comment in src/foo.js", None, cfg,
        semantic_router_enabled=True,
    )
    assert dec_sem.resolved_route == "task"
    assert dec_sem.requires_mutation is True

    questions = [
        "What does src/foo.js do?",
        "Explain how src/foo.js works.",
        "How does the JSDoc parser work?",
    ]
    for q in questions:
        dec = intent_router.route_intent(q, None, cfg)
        assert dec.resolved_route == "ask", (q, dec)
        assert dec.requires_mutation is False, q


# --------------------------------------------------------------------------- #
# B-30: Raw tool-call JSON filtered from GUI chat stream & final messages     #
# --------------------------------------------------------------------------- #

def test_b30_feed_strips_streamed_tool_call_json_preserves_prose(gui):  # noqa: F811
    job = core.STATE.begin_job("task", "test stream filter")
    client = SimpleNamespace(site="answer")
    feed = jobs._Feed(client, job)

    chunks = [
        "Checking ",
        "the file now.\n",
        '{"tool_calls": [{"tool": "read", ',
        '"arguments": {"file": "src/foo.js"}}]}\n',
        "Config example: ",
        '{"port": 8080, "debug": false}\n',
        '```json\n{"tool": "finish", "summary": "done"}\n```\n',
        '{"action": "read", "file": "src/bar.js"}\n',
        "All done!",
    ]
    for ch in chunks:
        feed.token(ch)
    mid = feed.finish("")

    try:
        text = core.STATE.message_text(mid)
    finally:
        core.STATE.end_job(job)

    assert "Checking the file now." in text
    assert '{"port": 8080, "debug": false}' in text
    assert "All done!" in text
    assert '"tool_calls"' not in text
    assert '"tool": "finish"' not in text
    assert '"action": "read"' not in text


# --------------------------------------------------------------------------- #
# H5-23: profile_details accurate is_hosted and is_image_model                #
# --------------------------------------------------------------------------- #

def test_h523_profile_catalog_reports_hosted_and_image_models():
    cfg = Config()
    cfg.active_profile = "local-qwen"
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.model = "Qwen4-35B-A3B"
    cfg.profiles = {
        "local-qwen": {
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "Qwen4-35B-A3B",
        },
        "deepseek-flash": {
            "provider": "deepseek",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
        },
        "gemini-4-hydrogen": {
            "provider": "gemini",
            "model": "gemini-4-hydrogen",
        },
        "qwen-image-2512": {
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "Qwen-Image-2512-GGUF",
        },
        "custom-img": {
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "custom-sd-cpp",
            "modality": "image",
        },
    }

    details = {p["name"]: p for p in core.profile_catalog(cfg, {})}
    assert details["local-qwen"]["is_hosted"] is False
    assert details["local-qwen"]["is_image_model"] is False
    assert details["deepseek-flash"]["is_hosted"] is True
    assert details["gemini-4-hydrogen"]["is_hosted"] is True
    assert details["qwen-image-2512"]["is_hosted"] is False
    assert details["qwen-image-2512"]["is_image_model"] is True
    assert details["qwen-image-2512"]["modality"] == "image"
    assert details["custom-img"]["is_image_model"] is True


# --------------------------------------------------------------------------- #
# H5-27: POST /api/stop honors body.session_id                                #
# --------------------------------------------------------------------------- #

def test_h527_post_stop_honors_body_session_id(gui):  # noqa: F811
    st, created = gui.post("/api/gui/sessions/new", {"title": "Tab B", "activate": False})
    assert st == 200
    sid_b = created["session_id"]
    state_default = core.REGISTRY.default()
    state_b = core.REGISTRY.get(sid_b, create=False)
    assert state_b is not None

    job_default = state_default.begin_job("task", "job A")
    job_b = state_b.begin_job("task", "job B")
    try:
        # Stop specifically Tab B via JSON body session_id
        status, body = gui.post("/api/stop", {"session_id": sid_b})
        assert status == 200 and body["ok"] is True
        assert job_b.cancelled is True
        assert job_default.cancelled is False

        # Unknown session_id must return 404, not silently touch default
        status_404, body_404 = gui.post("/api/stop", {"session_id": "gui-nonexistent"})
        assert status_404 == 404 and body_404["ok"] is False
        assert job_default.cancelled is False
    finally:
        state_default.end_job(job_default)
        state_b.end_job(job_b)
        gui.post("/api/gui/sessions/close", {"session_id": sid_b})


# --------------------------------------------------------------------------- #
# H5-32: POST /api/restore accepts valid checkpoint IDs (cp_XXXX)             #
# --------------------------------------------------------------------------- #

def test_h532_post_restore_accepts_checkpoint_ids(tmp_path, monkeypatch, gui):  # noqa: F811
    root = tmp_path / "proj_restore"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)
    target = root / "canary.txt"
    target.write_text("v1\n", encoding="utf-8")
    cp = checkpoints_mod.create_checkpoint(root, "v1 checkpoint", mode="manual")
    cp_id = cp["id"]
    assert cp_id.startswith("cp_")

    target.write_text("v2\n", encoding="utf-8")
    status, body = gui.post("/api/restore", {"snapshot": cp_id})
    assert status == 200, body
    assert body["ok"] is True
    assert target.read_text(encoding="utf-8") == "v1\n"

    # Also test short prefix cp_XXXX
    target.write_text("v3\n", encoding="utf-8")
    prefix = "_".join(cp_id.split("_")[:2])
    status2, body2 = gui.post("/api/restore", {"snapshot": prefix})
    assert status2 == 200, body2
    assert body2["ok"] is True
    assert target.read_text(encoding="utf-8") == "v1\n"


# --------------------------------------------------------------------------- #
# H5-28 & H5-34: Campaign cockpit worker profile & protected branch guidance  #
# --------------------------------------------------------------------------- #

def test_h528_h534_campaign_cockpit_worker_profiles_and_branch_guidance(
        tmp_path, monkeypatch, gui):  # noqa: F811
    camp_js = (VIEWS / "campaign.js").read_text(encoding="utf-8")
    assert "wp.assigned_profile || wp.worker_profile || wp.profile || wp.profile_tier" in camp_js
    assert "Create & checkout" in camp_js
    assert "/api/git/branch" in camp_js

    # Initialize a git repo on branch 'master' inside a test project root
    root = tmp_path / "proj_git"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)
    subprocess.run(["git", "init", "-b", "master"], cwd=root, check=True,
                   capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"],
                   cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"],
                   cwd=root, check=True, capture_output=True)
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True,
                   capture_output=True)

    st_plan, plan_res = gui.post("/api/campaign/plan", {
        "goal": "Add feature safely",
        "use_worktrees": True,
        "work_packages": [
            {"wp_id": "WP-1", "title": "Core", "profile_tier": "qwopus-9b"},
            {"wp_id": "WP-2", "title": "UI", "profile_tier": "qwen4-35b"},
        ],
    })
    assert st_plan == 200, plan_res
    assert plan_res["protected_branch"] is True
    assert plan_res["current_branch"] == "master"
    assert plan_res["suggested_branch"] == f"campaign/{plan_res['campaign_id']}"
    assert "master" in plan_res.get("branch_warning", "")

    st_det, det_res = gui.get(
        f"/api/campaign/detail?id={plan_res['campaign_id']}")
    assert st_det == 200, det_res
    assert det_res["campaign"]["protected_branch"] is True
    assert det_res["campaign"]["current_branch"] == "master"
    wps = {w["wp_id"]: w for w in det_res["work_packages"]}
    assert wps["WP-1"]["profile_tier"] == "qwopus-9b"
    assert wps["WP-2"]["profile_tier"] == "qwen4-35b"


# --------------------------------------------------------------------------- #
# H5-35: attention_state reports waiting_review while review is pending       #
# --------------------------------------------------------------------------- #

def test_h535_attention_state_waiting_review_while_job_active():
    st = core.State(session_id="gui-review-test", load_global_threads=False)
    job = st.begin_job("task", "editing")
    assert st.attention_state() == "running"

    rv = st.stage_review({
        "task": "edit app.py",
        "diffs": [],
        "writer": lambda: (True, "ok"),
    })
    assert st.attention_state() == "waiting_review"

    st._finish_review(rv, "applied", "ok")
    assert st.attention_state() == "running"
    st.end_job(job)
    assert st.attention_state() == "done"


# --------------------------------------------------------------------------- #
# B-33 / H5-29: Safe preview CORS without allow-same-origin                   #
# --------------------------------------------------------------------------- #

def test_b33_h529_preview_asset_cors_without_weakening_sandbox(tmp_path, monkeypatch, gui):  # noqa: F811
    root = tmp_path / "proj_preview"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)
    (root / "index.html").write_text(
        "<!doctype html><html><head></head><body><canvas></canvas></body></html>",
        encoding="utf-8",
    )
    (root / "assets").mkdir(exist_ok=True)
    (root / "assets" / "ship.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (root / "main.js").write_text("export const ok = 1;\n", encoding="utf-8")

    # /preview/ static assets get safe CORS + CORP headers
    for rel in ("assets/ship.png", "main.js"):
        st, hdrs, _ = gui.req("GET", f"/preview/{rel}", headers={"Origin": "null"})
        assert st == 200
        assert hdrs.get("Access-Control-Allow-Origin") == "null"
        assert hdrs.get("Cross-Origin-Resource-Policy") == "cross-origin"
        csp = hdrs.get("Content-Security-Policy", "")
        assert "sandbox allow-scripts" in csp
        assert "allow-same-origin" not in csp

    # /preview/ HTML keeps opaque-origin ACAO: null and sandboxed CSP
    st_h, hdrs_h, body_h = gui.req("GET", "/preview/index.html",
                                   headers={"Origin": "null"})
    assert st_h == 200
    assert hdrs_h.get("Access-Control-Allow-Origin") == "null"
    assert "allow-same-origin" not in hdrs_h.get("Content-Security-Policy", "")
    assert b"crossOrigin" in body_h

    # /api/* NEVER gets Access-Control-Allow-Origin: *
    st_api, hdrs_api, _ = gui.req("GET", "/api/state",
                                  headers={"Origin": "http://evil.example"})
    assert hdrs_api.get("Access-Control-Allow-Origin") != "*"
    assert st_api in (200, 403)
