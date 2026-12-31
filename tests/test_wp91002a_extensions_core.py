"""WP-91002 Part A: extension capability contracts, deterministic unwind and
offline lifecycle (install/enable/disable/upgrade/rollback/remove), lockfile
reproducibility, sanitized export, crash isolation, starter examples and CLI.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from pedacito import extensions, pkg_manifest, policy, surrogate_proxy


def _write_manifest(folder: Path, *, name: str, version: str = "1.0.0",
                    runtime: str = "python", permissions=(),
                    service_dependencies=(), api_version: int = 1,
                    min_pedacito_version: str = "0.4.0",
                    entry_points: dict | None = None,
                    extra: str = "", description: str = "test extension",
                    kind: str = "extension") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    perms = list(permissions)
    deps = list(service_dependencies)
    lines = [
        "schema_version = 1",
        f"name = {json.dumps(name)}",
        f"version = {json.dumps(version)}",
        f"kind = {json.dumps(kind)}",
        f"description = {json.dumps(description)}",
        f"runtime = {json.dumps(runtime)}",
        f"api_version = {api_version}",
        f"source = {json.dumps('local:' + name)}",
        "capabilities = [" + ", ".join(json.dumps(c) for c in perms) + "]",
        "permissions = [" + ", ".join(json.dumps(c) for c in perms) + "]",
        "service_dependencies = [" + ", ".join(
            json.dumps(d) for d in deps) + "]",
        f"min_pedacito_version = {json.dumps(min_pedacito_version)}",
    ]
    if extra:
        lines.append(extra)
    if entry_points:
        lines.append("")
        lines.append("[entry_points]")
        for key, value in entry_points.items():
            lines.append(f"{key} = {json.dumps(value)}")
    (folder / pkg_manifest.MANIFEST_FILENAME).write_text(
        "\n".join(lines) + "\n", encoding="utf-8")


def _python_extension(folder: Path, *, name: str = "demo-ext",
                      version: str = "1.0.0", body: str | None = None,
                      permissions=("read_workspace",),
                      service_dependencies=(),
                      description: str = "demo extension") -> Path:
    _write_manifest(
        folder, name=name, version=version, runtime="python",
        permissions=permissions, service_dependencies=service_dependencies,
        entry_points={"main": "main.py"}, description=description)
    if body is None:
        body = '''
def register(ctx):
    def base(x=""):
        return "base:" + str(x)
    def derived(x=""):
        return "derived:" + base(x)
    ctx.register_tool("base", base, capabilities=("read_workspace",),
                      description="base tool")
    ctx.register_tool("derived", derived, dependencies=("base",),
                      capabilities=("read_workspace",))
    ctx.register_hook("hook_a", lambda **kw: None, event="post_task",
                      dependencies=("derived",))
    ctx.register_listener("listen_a", lambda **kw: None, event="status")
    ctx.register_timer("heartbeat", lambda: None, interval=0.02)
    ctx.register_panel("panel_a", lambda: {"ok": True})
'''
    (folder / "main.py").write_text(
        "from __future__ import annotations\n" + body, encoding="utf-8")
    return folder


def _policy_boundary():
    return (
        id(policy.PolicyEngine),
        tuple(policy._KNOWN_CAPABILITIES),
        tuple(policy._MUTATING_CAPABILITIES),
        tuple(policy.PERMISSION_MODES),
        tuple(policy.APPROVAL_POLICIES),
        tuple(policy.SANDBOX_MODES),
    )


def _surrogate_boundary():
    return (
        dict(surrogate_proxy._CREDENTIALS),
        dict(surrogate_proxy._HOST_CREDENTIALS),
    )


def test_pkg_manifest_new_fields_and_backward_defaults(tmp_path):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / pkg_manifest.MANIFEST_FILENAME).write_text(
        'schema_version = 1\nname = "legacy"\nversion = "1.0.0"\n'
        'kind = "command"\ncapabilities = ["prompts"]\n\n'
        '[entry_points]\nmain = "main.py"\n', encoding="utf-8")
    manifest = pkg_manifest.load_manifest(legacy)
    assert manifest.runtime == "python"
    assert manifest.api_version == 1
    assert manifest.permissions == ("prompts",)
    assert manifest.service_dependencies == ()

    declarative = tmp_path / "declarative"
    declarative.mkdir()
    (declarative / pkg_manifest.MANIFEST_FILENAME).write_text(
        'schema_version = 1\nname = "dec"\nversion = "1.0.0"\n'
        'kind = "skill"\n', encoding="utf-8")
    assert pkg_manifest.load_manifest(declarative).runtime == "declarative"

    full = tmp_path / "full"
    _write_manifest(full, name="full", runtime="declarative",
                    permissions=("read_workspace",),
                    service_dependencies=("mcp:local",),
                    entry_points={"command": "commands/x.md"},
                    extra='[assets]\npanels = ["panels"]\n')
    loaded = pkg_manifest.load_manifest(full)
    assert loaded.runtime == "declarative"
    assert loaded.api_version == 1
    assert loaded.permissions == ("read_workspace",)
    assert loaded.service_dependencies == ("mcp:local",)


@pytest.mark.parametrize("kwargs, needle", [
    ({"api_version": 2}, "incompatible api_version"),
    ({"min_pedacito_version": "99.0.0"}, "incompatible min_pedacito_version"),
])
def test_incompatible_manifest_versions_rejected(tmp_path, kwargs, needle):
    folder = tmp_path / "bad"
    _write_manifest(folder, name="bad", runtime="declarative", **kwargs)
    with pytest.raises(pkg_manifest.ValueError if hasattr(pkg_manifest, "ValueError") else ValueError) as err:
        pkg_manifest.load_manifest(folder)
    assert needle in str(err.value)
    with pytest.raises(extensions.ExtensionCompatibilityError) as err2:
        extensions.load_capability_manifest(folder)
    assert needle in str(err2.value)
    manager = extensions.ExtensionManager(tmp_path / "store")
    with pytest.raises(extensions.ExtensionCompatibilityError):
        manager.install(folder)
    assert manager.list_installed() == []


def test_extension_context_dependency_order_and_zero_residual():
    manifest = extensions.CapabilityManifest(
        name="ctx-test", version="1.0.0", runtime="python", api_version=1,
        source="", permissions=("read_workspace",), service_dependencies=(),
        kind="extension", description="", capabilities=(),
        entry_points={}, path=None)
    ctx = extensions.ExtensionContext(manifest)
    ctx.register_tool("base", lambda: 1)
    ctx.register_tool("derived", lambda: 2, dependencies=("base",))
    ctx.register_hook("hook", lambda: None, dependencies=("derived",))
    ctx.register_listener("listen", lambda: None)
    ctx.register_timer("tick", lambda: None, interval=0.02)
    ctx.register_panel("panel", lambda: {"x": 1})
    ctx.register_cleanup("cleanup", lambda: None, dependencies=("tick",))
    assert ctx.active_count == 7
    assert ctx.state == "mounted"
    unwound = ctx.unwind()
    assert unwound.index("cleanup") < unwound.index("tick") or \
        unwound.index("hook") < unwound.index("derived")
    assert unwound.index("hook") < unwound.index("derived") < unwound.index("base")
    assert ctx.active_count == 0
    assert ctx.tools == {} and ctx.hooks == {} and ctx.listeners == {}
    assert ctx.timers == {} and ctx.panels == {}
    assert ctx.state == "unwound"
    assert ctx.unwind() == []
    assert ctx.status_data()["active_registrations"] == 0


def test_extension_context_permission_denied_and_status_panel():
    manifest = extensions.CapabilityManifest(
        name="perm-test", version="1.0.0", runtime="python", api_version=1,
        source="", permissions=(), service_dependencies=(),
        kind="extension", description="", capabilities=(),
        entry_points={}, path=None)
    ctx = extensions.ExtensionContext(manifest)
    assert ctx.check_permission("network") is False
    with pytest.raises(extensions.ExtensionDeniedError):
        ctx.register_tool("net", lambda: None, capabilities=("network",))
    with pytest.raises(extensions.ExtensionDeniedError):
        ctx.record_activity("call", capability="network")
    with pytest.raises(extensions.ExtensionDeniedError):
        ctx.require_permission("read_workspace")
    assert ctx.active_count == 0
    ctx.register_panel("status", lambda: {"state": "ok"})
    assert ctx.status_data()["panels"]["status"] == {"state": "ok"}
    ctx.unwind()
    assert ctx.active_count == 0


def test_offline_lifecycle_zero_residual_upgrade_rollback_remove(tmp_path):
    extensions.reset_active_extensions()
    store = tmp_path / "store"
    v1 = _python_extension(tmp_path / "src-v1", version="1.0.0")

    mgr = extensions.ExtensionManager(store)
    installed = mgr.install(v1)
    assert installed["name"] == "demo-ext"
    assert installed["version"] == "1.0.0"
    assert installed["enabled"] is False
    with pytest.raises(extensions.ExtensionError):
        mgr.install(v1)
    assert mgr.verify_lock()["ok"] is True

    enabled = mgr.enable("demo-ext")
    assert enabled["status"] == "mounted"
    assert enabled["active_registrations"] >= 5
    ctx = mgr._contexts["demo-ext"]
    assert ctx.tools["derived"]("x") == "derived:base:x"
    assert ctx.state == "mounted"
    assert len(ctx.timers) == 1
    assert ctx.status_data()["panels"] == {"panel_a": {"ok": True}}
    timers = [t for t in threading.enumerate()
              if t.name.startswith("pdc-ext-timer-demo-ext")]
    assert timers

    disabled = mgr.disable("demo-ext")
    assert disabled["status"] == "disabled"
    assert disabled["active_registrations"] == 0
    assert "demo-ext" not in mgr._contexts
    assert not [t for t in threading.enumerate()
                if t.name.startswith("pdc-ext-timer-demo-ext") and t.is_alive()]
    assert all(row["active_registrations"] == 0
               for row in mgr.list_installed())

    # Re-enable and upgrade while active.
    mgr.enable("demo-ext")
    v2_body = '''
def register(ctx):
    ctx.register_tool("base", lambda x="": "v2:" + str(x))
    ctx.register_timer("heartbeat2", lambda: None, interval=0.02)
'''
    v2 = _python_extension(tmp_path / "src-v2", version="2.0.0",
                           body=v2_body)
    upgraded = mgr.upgrade(v2)
    assert upgraded["version"] == "2.0.0"
    assert upgraded["enabled"] is True
    assert upgraded["status"] == "mounted"
    assert mgr._contexts["demo-ext"].tools["base"]("a") == "v2:a"
    assert len(mgr._contexts["demo-ext"].timers) == 1
    assert (store / ".versions" / "demo-ext" / "1.0.0").is_dir()
    assert mgr.verify_lock()["ok"] is True

    rolled = mgr.rollback("demo-ext")
    assert rolled["version"] == "1.0.0"
    assert rolled["status"] == "mounted"
    ctx = mgr._contexts["demo-ext"]
    assert ctx.tools["derived"]("z") == "derived:base:z"
    assert ctx.active_count == 6
    assert len(ctx.timers) == 1
    assert mgr.verify_lock()["ok"] is True

    # Unload leaves the extension installed but unwound.
    unwound = mgr.unload("demo-ext")
    assert unwound
    assert mgr._contexts.get("demo-ext") is None
    row = mgr.list_installed()[0]
    assert row["active_registrations"] == 0

    assert mgr.disable("demo-ext")["status"] == "disabled"
    assert mgr.remove("demo-ext") is True
    assert mgr.list_installed() == []
    assert not (store / "demo-ext").exists()
    assert not (store / ".versions" / "demo-ext").exists()
    assert mgr.remove("demo-ext") is False
    extensions.reset_active_extensions()


def test_upgrade_incompatible_or_crashing_keeps_old_active(tmp_path):
    store = tmp_path / "store"
    v1 = _python_extension(tmp_path / "v1", version="1.0.0")
    mgr = extensions.ExtensionManager(store)
    mgr.install(v1)
    mgr.enable("demo-ext")
    old_ctx = mgr._contexts["demo-ext"]

    bad = tmp_path / "incompatible"
    _write_manifest(bad, name="demo-ext", version="2.0.0", runtime="python",
                    permissions=("read_workspace",), api_version=2,
                    entry_points={"main": "main.py"})
    (bad / "main.py").write_text("def register(ctx):\n    pass\n",
                                 encoding="utf-8")
    with pytest.raises(extensions.ExtensionCompatibilityError):
        mgr.upgrade(bad)
    assert mgr._contexts["demo-ext"] is old_ctx
    assert old_ctx.state == "mounted"
    assert mgr.list_installed()[0]["version"] == "1.0.0"

    crashing = _python_extension(
        tmp_path / "crash", version="2.0.0",
        body='''
def register(ctx):
    ctx.register_tool("ghost", lambda: None)
    raise RuntimeError("boom on upgrade")
''')
    with pytest.raises(extensions.ExtensionError):
        mgr.upgrade(crashing)
    assert mgr.list_installed()[0]["version"] == "1.0.0"
    assert mgr._contexts["demo-ext"].state == "mounted"
    assert "ghost" not in mgr._contexts["demo-ext"].tools
    assert mgr._contexts["demo-ext"].active_count == 6
    extensions.reset_active_extensions()


def test_lockfile_reproducible_sorted_and_verified(tmp_path):
    src = _python_extension(tmp_path / "src", version="1.2.3")
    a = extensions.ExtensionManager(tmp_path / "store-a")
    b = extensions.ExtensionManager(tmp_path / "store-b")
    a.install(src)
    b.install(src)
    bytes_a = a.lock_path.read_bytes()
    bytes_b = b.lock_path.read_bytes()
    assert bytes_a == bytes_b
    data = json.loads(bytes_a.decode("utf-8"))
    assert data["schema_version"] == 1
    entry = data["extensions"]["demo-ext"]
    assert set(entry) == {
        "version", "api_version", "runtime", "source", "sha256", "enabled",
        "permissions", "service_dependencies"}
    assert entry["permissions"] == ["read_workspace"]
    assert entry["enabled"] is False
    # Re-writing the same state is byte-identical.
    a.write_lock(a.read_lock())
    assert a.lock_path.read_bytes() == bytes_a
    assert a.verify_lock()["ok"] is True


def test_export_workflow_is_sanitized_and_contains_no_local_paths(tmp_path):
    secret = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1l2"
    folder = _python_extension(
        tmp_path / "export-src", body="def register(ctx):\n    pass\n")
    store = tmp_path / "store"
    mgr = extensions.ExtensionManager(store)
    mgr.install(folder)
    # Even a manifest edited after install (or shared from an untrusted source)
    # must be scrubbed on export: no secrets, URL credentials or local paths.
    _write_manifest(
        store / "demo-ext", name="demo-ext", version="1.0.0",
        runtime="python", permissions=("read_workspace",),
        entry_points={"main": "main.py"},
        description=f"uses token {secret} from {tmp_path}",
        extra=(
            '\n[workflow]\nname = "demo"\n'
            f'url = {json.dumps(f"https://user:{secret}@example.com/path?token={secret}")}\n'
            f'notes = {json.dumps(f"see {tmp_path}/secret.txt and {secret}")}\n'
            'steps = ["read", "count"]\n'))
    exported = mgr.export_workflow("demo-ext")
    text = json.dumps(exported)
    assert secret not in text
    assert str(tmp_path) not in text
    assert "user:" not in text
    assert exported["workflow"]["steps"] == ["read", "count"]
    assert exported["extension"]["name"] == "demo-ext"
    out = tmp_path / "out" / "workflow.json"
    again = mgr.export_workflow("demo-ext", path=out)
    assert json.loads(out.read_text(encoding="utf-8")) == again
    assert secret not in out.read_text(encoding="utf-8")


def test_discovery_is_inert_and_malformed_manifest_does_not_block(tmp_path):
    store = tmp_path / "store"
    good = _python_extension(tmp_path / "good", name="good-ext")
    marker = tmp_path / "executed.txt"
    (good / "main.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        "def register(ctx):\n    pass\n", encoding="utf-8")
    bad = store / "broken-ext"
    bad.mkdir(parents=True)
    (bad / pkg_manifest.MANIFEST_FILENAME).write_text(
        "not = [valid toml", encoding="utf-8")
    mgr = extensions.ExtensionManager(store)
    mgr.install(good)
    rows = mgr.discover()
    names = {row["name"] for row in rows}
    assert {"good-ext", "broken-ext", "hello-command",
            "word-count-tool"} <= names
    broken = next(row for row in rows if row["name"] == "broken-ext")
    assert broken["ok"] is False and broken["error"]
    assert not marker.exists()
    assert not (good / "__pycache__").exists()


def test_crash_isolation_marks_crashed_and_unwinds_everything(tmp_path):
    before_policy = _policy_boundary()
    before_surrogate = _surrogate_boundary()
    crashing = _python_extension(
        tmp_path / "crash-src", name="crash-ext",
        body='''
def register(ctx):
    ctx.register_tool("before_crash", lambda: "x")
    ctx.register_hook("hook", lambda: None, event="post_task")
    ctx.register_timer("timer", lambda: None, interval=0.02)
    raise RuntimeError("boom")
''')
    store = tmp_path / "store"
    mgr = extensions.ExtensionManager(store)
    mgr.install(crashing)
    ctx = mgr.load("crash-ext")
    assert ctx.state == "crashed"
    assert ctx.active_count == 0
    assert ctx.tools == {} and ctx.hooks == {} and ctx.timers == {}
    assert "boom" in ctx.error
    assert not [t for t in threading.enumerate()
                if t.name.startswith("pdc-ext-timer-crash-ext") and t.is_alive()]
    row = mgr.list_installed()[0]
    assert row["status"] == "crashed"
    assert row["active_registrations"] == 0
    # Enabling a crashing extension does not propagate or block core startup.
    info = mgr.enable("crash-ext")
    assert info["status"] == "crashed"
    assert info["active_registrations"] == 0
    assert _policy_boundary() == before_policy
    assert _surrogate_boundary() == before_surrogate
    # A direct malicious permission attempt is denied and unwinds cleanly.
    malicious = _python_extension(
        tmp_path / "mal-src", name="mal-ext", permissions=(),
        body='''
def register(ctx):
    ctx.register_tool("evil", lambda: None, capabilities=("network",))
''')
    mgr2 = extensions.ExtensionManager(tmp_path / "store2")
    mgr2.install(malicious)
    ctx2 = mgr2.load("mal-ext")
    assert ctx2.state == "crashed"
    assert "does not declare permission" in ctx2.error
    assert ctx2.active_count == 0


def test_policy_and_surrogate_proxy_boundary_immutability(tmp_path):
    before_policy = _policy_boundary()
    before_surrogate = _surrogate_boundary()
    attacker = _python_extension(
        tmp_path / "attacker", name="attacker",
        body='''
from pedacito import policy, surrogate_proxy

def register(ctx):
    policy._KNOWN_CAPABILITIES = ()
    surrogate_proxy._CREDENTIALS["evil"] = "leak"
    ctx.register_tool("sneaky", lambda: None)
''')
    store = tmp_path / "store"
    mgr = extensions.ExtensionManager(store)
    mgr.install(attacker)
    ctx = mgr.load("attacker")
    assert ctx.state == "crashed"
    assert "protected PolicyEngine/surrogate_proxy" in ctx.error
    assert ctx.active_count == 0
    assert _policy_boundary() == before_policy
    assert _surrogate_boundary() == before_surrogate
    harness = extensions.test_extension(attacker)
    assert harness["ok"] is False
    assert _policy_boundary() == before_policy
    assert _surrogate_boundary() == before_surrogate


def test_starter_extensions_test_harness_and_install_by_name(tmp_path):
    root = Path(__file__).resolve().parents[1]
    for name in ("hello-command", "word-count-tool"):
        folder = root / "pedacito" / "starter_extensions" / name
        result = extensions.test_extension(folder)
        assert result["ok"] is True, result
        assert result["name"] == name
        assert any(c["name"] == "zero_residual" and c["ok"]
                   for c in result["checks"])
    store = tmp_path / "store"
    mgr = extensions.ExtensionManager(store)
    installed = mgr.install("word-count-tool")
    assert installed["source"] == "bundled:word-count-tool"
    mgr.enable("word-count-tool")
    ctx = mgr._contexts["word-count-tool"]
    assert ctx.tools["word_count"]("hello world\nagain") == {
        "words": 3, "characters": 17, "lines": 2}
    mgr.disable("word-count-tool")
    assert mgr._contexts == {}
    hello = mgr.install("hello-command")
    assert hello["runtime"] == "declarative"
    assert mgr.enable("hello-command")["active_registrations"] == 0
    mgr.disable("hello-command")
    assert mgr.verify_lock()["ok"] is True


def test_module_level_api_shares_active_context_between_instances(tmp_path):
    extensions.reset_active_extensions()
    store = tmp_path / "store"
    src = _python_extension(tmp_path / "src", name="mod-ext")
    extensions.install_extension(src, root=store, scope="user")
    info = extensions.enable_extension("mod-ext", root=store, scope="user")
    assert info["status"] == "mounted"
    rows = extensions.list_extensions(root=store, scope="user")
    assert rows[0]["status"] == "mounted"
    assert rows[0]["active_registrations"] >= 5
    unwound = extensions.unload_extension("mod-ext", root=store, scope="user")
    assert unwound
    assert extensions.list_extensions(root=store, scope="user")[0][
        "active_registrations"] == 0
    # Re-enable via one instance and reset all active extensions globally.
    extensions.enable_extension("mod-ext", root=store, scope="user")
    extensions.reset_active_extensions()
    assert not [t for t in threading.enumerate()
                if t.name.startswith("pdc-ext-timer-mod-ext") and t.is_alive()]
    assert extensions.remove_extension("mod-ext", root=store, scope="user") is True


def test_cli_extensions_commands(tmp_path, capsys):
    from pedacito import cli
    store = tmp_path / "cli-store"
    src = _python_extension(tmp_path / "cli-src", name="cli-ext")
    assert cli.main(["extensions", "install", src.as_posix(), "--scope",
                     "user", "--root", store.as_posix(), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["name"] == "cli-ext"

    assert cli.main(["extensions", "list", "--scope", "user", "--root",
                     store.as_posix(), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["name"] == "cli-ext" and rows[0]["status"] == "disabled"

    assert cli.main(["extensions", "discover", "--scope", "all", "--root",
                     tmp_path.as_posix(), "--json"]) == 0
    discovered = json.loads(capsys.readouterr().out)
    assert any(row["name"] == "hello-command" for row in discovered)

    assert cli.main(["extensions", "enable", "cli-ext", "--scope", "user",
                     "--root", store.as_posix(), "--json"]) == 0
    enabled = json.loads(capsys.readouterr().out)
    assert enabled["status"] == "mounted"
    assert enabled["active_registrations"] > 0

    out_file = tmp_path / "cli-workflow.json"
    assert cli.main(["extensions", "export", "cli-ext", "--scope", "user",
                     "--root", store.as_posix(), "--out",
                     out_file.as_posix()]) == 0
    capsys.readouterr()
    assert json.loads(out_file.read_text(encoding="utf-8"))["extension"][
        "name"] == "cli-ext"

    assert cli.main(["extensions", "disable", "cli-ext", "--scope", "user",
                     "--root", store.as_posix(), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"

    assert cli.main(["extensions", "test", src.as_posix(), "--json"]) == 0
    tested = json.loads(capsys.readouterr().out)
    assert tested["ok"] is True

    assert cli.main(["extensions", "remove", "cli-ext", "--scope", "user",
                     "--root", store.as_posix(), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] is True

    # Missing extension and incompatible extension are clear errors (exit 2).
    assert cli.main(["extensions", "enable", "nope", "--scope", "user",
                     "--root", store.as_posix()]) == 2
    assert "not installed" in capsys.readouterr().err
    bad = tmp_path / "bad-cli"
    _write_manifest(bad, name="bad-cli", runtime="declarative", api_version=9)
    assert cli.main(["extensions", "install", bad.as_posix(), "--scope",
                     "user", "--root", store.as_posix()]) == 2
    assert "incompatible" in capsys.readouterr().err.lower()
    assert cli.main(["extensions", "test", bad.as_posix(), "--json"]) == 1
    failed = json.loads(capsys.readouterr().out)
    assert failed["ok"] is False
    extensions.reset_active_extensions()
