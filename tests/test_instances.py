"""WP-9508 slice 08a: frozen instance identity/resolver and lifecycle.

Covers the frozen identity/resolver contract, legacy personal-path
compatibility, validated names, fail-closed selection, temporary ownership,
safe restart/cleanup, and that unfamiliar or live resources are never deleted.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from pedacito import instances

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_identity():
    instances.reset_instance_identity()
    yield
    instances.reset_instance_identity()


def _rewrite_manifest(instances_dir: Path, name: str, **changes) -> dict:
    path = instances_dir / name / instances.MANIFEST_NAME
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(changes)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return data


# ------------------------------------------------------------------ identity
def test_personal_identity_matches_legacy_paths(tmp_path, monkeypatch):
    if os.name == "nt":
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.delenv(instances.ENV_INSTANCE, raising=False)
    monkeypatch.delenv(instances.ENV_INSTANCES_DIR, raising=False)
    from pedacito import config

    ident = instances.personal_identity()
    assert ident.is_personal
    assert not ident.temporary
    assert ident.root is None
    assert ident.manifest_path is None
    assert ident.config_dir == config._user_config_dir()
    assert ident.state_dir == config._user_state_dir()
    assert ident.user_config == config._user_config_dir() / "config.toml"
    assert ident.themes_file == config._user_config_dir() / "themes.json"
    assert ident.browser_data_dir == ident.cache_dir / "browser"
    assert (Path(ident.to_dict()["browser_data_dir"]).as_posix()
            == ident.browser_data_dir.as_posix())
    assert ident.keyring_service == "pedacito"
    assert ident.project_state_dir(tmp_path) == tmp_path / ".pedacito"
    assert ident.project_cache_dir(tmp_path) == tmp_path / ".pedacito"
    assert ident.instances_dir == ident.state_dir / "instances"


def test_named_layout_and_project_isolation(tmp_path):
    root = tmp_path / "instances"
    info = instances.create_instance("work-1", instances_dir=root)
    ident = info.identity
    inst_root = root / "work-1"
    assert info.kind == "named" and not info.temporary
    assert ident.kind == "named" and not ident.is_personal
    assert ident.root == inst_root
    assert ident.config_dir == inst_root / "config"
    assert ident.state_dir == inst_root / "state"
    assert ident.cache_dir == inst_root / "cache"
    assert ident.locks_dir == inst_root / "locks"
    assert ident.sockets_dir == inst_root / "sockets"
    assert ident.workers_dir == inst_root / "workers"
    assert ident.tmp_dir == inst_root / "tmp"
    assert ident.logs_dir == inst_root / "logs"
    assert ident.user_config == inst_root / "config" / "config.toml"
    assert ident.themes_file == inst_root / "config" / "themes.json"
    assert ident.browser_data_dir == inst_root / "cache" / "browser"
    assert (Path(ident.to_dict()["browser_data_dir"]).as_posix()
            == ident.browser_data_dir.as_posix())
    assert ident.manifest_path == inst_root / instances.MANIFEST_NAME
    assert ident.keyring_service == "pedacito.instance.work-1"
    assert ident.project_state_dir(tmp_path) == (
        tmp_path / ".pedacito" / "instances" / "work-1")
    for path in (ident.config_dir, ident.state_dir, ident.cache_dir,
                 ident.locks_dir, ident.sockets_dir, ident.workers_dir,
                 ident.tmp_dir, ident.logs_dir):
        assert path.is_dir()
    if os.name != "nt":
        assert stat.S_IMODE(inst_root.stat().st_mode) == 0o700
        assert stat.S_IMODE(ident.manifest_path.stat().st_mode) == 0o600
    manifest = json.loads(ident.manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == instances.SCHEMA_VERSION
    assert manifest["id"] == info.instance_id
    assert manifest["generation"] == 1


def test_browser_data_dir_isolated_across_identity_kinds(tmp_path, monkeypatch):
    if os.name == "nt":
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.delenv(instances.ENV_INSTANCE, raising=False)
    monkeypatch.delenv(instances.ENV_INSTANCES_DIR, raising=False)
    root = tmp_path / "instances"
    personal = instances.personal_identity()
    named = instances.create_instance("work", instances_dir=root).identity
    temporary = instances.create_instance(
        "tmp-web", temporary=True, instances_dir=root).identity
    dirs = [personal.browser_data_dir, named.browser_data_dir,
            temporary.browser_data_dir]
    assert len({str(path) for path in dirs}) == 3
    assert personal.browser_data_dir == personal.cache_dir / "browser"
    assert named.browser_data_dir == named.cache_dir / "browser"
    assert temporary.browser_data_dir == temporary.cache_dir / "browser"
    # Named/temporary creation prepares the per-instance browser directory;
    # personal stays lazy and read-only path lookup exposes the same path.
    assert not personal.browser_data_dir.exists()
    assert named.browser_data_dir.is_dir()
    assert temporary.browser_data_dir.is_dir()
    for ident in (personal, named, temporary):
        assert (Path(ident.to_dict()["browser_data_dir"]).as_posix()
                == ident.browser_data_dir.as_posix())
    # Creation is explicit, idempotent and fail-closed against symlinks/non-dirs.
    created = named.ensure_browser_data_dir()
    assert created == named.browser_data_dir and created.is_dir()
    outside = tmp_path / "outside-browser"
    outside.mkdir()
    link = personal.browser_data_dir
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pass
    else:
        with pytest.raises(instances.InstanceInvalidError):
            personal.ensure_browser_data_dir()
        assert not (outside / "storage").exists()
    not_dir = temporary.browser_data_dir
    not_dir.rmdir()
    not_dir.write_text("not a dir", encoding="utf-8")
    with pytest.raises(instances.InstanceInvalidError):
        temporary.ensure_browser_data_dir()
    assert not_dir.read_text(encoding="utf-8") == "not a dir"


def test_status_json_exposes_read_only_browser_data_dir(tmp_path, monkeypatch,
                                                       capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv(instances.ENV_INSTANCES_DIR, str(tmp_path / "instances"))
    monkeypatch.delenv(instances.ENV_INSTANCE, raising=False)
    instances.reset_instance_identity()
    from types import SimpleNamespace

    from pedacito.cli import cmd_ops

    args = SimpleNamespace(action="status", name=None, temporary=False,
                           json=True)
    assert cmd_ops._cmd_instance(args) == 0
    payload = json.loads(capsys.readouterr().out)
    active = payload["active"]
    expected = Path(active["cache_dir"]) / "browser"
    assert (Path(active["browser_data_dir"]).as_posix()
            == expected.as_posix())
    assert not expected.exists()


def test_name_validation_and_reserved_names():
    for good in ("work", "a", "team-a_1.2", "tmp-123-abcd"):
        assert instances.validate_instance_name(good) == good
        assert instances.is_valid_instance_name(good)
    bad = ("", " Work", "work ", "Bad", "bad/name", "bad\\name", "../x",
           "..", "a..b", "a.", ".hidden", "-dash", "a" * 65,
           "default", "personal", "temp", "temporary", "con", "nul.txt",
           None, 7, b"work")
    for value in bad:
        assert not instances.is_valid_instance_name(value), value
        with pytest.raises(instances.InstanceNameError):
            instances.validate_instance_name(value)


# ------------------------------------------------------------- create/list/inspect
def test_create_list_inspect_and_skip_unfamiliar(tmp_path):
    root = tmp_path / "instances"
    named = instances.create_instance("work", instances_dir=root)
    temp = instances.create_instance("tmp-one", temporary=True,
                                     instances_dir=root)
    (root / "foreign").mkdir()
    (root / "foreign" / "keep.txt").write_text("keep", encoding="utf-8")
    (root / "notes.txt").write_text("keep", encoding="utf-8")
    (root / "broken").mkdir()
    (root / "broken" / instances.MANIFEST_NAME).write_text(
        "{not-json", encoding="utf-8")

    listed = instances.list_instances(instances_dir=root)
    assert [item.name for item in listed] == ["tmp-one", "work"]
    assert listed[0].temporary and not listed[1].temporary
    called = instances.inspect_instance("work", instances_dir=root)
    assert called.instance_id == named.instance_id
    assert called.owner_pid == os.getpid()
    assert called.owner_alive is True
    assert called.live is False
    assert called.to_dict()["config_dir"] == str(named.identity.config_dir)
    assert temp.identity.project_state_dir(tmp_path).name == "tmp-one"
    # Inspection/list never deletes unfamiliar or malformed entries.
    assert (root / "foreign" / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (root / "notes.txt").is_file()
    assert (root / "broken" / instances.MANIFEST_NAME).is_file()


def test_create_never_overwrites_existing_or_unfamiliar_paths(tmp_path):
    root = tmp_path / "instances"
    instances.create_instance("work", instances_dir=root)
    with pytest.raises(instances.InstanceExistsError):
        instances.create_instance("work", instances_dir=root)
    foreign = root / "foreign"
    foreign.mkdir()
    (foreign / "data.txt").write_text("do not touch", encoding="utf-8")
    with pytest.raises(instances.InstanceExistsError):
        instances.create_instance("foreign", instances_dir=root)
    assert (foreign / "data.txt").read_text(encoding="utf-8") == "do not touch"
    corrupt = root / "corrupt"
    corrupt.mkdir()
    (corrupt / instances.MANIFEST_NAME).write_text("{}", encoding="utf-8")
    with pytest.raises(instances.InstanceExistsError):
        instances.create_instance("corrupt", instances_dir=root)
    assert (corrupt / instances.MANIFEST_NAME).read_text(encoding="utf-8") == "{}"
    # A named create requires a name; a temporary one auto-generates one.
    with pytest.raises(instances.InstanceNameError):
        instances.create_instance(None, instances_dir=root)
    auto = instances.create_instance(None, temporary=True,
                                     instances_dir=root)
    assert auto.name.startswith("tmp-")
    assert instances.is_valid_instance_name(auto.name)


# ----------------------------------------------------------- selection/freezing
def test_resolution_and_fail_closed_selection(tmp_path):
    root = tmp_path / "instances"
    named = instances.create_instance("work", instances_dir=root)
    personal = instances.resolve_instance(name=None, env={},
                                          instances_dir=root)
    assert personal.is_personal
    assert instances.resolve_instance("", instances_dir=root).is_personal
    assert instances.resolve_instance("work", instances_dir=root).name == "work"
    env = {instances.ENV_INSTANCE: "work",
           instances.ENV_INSTANCES_DIR: str(root)}
    assert instances.resolve_instance(env=env).name == "work"
    assert instances.resolve_instance(env={instances.ENV_INSTANCE: ""},
                                      instances_dir=root).is_personal

    with pytest.raises(instances.InstanceNotFoundError):
        instances.resolve_instance("missing", instances_dir=root)
    with pytest.raises(instances.InstanceNameError):
        instances.resolve_instance("../escape", instances_dir=root)
    with pytest.raises(instances.InstanceNameError):
        instances.resolve_instance(" ", instances_dir=root)
    (root / "foreign").mkdir()
    with pytest.raises(instances.InstanceInvalidError):
        instances.resolve_instance("foreign", instances_dir=root)
    broken = root / "broken"
    broken.mkdir()
    (broken / instances.MANIFEST_NAME).write_text("[]", encoding="utf-8")
    with pytest.raises(instances.InstanceInvalidError):
        instances.resolve_instance("broken", instances_dir=root)
    instances.create_instance("tampered", instances_dir=root)
    _rewrite_manifest(root, "tampered", schema_version=99)
    with pytest.raises(instances.InstanceInvalidError):
        instances.resolve_instance("tampered", instances_dir=root)
    assert named.identity.user_config.name == "config.toml"


def test_freeze_is_single_and_fail_closed(tmp_path, monkeypatch):
    root = tmp_path / "instances"
    instances.create_instance("one", instances_dir=root)
    instances.create_instance("two", instances_dir=root)
    frozen = instances.freeze_instance("one", instances_dir=root)
    assert instances.get_instance_identity() is frozen
    assert instances.freeze_instance("one", instances_dir=root) is frozen
    with pytest.raises(instances.InstanceSelectionError):
        instances.freeze_instance("two", instances_dir=root)
    assert instances.get_instance_identity() is frozen
    instances.reset_instance_identity()
    assert instances.get_instance_identity().is_personal

    instances.reset_instance_identity()
    cleaned, name = instances.extract_instance_flag(
        ["--instance=two", "ask", "hello"])
    assert name == "two" and cleaned == ["ask", "hello"]
    monkeypatch.setenv(instances.ENV_INSTANCES_DIR, str(root))
    ident = instances.freeze_for_cli(cleaned, explicit_name=name)
    assert ident.name == "two"
    with pytest.raises(instances.InstanceNameError):
        instances.extract_instance_flag(["--instance"])
    with pytest.raises(instances.InstanceSelectionError):
        instances.extract_instance_flag(
            ["--instance", "one", "--instance", "two"])
    # Tokens after `--` are positional data, not flags.
    cleaned, found = instances.extract_instance_flag(
        ["ask", "--", "--instance", "work"])
    assert found is None and cleaned[-2:] == ["--instance", "work"]


# ------------------------------------------------------------ temporary ownership
def test_temporary_ownership_and_selection(tmp_path, monkeypatch):
    root = tmp_path / "instances"
    info = instances.create_instance("tmp-owned", temporary=True,
                                     instances_dir=root)
    assert info.temporary and info.owner_pid == os.getpid()
    assert info.owner_alive and info.live
    assert instances.resolve_instance("tmp-owned",
                                      instances_dir=root).temporary

    # Another live owner blocks selection, cleanup and stale cleanup.
    _rewrite_manifest(root, "tmp-owned", owner_pid=424242,
                      owner_started_at=None)
    monkeypatch.setattr(instances, "_pid_alive",
                        lambda pid, started_at=None: int(pid) == 424242)
    other = instances.inspect_instance("tmp-owned", instances_dir=root)
    assert other.owner_alive and other.live
    with pytest.raises(instances.InstanceSelectionError):
        instances.resolve_instance("tmp-owned", instances_dir=root)
    with pytest.raises(instances.InstanceLiveError):
        instances.cleanup_instance("tmp-owned", instances_dir=root)
    report = instances.cleanup_stale(instances_dir=root)
    assert report.removed == ()
    assert report.skipped and report.skipped[0][0] == "tmp-owned"
    assert (root / "tmp-owned").is_dir()

    # A dead owner is stale: selection fails closed; cleanup_stale removes it.
    _rewrite_manifest(root, "tmp-owned", owner_pid=424243,
                      owner_started_at=None)
    with pytest.raises(instances.InstanceSelectionError):
        instances.resolve_instance("tmp-owned", instances_dir=root)
    stale = instances.inspect_instance("tmp-owned", instances_dir=root)
    assert not stale.owner_alive and not stale.live
    report = instances.cleanup_stale(instances_dir=root)
    assert report.removed == ("tmp-owned",)
    assert not (root / "tmp-owned").exists()


def test_cleanup_refuses_live_resources_and_preserves_unfamiliar(tmp_path):
    root = tmp_path / "instances"
    info = instances.create_instance("tmp-live", temporary=True,
                                     instances_dir=root)
    (info.identity.locks_dir / "held.lock").write_text("x", encoding="utf-8")
    with pytest.raises(instances.InstanceLiveError):
        instances.cleanup_instance("tmp-live", instances_dir=root)
    assert info.identity.root.is_dir()
    assert (info.identity.locks_dir / "held.lock").is_file()
    cleanup = instances.cleanup_stale(instances_dir=root)
    assert cleanup.removed == ()
    assert cleanup.skipped[0][0] == "tmp-live"

    (info.identity.locks_dir / "held.lock").unlink()
    daemon = info.identity.state_dir / "daemon.json"
    daemon.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    with pytest.raises(instances.InstanceLiveError):
        instances.cleanup_instance("tmp-live", instances_dir=root)
    assert daemon.is_file()
    daemon.write_text("not-json", encoding="utf-8")
    with pytest.raises(instances.InstanceLiveError):
        instances.cleanup_instance("tmp-live", instances_dir=root)
    daemon.unlink()
    assert instances.cleanup_instance("tmp-live",
                                      instances_dir=root).removed == ("tmp-live",)
    assert not info.identity.root.exists()

    # Sibling unfamiliar entries and corrupt manifests are never deleted.
    stale = instances.create_instance("tmp-stale", temporary=True,
                                      instances_dir=root)
    _rewrite_manifest(root, "tmp-stale", owner_pid=424244,
                      owner_started_at=None)
    foreign = root / "foreign"
    foreign.mkdir()
    (foreign / "keep").write_text("keep", encoding="utf-8")
    broken = root / "broken"
    broken.mkdir()
    (broken / instances.MANIFEST_NAME).write_text("{}", encoding="utf-8")
    (root / "notes.txt").write_text("keep", encoding="utf-8")
    report = instances.cleanup_stale(instances_dir=root)
    assert report.removed == ("tmp-stale",)
    assert not stale.identity.root.exists()
    assert (foreign / "keep").read_text(encoding="utf-8") == "keep"
    assert (broken / instances.MANIFEST_NAME).read_text(encoding="utf-8") == "{}"
    assert (root / "notes.txt").is_file()
    with pytest.raises(instances.InstanceInvalidError):
        instances.cleanup_instance("foreign", instances_dir=root)
    assert (foreign / "keep").is_file()


# ------------------------------------------------------------ restart/context
def test_restart_named_preserves_data_and_refuses_live(tmp_path):
    root = tmp_path / "instances"
    info = instances.create_instance("work", instances_dir=root)
    cfg = info.identity.config_dir / "config.toml"
    state = info.identity.state_dir / "keep.txt"
    cfg.write_text("model = \"x\"\n", encoding="utf-8")
    state.write_text("keep", encoding="utf-8")
    marker = info.identity.sockets_dir / "live.sock"
    marker.write_text("busy", encoding="utf-8")
    with pytest.raises(instances.InstanceLiveError):
        instances.restart_instance("work", instances_dir=root)
    assert instances.inspect_instance("work", instances_dir=root).generation == 1
    marker.unlink()
    restarted = instances.restart_instance("work", instances_dir=root)
    assert restarted.generation == 2
    assert restarted.restarted_at is not None
    assert restarted.instance_id == info.instance_id
    assert cfg.read_text(encoding="utf-8") == "model = \"x\"\n"
    assert state.read_text(encoding="utf-8") == "keep"
    with pytest.raises(instances.InstanceNotFoundError):
        instances.restart_instance("missing", instances_dir=root)


def test_restart_stale_temporary_recreates_owned_instance(tmp_path):
    root = tmp_path / "instances"
    old = instances.create_instance("tmp-old", temporary=True,
                                    instances_dir=root)
    (old.identity.state_dir / "old.txt").write_text("old", encoding="utf-8")
    _rewrite_manifest(root, "tmp-old", owner_pid=424245,
                      owner_started_at=None)
    fresh = instances.restart_instance("tmp-old", instances_dir=root)
    assert fresh.temporary and fresh.owner_pid == os.getpid()
    assert fresh.instance_id != old.instance_id
    assert fresh.generation == 1
    assert not (fresh.identity.state_dir / "old.txt").exists()
    assert instances.resolve_instance(
        "tmp-old", instances_dir=root).temporary


def test_temporary_instance_context_owner_cleanup(tmp_path):
    root = tmp_path / "instances"
    with instances.temporary_instance("tmp-ctx", instances_dir=root) as ident:
        assert ident.temporary
        assert ident.root.is_dir()
        (ident.state_dir / "work.txt").write_text("x", encoding="utf-8")
    assert not (root / "tmp-ctx").exists()

    # A live/unfamiliar marker is preserved on context exit, never deleted.
    with instances.temporary_instance("tmp-safe", instances_dir=root) as ident:
        marker = ident.sockets_dir / "busy.sock"
        marker.write_text("x", encoding="utf-8")
    assert ident.root.is_dir()
    assert marker.is_file()
    marker.unlink()
    assert instances.cleanup_instance("tmp-safe",
                                      instances_dir=root).removed == ("tmp-safe",)


# ----------------------------------------------------------- config/CLI wiring
def test_config_paths_use_frozen_instance_in_subprocess(tmp_path):
    root = tmp_path / "instances"
    info = instances.create_instance("work", instances_dir=root)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PEDACITO_")}
    env["PYTHONPATH"] = str(REPO_ROOT)
    env[instances.ENV_INSTANCES_DIR] = str(root)
    env[instances.ENV_INSTANCE] = "work"
    probe = (
        "from pedacito import config, instances\n"
        "i = instances.get_instance_identity()\n"
        "assert i.name == 'work'\n"
        "assert config.USER_CONFIG == i.user_config\n"
        "assert config.USER_STATE_DIR == i.state_dir\n"
        "assert config.USER_THEMES == i.themes_file\n"
        "assert config.user_config_dir() == i.config_dir\n"
        "print('ok')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], cwd=str(REPO_ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "ok"
    assert info.identity.user_config == root / "work" / "config" / "config.toml"

    # Importing config with a missing selected instance fails closed.
    bad_env = dict(env)
    bad_env[instances.ENV_INSTANCE] = "missing"
    done = subprocess.run(
        [sys.executable, "-c", "import pedacito.config"],
        cwd=str(REPO_ROOT), env=bad_env,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert done.returncode != 0
    assert "InstanceNotFoundError" in done.stderr or "does not exist" in done.stderr

    # CLI --instance dispatch freezes before config/logging and exits 2 cleanly.
    done = subprocess.run(
        [sys.executable, "-m", "pedacito", "--instance", "work", "--version"],
        cwd=str(REPO_ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    for argv in (["--instance", "missing", "--version"],
                 ["--instance", "bad/name", "--version"]):
        done = subprocess.run(
            [sys.executable, "-m", "pedacito", *argv],
            cwd=str(REPO_ROOT), env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
        assert done.returncode == 2
        assert "ERROR:" in done.stderr
    env_missing = dict(env)
    env_missing[instances.ENV_INSTANCE] = "missing"
    done = subprocess.run(
        [sys.executable, "-m", "pedacito", "--version"],
        cwd=str(REPO_ROOT), env=env_missing,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert done.returncode == 2
    assert "ERROR:" in done.stderr


def test_importing_instance_module_does_not_load_config():
    env = {k: v for k, v in os.environ.items() if not k.startswith("PEDACITO_")}
    env["PYTHONPATH"] = str(REPO_ROOT)
    probe = (
        "import sys\n"
        "import pedacito.instances\n"
        "assert 'pedacito.config' not in sys.modules\n"
        "print('ok')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], cwd=str(REPO_ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "ok"


def test_symlinked_instance_is_refused_and_outside_data_kept(tmp_path):
    root = tmp_path / "instances"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep", encoding="utf-8")
    link = root / "escaped"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    with pytest.raises(instances.InstanceInvalidError):
        instances.resolve_instance("escaped", instances_dir=root)
    with pytest.raises(instances.InstanceInvalidError):
        instances.cleanup_instance("escaped", instances_dir=root)
    assert link.is_symlink()
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep"


def test_path_surface_inventory_is_complete():
    assert set(instances.PATH_SURFACES) == {
        "config_paths", "cli_dispatch", "settings", "browser_data", "state",
        "project_caches", "credentials", "locks", "sockets", "workers",
    }
    for name, entry in instances.PATH_SURFACES.items():
        assert entry["modules"], name
        assert entry["resolver"] and entry["note"], name
