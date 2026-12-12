"""Contract checks for the behavior-preserving GUI route split."""

import importlib

from pedacito.gui import server


def test_domain_route_modules_import_cleanly():
    for name in (
        "files", "git", "jobs", "misc", "preview", "projects", "review",
        "servers", "sessions", "settings",
    ):
        assert importlib.import_module(f"pedacito.gui.routes.{name}")


def test_existing_route_registry_paths_and_methods_are_preserved():
    # v0.8.4 added 2 campaign GET + 9 campaign POST routes on top of v0.8.2
    # (46 GET / 108 POST -> 48 / 119); v0.9.0 adds external roots, Clear Plan,
    # and named credential routes (50 GET / 125 POST).
    assert len(server.GET_ROUTES) >= 50
    assert len(server.POST_ROUTES) >= 125

    for path in (
        "/api/state", "/api/files", "/api/git/status", "/api/preview",
        "/api/review", "/api/plan", "/api/settings", "/api/servers",
        "/api/hardware", "/api/benchmarks",
        "/api/campaign/list", "/api/campaign/detail",
    ):
        assert path in server.GET_ROUTES

    for path in (
        "/api/voice/transcribe", "/api/git/stage", "/api/arena/run",
        "/api/runner/exec", "/api/review/decide", "/api/project/reset",
        "/api/servers/load", "/api/run", "/api/settings/set",
        "/api/benchmarks/run", "/api/campaign/plan", "/api/campaign/approve",
        "/api/campaign/pause", "/api/campaign/resume", "/api/campaign/run",
        "/api/campaign/steer",
        "/api/campaign/reassign", "/api/campaign/gate",
        "/api/campaign/restore", "/api/campaign/takeover",
    ):
        assert path in server.POST_ROUTES

    assert "/api/runner/exec" not in server.GET_ROUTES
    assert "/api/git/stage" not in server.GET_ROUTES
    assert "/api/state" not in server.POST_ROUTES


def test_server_legacy_exports_and_patchable_handler_globals_remain():
    for name in (
        "GET_ROUTES", "POST_ROUTES", "get", "post", "create_server", "run",
        "PREVIEW_CSP", "PREVIEW_STORAGE_SHIM", "_within", "_profile_availability",
        "_restart_process", "_runner_exec", "_servers_get", "_decide",
    ):
        assert hasattr(server, name)

    assert server.GET_ROUTES["/api/files"] is server._files
    assert server.GET_ROUTES["/api/servers"] is server._servers_get
    assert all(
        handler.__globals__ is vars(server)
        for registry in (server.GET_ROUTES, server.POST_ROUTES)
        for handler in registry.values()
    )
