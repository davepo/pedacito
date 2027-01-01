"""Shared test isolation.

Every test must be hermetic: it must never read the developer's real
`~/.config/pedacito/config.toml` (which can carry a `default_profile`, VRAM,
cache quantization and other settings that would change the result) and must
never honour ambient `PEDACITO_*` environment variables. This autouse fixture
points `USER_CONFIG` at a per-test path that does not exist, points the
per-user state folder (`USER_STATE_DIR`, where project-less chats and session
logs live) at a per-test path, drops any `PEDACITO_*` variables, and redirects
the environment `_user_config_dir()` prefers over `$HOME`
(`$XDG_CONFIG_HOME` on POSIX, `%APPDATA%` on Windows), so the whole suite is
deterministic regardless of the machine it runs on. All of those paths live
BESIDE `tmp_path`, never inside it: tests assert that a dry run or a fresh
scaffold left `tmp_path` empty, and isolation litter would read as the code
under test writing files.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Strip ambient PEDACITO_* instance vars BEFORE importing pedacito: modules
# such as pedacito.config / pedacito.instances resolve instance identity and
# user paths at import time, so a Landlock-confined `--instance builder
# --protect-config` shell would otherwise leak its ambient configuration into
# collection before the per-test autouse fixture gets a chance to delenv it.
for _key in list(os.environ):
    if _key.startswith("PEDACITO_"):
        os.environ.pop(_key, None)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import instances as instances_mod
from pedacito import llm as llm_mod

# Belt-and-braces: if any pytest plugin imported instances before this
# conftest ran, clear the frozen host/instance identity so config paths can
# never resolve to the host builder config.toml during collection or tests.
instances_mod.reset_instance_identity()

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_tier_sets() -> tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]]:
    """Load tier module/node sets from scripts/ci_preflight.py (single source of truth)."""
    scripts_dir = str(_REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import ci_preflight  # type: ignore[import-not-found]
    return (
        frozenset(ci_preflight.OS_MATRIX_TESTS),
        frozenset(ci_preflight.SERIAL_ONLY_TESTS),
        frozenset(ci_preflight.SERIAL_ONLY_NODES),
        frozenset(ci_preflight.BROWSER_HEAVY_TESTS),
    )


def pytest_collection_modifyitems(config, items) -> None:
    """Assign tier markers (`unit`, `os_matrix`, `integration`, `slow`) consistently.

    * Modules listed in ``OS_MATRIX_TESTS`` receive ``os_matrix``.
    * Modules/nodes in ``SERIAL_ONLY_TESTS`` / ``SERIAL_ONLY_NODES`` receive
      ``slow`` and ``integration``.
    * Modules in ``BROWSER_HEAVY_TESTS`` receive ``integration``.
    * Any item not marked ``slow``, ``integration``, ``network``, or
      ``live_probe`` receives ``unit``.
    """
    os_matrix_set, serial_files, serial_nodes, browser_files = _load_tier_sets()
    mark_os = pytest.mark.os_matrix
    mark_slow = pytest.mark.slow
    mark_integration = pytest.mark.integration
    mark_unit = pytest.mark.unit
    for item in items:
        try:
            rel = Path(str(item.path)).resolve().relative_to(_REPO_ROOT).as_posix()
        except Exception:
            rel = str(item.nodeid).split("::", 1)[0].replace("\\", "/")
        node_norm = str(item.nodeid).replace("\\", "/")
        if rel in os_matrix_set:
            item.add_marker(mark_os)
        if rel in serial_files or node_norm in serial_nodes:
            item.add_marker(mark_slow)
            item.add_marker(mark_integration)
        if rel in browser_files:
            item.add_marker(mark_integration)
        if not any(
            item.get_closest_marker(name) is not None
            for name in ("slow", "integration", "network", "live_probe")
        ):
            item.add_marker(mark_unit)


@pytest.fixture
def strict_grader():
    """Positive grading requires outbound-network denial by the OS."""
    if sys.platform == "win32":
        from pedacito import confinement

        try:
            confinement.select_strict_backend()
        except confinement.ConfinementUnavailable as exc:
            if "win_restricted" not in str(exc):
                raise
            pytest.skip(str(exc))

if os.name == "nt":
    import site

    _user_site = site.getusersitepackages()
    _USER_SITE = _user_site if _user_site and Path(_user_site).is_dir() else None
else:
    _USER_SITE = None


@pytest.fixture(scope="session", autouse=True)
def _fast_http_server_shutdown():
    """Avoid 0.5s select() sleep on every loopback HTTP server teardown."""
    import socketserver

    orig = socketserver.BaseServer.serve_forever

    def _fast_serve_forever(self, poll_interval=0.02):
        return orig(self, poll_interval=min(float(poll_interval), 0.02))

    socketserver.BaseServer.serve_forever = _fast_serve_forever
    try:
        yield
    finally:
        socketserver.BaseServer.serve_forever = orig


@pytest.fixture(autouse=True)
def _reset_git_summary_cache_after_test():
    """Clear the process-global git summary cache so stale payloads never
    leak across tests in the same xdist worker (CI Strategy §4.4)."""
    yield
    try:
        from pedacito.gui.routes import git as gui_git_routes

        gui_git_routes._git_summary_cache.clear()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _reset_remote_manager_after_test():
    """Clear the process-global remote manager installed by remote tests.

    `RemoteManager` route installation writes ``gui.routes.jobs.REMOTE_MANAGER``
    as a module global. Without teardown, later local-GUI tests in the same
    pytest worker see a stale remote manager (``/api/remote/status`` answers
    200 instead of 404 and the mobile PWA shell auto-activates).
    """
    yield
    try:
        from pedacito.gui import server as gui_server
        from pedacito.gui.routes import jobs as gui_jobs

        gui_server.REMOTE_MANAGER = None
        gui_jobs.REMOTE_MANAGER = None
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_live_probes(monkeypatch, request):
    if request.node.get_closest_marker("live_probe") is not None:
        return
    monkeypatch.setenv("PEDACITO_CHECK_FOR_UPDATES", "false")
    monkeypatch.setenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG", "false")
    monkeypatch.setattr(llm_mod.LLMClient, "model_info", lambda self, model=None: None)


def _invalidate_incomplete_cli_runtime() -> None:
    """Drop a lazy ``pedacito.cli`` runtime built from a partial import.

    Importing a handler submodule such as ``pedacito.cli.cmd_campaign`` before
    the dispatch runtime is loaded can trigger ``_load_runtime`` mid-import:
    the runtime snapshot then misses names defined later in that module (e.g.
    ``_cmd_campaign``), poisoning every later dispatch in the same process.
    Detect such an incomplete snapshot and let the next dispatch rebuild it.
    """
    dispatch = sys.modules.get("pedacito.cli.dispatch")
    if dispatch is None:
        return
    runtime = getattr(dispatch, "_RUNTIME", None)
    if runtime is None:
        return
    for module in getattr(dispatch, "_RUNTIME_MODULES", ()) or ():
        for name in vars(module):
            if name.startswith("__") and name.endswith("__"):
                continue
            if name not in runtime:
                dispatch._RUNTIME = None
                dispatch._RUNTIME_DEFAULTS = None
                dispatch._RUNTIME_MODULES = ()
                return


@pytest.fixture(autouse=True)
def _isolate_cli_lazy_runtime():
    """Never let an import-time partial CLI runtime leak across tests."""
    _invalidate_incomplete_cli_runtime()
    yield
    _invalidate_incomplete_cli_runtime()


@pytest.fixture(autouse=True)
def _isolate_gui_active_thread():
    """Never leak an empty-thread GUI State into the next test.

    The process-wide GUI ``STATE`` always owns one active thread. Fixtures that
    reset it must not leave ``threads == {}`` / ``thread_id == ""`` behind, or
    later tests in the same xdist worker trip over a missing default thread.
    """
    yield
    core = sys.modules.get("pedacito.gui.core")
    if core is None:
        return
    state = core.STATE
    try:
        with state.lock:
            valid = bool(state.thread_id) and state.thread_id in state.threads
        if not valid:
            try:
                state.bus.close()
            except Exception:
                pass
            raw = core.REGISTRY.resolve()
            raw.__init__(session_id=raw.session_id,
                         load_global_threads=False)
    except Exception:
        # Preserve the test's own outcome; the GUI fixtures assert teardown.
        pass


@pytest.fixture(autouse=True)
def _isolate_instance_identity():
    """Reset the process-global frozen instance identity between tests.

    ``pedacito.instances._FROZEN_IDENTITY`` is module-level state that outlives
    a single test. A test that freezes a NON-personal identity and does not
    reset it would redirect later tests in the same xdist worker: e.g.
    ``cli.dispatch._user_config_path_light`` consults the frozen identity FIRST,
    so a leaked named/temporary identity bypasses a monkeypatched ``USER_CONFIG``
    (seen intermittently in ``test_preparse_lang_does_not_call_load_config``).
    Mirrors ``tests/test_isolation.py::_reset_state``. Tests that freeze an
    identity inside the test body keep it for that test; the reset only runs
    before and after, so within-test freezes and their own monkeypatch/finally
    teardown stay intact.
    """
    from pedacito import instances as instances_mod

    def _reset() -> None:
        reset = getattr(instances_mod, "reset_instance_identity", None)
        if callable(reset):
            reset()
        else:  # pragma: no cover - defensive if the public helper is removed
            instances_mod._FROZEN_IDENTITY = None

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _isolate_i18n_language():
    """Reset the process-global i18n language around every test.

    ``i18n.set_current_lang`` mutates module-global state used by CLI/TUI/GUI
    formatting. A test that switches to e.g. ``es`` must not leak that language
    into later tests on the same xdist worker. Two directions are guarded
    (WP-9906 Slice 8B):

    * BEFORE the test the language is reset to ``i18n.DEFAULT_LANGUAGE``, so a
      test that crashed before its own restore (or leaked through a non-
      monkeypatched global write) cannot poison the next test in the shard;
      every test therefore starts from the pristine default.
    * AFTER the test the pre-test language is restored, so fixtures/utilities
      that pinned a language outside ``monkeypatch`` keep their observed
      behavior across the boundary.

    The per-language catalog cache (``i18n._catalogs``) is snapshotted too: a
    test that swaps or mutates a cached catalog (a stubbed locale) must not
    leak its mutation into later tests in the same process. TUI/GUI sessions
    keep their own per-instance ``lang`` attribute; the process-global that
    ``i18n.t()`` resolves against is the one reset here (per-session copies
    die with their session object, and the GUI config ``language`` key is
    covered by the ``USER_CONFIG`` isolation in ``_isolate_environment``).
    """
    from pedacito import i18n
    previous = i18n.get_current_lang()
    catalogs = dict(getattr(i18n, "_catalogs", {}))
    i18n.set_current_lang(i18n.DEFAULT_LANGUAGE)
    try:
        yield
    finally:
        i18n.set_current_lang(previous)
        cache = getattr(i18n, "_catalogs", None)
        if cache is not None and cache != catalogs:
            try:
                with i18n._catalog_lock:
                    cache.clear()
                    cache.update(catalogs)
            except Exception:
                # Never let cache restoration mask the test's own outcome.
                pass


@pytest.fixture(autouse=True)
def _isolate_environment(tmp_path_factory, monkeypatch):
    # Everything redirected here must stay OUT of tmp_path: that directory is
    # the test's own project/workspace, and assertions like "a dry run wrote
    # nothing" or a folder listing count every entry there.
    iso = tmp_path_factory.mktemp("isolation")
    user_config = iso / "config.toml"
    user_themes = iso / "themes.json"
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_config)
    if hasattr(config_mod, "USER_THEMES"):
        monkeypatch.setattr(config_mod, "USER_THEMES", user_themes)
    paths_mod = sys.modules.get("pedacito.config.paths")
    if paths_mod is not None:
        monkeypatch.setattr(paths_mod, "USER_CONFIG", user_config)
        monkeypatch.setattr(paths_mod, "USER_THEMES", user_themes)
    # These modules retain import-time aliases rather than looking up the
    # config package's USER_CONFIG on each call. Redirect every writer so
    # tests never touch the developer's real config, even outside GUI tests'
    # own `gui` fixture.
    config_editor = sys.modules.get("pedacito.config_editor")
    if config_editor is not None:
        assert config_editor.config_mod is config_mod
    settings_api = sys.modules.get("pedacito.gui.settings_api")
    if settings_api is not None:
        monkeypatch.setattr(settings_api, "USER_CONFIG", user_config)
    gui_core = sys.modules.get("pedacito.gui.core")
    if gui_core is not None:
        monkeypatch.setattr(gui_core, "USER_CONFIG", user_config)
        monkeypatch.setattr(gui_core, "RECENT_FILE",
                            iso / "state" / "gui_recent.json")
    cli_common = sys.modules.get("pedacito.cli.common")
    if cli_common is not None:
        monkeypatch.setattr(cli_common, "USER_CONFIG", user_config)
    # themes.py calls this THEMES_FILE (not THEMES_PATH); themes_path() is the
    # accessor used by runtime code. Pin both the stored file and its accessor
    # to the isolated per-test config directory.
    themes = sys.modules.get("pedacito.themes")
    if themes is not None:
        monkeypatch.setattr(themes, "THEMES_FILE", user_themes)
    # Project-less chat threads and session logs go to the per-user state
    # folder: keep every test away from the developer's real conversations.
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", iso / "state" / "pedacito")
    for key in [k for k in os.environ if k.startswith("PEDACITO_")]:
        monkeypatch.delenv(key, raising=False)
    # The update check is the one feature that may touch the network: keep the
    # whole suite offline by default. Feature tests re-enable it explicitly.
    monkeypatch.setenv("PEDACITO_CHECK_FOR_UPDATES", "false")
    # `_user_config_dir()` prefers $XDG_CONFIG_HOME (or %APPDATA% on Windows)
    # over $HOME. CI images set it to the runner's real profile, so a test
    # that points HOME at a tmp dir would still touch the real user config.
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    if os.name == "nt":
        if _USER_SITE is not None:
            cur_pp = os.environ.get("PYTHONPATH", "")
            parts = [p for p in cur_pp.split(os.pathsep) if p]
            if _USER_SITE not in parts:
                parts.append(_USER_SITE)
                monkeypatch.setenv("PYTHONPATH", os.pathsep.join(parts))
        appdata = iso / "appdata"
        (appdata / "pedacito").mkdir(parents=True)
        monkeypatch.setenv("APPDATA", str(appdata))
        localappdata = iso / "localappdata"
        (localappdata / "pedacito").mkdir(parents=True)
        monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    # Clear thread-local auto-classifier taint and process-wide default lease
    # manager between tests so xdist workers never leak injection taint, held
    # in-memory leases, or a stale CrossProcessDeviceLease lock dir into
    # subsequent unrelated tests.
    from pedacito import auto_classifier
    from pedacito import leases as leases_mod
    from pedacito import security as security_mod
    from pedacito.llm import cooldowns as llm_cooldowns
    auto_classifier.clear_session_taint()
    leases_mod.reset_default_lease_manager()
    with llm_cooldowns._lock:
        llm_cooldowns._entries.clear()
    # The permission broker is a process-wide global installed by the TUI, the
    # GUI and RPC. Snapshot and restore it so one test's (possibly unclosed)
    # session can never make later tests in the same xdist worker see a live
    # human-in-the-loop broker: that silently flips the tool schema (adds
    # `run`) and turns refusals into "[PERMISSION DENIED BY USER: ...]".
    previous_permission_hook = security_mod.permission_handler()
    try:
        yield
    finally:
        security_mod.install_permission_hook(previous_permission_hook)
        auto_classifier.clear_session_taint()
        leases_mod.reset_default_lease_manager()
        with llm_cooldowns._lock:
            llm_cooldowns._entries.clear()
