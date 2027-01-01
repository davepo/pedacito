"""WP-91101 Slice 1B-3: fast project-open liveness, zero-deadlock concurrency,
internal-boot isolation, the WP-91105A `--prepush` partition and the UI
loading-indicator contract.

Covers:
1. A cold open of a ~1,300-file project reaches interactive readiness in
   < 3 s: STATE root/cfg/client/idx/agent are ready when `open_project`
   returns, `STATE.project_open` carries phase/heartbeat liveness, and the
   background workers (migration, index refresh, project detection, model
   probe, security scan) finish without lingering threads or a stuck lock.
2. Interactive operations (Security Acknowledge, /api/state status, thread
   save/load) never deadlock while `open_project` background workers are
   mid-flight (token/ownership fence, lock-short phase writes).
3. Internal boot jobs (project/index/check/open) never set chat-running
   state: `begin_job`/`end_job` persist nothing for them, SSE job events and
   `/api/state` carry the `internal_boot` marker, and `project_open` is
   always exposed.
4. The `select-prepush` unit/browser partition is disjoint, exhaustive and
   routes browser/Qt + serial-only modules to the dedicated Pass 2; the
   two-pass runner script and validate-ci wiring stay intact, and this file
   itself passes the Windows-portability AST checks.
5. Static UI contract: app.js `ProjectOpenBar`/`isInternalBootJob` heartbeat
   + stalled handling; chat.js composer gating on `isInternalBootJob`.

No Playwright/Qt: this module stays in the bounded parallel unit pass.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import ci_preflight  # noqa: E402

from pedacito import config as config_mod  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito import security as security_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs  # noqa: E402

STATIC_DIR = REPO / "pedacito" / "gui" / "static"
LOCALES_DIR = REPO / "pedacito" / "locales"
LOCALES = ("en", "es", "de", "fr", "ja", "pt-br", "zh")

PROJECT_OPENING_KEYS = {
    "gui.project_opening.title": set(),
    "gui.project_opening.phase_loading_config": set(),
    "gui.project_opening.phase_loading_index": set(),
    "gui.project_opening.phase_checking_git": set(),
    "gui.project_opening.phase_security_scan": set(),
    "gui.project_opening.phase_ready": set(),
    "gui.project_opening.step_of": {"step", "total"},
    "gui.project_opening.alive": {"secs"},
    "gui.project_opening.still_working": set(),
    "gui.project_opening.elapsed": {"secs"},
    "gui.project_opening.send_title": set(),
}

_OPEN_THREAD_PREFIXES = ("pedacito-project-open-bg", "pedacito-project-heartbeat")


# --- helpers ------------------------------------------------------------------


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """A hermetic HOME/XDG home so no config/state path can escape tmp_path."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    if os.name == "nt":
        appdata = home / "AppData" / "Roaming"
        localappdata = home / "AppData" / "Local"
        appdata.mkdir(parents=True)
        localappdata.mkdir(parents=True)
        monkeypatch.setenv("APPDATA", str(appdata))
        monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    return home


def _write_user_config() -> None:
    """A confirmed-local profile so config load + probe stay offline."""
    cfg_path = config_mod.USER_CONFIG
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        'default_profile = "local"\n'
        '[universal]\nvram_gb = 8\n'
        '[profiles.local]\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'model = "qwen3-8b"\n',
        encoding="utf-8",
    )


def _build_project(root: Path, count: int) -> Path:
    """A synthetic repo of `count` tiny files, statically indexed on disk."""
    root.mkdir(parents=True, exist_ok=True)
    pkg = root / "src"
    for i in range(count):
        sub = pkg / f"mod_{i // 100}"
        sub.mkdir(parents=True, exist_ok=True)
        (sub / f"file_{i:04d}.py").write_text(
            f"def fn_{i}(x):\n    return x\n", encoding="utf-8")
    build_cfg = Config()
    build_cfg._root = str(root)
    built = index_mod.build([str(root)], build_cfg, client=None, root=root,
                            summarise=False, verbose=False)
    assert len(built.files) >= count
    return root


def _open_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate()
            if t.is_alive() and t.name.startswith(_OPEN_THREAD_PREFIXES)]


def _wait_until(predicate, timeout: float, interval: float = 0.05) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _fresh_state(session_id: str) -> core.State:
    return core.State(session_id=session_id, load_global_threads=False)


# --- 1. fast cold open ---------------------------------------------------------


def test_cold_open_1300_files_interactive_readiness_under_3s(
        isolated_home, tmp_path, monkeypatch):
    """`open_project` returns interactive readiness fast on a 1,300-file repo:
    critical STATE is ready at return, liveness is present, and the deferred
    background work (migration/refresh/detection/probe/security scan) drains
    cleanly with no lingering thread or stuck STATE.lock."""
    _write_user_config()
    root = _build_project(tmp_path / "bigproj", 1300)

    st = _fresh_state("wp91101-fast-open")
    monkeypatch.setattr(jobs, "STATE", st)
    probed: list[str] = []
    monkeypatch.setattr(jobs, "_probe_server",
                        lambda client, cfg: probed.append(str(cfg.model)))

    t0 = time.perf_counter()
    jobs.open_project(str(root), "local", announce=False)
    elapsed = time.perf_counter() - t0
    assert elapsed < 3.0, (
        f"open_project interactive readiness took {elapsed:.2f}s (budget 3.0s)")

    # Critical interactive state is ready at return.
    assert st.root is not None
    assert Path(str(st.root)).resolve() == root.resolve()
    assert st.cfg is not None
    assert st.client is not None
    assert st.idx is not None
    assert st.agent is not None

    # project_open liveness surface is present and well-formed.
    po = st.project_open
    assert isinstance(po, dict)
    assert po["internal_boot"] is True
    assert po["started"] > 0
    assert po["heartbeat"] > 0
    assert po["phase"] in core.PROJECT_OPEN_PHASES
    assert po["label"]

    # The deferred background work completes (bounded, never forever).
    assert _wait_until(lambda: not st.project_open["active"], 60.0), (
        f"background project-open work never finished: {st.project_open}")
    assert st.project_open["phase"] == "ready"
    assert probed, "background model-server probe never ran"

    # No lingering boot threads and no deadlocked STATE.lock.
    assert _wait_until(lambda: not _open_threads(), 10.0), (
        [t.name for t in _open_threads()])
    assert st.lock.acquire(timeout=5.0)
    st.lock.release()


# --- 2. zero STATE.lock deadlock mid-open --------------------------------------


def test_interactive_ops_never_deadlock_while_open_workers_run(
        isolated_home, tmp_path, monkeypatch):
    """While the background open workers are mid-flight (refresh + security
    scan held on release events), the interactive surfaces the GUI uses during
    an open -- /api/state, thread save, Security Acknowledge -- must all
    complete. None may deadlock on STATE.lock or the security cache."""
    _write_user_config()
    root = _build_project(tmp_path / "smallproj", 40)

    st = _fresh_state("wp91101-deadlock")
    monkeypatch.setattr(jobs, "STATE", st)
    monkeypatch.setattr(jobs, "_probe_server", lambda client, cfg: None)

    refresh_release = threading.Event()
    scan_release = threading.Event()
    refresh_seen: list[Path] = []
    full_scan_seen: list[Path] = []
    real_security_status = security_mod.security_status

    def slow_refresh(idx, args, cfg, root_, verbose=False):
        refresh_seen.append(Path(str(root_)))
        assert refresh_release.wait(30.0), "refresh release never set"
        return idx

    def slow_security_status(*a, **kw):
        # Only the background worker's full scan (use_cache=False) is held;
        # the cached advisory path (use_cache=True) used by /api/state polls
        # and the ack route stays responsive (stale-while-revalidate).
        if not kw.get("use_cache", False):
            if a:
                full_scan_seen.append(Path(str(a[0])))
            assert scan_release.wait(30.0), "scan release never set"
        return real_security_status(*a, **kw)

    monkeypatch.setattr(jobs.cli_mod, "_refresh", slow_refresh)
    monkeypatch.setattr(security_mod, "security_status", slow_security_status)

    open_errors: list[BaseException] = []

    def run_open() -> None:
        try:
            jobs.open_project(str(root), "local", announce=False)
        except BaseException as exc:  # pragma: no cover - failure path
            open_errors.append(exc)

    open_thread = threading.Thread(target=run_open, daemon=True,
                                   name="wp91101-open")
    open_thread.start()
    open_thread.join(15.0)
    assert not open_thread.is_alive(), "open_project never returned"
    assert not open_errors, open_errors
    # The background worker is still blocked mid-open by design.
    assert st.project_open["active"] is True

    # The routes read the process-global STATE for the open project; mirror
    # what the GUI server sees while the open is in flight.
    with core.STATE.lock:
        prev_root, prev_cfg = core.STATE.root, core.STATE.cfg
        core.STATE.root, core.STATE.cfg = root, st.cfg
    try:
        # 1) /api/state status polls must answer quickly mid-open.
        for _ in range(5):
            box: dict = {}

            def poll_status() -> None:
                box["payload"] = st.status()

            poller = threading.Thread(target=poll_status, daemon=True)
            poller.start()
            poller.join(5.0)
            assert not poller.is_alive(), "/api/state status deadlocked"
            assert box["payload"]["project_open"]["active"] is True

        # 2) Saving the active thread must not deadlock either.
        saver = threading.Thread(target=st.save_active_thread, daemon=True)
        saver.start()
        saver.join(5.0)
        assert not saver.is_alive(), "save_active_thread deadlocked"

        # 3) Loading thread records (disk read off the lock) stays responsive.
        records = core.load_thread_records(root)
        assert isinstance(records, list)

        # 4) Security Acknowledge (POST /api/security/ack handler) completes
        # once the held scan release lands.
        scan_release.set()
        from pedacito.gui.routes.settings import _security_ack
        ack_box: dict = {}

        def run_ack() -> None:
            ack_box["result"] = _security_ack({}, {})

        acker = threading.Thread(target=run_ack, daemon=True)
        acker.start()
        acker.join(15.0)
        assert not acker.is_alive(), "Security Acknowledge deadlocked"
        assert ack_box["result"][0] == 200, ack_box["result"]
        assert refresh_seen, "background refresh never ran"
    finally:
        with core.STATE.lock:
            core.STATE.root, core.STATE.cfg = prev_root, prev_cfg

    # Releasing the refresh lets the background worker drain to "ready".
    refresh_release.set()
    assert _wait_until(lambda: not _open_threads(), 30.0), (
        [t.name for t in _open_threads()])
    assert _wait_until(lambda: not st.project_open["active"], 10.0)
    assert st.project_open["phase"] == "ready"
    assert full_scan_seen, "background full security scan never ran"
    assert st.lock.acquire(timeout=5.0)
    st.lock.release()


# --- 3. internal boot never sets chat-running state ----------------------------


def test_job_internal_boot_kind_classification():
    for kind in core.INTERNAL_BOOT_KINDS:
        job = core.Job(1, kind, "boot")
        assert job.internal_boot is True, kind
        assert core.job_is_internal_boot(job) is True, kind
        assert core.job_is_internal_boot(job, None) is True, kind
    for kind in (*core.RUN_KINDS, "ask"):
        job = core.Job(2, kind, "chat")
        assert job.internal_boot is False, kind
        assert core.job_is_internal_boot(job) is False, kind
    # Other infrastructure kinds are internal boot only with no model target.
    job = core.Job(3, "calibrate", "calibrate")
    assert core.job_is_internal_boot(job) is True
    job.target_model = "some-model"
    assert core.job_is_internal_boot(job) is False
    # An explicit marker always wins.
    job = core.Job(4, "task", "chat")
    job.internal_boot = True
    assert core.job_is_internal_boot(job) is True
    assert core.job_is_internal_boot(None) is False


def test_begin_end_job_never_persists_chat_running_for_internal_boot(
        monkeypatch):
    st = _fresh_state("wp91101-persist")
    persisted: list[str] = []
    monkeypatch.setattr(st, "_persist_session_status",
                        lambda status: persisted.append(status))

    boot = st.begin_job("project", "Opening project")
    assert boot is not None and boot.active is True
    assert persisted == [], "internal boot persisted a chat status"
    assert st._current_persist_status() == ""
    starts = [e for e in st.bus._events
              if e.get("type") == "job" and e.get("state") == "start"]
    assert starts and starts[-1].get("internal_boot") is True

    st.end_job(boot)
    ends = [e for e in st.bus._events
            if e.get("type") == "job" and e.get("state") == "end"]
    assert ends and ends[-1].get("internal_boot") is True
    assert persisted == [], "internal boot end persisted a chat status"

    # A real chat run still persists running -> done.
    chat = st.begin_job("task", "chat run")
    assert persisted == ["running"]
    st.end_job(chat)
    assert persisted == ["running", "done"]


def test_api_state_exposes_project_open_and_internal_boot_job():
    st = _fresh_state("wp91101-state")
    st.begin_job("project", "Opening project")
    payload = st.status()
    po = payload.get("project_open")
    assert isinstance(po, dict)
    for key in ("active", "phase", "label", "started", "heartbeat",
                "internal_boot"):
        assert key in po, key
    assert po["internal_boot"] is True
    job_payload = payload.get("job")
    assert isinstance(job_payload, dict)
    assert job_payload["kind"] == "project"
    assert job_payload["internal_boot"] is True

    # Phase/heartbeat/finish lifecycle on the liveness surface.
    token = st.begin_project_open(time.time())
    assert token > 0
    assert st.update_project_open("loading_index", token=token) is True
    assert st.project_open["phase"] == "loading_index"
    assert st.touch_project_open(token) is True
    assert st.project_open["heartbeat"] > 0
    # A stale token can never mutate the current open.
    assert st.update_project_open("security_scan", token=token - 1) is False
    assert st.finish_project_open(token, phase="ready") is True
    assert st.project_open["active"] is False
    assert st.project_open["phase"] == "ready"


def test_static_ui_boot_gating_contract():
    """The loading indicator and composer gating are wired in the shipped JS."""
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    controls_js = (STATIC_DIR / "views" / "controls.js").read_text(
        encoding="utf-8")
    assert "export function ProjectOpenBar()" in controls_js
    assert "export function isInternalBootJob(j)" in controls_js
    assert "export function projectOpenInfo()" in controls_js
    assert "<${ProjectOpenBar} />" in app_js
    assert "ProjectOpenBar, composerControl, isInternalBootJob" in app_js
    # Heartbeat / stalled handling on the bar.
    assert "po-heartbeat" in controls_js
    assert "data-stalled" in controls_js
    assert "gui.project_opening.alive" in controls_js
    assert "gui.project_opening.still_working" in controls_js
    assert "gui.project_opening.elapsed" in controls_js
    assert "gui.project_opening.step_of" in controls_js
    # Escape must never stop an internal boot job.
    assert "isInternalBootJob(j)" in app_js

    chat_js = (STATIC_DIR / "views" / "chat.js").read_text(encoding="utf-8")
    assert "isInternalBootJob" in chat_js
    assert "bootJob" in chat_js
    assert "gui.project_opening.send_title" in chat_js
    # The composer never renders the chat-run danger/stop state for boot jobs.
    assert "disabled=${preflightBusy || bootJob" in chat_js


# --- 4. split --prepush shard selection ----------------------------------------


def test_prepush_partition_is_disjoint_exhaustive_and_routes_browser():
    report = ci_preflight.prepush_manifest(REPO)
    assert report["ok"], report["errors"]
    universe = set(ci_preflight.discover_test_files(REPO))
    unit = set(report["unit"])
    browser_modules = set(report["browser_modules"])
    assert not (unit & browser_modules), sorted(unit & browser_modules)[:10]
    assert unit | browser_modules == universe
    # Pass 1 (bounded parallel unit) excludes every browser/Qt + serial module.
    for rel in ci_preflight.BROWSER_HEAVY_TESTS:
        assert rel in browser_modules, f"browser module missing: {rel}"
    for rel in ci_preflight.SERIAL_ONLY_TESTS:
        assert rel not in unit
        assert rel in set(report["browser"])
    for node in ci_preflight.SERIAL_ONLY_NODES:
        assert node in report["browser"]
    # Key Playwright/Qt modules are routed to the dedicated Pass 2.
    for key in ("tests/test_browser_crucible.py", "tests/test_domcheck.py",
                "tests/test_wp9106_desktop_pyside6.py",
                "tests/test_v094_gui_execution_controls.py"):
        assert key in browser_modules, key
    # This unit test file itself belongs to the bounded unit pass.
    assert "tests/test_wp91101_fast_open_liveness.py" in unit


def test_select_prepush_cli_outputs_parse_cleanly(capsys):
    rc = ci_preflight.main(["select-prepush", "--pass", "unit",
                            "--root", str(REPO)])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    unit_files = out.split()
    assert unit_files, "select-prepush unit printed nothing"
    assert all(f.startswith("tests/") and f.endswith(".py") for f in unit_files)
    assert len(unit_files) == len(set(unit_files))

    rc = ci_preflight.main(["select-prepush", "--pass", "browser", "--json",
                            "--root", str(REPO)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["pass"] == "browser"
    assert payload["manifest"]["ok"] is True
    assert not payload["missing"]
    browser_files = payload["files"]
    assert set(browser_files) & set(unit_files) == set()
    for rel in ci_preflight.BROWSER_HEAVY_TESTS:
        assert rel in browser_files, rel


def test_validate_ci_wiring_and_portability_of_this_file():
    # validate-ci is still a wired subcommand of the shared preflight CLI.
    parser = ci_preflight.build_parser()
    subactions = [a for a in parser._actions
                  if hasattr(a, "choices") and isinstance(a.choices, dict)]
    assert subactions and "validate-ci" in subactions[0].choices
    assert "select-prepush" in subactions[0].choices
    # The portability checks validate-ci enforces pass for this new file.
    report = ci_preflight.check_portability(
        REPO, paths=["tests/test_wp91101_fast_open_liveness.py"])
    assert report["ok"], report["errors"]


def test_local_prepush_runner_is_two_bounded_passes():
    script = (REPO / "scripts" / "run_local_full_pytest.sh").read_text(
        encoding="utf-8")
    # Pass 1: bounded parallel unit workers, never the whole suite unbounded.
    assert "select-prepush --pass unit" in script
    assert "min(8," in script, "pass 1 worker cap min(8, cpu) missing"
    assert '-n "$WORKERS_STR"' in script
    # Pass 2: dedicated serial (-n 0) browser/Qt + serial-only selection.
    assert "select-prepush --pass browser" in script
    assert "-n 0" in script
    assert "Pass 1" in script and "Pass 2" in script


# --- 5. locale parity for the project-open indicator ---------------------------


def test_locale_files_carry_project_opening_keys_with_parity():
    catalogs = {}
    for loc in LOCALES:
        data = json.loads((LOCALES_DIR / f"{loc}.json").read_text(
            encoding="utf-8"))
        catalogs[loc] = data
        for key, placeholders in PROJECT_OPENING_KEYS.items():
            assert key in data, f"{loc}.json missing {key}"
            value = data[key]
            assert isinstance(value, str) and value.strip(), f"{loc}.{key}"
            found = set(re.findall(r"\{(\w+)\}", value))
            assert found == placeholders, (
                f"{loc}.{key}: placeholders {found} != {placeholders}")
    # Exact key-set parity across all locales for the whole catalog.
    reference = set(catalogs["en"])
    for loc in LOCALES[1:]:
        assert set(catalogs[loc]) == reference, (
            f"{loc}.json key parity drift vs en.json")