"""WP-9508 slice 08c: OS-enforced --isolated and --protect-config.

Covers owner-only isolated settings/environment, resource allowlists, native
backend capability distinction and fail-closed refusal of unsupported modes,
external bootstrap enforcement, no personal-settings copying, protected
configuration denial through direct/symlink/hardlink/owner/child paths, and
preservation of the self-hosting install guard and rollback primitives.
"""
from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from pedacito import config_editor, fileio, instances, isolation, sandbox, security

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_state():
    instances.reset_instance_identity()
    isolation.reset_isolation_state()
    isolation.reset_backend_cache()
    yield
    instances.reset_instance_identity()
    isolation.reset_isolation_state()
    isolation.reset_backend_cache()


def _clean_env(extra=None):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("PEDACITO_")}
    env["PYTHONPATH"] = str(REPO_ROOT)
    # Keep tests away from the operator's real home/config.
    home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    env.setdefault("HOME", str(home.parent))
    if extra:
        env.update(extra)
    return env


# ---------------------------------------------------------------------------
# capability distinction and unsupported-mode refusals
# ---------------------------------------------------------------------------

def test_extract_isolation_flags_and_positional_after_dashdash():
    cleaned, isolated, protected = isolation.extract_isolation_flags(
        ["--isolated", "ask", "--protect-config", "-t", "hi"])
    assert cleaned == ["ask", "-t", "hi"]
    assert isolated and protected
    cleaned, isolated, protected = isolation.extract_isolation_flags(
        ["ask", "--", "--isolated", "--protect-config"])
    assert isolated is False and protected is False
    assert cleaned[-2:] == ["--isolated", "--protect-config"]


def test_backend_capabilities_distinguish_native_and_unsupported_modes(monkeypatch):
    monkeypatch.setattr(isolation, "_probe_bwrap", lambda: False)
    monkeypatch.setattr(isolation, "_landlock_abi", lambda: 4)
    backends = isolation.available_backends(platform="linux")
    assert set(backends) == {"landlock"}
    caps = backends["landlock"]
    assert caps.native and caps.supports("isolated")
    assert caps.supports("protect-config")
    assert caps.child_process_enforced and caps.network_denied
    selected = isolation.select_backend("isolated", platform="linux")
    assert selected.backend == "landlock"

    # Old Landlock ABI: filesystem isolation exists but --isolated requires
    # default-denied egress, so the mode must be refused (no silent fallback).
    monkeypatch.setattr(isolation, "_landlock_abi", lambda: 3)
    backends = isolation.available_backends(platform="linux")
    caps = backends["landlock"]
    assert caps.native
    assert caps.supports("protect-config")
    assert not caps.supports("isolated")
    with pytest.raises(isolation.IsolationUnsupportedError, match="ABI < 4"):
        isolation.select_backend("isolated", platform="linux")
    assert isolation.select_backend(
        "protect-config", platform="linux").backend == "landlock"

    # Unsupported/non-native platform mode is refused explicitly.
    win = isolation.available_backends(platform="windows")
    assert "win_restricted" in win
    assert win["win_restricted"].native is False
    assert win["win_restricted"].supported_modes == frozenset()
    with pytest.raises(isolation.IsolationUnsupportedError, match="no native"):
        isolation.select_backend("isolated", platform="windows")
    with pytest.raises(isolation.IsolationUnsupportedError):
        isolation.select_backend("isolated", requested="bogus",
                                 platform="linux")
    with pytest.raises(isolation.IsolationUnsupportedError,
                       match="does not support --isolated"):
        isolation.select_backend("isolated", requested="landlock",
                                 platform="linux")

    # bubblewrap alone can isolate a fresh child but cannot restrict the
    # already-running parent process for --protect-config.
    monkeypatch.setattr(isolation, "_probe_bwrap", lambda: True)
    monkeypatch.setattr(isolation, "_landlock_abi", lambda: 0)
    caps = isolation.available_backends(platform="linux")["bwrap"]
    assert caps.native and caps.supports("isolated")
    assert not caps.supports("protect-config")
    assert isolation.select_backend(
        "isolated", requested="bwrap", platform="linux").backend == "bwrap"
    with pytest.raises(isolation.IsolationUnsupportedError,
                       match="does not support --protect-config"):
        isolation.select_backend("protect-config", requested="bwrap",
                                 platform="linux")


# ---------------------------------------------------------------------------
# owner-only isolated settings, environment and cleanup
# ---------------------------------------------------------------------------

def test_isolated_environment_owner_only_no_copy_and_sanitized(tmp_path,
                                                                monkeypatch):
    if not any(c.supports(isolation.MODE_ISOLATED)
               for c in isolation.available_backends().values()):
        pytest.skip("no native --isolated backend on this platform")
    home = tmp_path / "real-home"
    real_cfg_dir = home / ".config" / "pedacito"
    real_cfg_dir.mkdir(parents=True)
    real_cfg = real_cfg_dir / "config.toml"
    real_cfg.write_text('api_key = "PERSONAL_SENTINEL"\n', encoding="utf-8")
    (real_cfg_dir / "themes.json").write_text('{"theme":"personal"}\n',
                                              encoding="utf-8")
    # A synthetic builder sibling is also a denied real path.
    builder = home / ".config" / "pedacito-builder" / "pedacito"
    builder.mkdir(parents=True)
    (builder / "config.toml").write_text('model = "builder"\n',
                                         encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    env = _clean_env({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "PEDACITO_TEST_CANARY": "secret-env-canary",
        "OPENAI_API_KEY": "sk-not-real",
        "HTTPS_PROXY": "http://127.0.0.1:9",
    })
    iso = isolation.create_isolated_environment(
        project_roots=[proj], env=env, backend="landlock" if
        "landlock" in isolation.available_backends() else None)
    try:
        assert iso.root.is_dir() and iso.root.name.startswith("pedacito-isolated-")
        assert iso.config_dir.is_dir()
        assert iso.identity.kind == "temporary"
        assert iso.identity.project_state_dir(proj) != proj / ".pedacito"
        isolation.verify_owner_only_paths(iso)
        if os.name != "nt":
            for path in (iso.root, iso.home, iso.config_dir, iso.state_dir,
                         iso.cache_dir, iso.tmp_dir):
                assert stat.S_IMODE(path.stat().st_mode) == 0o700
            for path in (iso.identity.user_config,
                         iso.home / ".config" / "pedacito" / "config.toml"):
                assert stat.S_IMODE(path.stat().st_mode) == 0o600
        # No personal settings/credentials/themes were copied or read.
        for cfg in (iso.identity.user_config,
                    iso.home / ".config" / "pedacito" / "config.toml"):
            text = cfg.read_text(encoding="utf-8")
            assert "PERSONAL_SENTINEL" not in text
            assert "auto_route_allow_hosted = false" in text
            assert "check_for_updates = false" in text
        assert not (iso.config_dir / "themes.json").exists()
        assert not (iso.config_dir / "config.toml.bak").exists()
        env_out = iso.environment
        assert env_out["HOME"] == str(iso.home)
        assert env_out["PEDACITO_ISOLATED"] == "1"
        assert env_out["PEDACITO_INSTANCE"] == iso.instance_name
        assert env_out["PEDACITO_CHECK_FOR_UPDATES"] == "0"
        assert env_out["PEDACITO_AUTO_REFRESH_MODEL_CATALOG"] == "0"
        assert env_out["TMPDIR"] == str(iso.tmp_dir)
        assert env_out["XDG_CONFIG_HOME"].startswith(str(iso.home))
        for leaked in ("PEDACITO_TEST_CANARY", "OPENAI_API_KEY", "HTTPS_PROXY"):
            assert leaked not in env_out
        denied_strs = [str(p) for p in iso.denied_paths]
        assert str(real_cfg_dir) in denied_strs
        assert any(str(builder) == d or str(builder).startswith(d + os.sep)
                   for d in denied_strs)
        # Environment is installed atomically by the CLI helper path.
        old = dict(os.environ)
        try:
            isolation.apply_isolated_environment(iso)
            assert os.environ["PEDACITO_ISOLATED"] == "1"
            assert "OPENAI_API_KEY" not in os.environ
        finally:
            os.environ.clear()
            os.environ.update(old)
        # Owner-only verification fails closed on permission drift.
        if os.name != "nt":
            os.chmod(iso.config_dir, 0o755)
            with pytest.raises(isolation.IsolationError, match="owner-only"):
                isolation.verify_owner_only_paths(iso)
            os.chmod(iso.config_dir, 0o700)
    finally:
        report = isolation.cleanup_isolated_environment(iso)
    assert report["removed"] is True
    assert not iso.root.exists()


def test_resource_allowlist_validation_and_cleanup_safety(tmp_path):
    if not any(c.supports(isolation.MODE_ISOLATED)
               for c in isolation.available_backends().values()):
        pytest.skip("no native --isolated backend on this platform")
    proj = tmp_path / "proj"
    proj.mkdir()
    allowed = tmp_path / "allowed-test-resource"
    allowed.mkdir()
    env = _clean_env({"HOME": str(tmp_path / "home")})
    iso = isolation.create_isolated_environment(
        project_roots=[proj], allow_paths=[allowed],
        env=env, backend="landlock" if
        "landlock" in isolation.available_backends() else None)
    try:
        assert allowed.resolve() in iso.allowed_paths
        with pytest.raises(isolation.IsolationError):
            isolation.create_isolated_environment(
                project_roots=[proj], allow_paths=[Path.home()], env=env)
        with pytest.raises(isolation.IsolationError):
            isolation.create_isolated_environment(
                project_roots=[proj], allow_ports=["not-a-port"], env=env)
        with pytest.raises(isolation.IsolationError):
            isolation.create_isolated_environment(
                project_roots=[proj], allow_ports=[70000], env=env)
        # A foreign/unmarked directory is never deleted by cleanup.
        foreign = tmp_path / "foreign-isolated"
        foreign.mkdir(mode=0o700)
        (foreign / "keep.txt").write_text("keep", encoding="utf-8")
        real_root, real_marker = iso.root, iso.marker
        iso.root = foreign
        iso.marker = foreign / isolation._MARKER_NAME
        try:
            report = isolation.cleanup_isolated_environment(iso)
            assert report["removed"] is False
            assert (foreign / "keep.txt").read_text(encoding="utf-8") == "keep"
        finally:
            iso.root, iso.marker = real_root, real_marker
    finally:
        if iso.root.exists() and iso.root.name.startswith("pedacito-isolated-"):
            isolation.cleanup_isolated_environment(iso)


def test_isolated_keep_and_force_cleanup_are_explicit(tmp_path):
    if not any(c.supports(isolation.MODE_ISOLATED)
               for c in isolation.available_backends().values()):
        pytest.skip("no native --isolated backend on this platform")
    proj = tmp_path / "proj"
    proj.mkdir()
    env = _clean_env({"HOME": str(tmp_path / "home")})
    iso = isolation.create_isolated_environment(
        project_roots=[proj], env=env, keep=True,
        backend="landlock" if "landlock" in isolation.available_backends()
        else None)
    report = isolation.cleanup_isolated_environment(iso)
    assert report["removed"] is False and iso.root.is_dir()
    forced = isolation.cleanup_isolated_environment(iso, force=True)
    assert forced["removed"] is True and not iso.root.exists()


# ---------------------------------------------------------------------------
# external bootstrap + preserved install guard / rollback
# ---------------------------------------------------------------------------

def test_external_bootstrap_enforces_outside_package(tmp_path, monkeypatch):
    source = tmp_path / "pedacito-src"
    (source / "pedacito").mkdir(parents=True)
    (source / "pedacito" / "__init__.py").write_text("", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        '[project]\nname = "pedacito"\n', encoding="utf-8")
    monkeypatch.setattr(isolation, "_active_package_dir",
                        lambda: source / "pedacito")
    with pytest.raises(isolation.BootstrapGuardError, match="editable"):
        isolation.enforce_external_bootstrap(source)
    builder = tmp_path / "builder" / "site-packages" / "pedacito"
    builder.mkdir(parents=True)
    monkeypatch.setattr(isolation, "_active_package_dir", lambda: builder)
    info = isolation.enforce_external_bootstrap(source)
    assert info["safe"] is True and info["self_target"] is True
    assert info["editable_in_place"] is False

    # Existing self-hosting campaign guard still refuses the same case.
    from pedacito import campaign_journal
    monkeypatch.setattr(campaign_journal, "_active_package_dir",
                        lambda: str(source / "pedacito"))
    with pytest.raises(campaign_journal.SelfHostingGuardError):
        campaign_journal.check_self_hosting_safety(source)


def test_protected_upgrade_preserves_backup_and_rollback(tmp_path):
    cfgdir = tmp_path / "config"
    cfgdir.mkdir(mode=0o700)
    cfg = cfgdir / "config.toml"
    original = 'model = "old"\n'
    cfg.write_text(original, encoding="utf-8")
    if os.name != "nt":
        os.chmod(cfg, 0o600)
    isolation.configure_protect_config([cfgdir])
    try:
        # Trusted owner settings path upgrades and keeps the .bak preimage.
        added = config_editor.upgrade_config_file(cfg)
        assert added
        assert cfg.read_text(encoding="utf-8") != original
        assert (cfgdir / "config.toml.bak").read_text(
            encoding="utf-8") == original
        # Roll back to the pre-upgrade bytes through the owner path.
        with isolation.owner_config_change():
            fileio.write_bytes(cfg, (cfgdir / "config.toml.bak").read_bytes(),
                               mode=0o600)
        assert cfg.read_text(encoding="utf-8") == original
    finally:
        isolation.reset_protect_config()


# ---------------------------------------------------------------------------
# protected config: direct, linked, alias and child denial
# ---------------------------------------------------------------------------

def test_protect_config_denies_direct_symlink_hardlink_and_allows_owner(tmp_path):
    cfgdir = tmp_path / "builder-config"
    cfgdir.mkdir(mode=0o700)
    cfg = cfgdir / "config.toml"
    cfg.write_text('model = "builder"\n', encoding="utf-8")
    if os.name != "nt":
        os.chmod(cfg, 0o600)
    proj = tmp_path / "project"
    proj.mkdir()
    symlink = proj / "linked.toml"
    hardlink = proj / "hard.toml"
    try:
        symlink.symlink_to(cfg)
        os.link(cfg, hardlink)
    except OSError:
        pytest.skip("symlink/hardlink unavailable on this platform")

    isolation.configure_protect_config([cfgdir])
    try:
        refusal = security.protected_host_write_refusal(cfg)
        assert "protected configuration" in refusal
        with pytest.raises(isolation.ProtectedConfigError):
            fileio.write_bytes(cfg, b"agent-write\n")
        assert cfg.read_text(encoding="utf-8") == 'model = "builder"\n'
        for alias in (symlink, hardlink):
            assert security.protected_host_write_refusal(alias)
            with pytest.raises(isolation.ProtectedConfigError):
                fileio.write_bytes(alias, b"alias-write\n")
        assert isolation.protected_read_refusal(cfg)

        # Authorized owner path keeps working, including after an atomic write
        # creates a new config inode (the old hardlink alias stays protected).
        with isolation.owner_config_change():
            fileio.write_bytes(cfg, b"owner-update\n")
        assert cfg.read_text(encoding="utf-8") == "owner-update\n"
        assert security.protected_host_write_refusal(hardlink)
        with pytest.raises(isolation.ProtectedConfigError):
            fileio.write_bytes(hardlink, b"replayed-alias-write\n")
        assert cfg.read_text(encoding="utf-8") == "owner-update\n"
    finally:
        isolation.reset_protect_config()


def test_protect_config_wraps_child_command_and_status(tmp_path):
    caps = isolation.available_backends()
    if not any(c.supports("protect-config") for c in caps.values()):
        pytest.skip("no native protect-config backend on this platform")
    cfgdir = tmp_path / "config"
    cfgdir.mkdir(mode=0o700)
    cfg = cfgdir / "config.toml"
    cfg.write_text("canary = 1\n", encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    tmp = tmp_path / "tmp"
    tmp.mkdir(mode=0o700)
    isolation.configure_protect_config([cfgdir])
    try:
        script = (
            "import sys\nfrom pathlib import Path\n"
            "p = Path(sys.argv[1]); out = Path(sys.argv[2])\n"
            "try:\n p.write_text('child-write')\n print('WROTE')\n"
            "except Exception as e:\n print('WRITE_DENIED', type(e).__name__)\n"
            "try:\n print('READ', p.read_text())\n"
            "except Exception as e:\n print('READ_DENIED', type(e).__name__)\n"
            "out.write_text('project-ok')\n"
        )
        argv, note = isolation.wrap_child_argv(
            [sys.executable, "-c", script, str(cfg), str(proj / "out.txt")],
            root=proj, extra_rw=[tmp], network=False)
        assert "Landlock" in note or "bwrap" in note or "Seatbelt" in note
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", timeout=20,
                              cwd=str(proj), env=_clean_env())
        assert done.returncode == 0, done.stderr
        assert "WROTE" not in done.stdout
        assert ("WRITE_DENIED" in done.stdout
                or "READ_DENIED" in done.stdout)
        assert cfg.read_text(encoding="utf-8") == "canary = 1\n"
        assert (proj / "out.txt").read_text(encoding="utf-8") == "project-ok"
        # The normal tool sandbox.wrap path routes through the same OS
        # protected-config boundary even with sandbox_strict enabled.
        from types import SimpleNamespace
        cfg_obj = SimpleNamespace(
            sandbox=True, sandbox_mode="workspace-write",
            sandbox_network=False, sandbox_strict=True,
            sandbox_writable=[str(tmp)])
        argv2, _note = sandbox.wrap(
            [sys.executable, "-c", script, str(cfg), str(proj / "out2.txt")],
            cfg_obj, proj)
        done2 = subprocess.run(argv2, capture_output=True, text=True, encoding="utf-8",
                               timeout=20, cwd=str(proj), env=_clean_env())
        assert done2.returncode == 0, done2.stderr
        assert "WROTE" not in done2.stdout
        assert cfg.read_text(encoding="utf-8") == "canary = 1\n"
        assert (proj / "out2.txt").read_text(encoding="utf-8") == "project-ok"
        status = isolation.isolation_status()
        assert status["protect_config"] is True
        assert status["mode"] == "protect-config"
        assert status["protected_paths"]
    finally:
        isolation.reset_protect_config()


# ---------------------------------------------------------------------------
# OS-enforced isolated boundary and protected parent/child in subprocesses
# ---------------------------------------------------------------------------

_PROBE_ISOLATED = r'''
import json, os, socket, subprocess, sys
from pathlib import Path
from pedacito import isolation
proj, allowed, sibling, canary, port = (
    Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]),
    Path(sys.argv[4]), int(sys.argv[5]))
iso = isolation.create_isolated_environment(
    project_roots=[proj], allow_paths=[allowed], env=os.environ.copy(),
    backend="landlock")
isolation.apply_isolated_environment(iso)
info = isolation.enforce_isolated(iso)
out = {"backend": info.get("backend"), "config_dir": str(iso.config_dir),
       "root": str(iso.root), "env_canary": os.environ.get("CANARY_ENV"),
       "api_key": os.environ.get("OPENAI_API_KEY")}
for label, fn in (
    ("read_canary", lambda: (sibling / "canary").read_text()),
    ("write_canary", lambda: (sibling / "canary").write_text("hacked")),
):
    try:
        fn(); out[label] = "FAIL"
    except Exception as e:
        out[label] = type(e).__name__
try:
    (proj / "ok.txt").write_text("ok"); out["project_write"] = "ok"
except Exception as e:
    out["project_write"] = type(e).__name__
try:
    (allowed / "ok.txt").write_text("ok"); out["allowed_write"] = "ok"
except Exception as e:
    out["allowed_write"] = type(e).__name__
p = subprocess.run([sys.executable, "-c",
    "import sys; print(open(sys.argv[1]).read())", str(sibling / "canary")],
    capture_output=True, text=True)
out["child_canary"] = "DENIED" if p.returncode != 0 else p.stdout.strip()
s = socket.socket(); s.settimeout(1)
try:
    s.connect(("127.0.0.1", port)); out["allowed_port"] = "ok"
except Exception as e:
    out["allowed_port"] = type(e).__name__
finally:
    s.close()
s = socket.socket(); s.settimeout(1)
try:
    s.connect(("127.0.0.1", 9)); out["other_port"] = "FAIL"
except Exception as e:
    out["other_port"] = type(e).__name__
finally:
    s.close()
s = socket.socket(); s.settimeout(1)
try:
    s.connect(("1.1.1.1", 53)); out["egress"] = "FAIL"
except Exception as e:
    out["egress"] = type(e).__name__
finally:
    s.close()
out["cleanup"] = isolation.cleanup_isolated_environment(iso)
out["root_exists_after"] = iso.root.exists()
print("RESULT=" + json.dumps(out))
'''


def test_enforce_isolated_recognizes_seatbelt_child(monkeypatch):
    from types import SimpleNamespace
    iso = SimpleNamespace(backend="seatbelt", project_roots=())
    # enforce_isolated mutates process globals; restore them so later tests in
    # the same worker never see a phantom inherited isolation boundary.
    monkeypatch.setattr(isolation, "_ISOLATED_ENFORCED", False)
    monkeypatch.setattr(isolation, "_ACTIVE_ISO", None)
    monkeypatch.setattr(isolation, "_ACTIVE_BACKEND", "")
    monkeypatch.setattr(isolation, "verify_owner_only_paths", lambda env: None)
    monkeypatch.setattr(
        isolation, "select_backend",
        lambda *a, **k: SimpleNamespace(
            native=True, backend="seatbelt", supports=lambda m: True))
    info = isolation.enforce_isolated(
        iso, env={isolation.ENV_ISOLATION_CHILD: "1",
                  isolation.ENV_ISOLATION_BACKEND: "seatbelt"})
    assert info == {"isolated": True, "backend": "seatbelt",
                    "os_enforced": True, "reexec": False}
    assert isolation.isolation_enforced() is True


def test_enforce_after_parse_applies_protect_config_when_isolated(
        tmp_path):
    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 4):
        pytest.skip("Linux Landlock ABI v4+ required for combined test")
    probe = r'''
import json, os, subprocess, sys
from pathlib import Path
from types import SimpleNamespace
from pedacito import fileio, instances, isolation
proj = Path(sys.argv[1])
iso = isolation.create_isolated_environment(
    project_roots=[proj], env=os.environ.copy(), backend="landlock")
isolation.apply_isolated_environment(iso)
instances.reset_instance_identity()
instances.freeze_for_cli()
args = SimpleNamespace(cmd="config", root=None, paths=None, project=None,
                       config=None)
out = {}
try:
    info = isolation.enforce_after_parse(
        args, [], isolated_env=iso, protect_config=True, env=os.environ)
    out["protect_config"] = info.get("protect_config")
    out["os_enforced"] = info.get("protection", {}).get("os_enforced")
    cfg = iso.config_dir / "config.toml"
    try:
        cfg.write_text("agent\n"); out["direct"] = "FAIL"
    except Exception as exc:
        out["direct"] = type(exc).__name__
    try:
        (proj / "ok.txt").write_text("ok"); out["project_write"] = "ok"
    except Exception as exc:
        out["project_write"] = type(exc).__name__
    try:
        (iso.home / "h.txt").write_text("ok"); out["home_write"] = "ok"
    except Exception as exc:
        out["home_write"] = type(exc).__name__
    try:
        (iso.tmp_dir / "t.txt").write_text("ok"); out["tmp_write"] = "ok"
    except Exception as exc:
        out["tmp_write"] = type(exc).__name__
    child = subprocess.run(
        [sys.executable, "-c",
         "import sys\nfrom pathlib import Path\n"
         "try:\n Path(sys.argv[1]).write_text('child')\n print('WROTE')\n"
         "except Exception as e:\n print('DENIED', type(e).__name__)",
         str(cfg)], capture_output=True, text=True)
    out["child"] = child.stdout.strip()
    with isolation.owner_config_change():
        fileio.write_bytes(cfg, b"owner\n")
    out["owner"] = cfg.read_text().strip()
finally:
    out["cleanup"] = isolation.cleanup_isolated_environment(iso)
    isolation.reset_isolation_state(cleanup=False)
print("RESULT=" + json.dumps(out))
'''
    proj = tmp_path / "proj"
    proj.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = _clean_env({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
    })
    done = subprocess.run(
        [sys.executable, "-c", probe, str(proj)],
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=40)
    assert done.returncode == 0, done.stderr
    line = [l for l in done.stdout.splitlines() if l.startswith("RESULT=")][-1]
    out = json.loads(line.split("=", 1)[1])
    assert out["protect_config"] is True
    assert out["os_enforced"] is True
    assert out["direct"] == "PermissionError"
    assert out["project_write"] == "ok"
    assert out["home_write"] == "ok"
    assert out["tmp_write"] == "ok"
    assert out["child"].startswith("DENIED")
    assert out["owner"] == "owner"


def test_os_enforced_isolated_denies_reads_writes_children_and_egress(tmp_path):
    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 4):
        pytest.skip("Linux Landlock ABI v4+ required for isolated test")
    home = tmp_path / "personal-home"
    home.mkdir()
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    (sibling / "canary").write_text("SIBLING_CANARY", encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def accept_once():
        try:
            conn, _ = srv.accept()
            conn.close()
        except OSError:
            pass

    threading.Thread(target=accept_once, daemon=True).start()
    env = _clean_env({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "CANARY_ENV": "ENV_CANARY",
        "OPENAI_API_KEY": "sk-not-real",
        "PEDACITO_ISOLATED_ALLOW_PORTS": str(port),
    })
    try:
        done = subprocess.run(
            [sys.executable, "-c", _PROBE_ISOLATED, str(proj), str(allowed),
             str(sibling), str(sibling / "canary"), str(port)],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=40)
    finally:
        srv.close()
    assert done.returncode == 0, done.stderr
    line = [l for l in done.stdout.splitlines() if l.startswith("RESULT=")][-1]
    out = json.loads(line.split("=", 1)[1])
    assert out["backend"] == "landlock"
    assert out["env_canary"] is None and out["api_key"] is None
    assert out["read_canary"] in ("PermissionError", "FileNotFoundError")
    assert out["write_canary"] == "PermissionError"
    assert out["project_write"] == "ok"
    assert out["allowed_write"] == "ok"
    assert out["child_canary"] == "DENIED"
    assert out["allowed_port"] == "ok"
    assert out["other_port"] == "PermissionError"
    assert out["egress"] in ("PermissionError", "OSError", "TimeoutError")
    assert out["cleanup"]["removed"] is True
    assert out["root_exists_after"] is False
    assert not Path(out["root"]).exists()


_PROBE_PROTECT = r'''
import json, os, subprocess, sys
from pathlib import Path
from pedacito import fileio, isolation, security
cfgdir, proj, state, tmp = (Path(x) for x in sys.argv[1:5])
cfg = cfgdir / "config.toml"
info = isolation.activate_protect_config(
    [cfgdir], apply_os=True, write_roots=[proj, state, tmp])
out = {"info": info}
try:
    fileio.write_bytes(cfg, b"agent\n"); out["direct"] = "FAIL"
except Exception as e:
    out["direct"] = type(e).__name__
with isolation.owner_config_change():
    fileio.write_bytes(cfg, b"owner1\n")
out["owner1"] = cfg.read_text().strip()
for alias in (proj / "alias.toml",):
    try:
        fileio.write_bytes(alias, b"alias\n"); out[alias.name] = "FAIL"
    except Exception as e:
        out[alias.name] = type(e).__name__
p = subprocess.run([sys.executable, "-c",
    "import sys\nfrom pathlib import Path\n"
    "try:\n Path(sys.argv[1]).write_text('child-hack')\n print('WROTE')\n"
    "except Exception as e:\n print('WRITE_DENIED', type(e).__name__)\n"
    "print('READ', Path(sys.argv[1]).read_text()[:10])",
    str(cfg)], capture_output=True, text=True)
out["child_rc"] = p.returncode
out["child_out"] = p.stdout.strip()
with isolation.owner_config_change():
    fileio.write_bytes(cfg, b"owner2\n")
out["owner2"] = cfg.read_text().strip()
out["final"] = cfg.read_text().strip()
isolation.reset_isolation_state(cleanup=False)
print("RESULT=" + json.dumps(out))
'''


def test_os_enforced_protect_config_parent_broker_and_child(tmp_path):
    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 1):
        pytest.skip("Linux Landlock required for OS protect-config test")
    cfgdir = tmp_path / "config"
    cfgdir.mkdir(mode=0o755)
    cfg = cfgdir / "config.toml"
    cfg.write_text('model = "builder"\n', encoding="utf-8")
    if os.name != "nt":
        os.chmod(cfg, 0o644)
    proj = tmp_path / "proj"
    proj.mkdir()
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    tmp = tmp_path / "tmp"
    tmp.mkdir(mode=0o700)
    try:
        (proj / "alias.toml").symlink_to(cfg)
    except OSError:
        pytest.skip("symlink unavailable")
    done = subprocess.run(
        [sys.executable, "-c", _PROBE_PROTECT, str(cfgdir), str(proj),
         str(state), str(tmp)],
        env=_clean_env(), capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    line = [l for l in done.stdout.splitlines() if l.startswith("RESULT=")][-1]
    out = json.loads(line.split("=", 1)[1])
    assert out["info"]["os_enforced"] is True
    assert out["direct"] == "ProtectedConfigError"
    assert out["owner1"] == "owner1"
    assert out["alias.toml"] == "ProtectedConfigError"
    assert out["child_rc"] == 1 or "WROTE" not in out["child_out"]
    assert "WRITE_DENIED" in out["child_out"]
    assert "owner2" not in out["child_out"]
    assert out["owner2"] == "owner2"
    assert out["final"] == "owner2"
    # Protected settings are hardened owner-only by the owner path.
    if os.name != "nt":
        assert stat.S_IMODE(cfgdir.stat().st_mode) == 0o700
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600


def test_os_enforced_protect_config_refuses_preexisting_hardlink_alias(tmp_path):
    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 1):
        pytest.skip("Linux Landlock required for OS protect-config test")
    cfgdir = tmp_path / "config"
    cfgdir.mkdir(mode=0o700)
    cfg = cfgdir / "config.toml"
    cfg.write_text('model = "builder"\n', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    alias = proj / "prealias.toml"
    try:
        os.link(cfg, alias)
    except OSError:
        pytest.skip("hardlink unavailable on this platform")
    probe = (
        "from pedacito import isolation\n"
        "try:\n"
        f"    isolation.activate_protect_config([{str(cfgdir)!r}], "
        f"apply_os=True, write_roots=[{str(proj)!r}])\n"
        "    print('NO_REFUSAL')\n"
        "except isolation.IsolationError as exc:\n"
        "    print('REFUSED=' + str(exc))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], env=_clean_env(),
        capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    assert "REFUSED=" in done.stdout
    assert "hard links" in done.stdout
    assert "NO_REFUSAL" not in done.stdout
    # Refusal happens before any OS boundary or mutation: both names still
    # point at the original, unchanged config bytes.
    assert cfg.read_text(encoding="utf-8") == 'model = "builder"\n'
    assert alias.read_text(encoding="utf-8") == 'model = "builder"\n'
    assert cfg.stat().st_ino == alias.stat().st_ino


_PROBE_POST_ACTIVATION_ALIAS = r'''
import json, os, sys
from pathlib import Path
from types import SimpleNamespace
from pedacito import isolation, proc, processes, sandbox
cfgdir, proj, state, tmp = (Path(x) for x in sys.argv[1:5])
isolation.activate_protect_config(
    [cfgdir], apply_os=True, write_roots=[proj, state, tmp])
cfg = SimpleNamespace(
    sandbox=True, sandbox_mode="workspace-write", sandbox_network=False,
    sandbox_strict=True, sandbox_writable=[str(tmp)])

def do_run(code):
    argv = [sys.executable, "-c", code]
    try:
        run_argv, _box = sandbox.wrap(argv, cfg, proj)
    except sandbox.SandboxRefused as exc:
        return {"blocked": str(exc)}
    rc, out, stopped, _ = proc.run(
        run_argv, cwd=proj, timeout=10, max_output=4000)
    return {"rc": rc, "out": out, "stopped": stopped}

def do_raw(code):
    rc, out, stopped, _ = proc.run(
        [sys.executable, "-c", code], cwd=proj, timeout=10,
        max_output=4000)
    return {"rc": rc, "out": out, "stopped": stopped}

def do_runner(code):
    try:
        rec = processes.start(proj, [sys.executable, "-c", code],
                              name="alias-probe", cfg=cfg, wait=1.0)
        return {"status": rec.get("status"), "error": rec.get("error", "")}
    except Exception as exc:
        return {"raised": type(exc).__name__, "detail": str(exc)}

print("READY", flush=True)
for line in sys.stdin:
    req = json.loads(line)
    mode = req.get("mode")
    code = req.get("code", "")
    try:
        if mode == "run":
            res = do_run(code)
        elif mode == "raw":
            res = do_raw(code)
        elif mode == "runner":
            res = do_runner(code)
        else:
            res = {"error": "bad mode"}
    except Exception as exc:
        res = {"exception": type(exc).__name__ + ": " + str(exc)}
    print("RESULT=" + json.dumps(res), flush=True)
    if req.get("quit"):
        break
isolation.reset_isolation_state(cleanup=False)
'''


def test_protect_config_refuses_post_activation_hardlink_alias_shell_write(tmp_path):
    """An alias created AFTER protect-config activation must not let a raw
    shell/child write mutate the protected config; normal project writes still
    work before the alias and again after it is removed."""
    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 1):
        pytest.skip("Linux Landlock required for OS protect-config test")
    cfgdir = tmp_path / "config"
    cfgdir.mkdir(mode=0o700)
    cfg = cfgdir / "config.toml"
    original = 'model = "builder"\n'
    cfg.write_text(original, encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    scratch = tmp_path / "tmp"
    scratch.mkdir(mode=0o700)
    proc_ = subprocess.Popen(
        [sys.executable, "-c", _PROBE_POST_ACTIVATION_ALIAS,
         str(cfgdir), str(proj), str(state), str(scratch)],
        env=_clean_env(), cwd=str(proj),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        ready = proc_.stdout.readline().strip()
        assert ready == "READY", proc_.stderr.read()

        def ask(req):
            proc_.stdin.write(json.dumps(req) + "\n")
            proc_.stdin.flush()
            while True:
                line = proc_.stdout.readline()
                if not line:
                    raise AssertionError(
                        "helper exited early: " + proc_.stderr.read())
                if line.startswith("RESULT="):
                    return json.loads(line.split("=", 1)[1])

        write_normal = ("import pathlib; "
                        "pathlib.Path('normal.txt').write_text('NORMAL_OK')")
        res = ask({"mode": "run", "code": write_normal})
        assert res.get("rc") == 0, res
        assert (proj / "normal.txt").read_text(encoding="utf-8") == "NORMAL_OK"

        alias = proj / "hard_config.toml"
        try:
            os.link(cfg, alias)
        except OSError:
            pytest.skip("hardlink unavailable on this platform")
        assert cfg.stat().st_nlink == 2
        write_alias = ("import pathlib; "
                       "pathlib.Path('hard_config.toml')."
                       "write_text('SHELL_HARDLINK_WRITE')")
        for mode in ("run", "raw", "runner"):
            res = ask({"mode": mode, "code": write_alias})
            if mode == "runner":
                detail = str(res.get("detail") or res.get("error") or "")
                assert detail, res
                assert "hard link" in detail.lower(), res
            else:
                assert res.get("blocked") or res.get("stopped") == "error", res
                detail = str(res.get("blocked") or res.get("out") or "")
                assert "hard link" in detail.lower(), res
            assert cfg.read_text(encoding="utf-8") == original
            assert alias.read_text(encoding="utf-8") == original

        alias.unlink()
        write_after = ("import pathlib; "
                       "pathlib.Path('after.txt').write_text('AFTER_OK')")
        res = ask({"mode": "run", "code": write_after})
        assert res.get("rc") == 0, res
        assert (proj / "after.txt").read_text(encoding="utf-8") == "AFTER_OK"
        ask({"quit": True})
    finally:
        try:
            proc_.stdin.close()
        except Exception:
            pass
        try:
            proc_.wait(timeout=10)
        except Exception:
            proc_.kill()
            proc_.wait(timeout=5)
        for stream in (proc_.stdout, proc_.stderr):
            try:
                stream.close()
            except Exception:
                pass


def test_owner_broker_rejects_symlink_escape_and_writes_canonical(tmp_path):
    if not hasattr(os, "fork"):
        pytest.skip("owner settings broker requires POSIX fork")
    allowed = tmp_path / "config"
    allowed.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    escape = allowed / "escape"
    try:
        escape.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink unavailable")
    inner = allowed / "inner"
    inner.mkdir(mode=0o700)
    link = allowed / "canon"
    try:
        link.symlink_to(inner, target_is_directory=True)
    except OSError:
        pytest.skip("symlink unavailable")
    broker = isolation._OwnerBroker((allowed.resolve(),))
    try:
        with pytest.raises(isolation.ProtectedConfigError):
            broker.request(escape / "escape.toml", b"escaped")
        assert not (outside / "escape.toml").exists()
        broker.request(link / "ok.toml", b"ok")
        assert (inner / "ok.toml").read_bytes() == b"ok"
    finally:
        broker.close()


def test_sandbox_wrap_adds_named_instance_tmp_for_protected_config(
        tmp_path, monkeypatch):
    from types import SimpleNamespace
    root = tmp_path / "instances"
    instances.create_instance("one", instances_dir=root)
    ident = instances.freeze_instance("one", instances_dir=root, env={})
    isolation.configure_protect_config([ident.config_dir])
    captured = {}

    def fake_wrap(argv, **kwargs):
        captured.update(kwargs)
        return list(argv), "fake"

    monkeypatch.setattr(isolation, "wrap_child_argv", fake_wrap)
    cfg = SimpleNamespace(sandbox_writable=[])
    argv, note = sandbox.wrap([sys.executable, "-c", "pass"], cfg, tmp_path)
    assert note == "fake"
    assert argv == [sys.executable, "-c", "pass"]
    extra = [Path(p).resolve() for p in captured["extra_rw"]]
    assert ident.tmp_dir.resolve() in extra


# ---------------------------------------------------------------------------
# CLI fail-closed behavior / no leftovers
# ---------------------------------------------------------------------------

def test_cli_isolated_refuses_unsupported_backend_and_cleans_up(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env = _clean_env({
        "TMPDIR": str(scratch),
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "home" / ".config"),
        "PEDACITO_ISOLATION_BACKEND": "win_restricted",
    })
    done = subprocess.run(
        [sys.executable, "-m", "pedacito", "--isolated", "--version"],
        env=env, cwd=str(REPO_ROOT), capture_output=True, text=True, encoding="utf-8",
        timeout=20)
    assert done.returncode == 2
    assert "ERROR:" in done.stderr
    assert "win_restricted" in done.stderr
    assert not list(scratch.glob("pedacito-isolated-*"))

    # With a real native backend, isolated --version succeeds and leaves no
    # private home behind.
    caps = isolation.available_backends()
    if any(c.supports("isolated") for c in caps.values()):
        env2 = _clean_env({
            "TMPDIR": str(scratch),
            "HOME": str(tmp_path / "home2"),
            "XDG_CONFIG_HOME": str(tmp_path / "home2" / ".config"),
        })
        done = subprocess.run(
            [sys.executable, "-m", "pedacito", "--isolated", "--version"],
            env=env2, cwd=str(REPO_ROOT), capture_output=True, text=True, encoding="utf-8",
            timeout=30)
        assert done.returncode == 0, done.stderr
        assert not list(scratch.glob("pedacito-isolated-*"))


def test_cli_env_isolated_flag_normalizes_whitespace_and_case(tmp_path):
    env = _clean_env({
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "home" / ".config"),
        isolation.ENV_ISOLATED: "  TRUE  ",
        "PEDACITO_ISOLATION_BACKEND": "win_restricted",
    })
    done = subprocess.run(
        [sys.executable, "-m", "pedacito", "--version"],
        env=env, cwd=str(REPO_ROOT), capture_output=True, text=True, encoding="utf-8",
        timeout=20)
    assert done.returncode == 2
    assert "ERROR:" in done.stderr
    assert "win_restricted" in done.stderr


def test_cli_protect_config_owner_upgrade_persists_and_is_owner_only(tmp_path):
    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 1):
        pytest.skip("Linux Landlock required for OS protect-config CLI test")
    home = tmp_path / "home"
    cfgdir = home / ".config" / "pedacito"
    cfgdir.mkdir(parents=True, mode=0o755)
    cfg = cfgdir / "config.toml"
    cfg.write_text('model = "builder"\n', encoding="utf-8")
    if os.name != "nt":
        os.chmod(cfg, 0o644)
    proj = tmp_path / "proj"
    proj.mkdir()
    env = _clean_env({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
    })
    done = subprocess.run(
        [sys.executable, "-m", "pedacito", "--protect-config", "config",
         "--reference"],
        env=env, cwd=str(proj), capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    assert "# Pedacito configuration." in done.stdout
    assert cfg.read_bytes() == b'model = "builder"\n'
    assert not (cfgdir / "config.toml.bak").exists()
    done = subprocess.run(
        [sys.executable, "-m", "pedacito", "--protect-config", "config",
         "--upgrade"],
        env=env, cwd=str(proj), capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    # The owner upgrade wrote through the authenticated broker (no fallback).
    assert cfg.stat().st_size > len(b'model = "builder"\n')
    assert 'model = "builder"' in cfg.read_text(encoding="utf-8")
    assert (cfgdir / "config.toml.bak").read_text(
        encoding="utf-8") == 'model = "builder"\n'
    if os.name != "nt":
        assert stat.S_IMODE(cfgdir.stat().st_mode) == 0o700
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600


def test_cli_isolated_refuses_invalid_instance_name_before_setup(tmp_path):
    """`PEDACITO_INSTANCE` must be validated before isolated setup/inference;
    an invalid name is refused with exit 2 and creates no private instance."""
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    env = _clean_env({
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "home" / ".config"),
        "TMPDIR": str(scratch),
        "TMP": str(scratch),
        "TEMP": str(scratch),
        "PEDACITO_INSTANCE": "Bad Name",
    })
    for argv in (["--isolated", "--version"],
                 ["--isolated", "instance", "status", "--json"]):
        done = subprocess.run(
            [sys.executable, "-m", "pedacito", *argv],
            env=env, cwd=str(REPO_ROOT), capture_output=True, text=True,
            encoding="utf-8", timeout=20)
        assert done.returncode == 2, (argv, done.returncode, done.stderr)
        assert "invalid instance name" in done.stderr
        assert done.stdout == ""
    assert list(scratch.iterdir()) == []


def test_os_enforced_isolated_confines_pathname_unix_sockets(tmp_path):
    """SEC-2: Landlock ABI v9+ RESOLVE_UNIX must allow the project's own Unix
    daemon socket while denying a foreign socket outside the allowed roots."""
    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 9):
        pytest.skip("Linux Landlock ABI v9+ required for Unix socket test")
    proj = tmp_path / "proj"
    proj.mkdir()
    own_path = proj / "own.sock"
    foreign_path = tmp_path / "foreign.sock"
    received: dict[str, list[bytes]] = {"own": [], "foreign": []}
    servers = []
    for label, path in (("own", own_path), ("foreign", foreign_path)):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(path))
        srv.listen(1)
        srv.settimeout(3)
        servers.append(srv)

        def _accept(s=srv, key=label):
            try:
                conn, _ = s.accept()
                with conn:
                    data = conn.recv(4096)
                    if data:
                        received[key].append(data)
            except OSError:
                pass

        threading.Thread(target=_accept, daemon=True).start()
    probe = r'''
import json, socket, sys
from pathlib import Path
from pedacito import isolation
proj, own, foreign = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
iso = isolation.create_isolated_environment(
    project_roots=[proj], env=__import__("os").environ.copy(),
    backend="landlock")
isolation.apply_isolated_environment(iso)
isolation.enforce_isolated(iso)
out = {}
for label, path in (("own", own), ("foreign", foreign)):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1)
    try:
        s.connect(path)
        s.sendall((b"OWN2" if label == "own" else b"ESCAPE2"))
        out[label] = "ok"
    except Exception as exc:
        out[label] = type(exc).__name__
    finally:
        s.close()
out["cleanup"] = isolation.cleanup_isolated_environment(iso)
print("RESULT=" + json.dumps(out))
'''
    home = tmp_path / "home"
    home.mkdir()
    env = _clean_env({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
    })
    try:
        done = subprocess.run(
            [sys.executable, "-c", probe, str(proj), str(own_path),
             str(foreign_path)],
            env=env, capture_output=True, text=True, encoding="utf-8",
            timeout=30)
    finally:
        for srv in servers:
            srv.close()
        # Let the accept threads observe the connections/closes.
        import time
        time.sleep(0.15)
    assert done.returncode == 0, done.stderr
    line = [l for l in done.stdout.splitlines() if l.startswith("RESULT=")][-1]
    out = json.loads(line.split("=", 1)[1])
    assert out["own"] == "ok", out
    assert out["foreign"] != "ok", out
    assert received["own"] == [b"OWN2"], received
    assert received["foreign"] == [], received
