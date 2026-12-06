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
    assert len(server.GET_ROUTES) == 46
    assert len(server.POST_ROUTES) == 108

    for path in (
        "/api/state", "/api/files", "/api/git/status", "/api/preview",
        "/api/review", "/api/plan", "/api/settings", "/api/servers",
        "/api/hardware", "/api/benchmarks",
    ):
        assert path in server.GET_ROUTES

    for path in (
        "/api/voice/transcribe", "/api/git/stage", "/api/arena/run",
        "/api/runner/exec", "/api/review/decide", "/api/project/reset",
        "/api/servers/load", "/api/run", "/api/settings/set",
        "/api/benchmarks/run",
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
