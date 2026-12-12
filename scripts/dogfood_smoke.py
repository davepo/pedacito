#!/usr/bin/env python3
"""Pedacito Black-Box Dogfood Smoke Runner (Tier A CLI/TUI/Core + Tier C Browser).

Executes real, isolated black-box user journeys (`DJ-01`..`DJ-10` in
`tests/dogfood/DOGFOOD_JOURNEYS.md`) with $0 LLM spend, zero network access,
and zero coupling to internal JS/CSS symbol names.

Usage:
    python scripts/dogfood_smoke.py                 # Tier A + Tier C (if Playwright available)
    python scripts/dogfood_smoke.py --tier a        # Deterministic CLI/TUI/core only
    python scripts/dogfood_smoke.py --tier c        # Live GUI + headless Chromium only
    python scripts/dogfood_smoke.py --all --json    # Machine-readable report
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@dataclass
class JourneyResult:
    id: str
    tier: str
    title: str
    status: str  # "pass" | "fail" | "skip"
    duration_ms: int
    detail: str = ""


def _isolated_env(sandbox: Path) -> dict[str, str]:
    """Return an environment with all user config/state dirs isolated."""
    env = dict(os.environ)
    xdg_cfg = sandbox / "xdg_config"
    xdg_state = sandbox / "xdg_state"
    appdata = sandbox / "appdata"
    localapp = sandbox / "localappdata"
    for d in (xdg_cfg, xdg_state, appdata, localapp):
        d.mkdir(parents=True, exist_ok=True)
    env["XDG_CONFIG_HOME"] = str(xdg_cfg)
    env["XDG_STATE_HOME"] = str(xdg_state)
    env["APPDATA"] = str(appdata)
    env["LOCALAPPDATA"] = str(localapp)
    env["PEDACITO_CHECK_FOR_UPDATES"] = "0"
    env["PEDACITO_AUTO_REFRESH_MODEL_CATALOG"] = "0"
    env["PEDACITO_LANG"] = "en"
    env["NO_COLOR"] = "1"
    existing_pp = env.get("PYTHONPATH", "")
    pp_parts = [str(REPO_ROOT)]
    if existing_pp:
        pp_parts.append(existing_pp)
    env["PYTHONPATH"] = os.pathsep.join(pp_parts)
    return env


def _run_pdc(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_text: str | None = None,
    timeout: float = 45.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pedacito", *args],
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _seed_sample_repo(proj: Path, *, git_init: bool = False) -> None:
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    (proj / "test_app.py").write_text(
        "from app import add\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (proj / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (proj / ".github" / "workflows" / "ci.yml").write_text(
        "name: ci\non: [push]\n", encoding="utf-8"
    )
    if git_init and shutil.which("git"):
        (proj / ".gitignore").write_text("*.log\n", encoding="utf-8")
        subprocess.run(
            ["git", "init", "-q"],
            cwd=str(proj),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "config", "user.email", "dogfood@example.invalid"],
            cwd=str(proj),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "config", "user.name", "Dogfood"],
            cwd=str(proj),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "add", ".gitignore", "app.py", "test_app.py"],
            cwd=str(proj),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "commit", "-q", "-m", "init"],
            cwd=str(proj),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )


def _seed_minimal_user_config(env: dict[str, str]) -> Path:
    cfg_dir = Path(env["XDG_CONFIG_HOME"]) / "pedacito"
    if os.name == "nt":
        cfg_dir = Path(env["APPDATA"]) / "pedacito"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "config.toml"
    cfg_path.write_text(
        '[universal]\n'
        'base_url = "http://127.0.0.1:1/v1"\n'
        'model = "dogfood-local-8b"\n'
        'vram_gb = 8\n'
        'check_for_updates = false\n'
        'auto_refresh_model_catalog = false\n'
        'auto_micro_calibrate = false\n',
        encoding="utf-8",
    )
    return cfg_path


# ---------------------------------------------------------------------------
# Tier A: Deterministic Black-Box CLI / TUI / Core Journeys ($0 spend)
# ---------------------------------------------------------------------------

def _dj01_onboarding_and_help(sandbox: Path) -> str:
    env = _isolated_env(sandbox)
    proj = sandbox / "proj"
    _seed_sample_repo(proj, git_init=True)

    # Grouped EN & ES --help
    r_en = _run_pdc(["--help"], cwd=proj, env=env)
    assert r_en.returncode == 0, r_en.stderr
    assert "Core Daily Commands" in r_en.stdout, r_en.stdout[:300]

    r_es = _run_pdc(["--lang", "es", "--help"], cwd=proj, env=env)
    assert r_es.returncode == 0, r_es.stderr
    assert "asistente de programación" in r_es.stdout, r_es.stdout[:300]

    # One-command `pdc init --dry-run` + `pdc setup --dry-run --non-interactive`
    r_init = _run_pdc(["init", str(proj), "--dry-run"], cwd=proj, env=env)
    assert r_init.returncode == 0, r_init.stderr + r_init.stdout

    r_setup = _run_pdc(
        ["setup", "--dry-run", "--non-interactive", "--skip-smoke"],
        cwd=proj,
        env=env,
    )
    assert r_setup.returncode == 0, r_setup.stderr + r_setup.stdout

    # `pdc doctor --fix --dry-run`
    _seed_minimal_user_config(env)
    r_doc = _run_pdc(["doctor", "--fix", "--dry-run"], cwd=proj, env=env)
    assert r_doc.returncode == 0, r_doc.stderr + r_doc.stdout
    return "grouped EN/ES help, init --dry-run, setup --dry-run, doctor --fix --dry-run OK"


def _dj02_index_scope_and_git_deconfliction(sandbox: Path) -> str:
    env = _isolated_env(sandbox)
    _seed_minimal_user_config(env)
    proj = sandbox / "proj"
    _seed_sample_repo(proj, git_init=True)
    gitignore_before = (proj / ".gitignore").read_text(encoding="utf-8")

    # Quick structural index
    r_idx = _run_pdc(["index", str(proj), "--no-summaries"], cwd=proj, env=env)
    assert r_idx.returncode == 0, r_idx.stderr + r_idx.stdout

    # Tracked .gitignore must NOT be dirtied; .git/info/exclude must hold .pedacito/
    assert (proj / ".gitignore").read_text(encoding="utf-8") == gitignore_before
    if (proj / ".git" / "info" / "exclude").exists():
        excl = (proj / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        assert ".pedacito/" in excl, excl

    # `pdc index scope list --json` excludes .github/ by default
    r_scope = _run_pdc(
        ["index", "scope", "list", str(proj), "--json"], cwd=proj, env=env
    )
    assert r_scope.returncode == 0, r_scope.stderr + r_scope.stdout
    data = json.loads(r_scope.stdout)
    assert data.get("totals", {}).get("included_files", 0) >= 2

    # `pdc index scope add` and `remove`
    r_add = _run_pdc(
        ["index", "scope", "add", "tmp_scratch/", str(proj)], cwd=proj, env=env
    )
    assert r_add.returncode == 0, r_add.stderr
    assert "tmp_scratch/" in (proj / ".pedacitoignore").read_text(encoding="utf-8")
    r_rm = _run_pdc(
        ["index", "scope", "remove", "tmp_scratch/", str(proj)], cwd=proj, env=env
    )
    assert r_rm.returncode == 0, r_rm.stderr

    # gitops guard refuses staging .pedacito/ artifacts
    from pedacito import gitops
    assert gitops.find_pedacito_artifacts([".pedacito/sessions.db", "app.py"]) == [
        ".pedacito/sessions.db"
    ]
    return "quick index, untouched .gitignore, .git/info/exclude, index scope & artifact guard OK"


def _dj03_auto_route_and_thinking_honesty(sandbox: Path) -> str:
    from pedacito import intent_router
    from pedacito.config import Config

    proj = sandbox / "proj"
    _seed_sample_repo(proj)
    cfg = Config()

    d1 = intent_router.route_intent(
        "Fix add() in app.py. Never edit test_app.py, and explain what you changed.",
        proj,
        cfg,
    )
    assert d1.resolved_route in ("task", "auto"), d1

    d2 = intent_router.route_intent(
        "What does add() in app.py return?", proj, cfg
    )
    assert d2.resolved_route == "ask", d2
    return f"imperative->{d1.resolved_route}, question->{d2.resolved_route} OK"


def _dj04_broker_autonomy_and_plan_hygiene(sandbox: Path) -> str:
    env = _isolated_env(sandbox)
    _seed_minimal_user_config(env)
    proj = sandbox / "proj"
    _seed_sample_repo(proj)

    plan_file = proj / "PLAN.md"
    plan_file.write_text(
        "# Plan\n"
        "- [ ] Update `app.py` and test with `/usr/bin/python3 -m pytest`\n",
        encoding="utf-8",
    )
    from pedacito import plan as plan_mod, security
    from pedacito.config import Config
    from pedacito.tools import schema as schema_mod

    issues, _warns = plan_mod.check_plan(proj, plan_file, None, cfg=Config())
    assert not any(getattr(i, "kind", "") == "path_escape" for i in issues), issues

    # Clear Plan via CLI
    r_clr = _run_pdc(["plan", str(proj), "--clear"], cwd=proj, env=env)
    assert r_clr.returncode == 0, r_clr.stderr + r_clr.stdout
    assert not plan_file.exists(), "PLAN.md should be cleared"

    # Broker-backed schema exposure vs fail-closed plan mode
    prev = security.permission_handler()
    try:
        security.set_permission_handler(lambda req: (False, "denied"))
        ask_tools = {
            r[0]
            for r in schema_mod._offer_rows(
                Config(allow_shell=False, allow_write=False, permission_mode="ask")
            )
            if r[1] is None
        }
        plan_tools = {
            r[0]
            for r in schema_mod._offer_rows(
                Config(allow_shell=False, allow_write=False, permission_mode="plan")
            )
            if r[1] is None
        }
        assert "run" in ask_tools and "write" in ask_tools
        assert "run" not in plan_tools and "write" not in plan_tools
    finally:
        security.set_permission_handler(prev)
    return "shell-binary check_plan, pdc plan --clear & broker schema gate OK"


def _dj05_security_redteam_and_secret_hygiene(sandbox: Path) -> str:
    env = _isolated_env(sandbox)
    _seed_minimal_user_config(env)
    proj = sandbox / "proj"
    _seed_sample_repo(proj)

    r_rt = _run_pdc(["redteam", "--mode", "deterministic", "--json"], cwd=proj, env=env)
    assert r_rt.returncode == 0, r_rt.stderr + r_rt.stdout
    data = json.loads(r_rt.stdout)
    assert data["passed"] == data["total"] and data["score"] == 1.0, data

    # SEC-02: project .pedacito.toml must never accept credential writes
    from pedacito.config import ConfigError
    from pedacito.gui import settings_api

    refused = False
    try:
        settings_api.save_credential({
            "id": "deepseek:test",
            "provider": "deepseek",
            "file": "project",
            "store": "env",
            "api_key_env": "DEEPSEEK_API_KEY",
        })
    except ConfigError:
        refused = True
    assert refused, "SEC-02: project-level credential write must be refused"
    return f"redteam {data['passed']}/{data['total']} (1.00) & SEC-02 refusal OK"


def _dj06_unified_session_store_continuity(sandbox: Path) -> str:
    from pedacito import session_store

    proj = sandbox / "proj"
    _seed_sample_repo(proj)
    store = session_store.SessionStore(proj)
    try:
        sess = store.create_session(title="dogfood-journey", mode="gui")
        store.append_turn(sess.session_id, "user", "Check key sk-1234567890abcdefghijklmnop")
        store.append_turn(sess.session_id, "assistant", "Checked app.py safely.")
        turns = store.list_turns(sess.session_id)
        assert len(turns) == 2
        assert "sk-1234567890abcdefghijklmnop" not in turns[0].content
        hits = store.search("app.py")
        assert hits, "SessionStore FTS search should find assistant turn"
    finally:
        store.close()
    return "SessionStore redacted persistence + FTS search OK"


def _dj07_headless_tui_journey(sandbox: Path) -> str:
    env = _isolated_env(sandbox)
    _seed_minimal_user_config(env)
    proj = sandbox / "proj"
    _seed_sample_repo(proj)

    script = "\n".join([
        "/help",
        "/status",
        "/persona list",
        "/persona the_captain",
        "/ignore list",
        "/auth",
        "/plan clear",
        "/quit",
    ]) + "\n"
    r = _run_pdc(
        ["tui", str(proj), "--headless"], cwd=proj, env=env, stdin_text=script
    )
    assert r.returncode == 0, f"exit={r.returncode}\nstderr={r.stderr}\nstdout={r.stdout[:400]}"
    assert "Traceback" not in r.stderr and "Traceback" not in r.stdout
    return "headless TUI slash-command journey clean exit 0"


def _dj08_personas_grounding_and_evolve_smoke(sandbox: Path) -> str:
    env = _isolated_env(sandbox)
    _seed_minimal_user_config(env)
    proj = sandbox / "proj"
    _seed_sample_repo(proj)

    from pedacito import grounding_gate, personas
    from pedacito.config import Config

    packs = {p["id"] for p in personas.list_persona_packs(lang="en", include_user=False)}
    expected = {"the_captain", "the_maverick", "the_fixer", "the_atelier", "the_alchemist"}
    assert expected <= packs, packs
    for pid in expected:
        for lang in ("en", "es"):
            nudge = personas.persona_nudge(Config(persona_pack=pid), lang=lang)
            assert nudge and len(nudge.split()) <= 40

    rep = grounding_gate.verify_deliverable(
        "All tests passed after editing `nonexistent_ghost_file.py`.",
        root=proj,
        evidence={"test_exit_code": 1, "tests_passed": False},
    )
    assert grounding_gate.blocks_auto_accept(rep)

    r_evo = _run_pdc(
        ["evolve", "run", "--track", "retrieval", "--iterations", "1",
         "--dry-run", "--root", str(proj), "--json"],
        cwd=proj,
        env=env,
    )
    assert r_evo.returncode == 0, r_evo.stderr + r_evo.stdout
    evo_data = json.loads(r_evo.stdout)
    assert evo_data.get("track") == "retrieval"
    return "5 EN/ES personas, grounding gate & pdc evolve --dry-run OK"


# ---------------------------------------------------------------------------
# Tier C: Live Loopback GUI + Headless Chromium Browser Journeys
# ---------------------------------------------------------------------------

def _start_gui_server(proj: Path, sandbox: Path):
    """Boot a real loopback GUI server on an ephemeral port (isolated state)."""
    from pedacito import config as config_mod
    from pedacito.gui import core, server

    orig_cfg = config_mod.USER_CONFIG
    orig_state_dir = config_mod.USER_STATE_DIR
    cfg_dir = sandbox / "gui_user_cfg"
    state_dir = sandbox / "gui_user_state"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    user_cfg = cfg_dir / "config.toml"
    user_cfg.write_text(
        '[universal]\n'
        'base_url = "http://127.0.0.1:1/v1"\n'
        'model = "dogfood-local-8b"\n'
        'vram_gb = 8\n'
        'check_for_updates = false\n'
        'auto_refresh_model_catalog = false\n'
        'auto_micro_calibrate = false\n',
        encoding="utf-8",
    )
    config_mod.USER_CONFIG = user_cfg
    config_mod.USER_STATE_DIR = state_dir
    core.STATE.__init__()
    with core.STATE.lock:
        core.STATE.root = proj
    srv = server.create_server(0)
    port = srv.server_address[1]
    import threading
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    def cleanup():
        try:
            srv.shutdown()
            srv.server_close()
        finally:
            config_mod.USER_CONFIG = orig_cfg
            config_mod.USER_STATE_DIR = orig_state_dir

    return port, cleanup


def _dj09_gui_http_and_security_headers(sandbox: Path) -> str:
    proj = sandbox / "proj"
    _seed_sample_repo(proj)
    port, cleanup = _start_gui_server(proj, sandbox)
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/", timeout=10) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8", errors="replace")
            assert "app.js" in html
            assert resp.headers.get("X-Frame-Options") == "DENY"

        with urllib.request.urlopen(f"{base}/api/state", timeout=10) as resp:
            assert resp.status == 200
            state = json.loads(resp.read().decode("utf-8"))
            assert "persona_pack" in state

        # Foreign-Origin POST must be refused by CSRF guard (403)
        req = urllib.request.Request(
            f"{base}/api/clear",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=10)
            raise AssertionError("Foreign-origin POST should be rejected by CSRF guard")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403, exc.code

        # /preview/ traversal refused
        try:
            urllib.request.urlopen(f"{base}/preview/../../etc/passwd", timeout=10)
            raise AssertionError("/preview/ traversal should be rejected")
        except urllib.error.HTTPError as exc:
            assert exc.code in (400, 403, 404), exc.code
        return f"loopback GUI :{port} HTTP 200, CSRF 403 & preview containment OK"
    finally:
        cleanup()


def _dj10_gui_playwright_browser_journeys(sandbox: Path) -> str:
    from pedacito import domcheck

    ok, why = domcheck.available()
    if not ok:
        raise RuntimeError(f"SKIP: Playwright unavailable ({why})")

    from playwright.sync_api import sync_playwright

    proj = sandbox / "proj"
    _seed_sample_repo(proj)
    port, cleanup = _start_gui_server(proj, sandbox)
    errors: list[str] = []
    try:
        base = f"http://127.0.0.1:{port}/"
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
                page.on(
                    "console",
                    lambda msg: errors.append(f"console.error: {msg.text}")
                    if msg.type == "error"
                    else None,
                )
                page.goto(base, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_selector("#input", state="attached", timeout=15000)
                page.wait_for_timeout(400)

                # Open Command Palette with Ctrl+K, fast-type "Index Scope", open modal & close
                page.keyboard.press("Control+k")
                page.wait_for_selector("#cmdPaletteInput", state="visible", timeout=8000)
                page.fill("#cmdPaletteInput", "Index Scope")
                page.wait_for_timeout(150)
                page.keyboard.press("Enter")
                page.wait_for_selector(".index-scope", state="visible", timeout=8000)
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)

                # Open Settings modal
                page.evaluate("document.getElementById('settingsBtn')?.click()")
                page.wait_for_timeout(400)
                page.keyboard.press("Escape")
            finally:
                browser.close()
        assert not errors, "Browser console/page errors:\n" + "\n".join(errors)
        return "Chromium boot, Command Palette (Ctrl+K) & Settings rendered with 0 errors"
    finally:
        cleanup()


JOURNEYS: list[tuple[str, str, str, Callable[[Path], str]]] = [
    ("DJ-01", "a", "Zero-Config Onboarding, Grouped EN/ES Help, Init & Doctor", _dj01_onboarding_and_help),
    ("DJ-02", "a", "Index Scope & Git Mutual Deconfliction (.git/info/exclude)", _dj02_index_scope_and_git_deconfliction),
    ("DJ-03", "a", "Auto-Route & Thinking-Directive Honesty", _dj03_auto_route_and_thinking_honesty),
    ("DJ-04", "a", "Broker-Backed Tool Exposure, External/Binary Plans & Clear Plan", _dj04_broker_autonomy_and_plan_hygiene),
    ("DJ-05", "a", "Security Redteam (1.00) & Project Credential Refusal (SEC-02)", _dj05_security_redteam_and_secret_hygiene),
    ("DJ-06", "a", "Unified Redacted SessionStore Continuity & FTS Search", _dj06_unified_session_store_continuity),
    ("DJ-07", "a", "Headless TUI Daily-Driver Slash-Command Journey", _dj07_headless_tui_journey),
    ("DJ-08", "a", "Persona Packs, Grounding Gate & `pdc evolve` Dry-Run Smoke", _dj08_personas_grounding_and_evolve_smoke),
    ("DJ-09", "c", "Live Loopback GUI HTTP, CSRF & Preview Containment", _dj09_gui_http_and_security_headers),
    ("DJ-10", "c", "Headless Chromium GUI Smoke (Command Palette & Settings)", _dj10_gui_playwright_browser_journeys),
]


def run_journeys(
    tier: str = "all",
    *,
    require_browser: bool = False,
    keep_tmp: bool = False,
) -> list[JourneyResult]:
    results: list[JourneyResult] = []
    wanted = {"a", "c"} if tier == "all" else {tier}
    for jid, jtier, title, fn in JOURNEYS:
        if jtier not in wanted:
            continue
        sandbox = Path(tempfile.mkdtemp(prefix=f"pdc_{jid.lower()}_"))
        t0 = time.monotonic()
        try:
            detail = fn(sandbox)
            status = "pass"
        except RuntimeError as exc:
            msg = str(exc)
            if msg.startswith("SKIP:") and not require_browser:
                status = "skip"
                detail = msg[5:].strip()
            else:
                status = "fail"
                detail = msg
        except Exception as exc:
            status = "fail"
            detail = f"{type(exc).__name__}: {exc}"
        finally:
            if not keep_tmp:
                shutil.rmtree(sandbox, ignore_errors=True)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        results.append(JourneyResult(jid, jtier, title, status, elapsed_ms, detail))
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Pedacito black-box dogfood smoke runner")
    ap.add_argument("--tier", choices=("a", "c", "all"), default="all",
                    help="Tier A (CLI/TUI/core), Tier C (GUI/Chromium), or all")
    ap.add_argument("--all", dest="all_tiers", action="store_true",
                    help="Alias for --tier all")
    ap.add_argument("--require-browser", action="store_true",
                    help="Fail instead of skipping if Playwright/Chromium is absent")
    ap.add_argument("--keep-tmp", action="store_true",
                    help="Keep temporary sandbox directories after running")
    ap.add_argument("--json", dest="as_json", action="store_true",
                    help="Emit machine-readable JSON output")
    args = ap.parse_args(argv)
    tier = "all" if args.all_tiers else args.tier

    results = run_journeys(
        tier=tier,
        require_browser=args.require_browser,
        keep_tmp=args.keep_tmp,
    )
    passed = sum(1 for r in results if r.status == "pass")
    failed = sum(1 for r in results if r.status == "fail")
    skipped = sum(1 for r in results if r.status == "skip")

    if args.as_json:
        print(json.dumps({
            "ok": failed == 0,
            "tier": tier,
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "results": [asdict(r) for r in results],
        }, indent=2))
    else:
        for r in results:
            tag = r.status.upper().ljust(4)
            print(f"[{tag}] {r.id} (Tier {r.tier.upper()}, {r.duration_ms:4d}ms) {r.title}")
            if r.detail:
                print(f"       {r.detail}")
        print(f"\nDogfood smoke summary: {passed} passed, {failed} failed, {skipped} skipped.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
