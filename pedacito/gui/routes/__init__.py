"""Domain route modules and the shared HTTP route decorator registry."""

# ruff: noqa: F401

from __future__ import annotations

from types import FunctionType

ROUTE_DEFS: list[tuple[str, str, object]] = []
_ROUTE_MODULES = ()

_ROUTE_ORDER = {
    "GET": (
        '/api/state',
        '/api/voice/status',
        '/api/gui/sessions',
        '/api/gui/layout',
        '/api/engine',
        '/api/snapshot',
        '/api/control/snapshot',
        '/api/desktop/capabilities',
        '/api/remote/probe',
        '/api/remote/status',
        '/api/remote/devices',
        '/api/deps',
        '/api/update',
        '/api/files',
        '/api/workspace/packages',
        '/api/index/scope',
        '/api/context/suggest',
        '/api/rules',
        '/api/backups',
        '/api/git/status',
        '/api/git/summary',
        '/api/checkpoints',
        '/api/checkpoints/diff',
        '/api/arena/last',
        '/api/runner/targets',
        '/api/runner/stream',
        '/api/file',
        '/api/commands',
        '/api/image/file',
        '/api/preview',
        '/api/fs',
        '/api/review',
        '/api/review/file',
        '/api/artifacts',
        '/api/plan',
        '/api/plan/diff',
        '/api/external/roots',
        '/api/prompt/report',
        '/api/settings',
        '/api/autopsy',
        '/api/trace/runs',
        '/api/trace',
        '/api/security/status',
        '/api/mcp/tools',
        '/api/integrations',
        '/api/how',
        '/api/mcp/servers',
        '/api/mcp/recipes',
        '/api/settings/credentials',
        '/api/extensions',
        '/api/memory',
        '/api/skills',
        '/api/evidence/recipes',
        '/api/procs',
        '/api/servers',
        '/api/hardware',
        '/api/i18n',
        '/api/themes',
        '/api/profiles',
        '/api/providers/presets',
        '/api/benchmarks',
        '/api/campaign/list',
        '/api/campaign/detail',
    ),
    "POST": (
        '/api/reload',
        '/api/gui/layout',
        '/api/voice/transcribe',
        '/api/rate-limit/auto-resume',
        '/api/gui/sessions/new',
        '/api/gui/sessions/reorder',
        '/api/gui/sessions/close',
        '/api/remote/pair',
        '/api/remote/pair-code',
        '/api/remote/revoke-device',
        '/api/remote/grant-device',
        '/api/remote/revoke',
        '/api/remote/permission',
        '/api/deps/install',
        '/api/update/check',
        '/api/update/run',
        '/api/update/cancel',
        '/api/update/restart',
        '/api/rules',
        '/api/git/stage',
        '/api/git/unstage',
        '/api/git/commit',
        '/api/git/branch',
        '/api/git/pr/draft',
        '/api/git/pr/create',
        '/api/checkpoints/create',
        '/api/checkpoints/restore',
        '/api/arena/run',
        '/api/arena/apply',
        '/api/runner/exec',
        '/api/visual/capture',
        '/api/visual/replay',
        '/api/visual/outbound/preview',
        '/api/visual/outbound/dispatch',
        '/api/runner/start',
        '/api/runner/stop',
        '/api/image/generate',
        '/api/plan/toggle-mode',
        '/api/debug-report',
        '/api/security/scan',
        '/api/security/mode-scan',
        '/api/security/lan-scan',
        '/api/security/lan-diff',
        '/api/security/remediation-preview',
        '/api/security/remediate',
        '/api/security/export-preview',
        '/api/security/export',
        '/api/security/hosted-review-preview',
        '/api/security/hosted-review',
        '/api/security/ack',
        '/api/security/gitignore',
        '/api/how',
        '/api/btw',
        '/api/mcp/servers',
        '/api/mcp/servers/delete',
        '/api/mcp/servers/test',
        '/api/mcp/recipes/add',
        '/api/integrations/enable',
        '/api/settings/credentials',
        '/api/settings/credentials/delete',
        '/api/settings/credentials/test',
        '/api/extensions/install',
        '/api/extensions/enable',
        '/api/extensions/disable',
        '/api/extensions/rollback',
        '/api/extensions/remove',
        '/api/extensions/test',
        '/api/peek',
        '/api/project',
        '/api/project/reset',
        '/api/memory',
        '/api/skills',
        '/api/skills/override',
        '/api/skills/draft',
        '/api/skills/delete',
        '/api/evidence/impact',
        '/api/evidence/failure',
        '/api/evidence/completion',
        '/api/session/consolidate',
        '/api/procs',
        '/api/servers/load',
        '/api/servers/unload',
        '/api/servers/pin',
        '/api/servers/auto-evict',
        '/api/thinking',
        '/api/effort',
        '/api/project/check',
        '/api/project/prune',
        '/api/profile',
        '/api/index',
        '/api/index/scope',
        '/api/check_model',
        '/api/run',
        '/api/ask',
        '/api/auto',
        '/api/new',
        '/api/chat',
        '/api/mode-check',
        '/api/refactor/rename',
        '/api/stop',
        '/api/steer',
        '/api/control',
        '/api/control/snapshot',
        '/api/answer',
        '/api/permission/decide',
        '/api/review/decide',
        '/api/review/rediff',
        '/api/review/reload',
        '/api/review/request-revision',
        '/api/restore',
        '/api/undo',
        '/api/plan',
        '/api/plan/revise',
        '/api/plan/execute',
        '/api/plan/clear',
        '/api/external/roots',
        '/api/spec/refine',
        '/api/refine',
        '/api/clear',
        '/api/threads/new',
        '/api/threads/select',
        '/api/threads/delete',
        '/api/threads/rename',
        '/api/term_clear',
        '/api/shutdown',
        '/api/settings/set',
        '/api/settings/preset',
        '/api/settings/profile',
        '/api/settings/profiles/order',
        '/api/settings/raw',
        '/api/settings/policy',
        '/api/settings/policy/preview',
        '/api/settings/setup',
        '/api/settings/setup-hosted',
        '/api/settings/trust',
        '/api/profiles/rename',
        '/api/settings/scout',
        '/api/settings/theme',
        '/api/settings/language',
        '/api/themes/select',
        '/api/themes/high-contrast',
        '/api/themes/save',
        '/api/themes/delete',
        '/api/settings/autotune',
        '/api/settings/models',
        '/api/settings/discover',
        '/api/settings/scan',
        '/api/settings/reset',
        '/api/models/scan',
        '/api/models/diagnostics',
        '/api/models/import',
        '/api/models/calibrate',
        '/api/calibrate',
        '/api/calibrate/all',
        '/api/providers/add',
        '/api/providers/probe',
        '/api/providers/import',
        '/api/providers/rescan',
        '/api/providers/refresh',
        '/api/benchmarks/run',
        '/api/campaign/plan',
        '/api/campaign/approve',
        '/api/campaign/pause',
        '/api/campaign/resume',
        '/api/campaign/run',
        '/api/campaign/steer',
        '/api/campaign/reassign',
        '/api/campaign/gate',
        '/api/campaign/restore',
        '/api/campaign/takeover',
        '/api/trajectories/export',
    ),
}


def get(path):
    """Collect a GET declaration for server.py to register."""
    def deco(fn):
        ROUTE_DEFS.append(("GET", path, fn))
        return fn
    return deco


def post(path):
    """Collect a POST declaration for server.py to register."""
    def deco(fn):
        ROUTE_DEFS.append(("POST", path, fn))
        return fn
    return deco


from . import sessions, jobs, files, git, preview, review, settings, projects
from . import servers, misc, campaign
from . import extensions
from . import layout

_ROUTE_MODULES = (
    sessions, jobs, files, git, preview, review, settings, projects, servers,
    misc, campaign, extensions, layout,
)


def _server_function(fn, namespace):
    """Rebind a route/helper function to the legacy server module namespace."""
    rebound = FunctionType(fn.__code__, namespace, fn.__name__, fn.__defaults__,
                           fn.__closure__)
    rebound.__kwdefaults__ = fn.__kwdefaults__
    rebound.__annotations__ = dict(fn.__annotations__)
    rebound.__dict__.update(fn.__dict__)
    rebound.__doc__ = fn.__doc__
    rebound.__module__ = namespace["__name__"]
    rebound.__qualname__ = fn.__qualname__
    return rebound


def bind_routes(namespace):
    """Re-export route symbols and preserve server.py's patchable globals."""
    namespace = vars(namespace)
    replacements = {}
    for module in _ROUTE_MODULES:
        for name, value in tuple(vars(module).items()):
            if name.startswith("__") or name in {"get", "post"}:
                continue
            if isinstance(value, FunctionType) and value.__globals__ is module.__dict__:
                rebound = _server_function(value, namespace)
                replacements[id(value)] = rebound
                setattr(module, name, rebound)
                value = rebound
            namespace[name] = value

    rebound_routes = []
    for method, path, handler in ROUTE_DEFS:
        rebound = replacements.get(id(handler))
        if rebound is None and isinstance(handler, FunctionType):
            owner = next((module for module in _ROUTE_MODULES
                          if handler.__globals__ is module.__dict__), None)
            if owner is not None:
                rebound = _server_function(handler, namespace)
        rebound_routes.append((method, path, rebound or handler))
    ROUTE_DEFS[:] = rebound_routes


__all__ = ["ROUTE_DEFS", "get", "post", "bind_routes"]
